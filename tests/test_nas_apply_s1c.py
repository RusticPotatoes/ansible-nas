"""Slice S1c of the nas_apply auto-apply work: close the gaps the owner-steps job found.

  1. `make approve` (misc/approve.sh): a signed approved/<UTC stamp> tag whose signed header equals
     the ref name, signed with a key that needs the owner (an agent-held hardware key, or an
     encrypted file key); an unencrypted file key is refused unless asked for; only that tag is
     pushed.
  2. The runner's venv, collections, roles and inventory, as the role installs them (pinned).
  3. The known_hosts entry for the read-only deploy remote, pinned by the role.
  4. The runner's own pre-flight: it refuses a missing ansible, inventory, wrong version or stale
     collections instead of "running" nothing and calling the house in step.

Everything is a fixture: repos and keys are made at run time under temporary folders, nothing
touches a real key, the vault or a host. Paths can point at a mutated copy (NAS_APPLY_*).
"""

import base64
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import yaml

from tests import test_nas_apply as base
from tests.nas_apply_support import REPO, ROLE, RUNNER, ansible_bin, need_ansible

APPROVE = Path(os.environ.get("NAS_APPLY_APPROVE", REPO / "misc" / "approve.sh"))
TASKS = Path(os.environ.get("NAS_APPLY_TASKS", ROLE / "tasks" / "main.yml"))
DEFAULTS = Path(os.environ.get("NAS_APPLY_ROLE_DEFAULTS", ROLE / "defaults" / "main.yml"))
CONFIG_TPL = Path(os.environ.get("NAS_APPLY_CONFIG_TPL", ROLE / "templates" / "config.ini.j2"))
REQUIREMENTS = Path(os.environ.get("NAS_APPLY_REQUIREMENTS", REPO / "requirements.yml"))
MAKEFILE = Path(os.environ.get("NAS_APPLY_MAKEFILE", REPO / "Makefile"))
INVENTORY = Path(os.environ.get("NAS_APPLY_INVENTORY", ROLE / "files" / "inventory.ini"))
# since S1d the installs live in their own task file (offline, from the hash-pinned cache)
INSTALL = Path(os.environ.get("NAS_APPLY_INSTALL_TASKS", ROLE / "tasks" / "install_pinned.yml"))

PASSPHRASE = "synthetic-passphrase-not-real"
# GitHub's published ed25519 host key fingerprint (docs.github.com, "GitHub's SSH key fingerprints").
GITHUB_ED25519 = "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU"

TMP = None
KEYS = {}


def setUpModule():
    """The runner tests' own synthetic keys, plus ours: encrypted, plain, and an allowed-signers file."""
    global TMP
    base.setUpModule()
    TMP = tempfile.TemporaryDirectory()
    for name, passphrase in (("enc", PASSPHRASE), ("plain", "")):
        path = Path(TMP.name) / name
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", passphrase,
                        "-C", base.OWNER, "-f", str(path)], check=True)
        KEYS[name] = path
    askpass = Path(TMP.name) / "askpass.sh"
    askpass.write_text(f"#!/bin/sh\necho '{PASSPHRASE}'\n")
    askpass.chmod(0o755)
    KEYS["askpass"] = askpass
    for name in ("enc", "plain"):
        pub = (Path(TMP.name) / f"{name}.pub").read_text().split()
        (Path(TMP.name) / f"{name}.signers").write_text(
            f'{base.OWNER} namespaces="git" {pub[0]} {pub[1]}\n')


def tearDownModule():
    TMP.cleanup()
    base.tearDownModule()


def real_git():
    return shutil.which("git")


