"""The nas_apply runner (slice S1a): the scheduled auto-apply's core, run for real.

    python3 -m unittest discover -s tests -p 'test_*.py'

Everything is made at test time under a temporary directory: signing keys (synthetic), an
upstream repository, fake hosts (a stub `ansible-playbook` that records its arguments and
answers from a scenario file). Nothing touches a real host, vault, key or the NAS. Each test
names the broken input it must refuse; tests/test_nas_apply_mutants.py breaks the runner on
purpose, one named mutant per rule, and checks the matching test goes red.

The paths below can point at a mutated copy (NAS_APPLY_* variables): that is how the mutant
checks run these same tests.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
ROLE = REPO / "roles" / "nas_apply"
RUNNER = Path(os.environ.get("NAS_APPLY_RUNNER", ROLE / "files" / "nas-apply"))
ROLE_DEFAULTS = Path(os.environ.get("NAS_APPLY_ROLE_DEFAULTS", ROLE / "defaults" / "main.yml"))
TMPFILES = Path(os.environ.get("NAS_APPLY_TMPFILES", ROLE / "templates" / "nas-apply.tmpfiles.conf.j2"))
WITH_LOCK = Path(os.environ.get("NAS_APPLY_WITH_LOCK", REPO / "misc" / "with-nas-lock.sh"))
MAKEFILE = Path(os.environ.get("NAS_APPLY_MAKEFILE", REPO / "Makefile"))

OWNER = "owner@example.com"
KEYS = {}
KEY_DIR = None


def setUpModule():
    """Synthetic keys, made now: the owner's (allowed) and a stranger's (not)."""
    global KEY_DIR
    KEY_DIR = tempfile.TemporaryDirectory()
    for name in ("owner", "stranger"):
        path = Path(KEY_DIR.name) / name
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", OWNER, "-f", str(path)],
            check=True,
        )
        KEYS[name] = path
    pub = (Path(KEY_DIR.name) / "owner.pub").read_text().split()
    (Path(KEY_DIR.name) / "allowed_signers").write_text(
        f'{OWNER} namespaces="git" {pub[0]} {pub[1]}\n'
    )


def tearDownModule():
    KEY_DIR.cleanup()


STUB = r'''#!/usr/bin/env python3
"""A fake ansible-playbook: records how it was called, answers from the scenario file."""
import json, os, sys
argv = sys.argv[1:]
phase = "syntax" if "--syntax-check" in argv else "check" if "--check" in argv else "apply"
scenario = json.load(open(os.environ["STUB_SCENARIO"]))
state = scenario["state"]
with open(scenario["calls"], "a") as f:
    f.write(json.dumps({"phase": phase, "argv": argv, "cwd": os.getcwd(),
                        "creds": os.environ.get("CREDENTIALS_DIRECTORY")}) + "\n")
applied = os.path.exists(state)
fail = scenario.get("fail")  # {"phase": ..., "task": ...}
changed = scenario.get("recheck_changed", 0) if applied else scenario.get("check_changed", 0)
if phase == "apply" and not (fail and fail["phase"] == "apply"):
    open(state, "w").write("applied")
task = {"task": {"name": "Settle things"}, "hosts": {"nas": {"changed": changed > 0}}}
failures = 0
if fail and fail["phase"] == phase:
    task = {"task": {"name": fail["task"]}, "hosts": {"nas": {"failed": True, "msg": "boom"}}}
    failures = 1
if phase == "syntax":
    sys.exit(1 if failures else 0)
out = {"plays": [{"tasks": [task]}],
       "stats": {"nas": {"ok": 3, "changed": changed, "failures": failures,
                         "unreachable": 0, "skipped": 0}}}
print(json.dumps(out))
sys.exit(2 if failures else 0)
'''


class World:
    """An upstream repo, a runner home, a fake host: everything the runner touches."""

    def __init__(self, root):
        self.root = Path(root)
        self.env = {
            "PATH": os.environ["PATH"],
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Owner",
            "GIT_AUTHOR_EMAIL": OWNER,
            "GIT_COMMITTER_NAME": "Owner",
            "GIT_COMMITTER_EMAIL": OWNER,
        }
        self.origin = self.root / "origin.git"
        self.work = self.root / "work"
        self.home = self.root / "var" / "nas-apply"
        self.creds = self.root / "creds"
        self.run_dir = self.root / "run" / "nas-apply"
        self.lock = self.run_dir / "apply.lock"
        self.calls = self.root / "calls.jsonl"
        self.scenario = self.root / "scenario.json"
        self.config = self.root / "config.ini"
        self.stub = self.root / "ansible-playbook"
        self.counter = 0
        self.git("init", "-q", "--bare", "-b", "develop", str(self.origin), cwd=self.root)
        self.git("clone", "-q", str(self.origin), str(self.work), cwd=self.root)
        for path in (self.home / "private", self.home / "control", self.creds, self.run_dir):
            path.mkdir(parents=True)
        self.lock.touch()
        (self.creds / "nas-apply.vault-pass").write_text("fake-vault-pass\n")
        (self.creds / "nas-apply.vault.yml").write_text("fake: vault\n")
        self.stub.write_text(STUB)
        self.stub.chmod(0o755)
        self.set_scenario()
        self.write_config()

    def write_config(self, **extra):
        values = {
            "home": self.home,
            "remote": self.origin,
            "branch": "develop",
            "allowed_signers": Path(KEY_DIR.name) / "allowed_signers",
            "lock": self.lock,
            "ansible_playbook": self.stub,
            "inventory": "inventories/inventory.ini",
            "playbook": "nas.yml",
            "mode": "apply",
        }
        values.update(extra)
        body = "\n".join(f"{k} = {v}" for k, v in values.items())
        self.config.write_text(f"[nas-apply]\n{body}\n")

    def set_scenario(self, **scenario):
        scenario.update(calls=str(self.calls), state=str(self.root / "applied.flag"))
        self.scenario.write_text(json.dumps(scenario))
        flag = self.root / "applied.flag"
        if flag.exists():
            flag.unlink()

    def git(self, *args, cwd=None, check=True):
        done = subprocess.run(
            ["git", *args], cwd=cwd or self.work, env=self.env, check=False,
            capture_output=True, text=True,
        )
        if check and done.returncode:
            raise AssertionError(f"git {args}: {done.stderr}")
        return done.stdout.strip()

    def commit(self, files, branch="develop", message="change"):
        """Commit `files` (path -> text, or None to delete) and push the branch."""
        self.git("checkout", "-q", "-B", branch)
        for name, text in files.items():
            path = self.work / name
            if text is None:
                path.unlink()
            elif isinstance(text, tuple):  # ("link", target)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.symlink_to(text[1])
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        self.git("push", "-q", "-f", "origin", branch)
        return self.git("rev-parse", "HEAD")

    def tag(self, name, commit, key="owner", signed=True, message="approved", push=True):
        args = ["-c", "gpg.format=ssh", "-c", f"user.signingkey={KEYS[key]}"]
        if signed:
            self.git(*args, "tag", "-s", "-f", name, commit, "-m", message)
        else:
            self.git("tag", "-a", "-f", name, commit, "-m", message)
        if push:
            self.git("push", "-q", "-f", "origin", f"refs/tags/{name}")

    def seed(self):
        """The first state: one auto role, one held, one unlisted; baseline is applied."""
        base = self.commit({
            "nas.yml": "---\n",
            "inventories/inventory.ini": "[nas]\n",
            "auto-apply.yml": yaml.safe_dump({"roles": {
                "auto_role": {"class": "auto", "tag": "auto_role", "reason": "test"},
                "held_role": {"class": "hold", "tag": "held_role", "reason": "test"},
            }}),
            "roles/auto_role/tasks/main.yml": "---\n",
            "roles/held_role/tasks/main.yml": "---\n",
            "roles/unlisted_role/tasks/main.yml": "---\n",
            "group_vars/nas.yml": "---\n",
            "docs/readme.md": "one\n",
        })
        out = self.runner("baseline", base)
        assert out.returncode == 0, out.stdout + out.stderr
        return base

    def runner(self, *args):
        env = {
            **self.env,
            "STUB_SCENARIO": str(self.scenario),
            "CREDENTIALS_DIRECTORY": str(self.creds),
        }
        return subprocess.run(
            [sys.executable, str(RUNNER), *args, "--config", str(self.config)],
            env=env, capture_output=True, text=True, timeout=300,
        )

    def run(self):
        return self.runner("run")

    def called(self):
        if not self.calls.exists():
            return []
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def applied(self):
        path = self.home / "private" / "state" / "applied"
        return path.read_text().strip() if path.exists() else None

    def status(self):
        return (self.home / "status.txt").read_text().strip()

    def latch(self):
        return self.home / "private" / "state" / "latch"


class RunnerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.w = World(self.tmp.name)
        self.base = self.w.seed()

    def tearDown(self):
        self.tmp.cleanup()

    def approve(self, files, name, trailer=None, message="change"):
        """Commit `files`, sign tag `name` on it; returns the commit."""
        commit = self.w.commit(files, message=message)
        text = "approved" + (f"\n\n{trailer}" if trailer else "")
        self.w.tag(name, commit, message=text)
        return commit

    def assertNothingRun(self, done, applied=None, contains=None):
        self.assertEqual(self.w.called(), [], done.stdout + done.stderr)
        self.assertEqual(self.w.applied(), applied or self.base)
        if contains:
            self.assertIn(contains, self.w.status())


class PositiveControl(RunnerCase):
    """A signed, auto-only change on develop applies; the same checks refuse the rest."""

    def test_signed_auto_only_tag_applies_with_the_right_flags(self):
        self.w.set_scenario(check_changed=1)
        commit = self.approve({"roles/auto_role/tasks/main.yml": "---\n# new\n"},
                              "approved/20261226T010000Z")
        done = self.w.run()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.w.applied(), commit)
        self.assertIn("fixed 1 drifted thing", self.w.status())
        phases = [c["phase"] for c in self.w.called()]
        self.assertEqual(phases, ["syntax", "check", "apply", "check"])
        apply_call = self.w.called()[2]
        argv = apply_call["argv"]
        self.assertEqual(argv[argv.index("--tags") + 1], "auto_role")
        self.assertEqual(argv[argv.index("--skip-tags") + 1], "held_role")
        self.assertNotIn("--diff", argv)
        self.assertIn(self.w.creds.name, " ".join(argv))  # the vault comes from the credential dir
        self.assertNotEqual(Path(apply_call["cwd"]).resolve(), self.w.work.resolve())

    def test_in_step_house_runs_nothing_to_apply_and_says_so(self):
        self.w.set_scenario(check_changed=0)
        commit = self.approve({"docs/readme.md": "two\n"}, "approved/20261226T010000Z")
        done = self.w.run()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("all in step", self.w.status())
        self.assertEqual([c["phase"] for c in self.w.called()], ["syntax", "check"])
        self.assertEqual(self.w.applied(), commit)

    def test_same_signed_tag_again_reapplies_drift(self):
        """Daily re-apply of the signed state removes drift without a new tag."""
        self.w.set_scenario(check_changed=1)
        commit = self.approve({"roles/auto_role/tasks/main.yml": "---\n# v\n"},
                              "approved/20261226T010000Z")
        self.assertEqual(self.w.run().returncode, 0)
        self.w.set_scenario(check_changed=2)
        (self.w.root / "calls.jsonl").unlink()
        done = self.w.run()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("fixed 2 drifted things", self.w.status())
        self.assertEqual(self.w.applied(), commit)
        self.assertIn("apply", [c["phase"] for c in self.w.called()])

    def test_check_only_mode_never_applies(self):
        self.w.write_config(mode="check-only")
        self.w.set_scenario(check_changed=1)
        self.approve({"roles/auto_role/tasks/main.yml": "---\n# v\n"}, "approved/20261226T010000Z")
        done = self.w.run()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn("apply", [c["phase"] for c in self.w.called()])
        self.assertIn("check only", self.w.status())
        self.assertEqual(self.w.applied(), self.base)

    def test_no_baseline_runs_nothing(self):
        (self.w.home / "private" / "state" / "applied").unlink()
        self.approve({"docs/readme.md": "two\n"}, "approved/20261226T010000Z")
        done = self.w.run()
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.w.called(), [])
        self.assertIn("baseline", self.w.status())


class SignedTag(RunnerCase):
    """Row 1 (and ruling fix 9): every unsigned, foreign, stray, stale or aliased tag refuses."""

    def refuses(self, expected):
        done = self.w.run()
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNothingRun(done)
        self.assertIn("nothing changed", self.w.status())
        self.assertIn(expected, self.w.status())

    def test_unsigned_tag_refuses(self):
        commit = self.w.commit({"docs/readme.md": "two\n"})
        self.w.tag("approved/20261226T010000Z", commit, signed=False)
        self.refuses("not signed")

    def test_tag_signed_by_a_key_not_allowed_refuses(self):
        commit = self.w.commit({"docs/readme.md": "two\n"})
        self.w.tag("approved/20261226T010000Z", commit, key="stranger")
        self.refuses("not signed")

    def test_lightweight_tag_refuses(self):
        commit = self.w.commit({"docs/readme.md": "two\n"})
        self.w.git("tag", "-f", "approved/20261226T010000Z", commit)
        self.w.git("push", "-q", "-f", "origin", "refs/tags/approved/20261226T010000Z")
        self.refuses("not signed")

    def test_signed_tag_off_develop_refuses(self):
        commit = self.w.commit({"docs/readme.md": "side\n"}, branch="side")
        self.w.tag("approved/20261226T010000Z", commit)
        self.refuses("not on develop")

    def test_signed_tag_behind_applied_refuses(self):
        old = self.w.commit({"docs/readme.md": "older\n"})
        newer = self.w.commit({"docs/readme.md": "newer\n"})
        self.w.runner("baseline", newer)
        self.w.tag("approved/20261226T010000Z", old)
        done = self.w.run()
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.w.called(), [])
        self.assertEqual(self.w.applied(), newer)
        self.assertIn("behind", self.w.status())

    def test_older_signed_tag_aliased_under_a_newer_name_refuses(self):
        """Fix 9: the signed `tag` header must equal the ref name."""
        commit = self.w.commit({"docs/readme.md": "two\n"})
        self.w.tag("approved/20261226T010000Z", commit)
        self.w.git("push", "-q", "origin",
                   "refs/tags/approved/20261226T010000Z:refs/tags/approved/99991231T235959Z")
        done = self.w.run()
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.w.called(), [])
        self.assertIn("name", self.w.status())
        self.assertIn("nothing changed", self.w.status())

    def test_newest_tag_wins_and_an_unsigned_newer_one_is_not_skipped(self):
        good = self.w.commit({"docs/readme.md": "two\n"})
        self.w.tag("approved/20261226T010000Z", good)
        bad = self.w.commit({"docs/readme.md": "three\n"})
        self.w.tag("approved/20261226T020000Z", bad, signed=False)
        self.refuses("not signed")


class HoldAndOrder(RunnerCase):
    """Rows 1 and 6: a range touching anything outside the allowlist holds, run after run."""

    def test_group_vars_hold_the_range_on_run_two_and_three(self):
        self.w.set_scenario(check_changed=1)
        t1 = self.approve({"roles/auto_role/tasks/main.yml": "---\n# one\n"},
                          "approved/20261226T010000Z")
        self.assertEqual(self.w.run().returncode, 0)
        self.assertEqual(self.w.applied(), t1)
        self.approve({"group_vars/nas.yml": "---\nx: 1\n", "docs/readme.md": "two\n"},
                     "approved/20261226T020000Z")
        (self.w.root / "calls.jsonl").unlink()
        for _ in (2, 3):
            done = self.w.run()
            self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertEqual(self.w.called(), [])
            self.assertEqual(self.w.applied(), t1)
            self.assertIn("waiting for you", self.w.status())
            self.assertIn("group_vars", self.w.status())

    def test_auto_apply_yml_and_other_control_files_hold(self):
        for path in ("auto-apply.yml", "nas.yml", "ansible.cfg", "requirements.yml",
                     "inventories/inventory.ini", "library/mod.py",
                     "callback_plugins/x.py", "roles/held_role/tasks/main.yml",
                     "roles/unlisted_role/tasks/main.yml", "roles/new_role/tasks/main.yml"):
            with self.subTest(path=path):
                (self.w.root / "calls.jsonl").unlink(missing_ok=True)
                commit = self.approve({path: "---\n# x\n"}, f"approved/2026122{self.w.counter}T010000Z")
                self.w.counter += 1
                done = self.w.run()
                self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertEqual(self.w.called(), [])
                self.assertEqual(self.w.applied(), self.base)
                self.assertIn("waiting for you", self.w.status())
                self.w.git("checkout", "-q", "-B", "develop", self.base)
                self.w.git("push", "-q", "-f", "origin", "develop")
                for tag in self.w.git("tag", "-l").split():
                    self.w.git("tag", "-d", tag)
                    self.w.git("push", "-q", "origin", f":refs/tags/{tag}")
                del commit

    def test_symlink_inside_an_auto_role_holds(self):
        self.approve({"roles/auto_role/files/x": ("link", "/etc/shadow")},
                     "approved/20261226T010000Z")
        done = self.w.run()
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.w.called(), [])
        self.assertIn("waiting for you", self.w.status())

    def test_newer_tag_with_hold_cleared_trailer_releases_the_range(self):
        self.w.set_scenario(check_changed=1)
        self.approve({"group_vars/nas.yml": "---\nx: 1\n"}, "approved/20261226T010000Z")
        self.assertNotEqual(self.w.run().returncode, 0)
        self.assertEqual(self.w.called(), [])
        commit = self.approve({"docs/readme.md": "two\n"}, "approved/20261226T020000Z",
                              trailer="Hold-cleared: yes")
        done = self.w.run()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.w.applied(), commit)

    def test_hold_cleared_in_a_commit_message_is_not_a_clearance(self):
        self.approve({"group_vars/nas.yml": "---\nx: 1\n"}, "approved/20261226T010000Z",
                     message="Hold-cleared: yes")
        done = self.w.run()
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.w.called(), [])

    def test_no_auto_role_runs_nothing_rather_than_everything(self):
        commit = self.approve({"auto-apply.yml": yaml.safe_dump({"roles": {}}),
                               "docs/readme.md": "two\n"}, "approved/20261226T010000Z",
                              trailer="Hold-cleared: yes")
        done = self.w.run()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.w.called(), [])
        self.assertIn("nothing set to run", self.w.status())
        self.assertEqual(self.w.applied(), commit)


class StopsAndLatch(RunnerCase):
    """Row 6: a stop in the check phase changes nothing; one in apply latches."""

    def setUp(self):
        super().setUp()
        self.commit = self.approve({"roles/auto_role/tasks/main.yml": "---\n# new\n"},
                                   "approved/20261226T010000Z")

    def test_failed_task_in_check_stops_with_nothing_changed(self):
        self.w.set_scenario(check_changed=1, fail={"phase": "check", "task": "Pull the thing"})
        done = self.w.run()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("stopped at Pull the thing; nothing changed", self.w.status())
        self.assertNotIn("apply", [c["phase"] for c in self.w.called()])
        self.assertFalse(self.w.latch().exists())
        self.assertEqual(self.w.applied(), self.base)

    def test_failed_syntax_check_stops_with_nothing_changed(self):
        self.w.set_scenario(check_changed=1, fail={"phase": "syntax", "task": "x"})
        done = self.w.run()
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual([c["phase"] for c in self.w.called()], ["syntax"])
        self.assertIn("nothing changed", self.w.status())

    def test_apply_failure_latches_then_clear_lets_the_next_run_go(self):
        self.w.set_scenario(check_changed=1, fail={"phase": "apply", "task": "Start the thing"})
        done = self.w.run()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("partly applied; stopped at Start the thing; runs paused", self.w.status())
        self.assertTrue(self.w.latch().exists())
        recorded = json.loads(self.w.latch().read_text())
        self.assertEqual(recorded["commit"], self.commit)
        self.assertEqual(recorded["phase"], "apply")
        self.assertEqual(self.w.applied(), self.base)
        before = len(self.w.called())
        done = self.w.run()  # the latch holds: the stub is not called
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(len(self.w.called()), before)
        self.assertIn("runs paused, waiting for you", self.w.status())
        self.w.set_scenario(check_changed=1)  # fixed by the owner
        self.assertEqual(self.w.runner("clear").returncode, 0)
        self.assertFalse(self.w.latch().exists())
        done = self.w.run()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.w.applied(), self.commit)

    def test_not_idempotent_result_latches(self):
        self.w.set_scenario(check_changed=1, recheck_changed=2)
        done = self.w.run()
        self.assertNotEqual(done.returncode, 0)
        self.assertTrue(self.w.latch().exists())
        self.assertIn("runs paused", self.w.status())
        self.assertEqual(self.w.applied(), self.base)

    def test_unreadable_ansible_output_stops(self):
        self.w.stub.write_text("#!/bin/sh\necho not json\nexit 0\n")
        done = self.w.run()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("nothing changed", self.w.status())
        self.assertEqual(self.w.applied(), self.base)


class LockAndPause(RunnerCase):
    def setUp(self):
        super().setUp()
        self.approve({"roles/auto_role/tasks/main.yml": "---\n# new\n"}, "approved/20261226T010000Z")
        self.w.set_scenario(check_changed=1)

    def test_lock_held_by_someone_else_skips_without_running_anything(self):
        holder = subprocess.Popen(["flock", "-n", str(self.w.lock), "sleep", "30"])
        try:
            time.sleep(0.5)
            done = self.w.run()
        finally:
            holder.terminate()
            holder.wait()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("someone else is applying", done.stdout)
        self.assertEqual(self.w.called(), [])
        self.assertEqual(self.w.applied(), self.base)

    def test_missing_lock_file_stops(self):
        self.w.lock.unlink()
        done = self.w.run()
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.w.called(), [])

    def test_pause_file_skips_run(self):
        (self.w.home / "control" / "pause").touch()
        done = self.w.run()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("paused", self.w.status())
        self.assertEqual(self.w.called(), [])
        self.assertEqual(self.w.applied(), self.base)

    def test_pause_is_only_tested_never_followed(self):
        (self.w.home / "control" / "pause").symlink_to(self.w.root / "nowhere")
        done = self.w.run()
        self.assertIn("paused", self.w.status())
        self.assertEqual(self.w.called(), [])

    def test_status_file_is_group_readable_not_world_readable(self):
        self.w.run()
        mode = stat.S_IMODE((self.w.home / "status.txt").stat().st_mode)
        self.assertEqual(mode, 0o640)


class RemoteLockWrapper(unittest.TestCase):
    """Row 4: run-remote holds the NAS's lock over ssh; a dropped ssh frees it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.lock = self.dir / "apply.lock"
        self.lock.touch()
        # A fake ssh: ignores the destination and runs the remote command here.
        ssh = self.dir / "ssh"
        ssh.write_text('#!/bin/sh\nshift\nexec sh -c "$*"\n')
        ssh.chmod(0o755)
        self.env = {**os.environ, "NAS_LOCK_SSH": str(ssh)}
        self.marker = self.dir / "ran"

    def tearDown(self):
        self.tmp.cleanup()

    def wrap(self, *command):
        return subprocess.run(
            ["sh", str(WITH_LOCK), "nas.example.com", str(self.lock), "--", *command],
            env=self.env, capture_output=True, text=True, timeout=60,
        )

    def test_busy_lock_refuses_with_75_and_runs_nothing(self):
        holder = subprocess.Popen(["flock", "-n", str(self.lock), "sleep", "30"])
        try:
            time.sleep(0.5)
            done = self.wrap("touch", str(self.marker))
        finally:
            holder.terminate()
            holder.wait()
        self.assertEqual(done.returncode, 75, done.stdout + done.stderr)
        self.assertIn("someone else is applying", done.stdout + done.stderr)
        self.assertFalse(self.marker.exists())

    def test_free_lock_is_held_while_the_command_runs_then_released(self):
        probe = f"flock -n {self.lock} true && echo free || echo held > {self.marker}"
        done = self.wrap("sh", "-c", probe)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.marker.read_text().strip(), "held")
        again = subprocess.run(["flock", "-n", str(self.lock), "true"])
        self.assertEqual(again.returncode, 0, "the lock was not released")

    def test_the_commands_own_exit_status_comes_back(self):
        self.assertEqual(self.wrap("sh", "-c", "exit 7").returncode, 7)


