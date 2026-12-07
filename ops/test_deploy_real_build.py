"""Exercise the real archive extraction and Docker build without deploying."""

import contextlib
import importlib.util
import io
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

if os.geteuid() != 0:
    raise SystemExit("Run as root and provide a deployment header and archive on stdin")

spec = importlib.util.spec_from_file_location("deploy_todo", Path(__file__).with_name("deploy-todo.py"))
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)
name = sys.argv[1] if len(sys.argv) == 2 else "todo" if len(sys.argv) == 1 else None
if name not in deploy.SERVICES:
    raise SystemExit("Expected an allowlisted service name")
settings = deploy.SERVICES[name]
service = settings["service"]
real_run = deploy.run
commands = []


def safe_run(*args):
    if args[:2] == (deploy.DOCKER, "build") or args[:3] == (deploy.DOCKER, "image", "rm"):
        real_run(*args)
    elif args[:2] == (deploy.DOCKER, "tag") or args == (
        *deploy.COMPOSE, "up", "-d", "--no-deps", "--force-recreate", service
    ):
        commands.append(args)
    else:
        raise ValueError(f"Unexpected command in isolated build: {args}")


def fake_output(*args):
    if args == (*deploy.COMPOSE, "config", "--format", "json", service):
        return '{"services":{"' + service + '":{"image":"' + settings["image"] + '"}}}'
    if args == (*deploy.COMPOSE, "ps", "-q", service):
        return "a" * 64
    if args == (deploy.DOCKER, "inspect", "--format", "{{.Image}}", "a" * 64):
        return "sha256:" + "b" * 64
    raise ValueError(f"Unexpected inspection in isolated build: {args}")


with tempfile.TemporaryDirectory(prefix="organise-api-smoke-") as directory:
    with mock.patch.object(sys, "argv", ["deploy-todo.py", name]), \
         mock.patch.object(deploy, "STATE", Path(directory) / "state"), \
         mock.patch.object(deploy, "run", side_effect=safe_run), \
         mock.patch.object(deploy, "output", side_effect=fake_output), \
         mock.patch.object(deploy, "wait_for_health"), \
         contextlib.redirect_stdout(io.StringIO()):
        deploy.main()
    expected = (*deploy.COMPOSE, "up", "-d", "--no-deps", "--force-recreate", service)
    if commands.count(expected) != 1:
        raise RuntimeError("Unexpected simulated service operations")
print(f"Isolated {service} build succeeded; no service or production tag was changed.")
