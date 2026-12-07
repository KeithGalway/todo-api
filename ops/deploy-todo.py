#!/usr/bin/python3
"""Build and deploy an allowlisted API received over a restricted SSH key."""

import fcntl
import json
import os
import re
import runpy
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import Path

STATE = Path("/var/lib/organise-deploy")
COMMON_HELPER = Path("/usr/local/sbin/organise-deploy")
DOCKER = "/usr/bin/docker"
IMAGE = "organise-todo-api:local"
PREVIOUS_IMAGE = "organise-todo-api:previous"
COMPOSE = (
    DOCKER, "compose", "-p", "organise-vps",
    "--env-file", "/home/keith/organise-vps/.env",
    "-f", "/home/keith/organise-vps/compose.yaml",
)
HEALTH_CHECK = (
    'const http=require("http");'
    'const req=http.get("http://127.0.0.1:10000/health",r=>{'
    'let body="";r.on("data",c=>body+=c);r.on("end",()=>{'
    'try{const health=JSON.parse(body);'
    'if(r.statusCode!==200||health.status!=="ok"||health.database!=="connected")'
    'process.exitCode=1;}catch(e){console.error(e.message);process.exitCode=1;}});});'
    'req.setTimeout(3000,()=>req.destroy(new Error("Health check timed out")));'
    'req.on("error",e=>{console.error(e.message);process.exitCode=1;});'
)
RECIPE_HEALTH_CHECK = (
    'const http=require("http");'
    'const req=http.request({hostname:"127.0.0.1",port:4001,path:"/recipes?count=1",method:"HEAD"},'
    'r=>{r.resume();if(r.statusCode!==200)process.exitCode=1;});'
    'req.setTimeout(3000,()=>req.destroy(new Error("Health check timed out")));'
    'req.on("error",e=>{console.error(e.message);process.exitCode=1;});req.end();'
)


def mongo_health_check(default_port):
    return (
        'const http=require("http");'
        f'const req=http.get({{hostname:"127.0.0.1",port:Number(process.env.PORT||{default_port}),path:"/api/health"}},'
        'r=>{let body="";r.on("data",c=>body+=c);r.on("end",()=>{'
        'try{if(r.statusCode!==200||JSON.parse(body).ok!==true)process.exitCode=1;}'
        'catch(e){console.error(e.message);process.exitCode=1;}});});'
        'req.setTimeout(3000,()=>req.destroy(new Error("Health check timed out")));'
        'req.on("error",e=>{console.error(e.message);process.exitCode=1;});'
    )


ONENOTE_HEALTH_CHECK = mongo_health_check(4001)
IMPORTER_HEALTH_CHECK = mongo_health_check(3000)
FINANCE_HEALTH_CHECK = (
    'const http=require("http");'
    'const req=http.get({hostname:"127.0.0.1",port:Number(process.env.PORT||3000),path:"/getdb"},'
    'r=>{let body="";r.on("data",c=>body+=c);r.on("end",()=>{'
    'try{if(r.statusCode!==200||!Array.isArray(JSON.parse(body)))process.exitCode=1;}'
    'catch(e){console.error(e.message);process.exitCode=1;}});});'
    'req.setTimeout(3000,()=>req.destroy(new Error("Health check timed out")));'
    'req.on("error",e=>{console.error(e.message);process.exitCode=1;});'
)
SERVICES = {
    "todo": {
        "service": "todo-api", "image": IMAGE, "previous": PREVIOUS_IMAGE,
        "files": ("Dockerfile", ".dockerignore", "package.json", "package-lock.json", "server.js", "auth.js"),
        "directories": (), "health": HEALTH_CHECK,
    },
    "recipe": {
        "service": "recipe", "image": "organise-recipe-api:local",
        "previous": "organise-recipe-api:previous",
        "files": ("Dockerfile", ".dockerignore", "package.json", "package-lock.json", "server.js"),
        "directories": ("src",), "health": RECIPE_HEALTH_CHECK,
    },
    "onenote": {
        "service": "onenote-api", "image": "organise-onenote-api:local",
        "previous": "organise-onenote-api:previous",
        "files": ("Dockerfile", ".dockerignore", "package.json", "package-lock.json", "server.js"),
        "directories": (), "health": ONENOTE_HEALTH_CHECK,
    },
    "importer": {
        "service": "onenote-importer", "image": "organise-onenote-importer:local",
        "previous": "organise-onenote-importer:previous",
        "files": ("Dockerfile", ".dockerignore", "package.json", "package-lock.json",
                  "server.js", "index.html", "script.js", "graph-client.js"),
        "directories": (), "health": IMPORTER_HEALTH_CHECK,
    },
    "finance": {
        "service": "finance-api", "image": "organise-finance-api:local",
        "previous": "organise-finance-api:previous",
        "files": ("Dockerfile", ".dockerignore", "package.json", "package-lock.json", "app.js"),
        "directories": (), "health": FINANCE_HEALTH_CHECK,
    },
}