class ApproveCase(unittest.TestCase):
    """A fixture upstream (origin.git, develop) and a clone to approve from."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.w = base.World(self.tmp.name)
        self.base = self.w.seed()
        self.commit = self.w.commit({"roles/auto_role/tasks/main.yml": "---\n# change\n"})
        self.agents = []

    def tearDown(self):
        for agent in self.agents:
            agent.terminate()
            agent.wait()
        self.tmp.cleanup()

    def remote_refs(self):
        out = self.w.git("for-each-ref", "--format=%(refname)", cwd=self.w.origin)
        return sorted(out.splitlines())

    def approve(self, key="enc", extra_env=None, path_prefix=None, **env):
        run_env = {
            **self.w.env,
            "HOME": self.tmp.name,
            "APPROVE_KEY": str(Path(TMP.name) / f"{key}.pub"),
            "SSH_ASKPASS": str(KEYS["askpass"]),
            "SSH_ASKPASS_REQUIRE": "force",
            "DISPLAY": ":0",
        }
        if path_prefix:
            run_env["PATH"] = f"{path_prefix}:{run_env['PATH']}"
        run_env.update({k: str(v) for k, v in env.items()})
        run_env.update(extra_env or {})
        return subprocess.run(["sh", str(APPROVE)], cwd=self.w.work, env=run_env, text=True,
                              capture_output=True, timeout=120, start_new_session=True)

    def new_tags(self):
        return [r for r in self.remote_refs() if r.startswith("refs/tags/")]

    def trust(self, key):
        self.w.write_config(allowed_signers=Path(TMP.name) / f"{key}.signers")


class ApproveSigns(ApproveCase):
    def test_an_encrypted_key_signs_and_only_the_tag_is_pushed(self):
        before = self.remote_refs()
        # a stray local tag and branch: nothing but the new approval may leave the machine
        self.w.git("tag", "stray")
        self.w.git("branch", "stray-branch")
        done = self.approve()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        added = sorted(set(self.remote_refs()) - set(before))
        self.assertEqual(len(added), 1, added)
        self.assertRegex(added[0], r"^refs/tags/approved/\d{8}T\d{6}Z$")
        self.assertEqual(sorted(set(before) - set(self.remote_refs())), [])
        self.assertIn(added[0].split("refs/tags/")[1], done.stdout)

    def test_the_signed_header_equals_the_ref_name_and_the_runner_accepts_it(self):
        self.trust("enc")
        done = self.approve()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        (ref,) = self.new_tags()
        name = ref[len("refs/tags/"):]
        text = self.w.git("cat-file", "tag", ref, cwd=self.w.origin)
        self.assertIn(f"\ntag {name}\n", "\n" + text)
        self.assertEqual(self.w.git("cat-file", "-t", ref, cwd=self.w.origin), "tag")
        self.w.set_scenario(check_changed=1)
        ran = self.w.run()
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertEqual(self.w.applied(), self.commit)
        self.assertIn("fixed 1 drifted thing", self.w.status())

    def test_a_mismatched_ref_and_signed_header_is_refused_and_never_pushed(self):
        """Ruling fix 9 on the signing side: an older signed tag aliased under a new name."""
        shim = Path(self.tmp.name) / "shim"
        shim.mkdir()
        (shim / "git").write_text(f'''#!{sys.executable}
import subprocess, sys
args = sys.argv[1:]
real = {real_git()!r}
if "tag" in args and "-s" in args:
    i = args.index("-s")
    name = args[i + 1]
    args[i + 1] = "approved/00000000T000000Z"   # sign under an older name ...
    done = subprocess.run([real, *args])
    if done.returncode == 0:                    # ... and alias it under the new one
        subprocess.run([real, "update-ref", "refs/tags/" + name, "refs/tags/approved/00000000T000000Z"])
    sys.exit(done.returncode)
sys.exit(subprocess.run([real, *args]).returncode)
''')
        (shim / "git").chmod(0o755)
        before = self.remote_refs()
        done = self.approve(path_prefix=str(shim))
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.remote_refs(), before)
        self.assertIn("does not match", done.stdout + done.stderr)
        stray = self.w.git("tag", "--list", "approved/*")
        self.assertNotIn("approved/2", stray)  # the alias was removed

    def test_a_commit_that_is_not_on_develop_is_refused(self):
        self.w.git("checkout", "-q", "-b", "side")
        (self.w.work / "side.txt").write_text("x\n")
        self.w.git("add", "-A")
        self.w.git("commit", "-q", "-m", "side")
        side = self.w.git("rev-parse", "HEAD")
        before = self.remote_refs()
        done = self.approve(APPROVE_COMMIT=side)
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.remote_refs(), before)
        self.assertIn("develop", done.stdout + done.stderr)

    def test_no_key_named_is_a_plain_refusal(self):
        env = {**self.w.env, "HOME": self.tmp.name}
        done = subprocess.run(["sh", str(APPROVE)], cwd=self.w.work, env=env, text=True,
                              capture_output=True, timeout=60)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.new_tags(), [])
        self.assertIn("APPROVE_KEY", done.stdout + done.stderr)


class ApproveKeyRules(ApproveCase):
    def test_an_unencrypted_file_key_is_refused_without_the_override(self):
        before = self.remote_refs()
        done = self.approve(key="plain")
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("not protected", done.stdout + done.stderr)
        self.assertEqual(self.remote_refs(), before)
        self.assertEqual(self.w.git("tag", "--list", "approved/*"), "")

    def test_the_explicit_override_signs_and_says_so(self):
        self.trust("plain")
        done = self.approve(key="plain", APPROVE_ALLOW_UNENCRYPTED="yes")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("without a passphrase", done.stdout + done.stderr)
        self.assertEqual(len(self.new_tags()), 1)

    def test_the_override_must_be_exactly_yes(self):
        done = self.approve(key="plain", APPROVE_ALLOW_UNENCRYPTED="1")
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertEqual(self.new_tags(), [])

    def test_a_key_held_by_an_agent_with_no_file_on_disk_signs(self):
        """The Secretive shape: the public key on disk, the private half only behind an agent."""
        sock = Path(self.tmp.name) / "agent.sock"
        agent = subprocess.Popen(["ssh-agent", "-D", "-a", str(sock)],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.agents.append(agent)
        for _ in range(50):
            if sock.exists():
                break
            time.sleep(0.1)
        added = subprocess.run(
            ["ssh-add", str(Path(TMP.name) / "enc")],
            env={"SSH_AUTH_SOCK": str(sock), "SSH_ASKPASS": str(KEYS["askpass"]),
                 "SSH_ASKPASS_REQUIRE": "force", "DISPLAY": ":0", "PATH": os.environ["PATH"]},
            capture_output=True, text=True, start_new_session=True)
        self.assertEqual(added.returncode, 0, added.stderr)
        keydir = Path(self.tmp.name) / "pubonly"
        keydir.mkdir()
        shutil.copy(Path(TMP.name) / "enc.pub", keydir / "owner.pub")
        self.trust("enc")
        done = self.approve(APPROVE_KEY=keydir / "owner.pub", APPROVE_AGENT_SOCK=sock,
                            SSH_ASKPASS="/nonexistent")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(len(self.new_tags()), 1)

    def test_an_agent_that_holds_a_different_key_does_not_count(self):
        sock = Path(self.tmp.name) / "agent.sock"
        agent = subprocess.Popen(["ssh-agent", "-D", "-a", str(sock)],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.agents.append(agent)
        for _ in range(50):
            if sock.exists():
                break
            time.sleep(0.1)
        added = subprocess.run(["ssh-add", str(Path(TMP.name) / "plain")], capture_output=True,
                               env={"SSH_AUTH_SOCK": str(sock), "PATH": os.environ["PATH"]})
        self.assertEqual(added.returncode, 0, added.stderr)
        keydir = Path(self.tmp.name) / "pubonly"
        keydir.mkdir()
        shutil.copy(Path(TMP.name) / "enc.pub", keydir / "owner.pub")  # not the key the agent holds
        done = self.approve(APPROVE_KEY=keydir / "owner.pub", APPROVE_AGENT_SOCK=sock)
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.new_tags(), [])
        self.assertIn("no private key", done.stdout + done.stderr)

    def test_a_public_key_with_no_private_half_anywhere_is_refused(self):
        keydir = Path(self.tmp.name) / "pubonly"
        keydir.mkdir()
        shutil.copy(Path(TMP.name) / "enc.pub", keydir / "owner.pub")
        done = self.approve(APPROVE_KEY=keydir / "owner.pub",
                            APPROVE_AGENT_SOCK=Path(self.tmp.name) / "no-agent.sock")
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.new_tags(), [])
        self.assertIn("no private key", done.stdout + done.stderr)

    def test_a_hardware_key_file_is_accepted_by_its_type(self):
        """sk-* keys keep the secret in the device: the file on disk is only a handle."""
        keydir = Path(self.tmp.name) / "sk"
        keydir.mkdir()
        blob = base64.b64encode(b"\0\0\0\x1asK-ssh-ed25519@openssh.com" + b"x" * 40).decode()
        (keydir / "owner.pub").write_text(f"sk-ssh-ed25519@openssh.com {blob} owner\n")
        (keydir / "owner").write_text("handle, not a secret\n")
        env = {**self.w.env, "HOME": self.tmp.name, "APPROVE_KEY": str(keydir / "owner.pub"),
               "APPROVE_CHECK_KEY_ONLY": "yes"}
        done = subprocess.run(["sh", str(APPROVE)], cwd=self.w.work, env=env, text=True,
                              capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("hardware", done.stdout)

    def test_the_script_never_pushes_more_than_one_named_tag(self):
        text = APPROVE.read_text()
        for bad in ("--tags", "--all", "--mirror", "--follow-tags", "push -f", "--force"):
            self.assertNotIn(bad, text)
        self.assertRegex(text, r'(?m)^ref=refs/tags/\$name$')
        pushes = re.findall(r"(?m)^[^#\n]*\bgit push\b.*$", text)
        self.assertEqual(len(pushes), 1, pushes)
        self.assertIn('"$ref:$ref"', pushes[0])


class MakeApprove(unittest.TestCase):
    def dry(self, *args):
        done = subprocess.run(["make", "-n", "-f", str(MAKEFILE), "-C", str(MAKEFILE.parent), *args],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_make_approve_runs_the_script_with_the_key_and_commit_given(self):
        out = self.dry("approve", "KEY=/keys/owner.pub", "COMMIT=abc123")
        self.assertIn("misc/approve.sh", out)
        self.assertIn("/keys/owner.pub", out)
        self.assertIn("abc123", out)

    def test_make_approve_without_a_key_says_how(self):
        done = subprocess.run(["make", "-f", str(MAKEFILE), "-C", str(MAKEFILE.parent), "approve"],
                              capture_output=True, text=True, timeout=60,
                              env={**os.environ, "APPROVE_KEY": ""})
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("KEY=", done.stdout + done.stderr)


# ---- the role: venv, collections, roles, inventory, known_hosts ---------------------------------

def tasks_flat(items=None):
    items = yaml.safe_load(TASKS.read_text()) if items is None else items
    for task in items:
        if "block" in task:
            yield from tasks_flat(task["block"])
        yield task


def task_with(module):
    found = [t for t in tasks_flat() if module in t]
    return found


def role_defaults():
    return yaml.safe_load(DEFAULTS.read_text())


def render(text, extra=None):
    """Fill {{ name }} from the role's defaults (enough for the simple templates here)."""
    values = {**role_defaults(), **(extra or {})}
    for _ in range(10):
        new = re.sub(r"\{\{\s*([A-Za-z_]+)\s*\}\}",
                     lambda m: str(values.get(m.group(1), m.group(0))), text)
        if new == text:
            break
        text = new
    return text


