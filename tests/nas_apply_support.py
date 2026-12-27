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


def need_ansible():
    if not ansible_python():
        raise unittest.SkipTest("ansible-core is not installed here")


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
