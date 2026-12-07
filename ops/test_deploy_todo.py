import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

spec = importlib.util.spec_from_file_location("deploy_todo", Path(__file__).with_name("deploy-todo.py"))
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)


@unittest.skipUnless(os.geteuid() == 0, "Deployment tests require root ownership checks")
class DeploymentTests(unittest.TestCase):
    def test_executable_has_unix_shebang(self):
        helper = Path(__file__).with_name("deploy-todo.py")
        self.assertTrue(helper.read_bytes().startswith(b"#!/usr/bin/python3\n"))

    def test_build_and_health_failures_do_not_leave_new_image_active(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            commands = []
            build_fails = False
            configured_image = deploy.IMAGE
            health_results = []
            old_image = "sha256:" + "a" * 64

            def extract_archive(archive, destination):
                for name in ("Dockerfile", ".dockerignore", "package.json", "package-lock.json", "server.js", "auth.js"):
                    (destination / name).write_text("test")

            def fake_run(*args):
                commands.append(args)
                if build_fails and args[:2] == (deploy.DOCKER, "build"):
                    raise subprocess.CalledProcessError(1, args)

            def fake_output(*args):
                if args[-4:] == ("config", "--format", "json", "todo-api"):
                    return '{"services":{"todo-api":{"image":"' + configured_image + '"}}}'
                if args[-3:] == ("ps", "-q", "todo-api"):
                    return "b" * 64
                if args[:2] == (deploy.DOCKER, "inspect"):
                    return old_image
                self.fail(f"Unexpected command: {args}")

            def fake_health(service, health_check):
                self.assertEqual((service, health_check), ("todo-api", deploy.HEALTH_CHECK))
                result = health_results.pop(0)
                if result:
                    raise result

            def deploy_revision(number, sha):
                payload = f"{sha} {number}\n".encode() + b"archive"
                common = {"MAX_ARCHIVE": 1024, "extract_archive": extract_archive}
                with mock.patch.object(sys, "argv", ["deploy-todo.py", "todo"]), \
                     mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload))), \
                     mock.patch.object(deploy, "STATE", root / "state"), \
                     mock.patch.object(deploy.runpy, "run_path", return_value=common), \
                     mock.patch.object(deploy, "run", side_effect=fake_run), \
                     mock.patch.object(deploy, "output", side_effect=fake_output), \
                     mock.patch.object(deploy, "wait_for_health", side_effect=fake_health), \
                     contextlib.redirect_stdout(io.StringIO()):
                    deploy.main()

            health_results[:] = [None]
            deploy_revision(2, "c" * 40)
            self.assertEqual((root / "state" / "todo-sequence").read_text(), f"2 {'c' * 40}\n")
            service_commands = [args for args in commands if args[:len(deploy.COMPOSE)] == deploy.COMPOSE]
            self.assertEqual(service_commands, [(*deploy.COMPOSE, "up", "-d", "--no-deps", "--force-recreate", "todo-api")])

            commands.clear()
            with self.assertRaises(ValueError):
                deploy_revision(1, "d" * 40)
            self.assertEqual(commands, [])

            configured_image = "other-image:local"
            with self.assertRaisesRegex(ValueError, "not configured"):
                deploy_revision(3, "d" * 40)
            self.assertEqual(commands, [])
            configured_image = deploy.IMAGE

            build_fails = True
            with self.assertRaises(subprocess.CalledProcessError):
                deploy_revision(3, "d" * 40)
            self.assertFalse(any(args[:2] == (deploy.DOCKER, "tag") for args in commands))

            commands.clear()
            build_fails = False
            health_results[:] = [RuntimeError("unhealthy"), None]
            with self.assertRaisesRegex(RuntimeError, "previous image restored"):
                deploy_revision(3, "d" * 40)
            self.assertIn((deploy.DOCKER, "tag", old_image, deploy.IMAGE), commands)
            self.assertEqual((root / "state" / "todo-sequence").read_text(), f"2 {'c' * 40}\n")

            commands.clear()
            health_results[:] = [RuntimeError("unhealthy"), RuntimeError("rollback unhealthy")]
            with self.assertRaisesRegex(RuntimeError, "rollback also failed"):
                deploy_revision(3, "d" * 40)

    def test_recipe_deploy_targets_only_recipe_service(self):
        with tempfile.TemporaryDirectory() as directory:
            commands = []
            old_image = "sha256:" + "a" * 64

            def extract_archive(archive, destination):
                for name in deploy.SERVICES["recipe"]["files"]:
                    (destination / name).write_text("test")
                (destination / "src").mkdir()

            def fake_output(*args):
                if args[-4:] == ("config", "--format", "json", "recipe"):
                    return '{"services":{"recipe":{"image":"organise-recipe-api:local"}}}'
                if args[-3:] == ("ps", "-q", "recipe"):
                    return "b" * 64
                if args[:2] == (deploy.DOCKER, "inspect"):
                    return old_image
                self.fail(f"Unexpected command: {args}")

            payload = f"{'c' * 40} 1\n".encode() + b"archive"
            common = {"MAX_ARCHIVE": 1024, "extract_archive": extract_archive}
            with mock.patch.object(sys, "argv", ["deploy-todo.py", "recipe"]), \
                 mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload))), \
                 mock.patch.object(deploy, "STATE", Path(directory) / "state"), \
                 mock.patch.object(deploy.runpy, "run_path", return_value=common), \
                 mock.patch.object(deploy, "run", side_effect=lambda *args: commands.append(args)), \
                 mock.patch.object(deploy, "output", side_effect=fake_output), \
                 mock.patch.object(deploy, "wait_for_health") as health, \
                 contextlib.redirect_stdout(io.StringIO()):
                deploy.main()
            self.assertIn((deploy.DOCKER, "tag", old_image, "organise-recipe-api:previous"), commands)
            self.assertIn((*deploy.COMPOSE, "up", "-d", "--no-deps", "--force-recreate", "recipe"), commands)
            self.assertFalse(any("todo-api" in args for args in commands))
            health.assert_called_once_with("recipe", deploy.RECIPE_HEALTH_CHECK)

    def test_rejects_unknown_service(self):
        with mock.patch.object(sys, "argv", ["deploy-todo.py", "unknown"]):
            with self.assertRaisesRegex(ValueError, "allowlisted"):
                deploy.main()

    def test_onenote_deploy_targets_only_onenote_service(self):
        with tempfile.TemporaryDirectory() as directory:
            commands = []
            old_image = "sha256:" + "a" * 64

            def extract_archive(archive, destination):
                for name in deploy.SERVICES["onenote"]["files"]:
                    (destination / name).write_text("test")

            def fake_output(*args):
                if args[-4:] == ("config", "--format", "json", "onenote-api"):
                    return '{"services":{"onenote-api":{"image":"organise-onenote-api:local"}}}'
                if args[-3:] == ("ps", "-q", "onenote-api"):
                    return "b" * 64
                if args[:2] == (deploy.DOCKER, "inspect"):
                    return old_image
                self.fail(f"Unexpected command: {args}")

            payload = f"{'c' * 40} 1\n".encode() + b"archive"
            common = {"MAX_ARCHIVE": 1024, "extract_archive": extract_archive}
            with mock.patch.object(sys, "argv", ["deploy-todo.py", "onenote"]), \
                 mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload))), \
                 mock.patch.object(deploy, "STATE", Path(directory) / "state"), \
                 mock.patch.object(deploy.runpy, "run_path", return_value=common), \
                 mock.patch.object(deploy, "run", side_effect=lambda *args: commands.append(args)), \
                 mock.patch.object(deploy, "output", side_effect=fake_output), \
                 mock.patch.object(deploy, "wait_for_health") as health, \
                 contextlib.redirect_stdout(io.StringIO()):
                deploy.main()
            self.assertIn((deploy.DOCKER, "tag", old_image, "organise-onenote-api:previous"), commands)
            service_commands = [args for args in commands if args[:len(deploy.COMPOSE)] == deploy.COMPOSE]
            self.assertEqual(service_commands, [(*deploy.COMPOSE, "up", "-d", "--no-deps", "--force-recreate", "onenote-api")])
            health.assert_called_once_with("onenote-api", deploy.ONENOTE_HEALTH_CHECK)
            self.assertEqual((Path(directory) / "state" / "onenote-sequence").read_text(), f"1 {'c' * 40}\n")

    def test_importer_and_finance_target_only_their_own_services(self):
        for name in ("importer", "finance"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                settings = deploy.SERVICES[name]
                commands = []
                old_image = "sha256:" + "a" * 64

                def extract_archive(archive, destination):
                    for filename in settings["files"]:
                        (destination / filename).write_text("test")

                def fake_output(*args):
                    if args[-4:] == ("config", "--format", "json", settings["service"]):
                        return '{"services":{"' + settings["service"] + '":{"image":"' + settings["image"] + '"}}}'
                    if args[-3:] == ("ps", "-q", settings["service"]):
                        return "b" * 64
                    if args[:2] == (deploy.DOCKER, "inspect"):
                        return old_image
                    self.fail(f"Unexpected command: {args}")

                payload = f"{'c' * 40} 1\n".encode() + b"archive"
                common = {"MAX_ARCHIVE": 1024, "extract_archive": extract_archive}
                with mock.patch.object(sys, "argv", ["deploy-todo.py", name]), \
                     mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload))), \
                     mock.patch.object(deploy, "STATE", Path(directory) / "state"), \
                     mock.patch.object(deploy.runpy, "run_path", return_value=common), \
                     mock.patch.object(deploy, "run", side_effect=lambda *args: commands.append(args)), \
                     mock.patch.object(deploy, "output", side_effect=fake_output), \
                     mock.patch.object(deploy, "wait_for_health") as health, \
                     contextlib.redirect_stdout(io.StringIO()):
                    deploy.main()
                self.assertIn((deploy.DOCKER, "tag", old_image, settings["previous"]), commands)
                service_commands = [args for args in commands if args[:len(deploy.COMPOSE)] == deploy.COMPOSE]
                self.assertEqual(service_commands, [(*deploy.COMPOSE, "up", "-d", "--no-deps", "--force-recreate", settings["service"])])
                health.assert_called_once_with(settings["service"], settings["health"])
                self.assertEqual((Path(directory) / "state" / f"{name}-sequence").read_text(), f"1 {'c' * 40}\n")


if __name__ == "__main__":
    unittest.main()