class VenvAndCollections(unittest.TestCase):
    def test_ansible_core_is_pinned_exactly_and_equals_the_repos_pin(self):
        pins = dict(re.findall(r"^([A-Za-z0-9_.-]+)==([0-9.]+)\s*$",
                               (REPO / "requirements-ansible.txt").read_text(), re.M))
        self.assertIn("ansible-core", pins)
        pip = task_with("ansible.builtin.pip")
        self.assertEqual(len(pip), 1)
        names = pip[0]["ansible.builtin.pip"]["name"]
        names = names if isinstance(names, list) else [names]
        rendered = [render(n) for n in names]
        self.assertIn(f"ansible-core=={pins['ansible-core']}", rendered)
        for name in rendered:
            self.assertRegex(name, r"^[A-Za-z0-9_.-]+==[0-9][0-9A-Za-z.]*$", "unpinned package")
        self.assertTrue(pins["ansible-core"].startswith("2.16."))

    def test_the_venv_is_a_plain_one_of_its_own_and_is_not_upgraded(self):
        spec = task_with("ansible.builtin.pip")[0]["ansible.builtin.pip"]
        self.assertTrue(render(spec["virtualenv"]).startswith("/usr/local/lib/nas-apply/"))
        self.assertIn("-m venv", render(spec["virtualenv_command"]))
        self.assertNotIn(spec.get("state"), ("latest",))
        self.assertFalse(spec.get("virtualenv_site_packages", False))
        self.assertNotIn("--upgrade", str(spec.get("extra_args", "")))
        self.assertNotIn("-U", str(spec.get("extra_args", "")).split())

    def test_the_runner_config_points_at_that_venv_and_a_pinned_version(self):
        text = render(CONFIG_TPL.read_text())
        spec = task_with("ansible.builtin.pip")[0]["ansible.builtin.pip"]
        venv = render(spec["virtualenv"])
        self.assertIn(f"ansible_playbook = {venv}/bin/ansible-playbook", text)
        self.assertIn(f"ansible_vault = {venv}/bin/ansible-vault", text)
        version = re.search(r"^ansible_core_version = (\S+)$", text, re.M)
        self.assertTrue(version, text)
        self.assertRegex(version.group(1), r"^2\.16\.\d+$")

    def test_every_collection_and_role_in_requirements_is_pinned(self):
        data = yaml.safe_load(REQUIREMENTS.read_text())
        entries = (data.get("collections") or []) + (data.get("roles") or [])
        self.assertGreaterEqual(len(entries), 6)
        for entry in entries:
            self.assertTrue(entry.get("version"), f"unpinned: {entry}")
            self.assertNotIn(str(entry["version"]), ("latest", "*", ""), entry)
            if entry.get("type") == "git":
                self.assertRegex(str(entry["version"]), r"^[0-9a-f]{40}$", entry)
            else:
                self.assertRegex(str(entry["version"]), r"^[0-9]+\.[0-9]+\.[0-9]+$", entry)

    def test_the_role_installs_the_pinned_requirements_into_root_owned_folders_once_per_change(self):
        install = list(tasks_flat(yaml.safe_load(INSTALL.read_text())))
        commands = [t for t in install if "ansible.builtin.command" in t
                    and "ansible-galaxy" in json.dumps(t)]
        joined = json.dumps(commands)
        self.assertIn("collection install", joined)
        self.assertIn("role install", joined)
        self.assertNotIn("--force", joined)  # a pinned install, never a refresh
        self.assertNotIn("--upgrade", joined)
        self.assertNotIn("-U ", joined)
        defaults = role_defaults()
        for key in ("nas_apply_collections_path", "nas_apply_roles_path"):
            self.assertTrue(render(defaults[key]).startswith("/usr/local/lib/nas-apply/"), key)
        # skipped when the stamp and the installed lock already match (they sit in one block)
        blocks = [t for t in yaml.safe_load(INSTALL.read_text()) if "block" in t]
        self.assertTrue(blocks and "stamp" in str(blocks[0]["when"]))
        stamp = [t for t in install if "ansible.builtin.copy" in t and "stamp" in json.dumps(t)]
        self.assertTrue(stamp, "the stamp of what was installed is not written")

    def test_the_config_names_the_collections_roles_and_stamp(self):
        text = render(CONFIG_TPL.read_text())
        for key in ("collections_path", "roles_path", "requirements_stamp"):
            self.assertRegex(text, rf"(?m)^{key} = /usr/local/lib/nas-apply/", key)

    def test_the_role_makes_the_packages_it_needs(self):
        defaults = role_defaults()
        self.assertTrue({"python3-venv", "python3-yaml"} <= set(defaults["nas_apply_packages"]))
        apt = task_with("ansible.builtin.apt")
        self.assertEqual(len(apt), 1)
        self.assertEqual(apt[0]["ansible.builtin.apt"].get("state", "present"), "present")