class Makefile(unittest.TestCase):
    """Fix 2 and fix 4: on-NAS runs ask for the vault password; run-remote never calls flock."""

    def dry(self, *args):
        done = subprocess.run(
            ["make", "-n", "-f", str(MAKEFILE), "-C", str(MAKEFILE.parent), *args],
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_run_on_the_nas_asks_for_the_vault_password(self):
        out = self.dry("run", "TAGS=pihole")
        self.assertIn("flock -n /run/nas-apply/apply.lock", out)
        steps = self.dry("run-steps", "TAGS=pihole")
        self.assertIn("--ask-vault-pass", steps)
        self.assertNotIn("--vault-password-file", steps)
        self.assertNotIn("vault_password.txt", out + steps)

    def test_run_remote_keeps_the_keychain_and_the_ssh_lock_not_a_local_flock(self):
        out = self.dry("run-remote", "TAGS=pihole")
        self.assertIn("misc/vault-pass-keychain.sh", out)
        self.assertIn("misc/with-nas-lock.sh", out)
        self.assertNotIn("flock -n", out)
        self.assertNotIn("--ask-vault-pass", out)
        self.assertNotIn("vault_password.txt", out)
        self.assertNotIn("flock", out)

    def test_the_pre_install_run_can_drop_the_lock(self):
        out = self.dry("run-remote", "TAGS=nas_apply", "LOCKCMD=")
        self.assertNotIn("with-nas-lock.sh", out)
        self.assertNotIn("flock", out)

    def test_no_target_still_names_the_old_default_password_file(self):
        self.assertNotIn("vault_password.txt", MAKEFILE.read_text())


class Modes(unittest.TestCase):
    """Row 5: the account's folders and the lock, as the role lays them out."""

    VARS = {
        "{{ nas_apply_home }}": "/var/lib/nas-apply",
        "{{ nas_apply_run_dir }}": "/run/nas-apply",
        "{{ nas_apply_user }}": "nas-apply",
        "{{ nas_apply_ctl_group }}": "nas-apply-ctl",
    }

    def subst(self, text):
        for name, value in self.VARS.items():
            text = text.replace(name, value)
        return text

    def layout(self):
        defaults = yaml.safe_load(ROLE_DEFAULTS.read_text())
        return [(self.subst(e["path"]), e["mode"]) for e in defaults["nas_apply_layout"]]

    def tmpfiles(self):
        lines = [self.subst(line).split() for line in TMPFILES.read_text().splitlines()
                 if line.strip() and not line.startswith("#")]
        return [(kind, path, mode, user, group) for kind, path, mode, user, group, *_ in lines]

    def test_role_layout_modes(self):
        got = dict(self.layout())
        self.assertEqual(got["/var/lib/nas-apply"], "0750")
        self.assertEqual(got["/var/lib/nas-apply/private"], "0700")
        self.assertEqual(got["/var/lib/nas-apply/control"], "0770")

    def test_run_dir_and_lock_belong_to_the_service_and_the_ctl_group(self):
        got = {path: (kind, mode, user, group) for kind, path, mode, user, group in self.tmpfiles()}
        self.assertEqual(got["/run/nas-apply"], ("d", "0770", "nas-apply", "nas-apply-ctl"))
        self.assertEqual(got["/run/nas-apply/apply.lock"],
                         ("f", "0660", "nas-apply", "nas-apply-ctl"))

    def test_the_service_user_is_in_the_group_that_owns_its_lock(self):
        defaults = yaml.safe_load(ROLE_DEFAULTS.read_text())
        self.assertEqual(defaults["nas_apply_ctl_group"], "nas-apply-ctl")
        tasks = (ROLE / "tasks" / "main.yml").read_text()
        self.assertIn("nas_apply_ctl_group", tasks)

    def test_in_a_container_a_ctl_member_can_pause_and_read_status_but_not_see_private(self):
        docker = shutil.which("docker")
        if not docker:
            self.skipTest("no docker")
        image = "python:3.12-slim"
        have = subprocess.run([docker, "image", "inspect", image], capture_output=True)
        if have.returncode:
            self.skipTest(f"{image} is not present (nothing is pulled by a test)")
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            lines = []
            for path, mode in self.layout():
                lines.append(f"mkdir -p {path}; chown nas-apply:nas-apply-ctl {path}; chmod {mode} {path}")
            for kind, path, mode, user, group in self.tmpfiles():
                lines.append(
                    f"mkdir -p {path}" if kind == "d" else f"touch {path}"
                )
                lines.append(f"chown {user}:{group} {path}; chmod {mode} {path}")
            tmp.chmod(0o755)
            (tmp / "config.ini").write_text(
                "[nas-apply]\nhome = /var/lib/nas-apply\nremote = /nowhere\nbranch = develop\n"
                "allowed_signers = /nowhere\nlock = /run/nas-apply/apply.lock\n"
                "ansible_playbook = /nowhere\ninventory = x\nplaybook = x\nmode = apply\n"
            )
            (tmp / "config.ini").chmod(0o644)
            script = "\n".join([
                "set -u",
                "groupadd nas-apply-ctl",
                "useradd -r -g nas-apply-ctl -s /usr/sbin/nologin -d /var/lib/nas-apply nas-apply",
                "useradd -m -G nas-apply-ctl alice",
                "useradd -m bob",
                *lines,
                "as() { u=$1; shift; runuser -u $u -- \"$@\"; }",
                "as alice touch /var/lib/nas-apply/control/pause && echo PAUSE_OK || echo PAUSE_DENIED",
                f"as nas-apply python3 /runner/{RUNNER.name} run --config /cfg/config.ini 2>&1; echo RUN_RC=$?",
                "as alice cat /var/lib/nas-apply/status.txt && echo STATUS_OK || echo STATUS_DENIED",
                "as alice ls /var/lib/nas-apply/private >/dev/null 2>&1 && echo PRIVATE_SEEN || echo PRIVATE_DENIED",
                "as bob cat /var/lib/nas-apply/status.txt >/dev/null 2>&1 && echo BOB_READ || echo BOB_DENIED",
                "as alice sh -c 'exec 9<>/run/nas-apply/apply.lock' && echo LOCK_OPEN_OK || echo LOCK_OPEN_DENIED",
            ])
            done = subprocess.run(
                [docker, "run", "--rm", "--pull", "never", "--network", "none",
                 "-v", f"{RUNNER.parent}:/runner:ro", "-v", f"{tmp}:/cfg:ro",
                 image, "sh", "-c", script],
                capture_output=True, text=True, timeout=300,
            )
        out = done.stdout
        self.assertIn("PAUSE_OK", out, out + done.stderr)
        self.assertIn("RUN_RC=0", out)
        self.assertIn("paused", out)
        self.assertIn("STATUS_OK", out)
        self.assertIn("PRIVATE_DENIED", out)
        self.assertIn("BOB_DENIED", out)
        self.assertIn("LOCK_OPEN_OK", out)


if __name__ == "__main__":
    unittest.main()
