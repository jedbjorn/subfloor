#!/usr/bin/env python3
"""Behavioral coverage for fork-extension sandbox image identity."""
from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".super-coder" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import run as run_mod  # noqa: E402
import sandbox_devkit  # noqa: E402
from sandbox_devkit import (  # noqa: E402
    MOUNT_MARKER,
    ProvisionFailed,
    SandboxImageError,
    _emit_image_state,
    build_images,
    cleanup_owned_resources,
    docker_run,
    enforce_container_resources,
    image_plan,
    launch_container,
    preflight_image,
    provision_checkout,
    provisioning_fingerprint,
    provisioning_payload,
    readiness,
    retire_superseded_base_images,
    volume_plans,
)


class FakeDocker:
    def __init__(self) -> None:
        self.commands: list[tuple[str, ...]] = []
        self.inputs: list[str | bytes | None] = []
        self.images: dict[str, dict] = {
            "python:3.14-slim": {
                "Id": "sha256:" + "a" * 64,
                "Created": "2026-08-01T00:00:00Z",
                "Config": {"Labels": {}},
            }
        }
        self.volumes: dict[str, dict] = {}
        self.containers: dict[str, str] = {}
        self.image_remove_failures: set[str] = set()
        self.build_counter = 0
        self.package_build_status = 0
        self.package_versions: dict[str, str] = {}
        self.package_architectures: dict[str, str] = {}
        self.package_statuses: dict[str, str] = {}
        self.hook_status = 0
        self.hook_delay = 0.0
        self.daemon_memory = 20 * 1024**3

    def __call__(
        self, command, *, check, text, capture_output=False, input=None, timeout=None
    ):
        self.assert_protocol(check, text)
        command = tuple(command)
        self.commands.append(command)
        self.inputs.append(input)
        if command[:2] == ("docker", "info"):
            return subprocess.CompletedProcess(
                command, 0, f"{self.daemon_memory}\n", ""
            )
        if command[:2] == ("docker", "pull"):
            return subprocess.CompletedProcess(command, 0, "pulled\n", "")
        if command[:2] == ("docker", "build"):
            tag = command[command.index("-t") + 1]
            if "-package-layer-" in tag and self.package_build_status:
                return subprocess.CompletedProcess(
                    command, self.package_build_status, "", "package build failed"
                )
            labels = {}
            for index, value in enumerate(command):
                if value == "--label":
                    key, label_value = command[index + 1].split("=", 1)
                    labels[key] = label_value
            kind = (
                "b"
                if "-base:" in tag
                else "k"
                if "-package-layer-" in tag
                else "p"
                if "-packages-" in tag
                else "e"
            )
            image_id = "sha256:" + kind * 64
            self.build_counter += 1
            self.images[tag] = {
                "Id": image_id,
                "Created": f"2026-08-12T12:00:{self.build_counter:02d}Z",
                "Config": {"Labels": labels},
            }
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:3] == ("docker", "image", "inspect"):
            image = self.images.get(command[3])
            if image is None:
                image = next(
                    (
                        candidate
                        for candidate in self.images.values()
                        if candidate["Id"] == command[3]
                    ),
                    None,
                )
            if image is None:
                return subprocess.CompletedProcess(command, 1, "", "not found")
            return subprocess.CompletedProcess(command, 0, json.dumps([image]), "")
        if command[:3] == ("docker", "volume", "inspect"):
            volume = self.volumes.get(command[3])
            if volume is None:
                return subprocess.CompletedProcess(command, 1, "", "not found")
            return subprocess.CompletedProcess(command, 0, json.dumps([volume]), "")
        if command[:3] == ("docker", "volume", "ls"):
            filters = [
                command[index + 1].removeprefix("label=")
                for index, value in enumerate(command)
                if value == "--filter"
            ]
            names = []
            for name, volume in self.volumes.items():
                labels = volume.get("Labels") or {}
                if all(labels.get(key) == expected for key, expected in (
                    item.split("=", 1) for item in filters
                )):
                    names.append(name)
            return subprocess.CompletedProcess(command, 0, "\n".join(names), "")
        if command[:3] == ("docker", "volume", "create"):
            labels = {}
            for index, value in enumerate(command):
                if value == "--label":
                    key, label_value = command[index + 1].split("=", 1)
                    labels[key] = label_value
            name = command[-1]
            self.volumes.setdefault(name, {"Name": name, "Labels": labels})
            return subprocess.CompletedProcess(command, 0, name + "\n", "")
        if command[:3] == ("docker", "volume", "rm"):
            self.volumes.pop(command[3], None)
            return subprocess.CompletedProcess(command, 0, command[3] + "\n", "")
        if command[:3] == ("docker", "image", "ls"):
            filters = [
                command[index + 1].removeprefix("label=")
                for index, value in enumerate(command)
                if value == "--filter"
            ]
            ids = []
            for image in self.images.values():
                labels = image.get("Config", {}).get("Labels") or {}
                if all(labels.get(key) == expected for key, expected in (
                    item.split("=", 1) for item in filters
                )):
                    ids.append(image["Id"])
            return subprocess.CompletedProcess(command, 0, "\n".join(ids), "")
        if command[:3] == ("docker", "image", "rm"):
            image_id = command[3]
            if image_id in self.image_remove_failures:
                return subprocess.CompletedProcess(command, 1, "", "image is in use")
            self.images = {
                tag: image for tag, image in self.images.items() if image["Id"] != image_id
            }
            return subprocess.CompletedProcess(command, 0, image_id + "\n", "")
        if command[:2] == ("docker", "run"):
            if "/usr/bin/dpkg-query" in command:
                format_index = next(
                    index
                    for index, value in enumerate(command)
                    if value.startswith("--showformat=")
                )
                names = command[format_index + 1 :]
                rows = [
                    "\t".join((
                        name,
                        self.package_architectures.get(name, "amd64"),
                        self.package_versions.get(name, "1.0"),
                        self.package_statuses.get(name, "install ok installed"),
                    ))
                    for name in names
                ]
                return subprocess.CompletedProcess(command, 0, "\n".join(rows) + "\n", "")
            if "--name" in command:
                name = command[command.index("--name") + 1]
                image = next(
                    (self.images[value]["Id"] for value in command if value in self.images),
                    None,
                )
                if image is None:
                    raise AssertionError(f"run image missing from command: {command}")
                self.containers[name] = image
            return subprocess.CompletedProcess(command, 0, "container-id\n", "")
        if command[:2] == ("docker", "update"):
            return subprocess.CompletedProcess(command, 0, command[-1] + "\n", "")
        if command[:3] == ("docker", "rm", "-f"):
            self.containers.pop(command[3], None)
            return subprocess.CompletedProcess(command, 0, command[3] + "\n", "")
        if command[:3] == ("docker", "inspect", "--format"):
            image = self.containers.get(command[4])
            if image is None:
                return subprocess.CompletedProcess(command, 1, "", "not found")
            value = "true\t" + image if "State.Running" in command[3] else image
            return subprocess.CompletedProcess(command, 0, value + "\n", "")
        if command[:2] == ("docker", "exec"):
            if self.hook_delay:
                time.sleep(self.hook_delay)
            return subprocess.CompletedProcess(
                command,
                self.hook_status,
                "provision stdout\n",
                "" if self.hook_status == 0 else "provision stderr\n",
            )
        raise AssertionError(f"unexpected command: {command}")

    @staticmethod
    def assert_protocol(check, text) -> None:
        if check is not False or text not in {True, False}:
            raise AssertionError("runner protocol changed")

    def builds(self) -> list[tuple[str, ...]]:
        return [command for command in self.commands if command[:2] == ("docker", "build")]


class ImageFixture:
    def __init__(
        self,
        parent: Path,
        name: str,
        *,
        sandbox: bool = True,
        mounts: bool = False,
        provision: bool = False,
        packages: list[str] | None = None,
    ) -> None:
        self.root = parent / name
        self.engine = self.root / ".super-coder"
        self.subfloor = self.root / ".subfloor"
        self.state = self.root / ".sc-state"
        self.context = self.root / "container"
        self.engine.mkdir(parents=True)
        (self.engine / "assets").mkdir()
        self.subfloor.mkdir()
        self.state.mkdir()
        self.context.mkdir(parents=True)
        (self.engine / "Dockerfile").write_text("FROM scratch\n")
        (self.engine / "assets" / "github_known_hosts").write_text(
            "github.com ssh-ed25519 AAAATEST\n"
        )
        (self.state / "engine.ref").write_text("a" * 40 + "\n")
        declaration: dict = {"version": 1}
        if provision:
            hook = self.subfloor / "provision"
            hook.write_text("#!/bin/sh\nexit 0\n")
            hook.chmod(0o755)
            (self.root / "requirements.lock").write_text("first\n")
            declaration["hooks"] = {
                "deps": {"argv": ["./.subfloor/provision"], "cwd": "."}
            }
            declaration["provision"] = {
                "hook": "deps",
                "inputs": ["requirements.lock"],
            }
        if sandbox:
            dockerfile = self.context / "Fork.Dockerfile"
            dockerfile.write_text(
                "ARG SC_BASE_IMAGE\n"
                "FROM busybox AS source\n"
                "RUN echo source > /payload\n"
                "FROM ${SC_BASE_IMAGE}\n"
                "COPY --from=source /payload /payload\n"
            )
            declaration["sandbox"] = {
                "dockerfile": "container/Fork.Dockerfile",
                "context": "container",
            }
            if mounts:
                declaration["sandbox"]["mounts"] = [
                    {"name": "python-env", "target": ".venv"}
                ]
        if packages is not None:
            declaration.setdefault("sandbox", {})["packages"] = {"apt": packages}
        (self.subfloor / "dev-kit.json").write_text(json.dumps(declaration))
        (self.root / ".gitignore").write_text("/.sc-state/local/\n")
        subprocess.run(("git", "init", "-q", str(self.root)), check=True)
        subprocess.run(("git", "-C", str(self.root), "add", "."), check=True)
        subprocess.run(
            (
                "git", "-C", str(self.root), "-c", "user.name=Test",
                "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture",
            ),
            check=True,
        )

    def plan(self):
        return image_plan(
            self.root,
            self.engine,
            "20260809T170000.000000Z",
            user="tester",
            uid="1000",
            gid="1000",
        )

    def commit(self, message: str) -> None:
        subprocess.run(("git", "-C", str(self.root), "add", "."), check=True)
        subprocess.run(
            (
                "git", "-C", str(self.root), "-c", "user.name=Test",
                "-c", "user.email=test@example.invalid", "commit", "-qm", message,
            ),
            check=True,
        )


class SandboxImagePlanTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        # `docker_run` creates the session-hash directory under the owner's
        # state home before it mounts it. Keep that out of the real one.
        environment = mock.patch.dict(
            os.environ, {"HOME": str(self.base / "operator-home")})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("XDG_STATE_HOME", None)

    def test_two_installations_share_exact_base_but_not_extension_tag(self):
        left = ImageFixture(self.base, "left").plan()
        right = ImageFixture(self.base, "right").plan()
        self.assertEqual(left.base_tag, right.base_tag)
        self.assertNotEqual(left.runtime_tag, right.runtime_tag)
        self.assertNotEqual(
            left.runtime_labels["sc.fork_identity"],
            right.runtime_labels["sc.fork_identity"],
        )

    def test_extension_contract_is_validated_before_any_docker_command(self):
        fixture = ImageFixture(self.base, "invalid")
        dockerfile = fixture.context / "Fork.Dockerfile"
        for text in (
            "FROM python:3.12\n",
            "ARG SC_BASE_IMAGE\nFROM python:3.12\n",
            "FROM ${SC_BASE_IMAGE}\nARG SC_BASE_IMAGE\n",
        ):
            with self.subTest(text=text):
                dockerfile.write_text(text)
                with self.assertRaisesRegex(SandboxImageError, "SC_BASE_IMAGE"):
                    fixture.plan()

    def test_extension_base_arg_must_be_global_before_first_stage(self):
        fixture = ImageFixture(self.base, "stage-local-arg")
        dockerfile = fixture.context / "Fork.Dockerfile"
        dockerfile.write_text(
            "FROM busybox AS source\n"
            "ARG SC_BASE_IMAGE\n"
            "FROM ${SC_BASE_IMAGE}\n"
        )

        with self.assertRaisesRegex(
            SandboxImageError,
            r"ARG SC_BASE_IMAGE must be global \(before the first FROM\)",
        ):
            fixture.plan()

    def test_missing_docker_is_a_host_prerequisite_error_not_invalid_state(self):
        fixture = ImageFixture(self.base, "missing-docker")
        completed = subprocess.run(
            (
                sys.executable,
                str(SCRIPTS / "sandbox_devkit.py"),
                "build",
                str(fixture.root),
                str(fixture.engine),
                "20260809T170000.000000Z",
                "tester",
                "1000",
                "1000",
            ),
            check=False,
            capture_output=True,
            text=True,
            env={**os.environ, "PATH": str(self.base / "empty-path")},
        )

        self.assertEqual(completed.returncode, 1)
        self.assertIn("dev-kit prerequisite error", completed.stderr)
        self.assertIn("cannot run docker", completed.stderr)
        self.assertNotIn("state: invalid", completed.stderr)

    def test_preflight_preserves_missing_docker_as_a_prerequisite_error(self):
        fixture = ImageFixture(self.base, "missing-docker-preflight")
        completed = subprocess.run(
            (
                sys.executable,
                str(SCRIPTS / "sandbox_devkit.py"),
                "preflight",
                str(fixture.root),
                str(fixture.engine),
                "20260809T170000.000000Z",
                "tester",
                "1000",
                "1000",
            ),
            check=False,
            capture_output=True,
            text=True,
            env={**os.environ, "PATH": str(self.base / "empty-path")},
        )

        self.assertEqual(completed.returncode, 1)
        self.assertIn("dev-kit prerequisite error", completed.stderr)
        self.assertIn("cannot run docker", completed.stderr)
        self.assertNotIn("state: invalid", completed.stderr)
        self.assertNotIn("--no-build cannot reuse", completed.stderr)

    def test_build_uses_local_base_tag_exact_context_and_required_labels(self):
        fixture = ImageFixture(self.base, "fork")
        plan = fixture.plan()
        docker = FakeDocker()

        result = build_images(plan, runner=docker)

        self.assertEqual(result, plan.runtime_tag)
        self.assertEqual(len(docker.builds()), 2)
        base, extension = docker.builds()
        self.assertEqual(base[-1], str(fixture.root.resolve()))
        self.assertEqual(extension[-1], "-")
        extension_input = docker.inputs[docker.commands.index(extension)]
        self.assertIsInstance(extension_input, bytes)
        self.assertGreater(len(extension_input), 1024)
        trust = (fixture.engine / "assets" / "github_known_hosts").read_bytes()
        self.assertIn(
            "SC_GITHUB_HOST_TRUST_B64=" + base64.b64encode(trust).decode("ascii"),
            base,
        )
        self.assertIn(
            "SC_GITHUB_HOST_TRUST_SHA256=" + hashlib.sha256(trust).hexdigest(),
            base,
        )
        self.assertIn("SC_PARENT_IMAGE=python:3.14-slim", base)
        self.assertNotIn("SC_PARENT_IMAGE=sha256:" + "a" * 64, base)
        self.assertIn("sc.parent_id=sha256:" + "a" * 64, base)
        self.assertIn(f"SC_BASE_IMAGE={plan.base_tag}", extension)
        self.assertNotIn("SC_BASE_IMAGE=sha256:" + "b" * 64, extension)
        for key, value in plan.runtime_labels.items():
            self.assertIn(f"{key}={value}", extension)
        self.assertEqual(
            set(plan.runtime_labels),
            {
                "sc.image_kind",
                "sc.engine_ref",
                "sc.harness_epoch",
                "sc.declaration_digest",
                "sc.fork_identity",
                "sc.dockerfile_digest",
                "sc.package_digest",
                "sc.build_identity",
                "sc.readiness_contract",
                "sc.package_contract",
                "sc.context_contract",
            },
        )

    def test_no_build_rejects_foreign_label_and_accepts_exact_image(self):
        plan = ImageFixture(self.base, "fork").plan()
        docker = FakeDocker()
        build_images(plan, runner=docker)
        exact_labels = dict(docker.images[plan.runtime_tag]["Config"]["Labels"])
        docker.images[plan.runtime_tag]["Config"]["Labels"]["sc.fork_identity"] = "other"
        with self.assertRaisesRegex(SandboxImageError, "stale or foreign"):
            preflight_image(plan, runner=docker)
        docker.images[plan.runtime_tag]["Config"]["Labels"] = exact_labels
        self.assertEqual(preflight_image(plan, runner=docker), plan.runtime_tag)

    def test_package_only_build_uses_canonical_argv_and_writes_exact_proof(self):
        fixture = ImageFixture(
            self.base,
            "packages",
            sandbox=False,
            packages=["jq=1.6-2.1", "curl"],
        )
        plan = fixture.plan()
        docker = FakeDocker()
        docker.package_versions.update({"curl": "7.88.1-10", "jq": "1.6-2.1"})

        selected = build_images(plan, runner=docker)

        self.assertEqual(selected, plan.package_tag)
        self.assertEqual([package.atom for package in plan.packages], ["curl", "jq=1.6-2.1"])
        package_build = next(
            command for command in docker.builds() if "-package-layer-" in command[command.index("-t") + 1]
        )
        self.assertIn(f"SC_BASE_IMAGE={plan.base_tag}", package_build)
        self.assertNotIn("SC_BASE_IMAGE=sha256:" + "b" * 64, package_build)
        dockerfile = docker.inputs[docker.commands.index(package_build)]
        self.assertEqual(
            dockerfile,
            "ARG SC_BASE_IMAGE\n"
            "FROM ${SC_BASE_IMAGE}\n"
            "USER root\n"
            'RUN ["apt-get", "update"]\n'
            'RUN ["apt-get","install","-y","--no-install-recommends","curl","jq=1.6-2.1"]\n'
            'RUN ["sh", "-c", "rm -rf /var/lib/apt/lists/*"]\n'
            "USER tester\n",
        )
        runtime_build = next(
            command for command in docker.builds() if "-packages-" in command[command.index("-t") + 1]
        )
        self.assertIn(f"SC_BASE_IMAGE={plan.package_layer_tag}", runtime_build)
        self.assertNotIn("SC_BASE_IMAGE=sha256:" + "k" * 64, runtime_build)
        self.assertIn("sc.package_layer_id=sha256:" + "k" * 64, runtime_build)
        proof_command = next(
            command
            for command in docker.commands
            if "/usr/bin/dpkg-query" in command
        )
        self.assertEqual(proof_command[-2:], ("curl", "jq"))
        artifact = next(
            (fixture.state / "local" / "dev-kit").glob("*/package-proof.json")
        )
        proof = json.loads(artifact.read_text())
        self.assertEqual(proof["requested"], ["curl", "jq=1.6-2.1"])
        self.assertEqual(
            [row["version"] for row in proof["observed"]],
            ["7.88.1-10", "1.6-2.1"],
        )
        receipt = json.loads(artifact.with_name("ready.json").read_text())
        self.assertEqual(receipt["format_version"], 2)
        self.assertTrue(receipt["source_tracked_clean"])
        self.assertEqual(preflight_image(plan, runner=docker), plan.package_tag)

    def test_extension_build_uses_local_package_layer_tag(self):
        fixture = ImageFixture(self.base, "package-extension", packages=["curl"])
        plan = fixture.plan()
        docker = FakeDocker()

        self.assertEqual(build_images(plan, runner=docker), plan.runtime_tag)

        extension_build = next(
            command
            for command in docker.builds()
            if command[command.index("-t") + 1] == plan.runtime_tag
        )
        self.assertIn(f"SC_BASE_IMAGE={plan.package_layer_tag}", extension_build)
        self.assertNotIn("SC_BASE_IMAGE=sha256:" + "k" * 64, extension_build)
        self.assertIn("sc.package_layer_id=sha256:" + "k" * 64, extension_build)

    def test_pinned_version_mismatch_falls_back_to_fresh_engine_baseline(self):
        fixture = ImageFixture(
            self.base,
            "pin-mismatch",
            sandbox=False,
            packages=["curl=8.0"],
        )
        plan = fixture.plan()
        docker = FakeDocker()
        docker.package_versions["curl"] = "7.0"

        selected = build_images(plan, runner=docker)

        self.assertEqual(selected, plan.base_tag)
        status_path = next(
            (fixture.state / "local" / "dev-kit").glob("*/status.json")
        )
        status = json.loads(status_path.read_text())
        self.assertEqual(status["core_runtime"], "ready")
        self.assertEqual(status["native_packages"], "advisory")
        self.assertEqual(status["selected_runtime"], "engine_baseline")
        self.assertEqual(status["cutover"], "baseline_fallback")
        self.assertIn("version mismatch", status["detail"])
        self.assertTrue(
            list((fixture.state / "local" / "runtime-flags" / "pending").glob("*.json"))
        )
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            _emit_image_state(plan, selected, "built")
        self.assertIn(
            "dev-kit image state: advisory — native_package_candidate; "
            f"selected engine_baseline {plan.base_tag}",
            output.getvalue(),
        )
        self.assertNotIn("image state: ready", output.getvalue())

    def test_package_failure_preserves_a_healthy_running_runtime_without_cutover(self):
        fixture = ImageFixture(
            self.base,
            "preserve-runtime",
            sandbox=False,
            packages=["curl"],
        )
        plan = fixture.plan()
        docker = FakeDocker()
        existing_id = "sha256:" + "9" * 64
        docker.containers["sandbox"] = existing_id
        docker.package_build_status = 100

        selected = build_images(plan, runner=docker, container="sandbox")

        self.assertEqual(selected, plan.runtime_tag)
        status_path = next(
            (fixture.state / "local" / "dev-kit").glob("*/status.json")
        )
        status = json.loads(status_path.read_text())
        self.assertEqual(status["selected_runtime"], "existing_unchanged")
        self.assertEqual(status["selected_image_id"], existing_id)
        self.assertEqual(status["cutover"], "unchanged")
        self.assertNotIn(("docker", "rm", "-f", "sandbox"), docker.commands)
        self.assertFalse(
            [
                command
                for command in docker.commands
                if command[:2] == ("docker", "run") and "--name" in command
            ]
        )

    def test_invalid_package_contract_is_advisory_after_baseline_proof(self):
        fixture = ImageFixture(
            self.base,
            "invalid-packages",
            sandbox=False,
            packages=["curl:amd64"],
        )
        plan = fixture.plan()
        self.assertTrue(plan.has_package_contract)
        self.assertEqual(plan.package_digest, "invalid")
        self.assertIn("name must match", plan.candidate_error)
        docker = FakeDocker()

        self.assertEqual(build_images(plan, runner=docker), plan.base_tag)
        self.assertEqual(len(docker.builds()), 1)
        self.assertTrue(
            [
                command
                for command in docker.commands
                if command[:2] == ("docker", "run") and "--network" in command
            ]
        )

    def test_no_build_ignores_untracked_context_but_rejects_tracked_drift(self):
        fixture = ImageFixture(self.base, "context-packages", packages=["curl"])
        plan = fixture.plan()
        docker = FakeDocker()
        build_images(plan, runner=docker)
        (fixture.context / "untracked.tmp").write_text("ignored by identity\n")
        self.assertEqual(preflight_image(plan, runner=docker), plan.runtime_tag)

        tracked = fixture.context / "Fork.Dockerfile"
        tracked.write_text(tracked.read_text() + "RUN echo changed\n")
        changed = fixture.plan()
        self.assertEqual(preflight_image(changed, runner=docker), changed.base_tag)
        status_path = next(
            (fixture.state / "local" / "dev-kit").glob("*/status.json")
        )
        status = json.loads(status_path.read_text())
        self.assertEqual(status["native_packages"], "advisory")
        self.assertEqual(status["classification"], "stale_no_build")

    def test_combined_packages_and_provision_require_both_receipt_layers(self):
        fixture = ImageFixture(
            self.base,
            "packages-provision",
            sandbox=False,
            packages=["curl"],
            provision=True,
        )
        plan = fixture.plan()
        docker = FakeDocker()

        selected = build_images(plan, runner=docker)
        status_path = next(
            (fixture.state / "local" / "dev-kit").glob("*/status.json")
        )
        self.assertEqual(json.loads(status_path.read_text())["package_receipt"], "pending")
        self.assertFalse(status_path.with_name("ready.json").exists())

        result = launch_container(
            plan,
            "sandbox",
            ("-d", "--name", "sandbox", MOUNT_MARKER, selected, "serve"),
            runner=docker,
            emit=False,
        )
        self.assertEqual(result["state"], "ready")
        receipt = json.loads(Path(result["receipt"]).read_text())
        self.assertEqual(receipt["packages"]["requested"], ["curl"])
        self.assertEqual(receipt["provision"]["name"], "deps")
        self.assertEqual(
            len([command for command in docker.commands if command[:2] == ("docker", "exec")]),
            1,
        )

    def test_package_advisory_skips_dependent_provision_but_runs_core_baseline(self):
        fixture = ImageFixture(
            self.base,
            "packages-provision-failure",
            sandbox=False,
            packages=["curl"],
            provision=True,
        )
        plan = fixture.plan()
        docker = FakeDocker()
        docker.package_build_status = 100
        docker.hook_status = 23

        self.assertEqual(build_images(plan, runner=docker), plan.base_tag)
        result = launch_container(
            plan,
            "sandbox",
            ("-d", "--name", "sandbox", MOUNT_MARKER, plan.base_tag, "serve"),
            runner=docker,
            emit=False,
        )
        self.assertEqual(result["state"], "advisory")
        self.assertEqual(result["core_runtime"], "ready")
        self.assertFalse(
            [command for command in docker.commands if command[:2] == ("docker", "exec")]
        )

    def test_package_evidence_persistence_failure_does_not_block_core(self):
        fixture = ImageFixture(
            self.base,
            "package-evidence-failure",
            sandbox=False,
            packages=["curl"],
        )
        (fixture.root / ".gitignore").write_text("# managed rule removed\n")
        fixture.commit("remove local evidence ignore rule")
        plan = fixture.plan()
        errors = io.StringIO()

        with contextlib.redirect_stderr(errors):
            selected = build_images(plan, runner=FakeDocker())

        self.assertEqual(selected, plan.base_tag)
        self.assertIn("advisory persistence", errors.getvalue())
        self.assertFalse((fixture.state / "local" / "dev-kit").exists())

    def test_malformed_advisory_api_success_remains_pending_without_blocking_core(
        self,
    ):
        fixture = ImageFixture(
            self.base,
            "malformed-advisory-api",
            sandbox=False,
            packages=["curl"],
        )
        (fixture.engine / "instance.json").write_text(json.dumps({"port": 8837}))
        plan = fixture.plan()
        docker = FakeDocker()
        docker.package_build_status = 100

        with mock.patch.object(
            sandbox_devkit.runtime_flags,
            "put_via_api",
            side_effect=sandbox_devkit.runtime_flags.RuntimeFlagError(
                "runtime advisory API returned a malformed success response"
            ),
        ):
            selected = build_images(plan, runner=docker)

        self.assertEqual(selected, plan.base_tag)
        pending = list(
            (fixture.state / "local" / "runtime-flags" / "pending").glob("*.json")
        )
        self.assertEqual(len(pending), 1)
        status_path = next(
            (fixture.state / "local" / "dev-kit").glob("*/status.json")
        )
        status = json.loads(status_path.read_text())
        self.assertEqual(status["core_runtime"], "ready")
        self.assertEqual(status["native_packages"], "advisory")
        self.assertEqual(status["advisory"]["state"], "pending")

    def test_success_after_advisory_writes_higher_generation_clearance_intent(self):
        fixture = ImageFixture(
            self.base,
            "package-clearance",
            sandbox=False,
            packages=["curl"],
        )
        plan = fixture.plan()
        docker = FakeDocker()
        docker.package_build_status = 100
        self.assertEqual(build_images(plan, runner=docker), plan.base_tag)

        docker.package_build_status = 0
        self.assertEqual(build_images(plan, runner=docker), plan.package_tag)

        pending = sorted(
            (fixture.state / "local" / "runtime-flags" / "pending").glob("*.json")
        )
        self.assertEqual(len(pending), 2)
        bodies = [json.loads(path.read_text())["body"] for path in pending]
        self.assertEqual([body["generation"] for body in bodies], [1, 2])
        self.assertEqual([body["state"] for body in bodies], ["open", "resolved"])
        self.assertEqual(bodies[1]["clearance"]["failed_generation"], 1)

    def test_declaration_without_sandbox_runs_on_one_labeled_base(self):
        plan = ImageFixture(self.base, "baseline", sandbox=False).plan()
        docker = FakeDocker()
        result = build_images(plan, runner=docker)
        self.assertEqual(result, plan.base_tag)
        self.assertEqual(len(docker.builds()), 1)
        self.assertEqual(plan.runtime_labels["sc.image_kind"], "engine-base")

    def test_build_retires_only_old_owned_base_generations(self):
        plan = ImageFixture(self.base, "retention", sandbox=False).plan()
        docker = FakeDocker()
        prior_ids = []
        for index in range(4):
            image_id = "sha256:" + str(index + 1) * 64
            prior_ids.append(image_id)
            docker.images[f"super-coder-base:prior-{index}"] = {
                "Id": image_id,
                "Created": f"2026-08-0{index + 1}T12:00:00Z",
                "Config": {"Labels": {
                    **plan.base_labels,
                    "sc.engine_ref": str(index + 1) * 40,
                }},
            }
        foreign_id = "sha256:" + "f" * 64
        docker.images["super-coder-base:foreign"] = {
            "Id": foreign_id,
            "Created": "2026-07-01T12:00:00Z",
            "Config": {"Labels": {
                **plan.base_labels,
                "sc.build_identity": "foreign",
            }},
        }

        self.assertEqual(build_images(plan, runner=docker), plan.base_tag)

        remaining_ids = {image["Id"] for image in docker.images.values()}
        current_id = "sha256:" + "b" * 64
        self.assertIn(current_id, remaining_ids)
        self.assertNotIn(prior_ids[0], remaining_ids)
        self.assertNotIn(prior_ids[1], remaining_ids)
        self.assertIn(prior_ids[2], remaining_ids)
        self.assertIn(prior_ids[3], remaining_ids)
        self.assertIn(foreign_id, remaining_ids)
        removals = [
            command for command in docker.commands
            if command[:3] == ("docker", "image", "rm")
        ]
        self.assertEqual({command[3] for command in removals}, set(prior_ids[:2]))
        self.assertNotIn(current_id, {command[3] for command in removals})
        listing = next(
            command for command in docker.commands
            if command[:3] == ("docker", "image", "ls")
        )
        self.assertIn("label=sc.image_kind=engine-base", listing)
        self.assertIn(
            f"label=sc.build_identity={plan.base_labels['sc.build_identity']}",
            listing,
        )

    def test_retention_keeps_in_use_image_and_does_not_fail_build(self):
        plan = ImageFixture(self.base, "retention-race", sandbox=False).plan()
        docker = FakeDocker()
        old_id = "sha256:" + "1" * 64
        for index, marker in enumerate(("1", "2", "3"), start=1):
            image_id = "sha256:" + marker * 64
            docker.images[f"super-coder-base:race-{marker}"] = {
                "Id": image_id,
                "Created": f"2026-07-0{index}T12:00:00Z",
                "Config": {"Labels": dict(plan.base_labels)},
            }
        docker.image_remove_failures.add(old_id)
        errors = io.StringIO()

        with contextlib.redirect_stderr(errors):
            result = build_images(plan, runner=docker)

        self.assertEqual(result, plan.base_tag)
        self.assertIn("image is in use", errors.getvalue())
        self.assertIn(old_id, {image["Id"] for image in docker.images.values()})

    def test_extension_build_retires_prior_fork_image(self):
        plan = ImageFixture(self.base, "extension-retention").plan()
        docker = FakeDocker()
        old_runtime_id = "sha256:" + "d" * 64
        docker.images["super-coder-sandbox-old:latest"] = {
            "Id": old_runtime_id,
            "Created": "2026-07-01T12:00:00Z",
            "Config": {"Labels": dict(plan.runtime_labels)},
        }
        old_base_ids = []
        for index, marker in enumerate(("1", "2", "3"), start=1):
            image_id = "sha256:" + marker * 64
            old_base_ids.append(image_id)
            docker.images[f"super-coder-base:extension-prior-{marker}"] = {
                "Id": image_id,
                "Created": f"2026-07-0{index}T12:00:00Z",
                "Config": {"Labels": dict(plan.base_labels)},
            }

        self.assertEqual(build_images(plan, runner=docker), plan.runtime_tag)

        remaining_ids = {image["Id"] for image in docker.images.values()}
        self.assertNotIn(old_runtime_id, remaining_ids)
        self.assertNotIn(old_base_ids[0], remaining_ids)
        removals = [
            command[3] for command in docker.commands
            if command[:3] == ("docker", "image", "rm")
        ]
        self.assertEqual(removals, [old_runtime_id, old_base_ids[0]])
        self.assertNotIn("sha256:" + "e" * 64, removals)
        self.assertNotIn("sha256:" + "b" * 64, removals)

    def test_retention_skips_malformed_owned_image(self):
        plan = ImageFixture(self.base, "malformed-retention").plan()
        docker = FakeDocker()
        malformed_id = "sha256:" + "9" * 64
        docker.images["super-coder-base:malformed"] = {
            "Id": malformed_id,
            "Config": {"Labels": dict(plan.base_labels)},
        }
        errors = io.StringIO()

        with contextlib.redirect_stderr(errors):
            removed = retire_superseded_base_images(
                plan,
                "sha256:" + "b" * 64,
                keep_prior=0,
                runner=docker,
            )

        self.assertEqual(removed, [])
        self.assertIn("no creation timestamp", errors.getvalue())
        self.assertIn(malformed_id, {image["Id"] for image in docker.images.values()})

    def test_retention_rejects_negative_history(self):
        plan = ImageFixture(self.base, "negative-retention", sandbox=False).plan()
        with self.assertRaisesRegex(ValueError, "non-negative"):
            retire_superseded_base_images(
                plan,
                "sha256:" + "b" * 64,
                keep_prior=-1,
                runner=FakeDocker(),
            )

    def test_declared_volumes_are_install_and_target_scoped(self):
        left_fixture = ImageFixture(self.base, "left", mounts=True)
        right_fixture = ImageFixture(self.base, "right", mounts=True)
        left = volume_plans(left_fixture.plan())[0]
        right = volume_plans(right_fixture.plan())[0]
        self.assertNotEqual(left.volume_name, right.volume_name)
        self.assertEqual(left.logical_name, "python-env")
        self.assertEqual(left.target, (left_fixture.root / ".venv").resolve())
        declaration = json.loads(
            (left_fixture.subfloor / "dev-kit.json").read_text()
        )
        declaration["sandbox"]["mounts"][0]["target"] = "cache/python"
        (left_fixture.subfloor / "dev-kit.json").write_text(json.dumps(declaration))
        moved = volume_plans(left_fixture.plan())[0]
        self.assertNotEqual(left.volume_name, moved.volume_name)

    def test_docker_run_creates_labeled_volume_and_mounts_only_declared_target(self):
        fixture = ImageFixture(self.base, "fork", mounts=True)
        plan = fixture.plan()
        docker = FakeDocker()
        self._seed_runtime_image(plan, docker)

        docker_run(
            plan,
            ("-d", "--name", "sandbox", MOUNT_MARKER, plan.runtime_tag, "serve"),
            runner=docker,
        )

        volume = volume_plans(plan)[0]
        create = next(
            command
            for command in docker.commands
            if command[:3] == ("docker", "volume", "create")
        )
        for key, value in volume.labels.items():
            self.assertIn(f"{key}={value}", create)
        initialization = next(
            command
            for command in docker.commands
            if command[:2] == ("docker", "run") and "--entrypoint" in command
        )
        self.assertIn("0:0", initialization)
        self.assertEqual(initialization[-2:], ("1000:1000", "/sc-devkit-volume"))
        run = next(
            command
            for command in docker.commands
            if command[:2] == ("docker", "run") and "-d" in command
        )
        expected_memory = str(12 * 1024**3)
        self.assertEqual(run[run.index("--memory") + 1], expected_memory)
        self.assertEqual(run[run.index("--memory-swap") + 1], expected_memory)
        mount = run[run.index("--mount") + 1]
        self.assertEqual(
            mount,
            f"type=volume,src={volume.volume_name},dst={volume.target}",
        )
        self.assertNotIn(f"{fixture.root}:{fixture.root}", mount)
        self.assertNotIn(MOUNT_MARKER, run)

    def test_foreign_existing_volume_blocks_container_start(self):
        plan = ImageFixture(self.base, "fork", mounts=True).plan()
        volume = volume_plans(plan)[0]
        docker = FakeDocker()
        docker.volumes[volume.volume_name] = {
            "Name": volume.volume_name,
            "Labels": {**volume.labels, "sc.fork_identity": "foreign"},
        }
        with self.assertRaisesRegex(SandboxImageError, "is foreign"):
            docker_run(
                plan,
                (MOUNT_MARKER, plan.runtime_tag, "serve"),
                runner=docker,
            )
        self.assertFalse(
            [
                command
                for command in docker.commands
                if command[:2] == ("docker", "run") and "-d" in command
            ]
        )

    def test_mac_launch_reports_rejected_mount_without_exposing_arguments(self):
        plan = ImageFixture(self.base, "fork", sandbox=False).plan()
        docker = FakeDocker()
        self._seed_runtime_image(plan, docker)
        missing = "/Users/operator/fixture home/.codex"
        fixture_key = "fixture-credential-" + "x" * 2100

        def run(command, **kwargs):
            if command[:2] == ("docker", "run") and "-d" in command:
                return subprocess.CompletedProcess(
                    command, 125, "", f"invalid mount config: bind source path does not exist: {missing}",
                )
            return docker(command, **kwargs)

        with (
            mock.patch.object(sandbox_devkit.sys, "platform", "darwin"),
            mock.patch("darwin_lima.Lima.load"),
        ):
            with self.assertRaisesRegex(SandboxImageError, "selected Mac context") as error:
                docker_run(
                    plan, ("-d", "-e", f"MISTRAL_API_KEY={fixture_key}", MOUNT_MARKER,
                           plan.runtime_tag, "serve"), runner=run,
                )
        self.assertIn(missing, str(error.exception)[:2048])
        self.assertNotIn(fixture_key, str(error.exception))

    def test_preserved_container_receives_current_memory_policy(self):
        plan = ImageFixture(self.base, "fork").plan()
        docker = FakeDocker()

        policy = enforce_container_resources(plan, "sandbox", runner=docker)

        expected = str(12 * 1024**3)
        self.assertEqual(policy.bytes, 12 * 1024**3)
        update = next(
            command
            for command in docker.commands
            if command[:2] == ("docker", "update")
        )
        self.assertEqual(
            update,
            (
                "docker",
                "update",
                "--memory",
                expected,
                "--memory-swap",
                expected,
                "sandbox",
            ),
        )

    @staticmethod
    def _seed_runtime_image(plan, docker: FakeDocker, image_id: str = "e") -> None:
        docker.images[plan.base_tag] = {
            "Id": "sha256:" + "b" * 64,
            "Config": {"Labels": {
                **plan.base_labels,
                "sc.parent_id": "sha256:" + "a" * 64,
            }},
        }
        docker.images[plan.runtime_tag] = {
            "Id": "sha256:" + image_id * 64,
            "Config": {"Labels": dict(plan.runtime_labels)},
        }
        docker.containers["sandbox"] = "sha256:" + image_id * 64

    def test_provision_receipt_reuses_exact_fingerprint_without_rerunning(self):
        fixture = ImageFixture(self.base, "fork", provision=True)
        plan = fixture.plan()
        docker = FakeDocker()
        self._seed_runtime_image(plan, docker)
        before = subprocess.run(
            ("git", "-C", str(fixture.root), "status", "--short"),
            check=True,
            capture_output=True,
            text=True,
        ).stdout

        first = provision_checkout(plan, "sandbox", runner=docker, emit=False)
        second = provision_checkout(plan, "sandbox", runner=docker, emit=False)

        self.assertFalse(first["reused"])
        self.assertTrue(second["reused"])
        self.assertEqual(first["fingerprint"], second["fingerprint"])
        self.assertEqual(
            len([c for c in docker.commands if c[:2] == ("docker", "exec")]),
            1,
        )
        receipt = json.loads(Path(first["receipt"]).read_text())
        self.assertEqual(receipt["state"], "ready")
        self.assertEqual(receipt["fingerprint"], first["fingerprint"])
        after = subprocess.run(
            ("git", "-C", str(fixture.root), "status", "--short"),
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        self.assertEqual(after, before)

    def test_provision_only_receipt_sets_and_restores_ready_status(self):
        fixture = ImageFixture(
            self.base,
            "provision-only-status",
            sandbox=False,
            provision=True,
        )
        plan = fixture.plan()
        docker = FakeDocker()
        selected = build_images(plan, runner=docker)
        status_path = next(
            (fixture.state / "local" / "dev-kit").glob("*/status.json")
        )
        before = json.loads(status_path.read_text())
        self.assertEqual(selected, plan.base_tag)
        self.assertEqual(before["fork_readiness"], "degraded")
        self.assertEqual(before["package_receipt"], "pending")
        docker.containers["sandbox"] = docker.images[plan.base_tag]["Id"]

        first = provision_checkout(plan, "sandbox", runner=docker, emit=False)
        ready = json.loads(status_path.read_text())
        self.assertFalse(first["reused"])
        self.assertEqual(ready["fork_readiness"], "ready")
        self.assertEqual(
            ready["package_receipt"],
            {"fingerprint": first["fingerprint"], "path": first["receipt"]},
        )

        ready["fork_readiness"] = "not_declared"
        status_path.write_text(json.dumps(ready))
        second = provision_checkout(plan, "sandbox", runner=docker, emit=False)
        restored = json.loads(status_path.read_text())
        self.assertTrue(second["reused"])
        self.assertEqual(restored["fork_readiness"], "ready")
        self.assertEqual(
            len(
                [
                    command
                    for command in docker.commands
                    if command[:2] == ("docker", "exec")
                ]
            ),
            1,
        )

    def test_failed_provision_retains_evidence_but_never_writes_success(self):
        fixture = ImageFixture(self.base, "fork", provision=True)
        plan = fixture.plan()
        docker = FakeDocker()
        docker.hook_status = 23
        self._seed_runtime_image(plan, docker)

        with self.assertRaises(ProvisionFailed) as raised:
            provision_checkout(plan, "sandbox", runner=docker, emit=False)

        self.assertEqual(raised.exception.status, 23)
        artifact = fixture.root / ".sc-state" / "local" / "dev-kit"
        self.assertFalse(list(artifact.glob("*/ready.json")))
        attempts = list(artifact.glob("*/attempts/*.json"))
        self.assertEqual(len(attempts), 1)
        metadata = json.loads(attempts[0].read_text())
        self.assertEqual(metadata["status"], 23)
        self.assertEqual(metadata["classification"], "hook_failure")
        log = attempts[0].with_suffix(".log").read_text()
        self.assertIn("provision stdout", log)
        self.assertIn("provision stderr", log)

    def test_unignored_artifact_root_fails_before_evidence_or_hook(self):
        fixture = ImageFixture(self.base, "fork", provision=True)
        (fixture.root / ".gitignore").write_text("# missing managed rule\n")
        plan = fixture.plan()
        docker = FakeDocker()
        self._seed_runtime_image(plan, docker)
        with self.assertRaisesRegex(SandboxImageError, "is not ignored"):
            provision_checkout(plan, "sandbox", runner=docker, emit=False)
        self.assertFalse((fixture.root / ".sc-state" / "local").exists())
        self.assertFalse(
            [command for command in docker.commands if command[:2] == ("docker", "exec")]
        )

    def test_fingerprint_covers_declared_automatic_image_seat_and_checkout_inputs(self):
        fixture = ImageFixture(self.base, "fork", provision=True)
        docker = FakeDocker()

        def fingerprint(current_fixture, *, seat="docker", image_id="e"):
            plan = current_fixture.plan()
            self._seed_runtime_image(plan, docker, image_id)
            return provisioning_fingerprint(
                provisioning_payload(plan, seat=seat, runner=docker)
            )

        values = {fingerprint(fixture)}
        (fixture.root / "requirements.lock").write_text("second\n")
        values.add(fingerprint(fixture))
        (fixture.subfloor / "provision").write_text("#!/bin/sh\necho changed\n")
        values.add(fingerprint(fixture))
        declaration_path = fixture.subfloor / "dev-kit.json"
        declaration = json.loads(declaration_path.read_text())
        (fixture.root / "work").mkdir()
        declaration["hooks"]["deps"]["argv"] = [
            "../.subfloor/provision",
            "--exact",
        ]
        declaration["hooks"]["deps"]["cwd"] = "work"
        declaration_path.write_text(json.dumps(declaration))
        values.add(fingerprint(fixture))
        values.add(fingerprint(fixture, seat="host"))
        values.add(fingerprint(fixture, image_id="f"))
        other = ImageFixture(self.base, "other", provision=True)
        values.add(fingerprint(other))
        self.assertEqual(len(values), 7)

    def test_concurrent_provisioners_execute_the_hook_once(self):
        fixture = ImageFixture(self.base, "fork", provision=True)
        plan = fixture.plan()
        docker = FakeDocker()
        docker.hook_delay = 0.2
        self._seed_runtime_image(plan, docker)
        results = []
        errors = []

        def provision():
            try:
                results.append(
                    provision_checkout(plan, "sandbox", runner=docker, emit=False)
                )
            except Exception as exc:  # noqa: BLE001 - captured for thread assertion
                errors.append(exc)

        threads = [threading.Thread(target=provision) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(result["reused"] for result in results), [False, True])
        self.assertEqual(
            len([c for c in docker.commands if c[:2] == ("docker", "exec")]),
            1,
        )

    def test_concurrent_launches_serialize_replacement_and_execute_setup_once(self):
        fixture = ImageFixture(self.base, "fork", mounts=True, provision=True)
        plan = fixture.plan()
        docker = FakeDocker()
        docker.hook_delay = 0.2
        self._seed_runtime_image(plan, docker)
        arguments = (
            "-d",
            "--name",
            "sandbox",
            MOUNT_MARKER,
            plan.runtime_tag,
            "serve",
        )
        results = []
        errors = []

        def launch():
            try:
                results.append(
                    launch_container(
                        plan, "sandbox", arguments, runner=docker, emit=False
                    )
                )
            except Exception as exc:  # noqa: BLE001 - captured for thread assertion
                errors.append(exc)

        threads = [threading.Thread(target=launch) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(result["reused"] for result in results), [False, True])
        self.assertEqual(
            len([c for c in docker.commands if c[:2] == ("docker", "exec")]),
            1,
        )
        main_runs = [
            command
            for command in docker.commands
            if command[:2] == ("docker", "run") and "-d" in command
        ]
        self.assertEqual(len(main_runs), 2)

    def test_readiness_requires_current_receipt_and_recovers_after_retry(self):
        fixture = ImageFixture(self.base, "fork", provision=True)
        plan = fixture.plan()
        docker = FakeDocker()
        self._seed_runtime_image(plan, docker)
        absent = readiness(plan, runner=docker)
        self.assertFalse(absent["ready"])
        provision_checkout(plan, "sandbox", runner=docker, emit=False)
        current = readiness(plan, runner=docker)
        self.assertTrue(current["ready"])
        (fixture.root / "requirements.lock").write_text("stale\n")
        fixture.commit("reviewed input update")
        stale_plan = fixture.plan()
        self._seed_runtime_image(stale_plan, docker)
        stale = readiness(stale_plan, runner=docker)
        self.assertFalse(stale["ready"])
        provision_checkout(stale_plan, "sandbox", runner=docker, emit=False)
        self.assertTrue(readiness(stale_plan, runner=docker)["ready"])

    def test_boot_inventory_rejects_content_only_provision_input_drift(self):
        fixture = ImageFixture(
            self.base,
            "boot-input-drift",
            sandbox=False,
            provision=True,
        )
        plan = fixture.plan()
        docker = FakeDocker()
        build_images(plan, runner=docker)
        docker.containers["sandbox"] = docker.images[plan.base_tag]["Id"]
        provision_checkout(plan, "sandbox", runner=docker, emit=False)

        with mock.patch.object(run_mod, "ENGINE", fixture.engine):
            current = run_mod.collect_dev_tools(
                fixture.root, "container", environment={"PATH": "/usr/bin"}
            )
            self.assertEqual(current["state"], "ready")

            (fixture.root / "requirements.lock").write_text("changed bytes\n")
            stale = run_mod.collect_dev_tools(
                fixture.root, "container", environment={"PATH": "/usr/bin"}
            )
            self.assertEqual(stale["state"], "stale")

    def test_boot_inventory_rejects_ready_receipt_image_label_mismatch(self):
        fixture = ImageFixture(
            self.base,
            "boot-image-mismatch",
            sandbox=False,
            provision=True,
        )
        plan = fixture.plan()
        docker = FakeDocker()
        build_images(plan, runner=docker)
        docker.containers["sandbox"] = docker.images[plan.base_tag]["Id"]
        provision_checkout(plan, "sandbox", runner=docker, emit=False)
        ready_path = next(
            (fixture.root / ".sc-state" / "local" / "dev-kit").glob(
                "*/ready.json"
            )
        )
        receipt = json.loads(ready_path.read_text())
        receipt["image"]["labels"]["sc.engine_ref"] = "stale"
        ready_path.write_text(json.dumps(receipt))

        with mock.patch.object(run_mod, "ENGINE", fixture.engine):
            inventory = run_mod.collect_dev_tools(
                fixture.root, "container", environment={"PATH": "/usr/bin"}
            )
        self.assertEqual(inventory["state"], "stale")

    def test_readiness_rejects_container_running_a_retagged_old_image(self):
        fixture = ImageFixture(self.base, "fork", provision=True)
        plan = fixture.plan()
        docker = FakeDocker()
        self._seed_runtime_image(plan, docker, "e")
        provision_checkout(plan, "sandbox", runner=docker, emit=False)
        docker.images[plan.runtime_tag] = {
            "Id": "sha256:" + "f" * 64,
            "Config": {"Labels": dict(plan.runtime_labels)},
        }
        with self.assertRaisesRegex(SandboxImageError, "runs .* current image"):
            readiness(plan, "sandbox", runner=docker)

    def test_cleanup_removes_only_exact_install_owned_extensions_and_volumes(self):
        left_fixture = ImageFixture(self.base, "left", mounts=True)
        right_fixture = ImageFixture(self.base, "right", mounts=True)
        left = left_fixture.plan()
        right = right_fixture.plan()
        docker = FakeDocker()
        for plan, image_id in ((left, "e"), (right, "f")):
            self._seed_runtime_image(plan, docker, image_id)
            docker_run(
                plan,
                (MOUNT_MARKER, plan.runtime_tag, "serve"),
                runner=docker,
            )
        base_id = "sha256:" + "b" * 64
        docker.images["shared-base"] = {
            "Id": base_id,
            "Config": {"Labels": {"sc.image_kind": "engine-base"}},
        }

        removed = cleanup_owned_resources(left_fixture.engine, runner=docker)

        self.assertEqual(len(removed), 2)
        self.assertNotIn(left.runtime_tag, docker.images)
        self.assertIn(right.runtime_tag, docker.images)
        self.assertIn("shared-base", docker.images)
        self.assertNotIn(volume_plans(left)[0].volume_name, docker.volumes)
        self.assertIn(volume_plans(right)[0].volume_name, docker.volumes)

    def test_no_build_rejects_every_image_identity_invalidator(self):
        fixture = ImageFixture(self.base, "fork")
        original = fixture.plan()
        docker = FakeDocker()
        build_images(original, runner=docker)
        self.assertEqual(preflight_image(original, runner=docker), original.runtime_tag)

        (fixture.state / "engine.ref").write_text("c" * 40 + "\n")
        changed_ref = fixture.plan()
        with self.assertRaises(SandboxImageError):
            preflight_image(changed_ref, runner=docker)
        (fixture.state / "engine.ref").write_text("a" * 40 + "\n")

        changed_epoch = image_plan(
            fixture.root,
            fixture.engine,
            "20260809T180000.000000Z",
            user="tester",
            uid="1000",
            gid="1000",
        )
        with self.assertRaises(SandboxImageError):
            preflight_image(changed_epoch, runner=docker)

        dockerfile = fixture.context / "Fork.Dockerfile"
        dockerfile.write_text(dockerfile.read_text() + "RUN echo changed\n")
        with self.assertRaises(SandboxImageError):
            preflight_image(fixture.plan(), runner=docker)

        dockerfile.write_text(dockerfile.read_text().removesuffix("RUN echo changed\n"))
        declaration = json.loads((fixture.subfloor / "dev-kit.json").read_text())
        declaration["hooks"] = {"test": {"argv": ["true"]}}
        (fixture.subfloor / "dev-kit.json").write_text(json.dumps(declaration))
        with self.assertRaises(SandboxImageError):
            preflight_image(fixture.plan(), runner=docker)

    def test_lock_timeout_is_non_ready_and_owner_release_allows_retry(self):
        fixture = ImageFixture(self.base, "fork", provision=True)
        plan = fixture.plan()
        docker = FakeDocker()
        self._seed_runtime_image(plan, docker)
        provision_checkout(plan, "sandbox", runner=docker, emit=False)
        (fixture.root / "requirements.lock").write_text("stale\n")
        fixture.commit("reviewed lock update")
        stale = fixture.plan()
        self._seed_runtime_image(stale, docker)
        lock = next(
            (fixture.root / ".sc-state" / "local" / "dev-kit").glob(
                "*/provision.lock"
            )
        )
        descriptor = lock.open("r+")
        fcntl.flock(descriptor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with self.assertRaisesRegex(SandboxImageError, "timed out waiting"):
                provision_checkout(
                    stale,
                    "sandbox",
                    runner=docker,
                    lock_timeout=0.01,
                    emit=False,
                )
        finally:
            fcntl.flock(descriptor.fileno(), fcntl.LOCK_UN)
            descriptor.close()
        retried = provision_checkout(stale, "sandbox", runner=docker, emit=False)
        self.assertFalse(retried["reused"])
        self.assertTrue(readiness(stale, runner=docker)["ready"])

    def test_failure_classification_matrix_never_creates_ready_receipt(self):
        expected = {
            23: "hook_failure",
            64: "invalid_configuration",
            78: "not_configured",
            126: "start_failure",
            137: "hook_failure",
        }
        for status, classification in expected.items():
            with self.subTest(status=status):
                fixture = ImageFixture(
                    self.base, f"failure-{status}", provision=True
                )
                plan = fixture.plan()
                docker = FakeDocker()
                docker.hook_status = status
                self._seed_runtime_image(plan, docker)
                with self.assertRaises(ProvisionFailed):
                    provision_checkout(plan, "sandbox", runner=docker, emit=False)
                artifact = fixture.root / ".sc-state" / "local" / "dev-kit"
                metadata_path = next(artifact.glob("*/attempts/*.json"))
                metadata = json.loads(metadata_path.read_text())
                self.assertEqual(metadata["classification"], classification)
                self.assertFalse(list(artifact.glob("*/ready.json")))

    def test_malformed_receipt_is_never_reused(self):
        fixture = ImageFixture(self.base, "fork", provision=True)
        plan = fixture.plan()
        docker = FakeDocker()
        self._seed_runtime_image(plan, docker)
        first = provision_checkout(plan, "sandbox", runner=docker, emit=False)
        Path(first["receipt"]).write_text("{broken")
        second = provision_checkout(plan, "sandbox", runner=docker, emit=False)
        self.assertFalse(second["reused"])
        self.assertEqual(
            len([c for c in docker.commands if c[:2] == ("docker", "exec")]),
            2,
        )

    def test_undeclared_files_do_not_affect_fingerprint_or_trigger_inference(self):
        fixture = ImageFixture(self.base, "fork", provision=True)
        plan = fixture.plan()
        docker = FakeDocker()
        self._seed_runtime_image(plan, docker)
        before = provisioning_fingerprint(
            provisioning_payload(plan, seat="docker", runner=docker)
        )
        (fixture.root / "package-lock.json").write_text('{"changed": true}\n')
        after = provisioning_fingerprint(
            provisioning_payload(fixture.plan(), seat="docker", runner=docker)
        )
        self.assertEqual(after, before)
        implementation = (SCRIPTS / "sandbox_devkit.py").read_text()
        for inferred_policy in ("requirements.txt", "package-lock", ".glob(", ".rglob("):
            self.assertNotIn(inferred_policy, implementation)

    def test_escaping_local_artifact_symlink_fails_before_any_write(self):
        fixture = ImageFixture(self.base, "fork", provision=True)
        outside = self.base / "outside-artifacts"
        outside.mkdir()
        (fixture.state / "local").symlink_to(outside, target_is_directory=True)
        plan = fixture.plan()
        docker = FakeDocker()
        self._seed_runtime_image(plan, docker)
        with self.assertRaisesRegex(SandboxImageError, "escapes the checkout"):
            provision_checkout(plan, "sandbox", runner=docker, emit=False)
        self.assertEqual(list(outside.iterdir()), [])


class LauncherGrammarParityTest(unittest.TestCase):
    """The mount guard reads `docker run` arguments with a fixed option table
    (sandbox_devkit.RUN_OPTIONS). These tests keep that table and the launcher
    in step: the real argument list goes through untouched, and an option any
    `docker_run` caller passes that is missing from the table fails here, not
    at a launch."""

    DISPATCH = SCRIPTS / "dispatch.sh"

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)

    # The browser-chat settings the review server reads from its environment.
    # The container gets a fixed argument list, so each is forwarded by name.
    CHAT_SETTINGS = (
        "SC_CHAT_COMPACT_WINDOW_CLAUDE",
        "SC_CHAT_COMPACT_WINDOW_CODEX",
        "SC_CHAT_COLD_RETURN_TOKENS",
        "SC_CHAT_COLD_RETURN_MINUTES",
    )

    def test_chat_settings_are_forwarded_by_name_only_when_set(self):
        import conversation_compaction

        # The forwarded names are exactly the ones the server reads.
        self.assertEqual(
            set(self.CHAT_SETTINGS),
            {
                *conversation_compaction.COMPACT_WINDOW_ENV.values(),
                conversation_compaction.COLD_RETURN_TOKENS_ENV,
                conversation_compaction.COLD_RETURN_IDLE_MINUTES_ENV,
            },
        )
        text = self.DISPATCH.read_text()
        start = text.index('chat_settings_env=""')
        end = text.index("pg_env=", start)
        fragment = text[start:end]
        cases = {
            "none set": {},
            "an empty value is not forwarded": {
                "SC_CHAT_COLD_RETURN_TOKENS": ""},
            "two set": {
                "SC_CHAT_COMPACT_WINDOW_CODEX": "off",
                "SC_CHAT_COLD_RETURN_MINUTES": "5"},
            "all set": {name: "1000" for name in self.CHAT_SETTINGS},
        }
        for label, settings in cases.items():
            with self.subTest(label):
                env = {"PATH": os.environ["PATH"], **settings}
                done = subprocess.run(
                    ["sh", "-c",
                     "set -e\n" + fragment
                     + '\nprintf "%s" "$chat_settings_env"'],
                    env=env, capture_output=True, text=True, check=True,
                )
                # Names only: the value is taken from the launch environment
                # by Docker and never written into the argument list.
                self.assertEqual(
                    done.stdout.split(),
                    [word for name in self.CHAT_SETTINGS if settings.get(name)
                     for word in ("-e", name)],
                )
        self.assertIn("$chat_settings_env", self.launch_block())

    # The launch block of the dispatcher, as text: the `docker run` arguments
    # between `"$CNAME" -- ` and the provisioning status check.
    def launch_block(self) -> str:
        text = self.DISPATCH.read_text()
        start = text.index('"$PY" "$S/sandbox_devkit.py" launch-container')
        start = text.index('"$CNAME" -- \\\n', start) + len('"$CNAME" -- \\\n')
        end = text.index("|| provision_rc=$?", start)
        return text[start:end].replace("\\\n", " ")

    def shell_words(self, block: str, values: dict[str, str]) -> list[str]:
        """What the shell passes for that block, given its variables.

        Variables are substituted as text and the result split the way sh
        splits it, so an unquoted variable becomes several arguments and a
        quoted one stays whole — exactly the launcher's behaviour.
        """
        import re
        import shlex

        def value(match):
            name = match.group(1) or match.group(2)
            self.assertIn(name, values, f"the launch block uses ${name}")
            return values[name]

        return shlex.split(re.sub(r"\$\{(\w+)\}|\$(\w+)", value, block))

    def auth_arguments(self) -> list[str]:
        """What sandbox_github_auth puts at SC_GITHUB_AUTH_ARGS, at its fullest."""
        import sandbox_github_auth

        target = sandbox_github_auth.AGENT_TARGET
        return ["--user", "1000:1000", "-e", "GH_TOKEN",
                "--mount", f"type=bind,src=/run/user/1000/ssh agent.sock,dst={target},readonly",
                "-e", f"SSH_AUTH_SOCK={target}"]

    def real_arguments(self, fixture, home: Path, *, optional: bool) -> list[str]:
        plan = fixture.plan()
        state_dir = "/var/lib/sc-state/instances/abc"
        registry = "/opt/python-registry"
        values = {
            "CNAME": "sc-fork", "SC_NET": "sc-net", "HOME": str(home),
            "dp": "8801", "p": "8800", "here": str(fixture.root),
            "IMG": plan.runtime_tag,
            "mistral_env": "-e MISTRAL_API_KEY=key" if optional else "",
            "disabled_harnesses_env": "-e SC_DISABLED_HARNESSES" if optional else "",
            "chat_settings_env": (
                " ".join(f"-e {name}" for name in self.CHAT_SETTINGS)
                if optional else ""),
            "pg_env": ("-e DATABASE_URL=postgresql://sc:sc@sc-pg-fork:5432/sc"
                       if optional else ""),
            # Built the way the dispatcher builds them (asserted below).
            "state_namespace_mounts": (
                f"--tmpfs {home}/.local/state:uid=0,gid=0,mode=0700 "
                f"--tmpfs {home}/.local/state/subfloor:uid=0,gid=0,mode=0700 "
                f"--tmpfs {home}/.local/state/subfloor/instances:uid=0,gid=0,mode=0700"
                if optional else ""),
            "state_mount": (
                f"-v {state_dir}:{home}/.local/state/subfloor/instances/abc"
                if optional else ""),
            "py_mount": f"-v {registry}:{registry}:ro" if optional else "",
        }
        words = self.shell_words(self.launch_block(), values)
        marker = words.index("SC_GITHUB_AUTH_ARGS")
        return words[:marker] + self.auth_arguments() + words[marker + 1:]

    def run_through_docker_run(self, fixture, home: Path, arguments: list[str]):
        plan = fixture.plan()
        docker = FakeDocker()
        SandboxImagePlanTest._seed_runtime_image(plan, docker)
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            os.environ.pop("XDG_STATE_HOME", None)
            docker_run(plan, arguments, runner=docker)
            expanded = sandbox_devkit.expand_home_mounts(arguments)
        run = next(command for command in docker.commands
                   if command[:2] == ("docker", "run") and "-d" in command)
        return plan, run, expanded

    def test_dispatcher_builds_its_variable_mounts_the_way_this_test_does(self):
        text = self.DISPATCH.read_text()
        for formula in (
            'state_mount="-v $state_dir:$state_target"',
            'py_mount="-v $pyreg:$pyreg:ro"',
            'py_mount="-v $pyver_dir:$pyver_dir:ro"',
            'state_namespace_mounts="--tmpfs $HOME/.local/state:uid=0,gid=0,mode=0700 '
            '--tmpfs $HOME/.local/state/subfloor:uid=0,gid=0,mode=0700 '
            '--tmpfs $HOME/.local/state/subfloor/instances:$instances_options"',
            'instances_options="ro,uid=0,gid=0,mode=0700"',
            '[ -n "$state_mount" ] && instances_options="uid=0,gid=0,mode=0700"',
            'mistral_env="-e MISTRAL_API_KEY=${MISTRAL_API_KEY}"',
            'disabled_harnesses_env="-e SC_DISABLED_HARNESSES"',
            *(
                f'[ -n "${{{name}:-}}" ] && '
                f'chat_settings_env="$chat_settings_env -e {name}"'
                for name in self.CHAT_SETTINGS
            ),
            'pg_env="-e DATABASE_URL=',
        ):
            self.assertIn(formula, text)

    def test_rootless_overlays_the_state_namespace_even_with_a_legacy_db(self):
        """Flag #792: a rootless launch of an install whose instance ID is
        bound but whose DB is still the legacy one got no overlay, so the
        container (uid 0) refused the image's uid-owned namespace and
        crash-looped. The dispatcher's own block runs here under sh."""
        import subprocess

        text = self.DISPATCH.read_text()
        start = text.index('    state_mount=""\n    state_namespace_mounts=""')
        end = text.index("    # Pinned-interpreter passthrough.", start)
        block = text[start:end]
        engine = "/repo/.super-coder"
        cases = {
            # (rootless, engine DB): (namespace overlay?, instance bind?)
            ("--rootless", f"{engine}/shell_db.db"): (True, False),
            ("--rootless", "/state/subfloor/instances/abc/shell_db.db"): (True, True),
            ("", f"{engine}/shell_db.db"): (False, False),
            ("", "/state/subfloor/instances/abc/shell_db.db"): (False, True),
        }
        collection = "/home/op/.local/state/subfloor/instances:"
        for (rootless, database), (overlay, bind) in cases.items():
            with self.subTest(rootless=rootless, database=database):
                script = (
                    "sc_darwin() { return 1; }\n"
                    f"sc_engine_db() {{ echo '{database}'; }}\n"
                    f"ENGINE='{engine}'; HOME=/home/op; github_auth_rootless='{rootless}'\n"
                    + block
                    + 'printf "%s\\n%s\\n" "$state_namespace_mounts" "$state_mount"\n'
                )
                out = subprocess.run(["sh", "-c", script], capture_output=True,
                                     text=True, check=True).stdout.split("\n")
                self.assertEqual(bool(out[0]), overlay, out)
                self.assertEqual(bool(out[1]), bind, out)
                if overlay:
                    self.assertIn("/home/op/.local/state/subfloor:uid=0,gid=0,mode=0700", out[0])
                    # Unbound: nothing may create private state in RAM.
                    expected = ("uid=0,gid=0,mode=0700" if bind
                                else "ro,uid=0,gid=0,mode=0700")
                    self.assertIn(f"{collection}{expected}", out[0].split())

    def test_real_launch_arguments_pass_the_guard_and_reach_docker_unchanged(self):
        cases = {
            # A spaced home and a checkout with a space and a comma: the
            # quoted arguments, and a dev-kit volume target with a comma.
            "spaced home, comma in the checkout": (
                "fork, with comma", "home dir/of operator", False),
            # Every optional piece: namespace tmpfs, instance state, the
            # interpreter mount, and the optional environment.
            "every optional mount": ("fork", "home", True),
            # A comma in the operator's home: the session-hash mount's source
            # is then one quoted CSV field, which Docker and the guard both
            # read as that path.
            "comma in the home": ("fork", "home, of operator", False),
        }
        for label, (name, home_name, optional) in cases.items():
            with self.subTest(label):
                fixture = ImageFixture(self.base / label.split()[0], name, mounts=True)
                home = self.base / label.split()[0] / home_name
                arguments = self.real_arguments(fixture, home, optional=optional)
                self.assertIn("SC_HOME_MOUNTS", arguments)
                self.assertIn(MOUNT_MARKER, arguments)
                plan, run, expanded = self.run_through_docker_run(
                    fixture, home, arguments)

                # Byte-identical: the launcher's arguments with the two markers
                # expanded and the resource arguments added, nothing else.
                marker = expanded.index(MOUNT_MARKER)
                memory = run[run.index("--memory") + 1]
                volumes = []
                for volume in volume_plans(plan):
                    target = str(volume.target)
                    if "," in target:
                        target = '"' + target + '"'
                    volumes += ["--mount",
                                f"type=volume,src={volume.volume_name},dst={target}"]
                self.assertTrue(volumes)
                # The one mount of the host auth authority's: the session-hash
                # directory, read-only, at its fixed place in the sandbox.
                sessions = (home / ".local" / "state" / "subfloor" / "auth-sessions"
                            / sandbox_devkit.install_key(fixture.root))
                source = f"src={sessions}"
                if "," in source:
                    source = '"' + source + '"'
                auth = ["--mount",
                        f"type=bind,{source},dst=/run/super-coder/auth-sessions,readonly"]
                self.assertEqual(list(run), [
                    "docker", "run", *expanded[:marker],
                    "--memory", memory, "--memory-swap", memory,
                    *volumes, *auth, *expanded[marker + 1:]])
                # The launcher made it, owner-only, before Docker could (as
                # root), and the guard reads the mount back as exactly that.
                self.assertEqual(stat.S_IMODE(sessions.stat().st_mode), 0o700)
                self.assertIn((str(sessions), True, "/run/super-coder/auth-sessions"),
                              sandbox_devkit.bind_mounts(run))
                self.assertEqual(
                    [target for _s, _ro, target in sandbox_devkit.bind_mounts(run)
                     ].count("/run/super-coder/auth-sessions"), 1)
                if "," in name:
                    self.assertIn(',dst="', " ".join(volumes))
                for relative in sandbox_devkit.HOME_BIND_MOUNTS:
                    self.assertIn(f"{home / relative}:{home / relative}", run)
                self.assertEqual(run[-5:], (plan.runtime_tag, "./sc", "serve", "--port", "8800"))

                # Every option in the final list is in the table, and the
                # option region ends exactly at the image.
                options = sandbox_devkit.run_options(run)
                self.assertEqual({option for option, _value in options}
                                 - set(sandbox_devkit.RUN_OPTIONS), set())
                consumed = 2 + sum(1 if value is None else 2 for _o, value in options)
                self.assertEqual(run[consumed], plan.runtime_tag)

    def test_an_option_a_caller_adds_without_the_table_fails_here(self):
        """Every option any `docker_run` caller can pass is in RUN_OPTIONS."""
        import re

        table = set(sandbox_devkit.RUN_OPTIONS)
        # 1. The dispatcher: the launch block and every variable it expands.
        text = self.DISPATCH.read_text()
        block = self.launch_block()
        block = block[:block.index('"$IMG"')]      # the rest is the container command
        used = set(re.findall(r"(?<![\w$\"=:/.-])(--?[A-Za-z][\w-]*)", block))
        for name in re.findall(r"\$(\w+)", block):
            for assignment in re.findall(rf'^\s*{name}="([^"\n]*)', text, re.M):
                used |= set(re.findall(r"(?:^|\s)(--?[A-Za-z][\w-]*)", assignment))
        self.assertTrue({"-d", "--init", "-v", "-p", "--tmpfs", "-e", "-w"} <= used, used)
        self.assertEqual(used - table, set(), "dispatch.sh passes an option that "
                         "sandbox_devkit.RUN_OPTIONS does not list")
        # 2. The GitHub-auth expansion and the resource arguments.
        for module, begin, finish in (
            ("sandbox_github_auth.py", "docker_args: list[str] = [",
             "return RuntimeArguments("),
            ("sandbox_resources.py", "def docker_arguments", "\ndef "),
        ):
            source = (SCRIPTS / module).read_text()
            start = source.index(begin)
            region = source[start:source.index(finish, start + len(begin))]
            passed = set(re.findall(r'"(--?[a-z][a-z-]*)"', region))
            self.assertTrue(passed, module)
            self.assertEqual(passed - table, set(), f"{module} passes an option "
                             "that sandbox_devkit.RUN_OPTIONS does not list")
        # 3. What docker_run itself adds.
        for option in ("--mount", "-v", "--memory", "--memory-swap"):
            self.assertIn(option, table)
        # And the failure mode, end to end: a launcher that grows an option
        # the table does not have is refused by name before docker runs.
        fixture = ImageFixture(self.base, "fork", mounts=True)
        home = self.base / "home"
        arguments = self.real_arguments(fixture, home, optional=True)
        arguments[1:1] = ["--cap-add", "SYS_PTRACE"]
        plan = fixture.plan()
        docker = FakeDocker()
        SandboxImagePlanTest._seed_runtime_image(plan, docker)
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            with self.assertRaisesRegex(
                    SandboxImageError, r"'--cap-add' is not in the launcher's option table"):
                docker_run(plan, arguments, runner=docker)
        self.assertFalse([command for command in docker.commands
                          if command[:2] == ("docker", "run") and "-d" in command])


if __name__ == "__main__":
    unittest.main()
