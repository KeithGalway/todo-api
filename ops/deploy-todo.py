#!/usr/bin/python3
"""Build and deploy the Todo API received over its restricted SSH key."""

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


def run(*command):
    subprocess.run(command, check=True)


def output(*command):
    return subprocess.check_output(command, text=True).strip()


def wait_for_health():
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            result = subprocess.run(
                (*COMPOSE, "exec", "-T", "todo-api", "node", "-e", HEALTH_CHECK),
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=8,
            )
            if result.returncode == 0:
                return
        except subprocess.TimeoutExpired:
            pass
        time.sleep(2)
    raise RuntimeError("Todo API did not become healthy with its database connected")


def main():
    if os.geteuid() != 0 or sys.argv[1:] != ["todo"]:
        raise ValueError("Expected root invocation for Todo deployment")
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
    with open(STATE / "todo.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        sequence_file = STATE / "todo-sequence"
        if sequence_file.exists():
            saved_sequence, saved_revision = sequence_file.read_text().split()
            if sequence < int(saved_sequence) or (
                sequence == int(saved_sequence) and revision != saved_revision
            ):
                raise ValueError("A newer Todo deployment has already completed")

        with tempfile.TemporaryDirectory(prefix="todo-", dir=STATE) as temp:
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
            for name in ("Dockerfile", ".dockerignore", "package.json", "package-lock.json", "server.js", "auth.js"):
                if not (source / name).is_file():
                    raise ValueError(f"Missing Todo build input: {name}")

            config = json.loads(output(*COMPOSE, "config", "--format", "json", "todo-api"))
            if config.get("services", {}).get("todo-api", {}).get("image") != IMAGE:
                raise ValueError("Todo Compose service is not configured to use the deployment image")
            container = output(*COMPOSE, "ps", "-q", "todo-api")
            if not re.fullmatch(r"[0-9a-f]{12,64}", container):
                raise ValueError("Expected exactly one running Todo container")
            old_image = output(DOCKER, "inspect", "--format", "{{.Image}}", container)
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", old_image):
                raise ValueError("Could not identify the running Todo image")
            candidate = f"organise-todo-api:deploy-{uuid.uuid4().hex}"
            run(DOCKER, "build", "--tag", candidate, str(source))
            try:
                run(DOCKER, "tag", old_image, PREVIOUS_IMAGE)
                try:
                    run(DOCKER, "tag", candidate, IMAGE)
                    run(*COMPOSE, "up", "-d", "--no-deps", "--force-recreate", "todo-api")
                    wait_for_health()
                    sequence_temp = temp_path / "sequence"
                    sequence_temp.write_text(f"{sequence} {revision}\n")
                    os.replace(sequence_temp, sequence_file)
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                    try:
                        run(DOCKER, "tag", old_image, IMAGE)
                        run(*COMPOSE, "up", "-d", "--no-deps", "--force-recreate", "todo-api")
                        wait_for_health()
                    except (OSError, RuntimeError, subprocess.SubprocessError) as rollback_error:
                        raise RuntimeError(
                            f"Todo deployment failed: {error}; rollback also failed: {rollback_error}"
                        ) from rollback_error
                    raise RuntimeError(f"Todo deployment failed; previous image restored: {error}") from error
            finally:
                try:
                    run(DOCKER, "image", "rm", candidate)
                except (OSError, subprocess.SubprocessError) as error:
                    print(f"Warning: could not remove candidate image: {error}", file=sys.stderr)
    print(f"Todo deployed: {revision}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, tarfile.TarError, subprocess.SubprocessError) as error:
        print(f"Deployment failed: {error}", file=sys.stderr, flush=True)
        sys.exit(1)
