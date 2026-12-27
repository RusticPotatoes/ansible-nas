"""Shared helpers of the nas_apply tests (not a test): load the runner under test, find
ansible-core's python, walk a play. Paths can point at a mutated copy (NAS_APPLY_* variables)."""

import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
ROLE = REPO / "roles" / "nas_apply"
RUNNER = Path(os.environ.get("NAS_APPLY_RUNNER", ROLE / "files" / "nas-apply"))
CALLBACK = Path(os.environ.get("NAS_APPLY_CALLBACK",
                               ROLE / "files" / "callback_plugins" / "nas_apply_json.py"))
WALK = HERE / "nas_apply_walk.py"
GAP = Path(os.environ.get("NAS_APPLY_GAP", HERE / "nas_apply_gap.py"))


def load_runner():
    loader = importlib.machinery.SourceFileLoader("nas_apply_runner_under_test", str(RUNNER))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def load_gap():
    loader = importlib.machinery.SourceFileLoader("nas_apply_gap_under_test", str(GAP))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def ansible_bin(name="ansible-playbook"):
    """The ansible command to use: from NAS_APPLY_ANSIBLE_BIN's folder, else PATH; None if absent."""
    folder = os.environ.get("NAS_APPLY_ANSIBLE_BIN")
    return shutil.which(name, path=folder) if folder else shutil.which(name)


def ansible_python():
    found = ansible_bin()
    if not found:
        return None
    first = Path(found).read_text(errors="replace").splitlines()[0]
    return first[2:].strip().split()[0] if first.startswith("#!") else None


MIN_ANSIBLE = (2, 15)  # nas_apply_walk.py imports init_plugin_loader, added in 2.15


def check_ansible_version(version):
    """Fail loudly (not skip) when ansible-core is older than the tests need; the repo pins it."""
    parts = tuple(int(n) for n in version.split(".")[:2])
    if parts < MIN_ANSIBLE:
        raise AssertionError(
            f"ansible-core {version} is too old for the nas_apply tests (need "
            f"{'.'.join(map(str, MIN_ANSIBLE))}+; the repo pins the version in requirements-ansible.txt). "
            "Put a venv with the pinned version first on PATH or set NAS_APPLY_ANSIBLE_BIN.")


def need_ansible():
    python = ansible_python()
    if not python:
        raise unittest.SkipTest("ansible-core is not installed here")
    done = subprocess.run([python, "-c", "import ansible; print(ansible.__version__)"],
                          capture_output=True, text=True, timeout=60)
    if done.returncode == 0 and done.stdout.strip():
        check_ansible_version(done.stdout.strip())


def walk(playbook, cwd, tags, skip):
    """Every task of the loaded play with whether `--tags tags --skip-tags skip` selects it."""
    need_ansible()
    done = subprocess.run(
        [ansible_python(), str(WALK), str(playbook), ",".join(tags), ",".join(skip)],
        cwd=cwd, capture_output=True, text=True, timeout=300,
    )
    if done.returncode:
        raise AssertionError(done.stdout + done.stderr)
    return json.loads(done.stdout)
