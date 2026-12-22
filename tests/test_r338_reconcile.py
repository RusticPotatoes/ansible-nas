"""Guards for the r338 NAS drift fixes: runtimes, resolv.conf, share permissions, CI lint deps.

    python3 -m unittest discover -s tests -p 'test_r338*.py'

Static checks over the role files and a render of the daemon.json expression; nothing is applied.
"""

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import jinja2
import yaml

REPO = Path(__file__).resolve().parent.parent


def load(rel):
    return yaml.safe_load((REPO / rel).read_text(encoding="utf-8"))


def daemon_json(daemon, runtimes):
    tasks = load("roles/ansible-nas-docker/tasks/main.yml")
    task = next(t for t in tasks if t.get("name") == "Generate Docker daemon.json")
    env = jinja2.Environment()
    env.filters["combine"] = lambda a, *b: {**a, **{k: v for d in b for k, v in d.items()}}
    env.filters["to_nice_json"] = lambda v: json.dumps(v, indent=4, sort_keys=True)
    env.tests["defined"] = lambda v: v is not None
    expr = task["ansible.builtin.copy"]["content"]
    return json.loads(env.from_string(expr).render(docker_daemon_json=daemon, docker_runtimes=runtimes))


class DockerRuntimes(unittest.TestCase):
    def test_default_adds_nothing(self):
        base = {"data-root": "/x", "storage-driver": "overlay2"}
        self.assertEqual(daemon_json(base, {}), base)

    def test_runsc_is_kept(self):
        out = daemon_json({"data-root": "/x"}, {"runsc": {"path": "/usr/bin/runsc"}})
        self.assertEqual(out["runtimes"], {"runsc": {"path": "/usr/bin/runsc"}})
        self.assertEqual(out["data-root"], "/x")

    def test_runtimes_already_in_daemon_json_are_merged(self):
        out = daemon_json({"runtimes": {"a": {"path": "/a"}}}, {"b": {"path": "/b"}})
        self.assertEqual(set(out["runtimes"]), {"a", "b"})

    def test_nas_declares_runsc(self):
        self.assertIn("runsc", load("group_vars/nas.yml")["docker_runtimes"])


class ResolvConf(unittest.TestCase):
    def setUp(self):
        self.tasks = load("roles/ansible-nas-general/tasks/main.yml")

    def test_tailscale_file_is_never_overwritten(self):
        write = next(t for t in self.tasks if t["name"].startswith("Write a simple host resolv.conf"))
        self.assertTrue(any("tailscale" in str(c) for c in write["when"]))
        probe = next(t for t in self.tasks if t["name"].startswith("Look for a Tailscale"))
        self.assertIs(probe["check_mode"], False)
        self.assertIs(probe["changed_when"], False)

    def test_default_respects_tailscale(self):
        self.assertTrue(load("roles/ansible-nas-general/defaults/main.yml")["ansible_nas_resolv_conf_respect_tailscale"])


class SharePermissions(unittest.TestCase):
    def test_overrides_and_opt_out_exist(self):
        tasks = load("roles/ansible-nas-general/tasks/main.yml")
        task = next(t for t in tasks if t["name"] == "Permission share directories")
        body = task["ansible.builtin.file"]
        for key in ("owner", "group", "mode"):
            self.assertIn("item.", str(body[key]))
        self.assertIn("manage_permissions", str(task["when"]))
        self.assertIn("ansible_nas_manage_share_permissions", str(task["loop"]))

    def test_defaults_are_unchanged(self):
        tasks = load("roles/ansible-nas-general/tasks/main.yml")
        body = next(t for t in tasks if t["name"] == "Permission share directories")["ansible.builtin.file"]
        self.assertIn("'ansible-nas'", body["owner"])
        self.assertIn("u=rwX,g=rwX,o=rX", body["mode"])

    def test_timemachine_share_keeps_its_own_owner_and_mode(self):
        share = next(s for s in load("group_vars/nas.yml")["samba_extra_shares"] if s["name"] == "timemachine")
        self.assertEqual(share["owner"], "timemachine")
        self.assertEqual(share["permission_mode"], "0700")


class CiLint(unittest.TestCase):
    def test_workflow_installs_public_deps_and_lints_offline(self):
        text = (REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertIn("scripts/ci-lint-deps.sh", text)
        self.assertIn("ansible-lint --offline nas.yml", text)
        self.assertLess(text.index("ci-lint-deps.sh"), text.index("ansible-lint --offline"))

    def test_standin_is_written_for_every_private_role(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(
                [str(REPO / "scripts/ci-lint-deps.sh")],
                env={"PATH": "/usr/bin:/bin", "CI_LINT_DEPS_SKIP_GALAXY": "1", "CI_LINT_COLLECTIONS_ROOT": tmp},
                check=True,
                capture_output=True,
            )
            roles = {p.name for p in (Path(tmp) / "endora/homelab/roles").iterdir()}
        named = set(re.findall(r"endora\.homelab\.([a-z_0-9]+)", (REPO / "nas.yml").read_text(encoding="utf-8")))
        self.assertTrue(named <= roles, (named, roles))


if __name__ == "__main__":
    unittest.main()