class Inventory(unittest.TestCase):
    def test_the_role_installs_a_root_owned_local_inventory_and_the_config_names_it(self):
        copies = [t for t in task_with("ansible.builtin.copy")
                  if "inventory.ini" in json.dumps(t) and "src" in t["ansible.builtin.copy"]]
        self.assertEqual(len(copies), 1)
        spec = copies[0]["ansible.builtin.copy"]
        self.assertEqual((spec["owner"], spec["group"], str(spec["mode"])), ("root", "root", "0644"))
        self.assertEqual(render(spec["dest"]), "/etc/nas-apply/inventory.ini")
        self.assertIn("inventory = /etc/nas-apply/inventory.ini", render(CONFIG_TPL.read_text()))

    def test_it_is_the_local_host_only_in_the_nas_group_and_names_no_other_machine(self):
        need_ansible()
        done = subprocess.run([ansible_bin("ansible-inventory"), "-i", str(INVENTORY), "--list"],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        data = json.loads(done.stdout)
        self.assertEqual(data["nas"]["hosts"], ["localhost"])
        self.assertEqual(sorted(set(data["_meta"]["hostvars"])), ["localhost"])
        self.assertEqual(data["_meta"]["hostvars"]["localhost"]["ansible_connection"], "local")
        self.assertNotIn("t3", data)
        self.assertNotIn("builders", data)


class KnownHosts(unittest.TestCase):
    def rendered_known_hosts(self):
        copies = [t for t in task_with("ansible.builtin.copy")
                  if "known_hosts" in json.dumps(t)]
        self.assertEqual(len(copies), 1, "the role does not write the known_hosts file")
        spec = copies[0]["ansible.builtin.copy"]
        self.assertEqual(render(spec["dest"]), "/etc/nas-apply/known_hosts")
        self.assertEqual((spec["owner"], spec["group"], str(spec["mode"])), ("root", "root", "0644"))
        entries = role_defaults()["nas_apply_known_hosts"]
        return "".join(f"{e['host']} {e['key']}\n" for e in entries), entries

    def test_the_pinned_github_key_has_the_published_fingerprint(self):
        text, entries = self.rendered_known_hosts()
        self.assertIn("github.com", [e["host"] for e in entries])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "known_hosts"
            path.write_text(text)
            found = subprocess.run(["ssh-keygen", "-F", "github.com", "-f", str(path), "-l"],
                                   capture_output=True, text=True)
            self.assertEqual(found.returncode, 0, found.stdout + found.stderr)
            self.assertIn(GITHUB_ED25519, found.stdout)

    def test_the_runners_ssh_trusts_only_that_file_and_checks_strictly(self):
        text = render(CONFIG_TPL.read_text())
        line = re.search(r"^git_ssh_command = (.*)$", text, re.M).group(1)
        self.assertIn("-o UserKnownHostsFile=/etc/nas-apply/known_hosts", line)
        self.assertIn("-o GlobalKnownHostsFile=/dev/null", line)
        self.assertIn("-o StrictHostKeyChecking=yes", line)
        # ssh itself reads the same options (-G prints what it would use; nothing connects)
        parts = line.split()[1:]
        done = subprocess.run(["ssh", "-G", *parts, "git@github.com"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("stricthostkeychecking true", done.stdout)
        self.assertIn("userknownhostsfile /etc/nas-apply/known_hosts", done.stdout)

    def test_the_role_refuses_a_remote_whose_host_it_does_not_pin(self):
        asserts = [t for t in task_with("ansible.builtin.assert")
                   if "nas_apply_known_hosts" in json.dumps(t)]
        self.assertEqual(len(asserts), 1, "no check that the remote's host is pinned")
        self.assertIn("nas_apply_remote", json.dumps(asserts[0]))

    def test_the_role_check_passes_the_pinned_host_and_fails_any_other(self):
        """The task's own expression, run by ansible, on a pinned and a stray remote."""
        need_ansible()
        check = [t for t in task_with("ansible.builtin.assert")
                 if "nas_apply_known_hosts" in json.dumps(t)][0]
        known = role_defaults()["nas_apply_known_hosts"]
        results = {}
        with tempfile.TemporaryDirectory() as tmp:
            for remote in ("git@github.com:RusticPotatoes/ansible-nas.git",
                           "ssh://git@github.com/RusticPotatoes/ansible-nas.git",
                           "git@evil.example.com:RusticPotatoes/ansible-nas.git"):
                play = Path(tmp) / "check.yml"
                play.write_text(yaml.safe_dump([{
                    "hosts": "localhost", "gather_facts": False,
                    "vars": {"nas_apply_remote": remote, "nas_apply_known_hosts": known,
                             "nas_apply_enabled": True},
                    "tasks": [check]}]))
                done = subprocess.run([ansible_bin(), "-i", "localhost,", "-c", "local", str(play)],
                                      capture_output=True, text=True, timeout=120,
                                      env={**os.environ, "ANSIBLE_NOCOLOR": "1"})
                results[remote] = done.returncode
        self.assertEqual(list(results.values()), [0, 0, 2], results)

    def test_the_default_remote_shape_is_covered_by_the_pinned_host(self):
        remote = "git@github.com:RusticPotatoes/ansible-nas.git"
        host = re.sub(r"^(?:ssh://)?[^@]*@([^:/]+).*$", r"\1", remote)
        self.assertIn(host, [e["host"] for e in role_defaults()["nas_apply_known_hosts"]])


# ---- the runner's pre-flight ---------------------------------------------------------------------

WRAPPER = r'''#!/bin/sh
# answers --version like ansible-playbook, records the environment of every call, then the stub
if [ "$1" = "--version" ]; then echo "ansible-playbook [core ${FAKE_VERSION:-2.16.3}]"; exit 0; fi
env | grep '^ANSIBLE_' >> "$FAKE_ENV_LOG"
exec "$STUB" "$@"
'''


class Preflight(base.RunnerCase):
    def setUp(self):
        super().setUp()
        self.reqs = "---\ncollections:\n  - name: ansible.posix\n    version: 2.2.2\n"
        self.base = self.w.commit({"requirements.yml": self.reqs})
        self.w.runner("baseline", self.base)
        self.wrapper = self.w.root / "wrapper"
        self.wrapper.write_text(WRAPPER)
        self.wrapper.chmod(0o755)
        self.env_log = self.w.root / "env.log"
        self.stamp = self.w.root / "requirements.sha256"
        self.w.write_config(ansible_playbook=self.wrapper)
        self.w.env.update(STUB=str(self.w.stub), FAKE_ENV_LOG=str(self.env_log))
        self.change = {"roles/auto_role/tasks/main.yml": "---\n# new\n"}

    def go(self, **config):
        config.setdefault("ansible_playbook", self.wrapper)
        self.w.write_config(**config)
        self.w.set_scenario(check_changed=1)
        self.approve(self.change, "approved/20261226T010000Z")
        return self.w.run()

    def stops(self, done, expected):
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.w.called(), [], "ansible ran")
        self.assertEqual(self.w.applied(), self.base)
        self.assertIn(expected, self.w.status())
        self.assertIn("nothing changed", self.w.status())

    def test_a_missing_inventory_stops_instead_of_running_on_no_hosts(self):
        self.stops(self.go(inventory="/etc/nas-apply/nope.ini"), "inventory")

    def test_a_missing_ansible_stops(self):
        self.stops(self.go(ansible_playbook=self.w.root / "no-ansible"), "ansible")

    def test_the_wrong_ansible_version_stops(self):
        self.w.env["FAKE_VERSION"] = "2.17.1"
        self.stops(self.go(ansible_core_version="2.16.3"), "ansible")

    def test_the_pinned_version_runs(self):
        done = self.go(ansible_core_version="2.16.3")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("apply", [c["phase"] for c in self.w.called()])

    def test_requirements_that_changed_since_the_install_stop_the_run(self):
        self.stamp.write_text("0" * 64 + "\n")
        self.stops(self.go(requirements_stamp=self.stamp), "collections")

    def test_a_missing_stamp_stops_the_run(self):
        self.stops(self.go(requirements_stamp=self.stamp), "collections")

    def test_a_matching_stamp_runs_with_the_installed_collections_and_roles(self):
        self.stamp.write_text(hashlib.sha256(self.reqs.encode()).hexdigest() + "\n")
        done = self.go(requirements_stamp=self.stamp, collections_path="/lib/nas/collections",
                       roles_path="/lib/nas/roles")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        log = self.env_log.read_text()
        self.assertIn("ANSIBLE_COLLECTIONS_PATH=/lib/nas/collections", log)
        roles = re.search(r"^ANSIBLE_ROLES_PATH=(.*)$", log, re.M).group(1)
        self.assertTrue(roles.endswith(":/lib/nas/roles"), roles)
        self.assertTrue(roles.split(":")[0].endswith("/work/current/roles"), roles)

    def test_without_the_new_keys_nothing_new_is_asked(self):
        done = self.go()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