def run(*command):
    subprocess.run(command, check=True)


def output(*command):
    return subprocess.check_output(command, text=True).strip()


def wait_for_health(service, health_check):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            result = subprocess.run(
                (*COMPOSE, "exec", "-T", service, "node", "-e", health_check),
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=8,
            )
            if result.returncode == 0:
                return
        except subprocess.TimeoutExpired:
            pass
        time.sleep(2)
    raise RuntimeError(f"{service} did not become healthy with its database connected")


def main():
    if os.geteuid() != 0 or len(sys.argv) != 2 or sys.argv[1] not in SERVICES:
        raise ValueError("Expected root invocation for an allowlisted API deployment")
    name = sys.argv[1]
    settings = SERVICES[name]
    service = settings["service"]
    image = settings["image"]
    header = sys.stdin.buffer.readline(128)
    if not re.fullmatch(rb"[0-9a-f]{40} [1-9][0-9]{0,18}\n", header):
        raise ValueError("Invalid deployment revision")
    revision, sequence_text = header.decode().split()
    sequence = int(sequence_text)

    common = runpy.run_path(str(COMMON_HELPER), run_name="organise_deploy_common")
    STATE.mkdir(mode=0o711, parents=True, exist_ok=True)
    if STATE.is_symlink() or STATE.stat().st_uid != 0 or STATE.stat().st_mode & 0o022:
        raise ValueError("Deployment state directory is not securely owned")
    STATE.chmod(0o711)
    with open(STATE / f"{name}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        sequence_file = STATE / f"{name}-sequence"
        if sequence_file.exists():
            saved_sequence, saved_revision = sequence_file.read_text().split()
            if sequence < int(saved_sequence) or (
                sequence == int(saved_sequence) and revision != saved_revision
            ):
                raise ValueError(f"A newer {name} deployment has already completed")

        with tempfile.TemporaryDirectory(prefix=f"{name}-", dir=STATE) as temp:
            temp_path = Path(temp)
            archive_path = temp_path / "source.tar"
            with archive_path.open("wb") as target:
                size = 0
                while True:
                    chunk = sys.stdin.buffer.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > common["MAX_ARCHIVE"]:
                        raise ValueError("Archive exceeds size limit")
                    target.write(chunk)
            source = temp_path / "source"
            source.mkdir()
            common["extract_archive"](archive_path, source)
            for filename in settings["files"]:
                if not (source / filename).is_file():
                    raise ValueError(f"Missing {name} build input: {filename}")
            for directory in settings["directories"]:
                if not (source / directory).is_dir():
                    raise ValueError(f"Missing {name} build input: {directory}")

            config = json.loads(output(*COMPOSE, "config", "--format", "json", service))
            if config.get("services", {}).get(service, {}).get("image") != image:
                raise ValueError(f"{service} Compose service is not configured to use the deployment image")
            container = output(*COMPOSE, "ps", "-q", service)
            if not re.fullmatch(r"[0-9a-f]{12,64}", container):
                raise ValueError(f"Expected exactly one running {service} container")
            old_image = output(DOCKER, "inspect", "--format", "{{.Image}}", container)
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", old_image):
                raise ValueError(f"Could not identify the running {service} image")
            candidate = f"{image.rsplit(':', 1)[0]}:deploy-{uuid.uuid4().hex}"
            run(DOCKER, "build", "--tag", candidate, str(source))
            try:
                run(DOCKER, "tag", old_image, settings["previous"])
                try:
                    run(DOCKER, "tag", candidate, image)
                    run(*COMPOSE, "up", "-d", "--no-deps", "--force-recreate", service)
                    wait_for_health(service, settings["health"])
                    sequence_temp = temp_path / "sequence"
                    sequence_temp.write_text(f"{sequence} {revision}\n")
                    os.replace(sequence_temp, sequence_file)
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                    try:
                        run(DOCKER, "tag", old_image, image)
                        run(*COMPOSE, "up", "-d", "--no-deps", "--force-recreate", service)
                        wait_for_health(service, settings["health"])
                    except (OSError, RuntimeError, subprocess.SubprocessError) as rollback_error:
                        raise RuntimeError(
                            f"{name} deployment failed: {error}; rollback also failed: {rollback_error}"
                        ) from rollback_error
                    raise RuntimeError(f"{name} deployment failed; previous image restored: {error}") from error
            finally:
                try:
                    run(DOCKER, "image", "rm", candidate)
                except (OSError, subprocess.SubprocessError) as error:
                    print(f"Warning: could not remove candidate image: {error}", file=sys.stderr)
    print(f"{name} deployed: {revision}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, tarfile.TarError, subprocess.SubprocessError) as error:
        print(f"Deployment failed: {error}", file=sys.stderr, flush=True)
        sys.exit(1)
