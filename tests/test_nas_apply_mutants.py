"""Mutation checks for the nas_apply runner (slice S1a): break it on purpose, one named mutant
per rule, and the test that guards the rule must go red.

    python3 -m unittest tests.test_nas_apply_mutants

A control run first: the same tests against an unmodified copy must pass, so a red mutant means
the break was caught, not that the wiring is off. Each mutant is a copy in a temporary directory
(the originals are never touched); tests/test_nas_apply.py reads the copy through NAS_APPLY_*.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ROLE = REPO / "roles" / "nas_apply"
T = "tests.test_nas_apply"

RUNNER = ("NAS_APPLY_RUNNER", ROLE / "files" / "nas-apply")
DEFAULTS = ("NAS_APPLY_ROLE_DEFAULTS", ROLE / "defaults" / "main.yml")
TMPFILES = ("NAS_APPLY_TMPFILES", ROLE / "templates" / "nas-apply.tmpfiles.conf.j2")
WITH_LOCK = ("NAS_APPLY_WITH_LOCK", REPO / "misc" / "with-nas-lock.sh")
MAKEFILE = ("NAS_APPLY_MAKEFILE", REPO / "Makefile")

# name: (file, old text, new text, the tests that must go red)
MUTANTS = {
    "fast-forward-before-hold": (
        RUNNER,
        "        self.hold_check(applied, commit, auto, cleared)\n",
        "        self.record_applied(commit)\n        self.hold_check(applied, commit, auto, cleared)\n",
        [f"{T}.HoldAndOrder.test_group_vars_hold_the_range_on_run_two_and_three"],
    ),
    "no-hold-check": (
        RUNNER, "        if held:\n", "        if False:\n",
        [f"{T}.HoldAndOrder.test_group_vars_hold_the_range_on_run_two_and_three",
         f"{T}.HoldAndOrder.test_auto_apply_yml_and_other_control_files_hold"],
    ),
    "symlinks-allowed-in-auto-roles": (
        RUNNER, "special = any(m in (\"120000\", \"160000\") for m in modes)", "special = False",
        [f"{T}.HoldAndOrder.test_symlink_inside_an_auto_role_holds"],
    ),
    "hold-cleared-ignored-in-the-wrong-place": (
        RUNNER, "\"Hold-cleared: yes\" in message", "True",
        [f"{T}.HoldAndOrder.test_hold_cleared_in_a_commit_message_is_not_a_clearance"],
    ),
    "no-tag-name-check": (
        RUNNER, "        if header.get(\"tag\") != name:\n", "        if False:\n",
        [f"{T}.SignedTag.test_older_signed_tag_aliased_under_a_newer_name_refuses"],
    ),
    "signature-not-verified": (
        RUNNER, "        if checked.returncode:\n", "        if False:\n",
        [f"{T}.SignedTag.test_unsigned_tag_refuses",
         f"{T}.SignedTag.test_tag_signed_by_a_key_not_allowed_refuses"],
    ),
    "off-develop-allowed": (
        RUNNER, "            self.refuse(f\"the tagged commit is not on {branch}\")\n", "            pass\n",
        [f"{T}.SignedTag.test_signed_tag_off_develop_refuses"],
    ),
    "behind-applied-allowed": (
        RUNNER,
        "            self.refuse(\"the newest approved tag is behind what is applied\" if behind.returncode == 0\n"
        "                        else \"the newest approved tag does not follow what is applied\")\n",
        "            pass\n",
        [f"{T}.SignedTag.test_signed_tag_behind_applied_refuses"],
    ),
    "older-valid-tag-skips-a-bad-newer-one": (
        RUNNER, "        return max(out)", "        return min(out)",
        [f"{T}.SignedTag.test_newest_tag_wins_and_an_unsigned_newer_one_is_not_skipped"],
    ),
    "no-latch-check": (
        RUNNER, "        if os.path.lexists(os.path.join(self.state, \"latch\")):\n", "        if False:\n",
        [f"{T}.StopsAndLatch.test_apply_failure_latches_then_clear_lets_the_next_run_go"],
    ),
    "apply-failure-does-not-latch": (
        RUNNER, "{\"commit\": commit, \"phase\": phase, \"role\": role})", "None)",
        [f"{T}.StopsAndLatch.test_apply_failure_latches_then_clear_lets_the_next_run_go"],
    ),
    "second-check-ignored": (
        RUNNER, "        if again.failed() or again.changed:\n", "        if again.failed():\n",
        [f"{T}.StopsAndLatch.test_not_idempotent_result_latches"],
    ),
    "apply-after-failed-check": (
        RUNNER, "        if check.failed():\n", "        if False:\n",
        [f"{T}.StopsAndLatch.test_failed_task_in_check_stops_with_nothing_changed"],
    ),
    "empty-auto-set-runs-everything": (
        RUNNER, "        if not auto:\n", "        if False:\n",
        [f"{T}.HoldAndOrder.test_no_auto_role_runs_nothing_rather_than_everything"],
    ),
    "no-lock": (
        RUNNER, "            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n", "            pass\n",
        [f"{T}.LockAndPause.test_lock_held_by_someone_else_skips_without_running_anything"],
    ),
    "pause-ignored": (
        RUNNER, "        if os.path.lexists(os.path.join(self.control, \"pause\")):\n", "        if False:\n",
        [f"{T}.LockAndPause.test_pause_file_skips_run"],
    ),
    "pause-follows-links": (
        RUNNER, "os.path.lexists(os.path.join(self.control, \"pause\"))", "os.path.exists(os.path.join(self.control, \"pause\"))",
        [f"{T}.LockAndPause.test_pause_is_only_tested_never_followed"],
    ),
    "status-world-readable": (
        RUNNER, "os.O_CREAT | os.O_TRUNC, 0o640)\n        with os.fdopen(fd, \"w\", encoding=\"utf-8\") as f:\n            f.write(line + \"\\n\")\n        os.chmod(tmp, 0o640)",
        "os.O_CREAT | os.O_TRUNC, 0o644)\n        with os.fdopen(fd, \"w\", encoding=\"utf-8\") as f:\n            f.write(line + \"\\n\")\n        os.chmod(tmp, 0o644)",
        [f"{T}.LockAndPause.test_status_file_is_group_readable_not_world_readable"],
    ),
    "home-0700": (
        DEFAULTS, "    mode: \"0750\"\n", "    mode: \"0700\"\n",
        [f"{T}.Modes.test_role_layout_modes",
         f"{T}.Modes.test_in_a_container_a_ctl_member_can_pause_and_read_status_but_not_see_private"],
    ),
    "lock-owned-by-root": (
        TMPFILES, "0660 {{ nas_apply_user }} {{ nas_apply_ctl_group }}", "0660 root root",
        [f"{T}.Modes.test_run_dir_and_lock_belong_to_the_service_and_the_ctl_group"],
    ),
    "wrapper-ignores-busy": (
        WITH_LOCK, "\t\tif [ \"$code\" -eq 75 ]; then\n", "\t\tif false; then\n",
        [f"{T}.RemoteLockWrapper.test_busy_lock_refuses_with_75_and_runs_nothing"],
    ),
    "wrapper-does-not-wait-for-the-lock": (
        WITH_LOCK, "until grep -q '^locked$' \"$dir/out\" 2>/dev/null; do", "until true; do",
        [f"{T}.RemoteLockWrapper.test_busy_lock_refuses_with_75_and_runs_nothing",
         f"{T}.RemoteLockWrapper.test_free_lock_is_held_while_the_command_runs_then_released"],
    ),
    "makefile-keeps-the-password-file": (
        MAKEFILE, "VAULT_ARGS ?= --ask-vault-pass", "VAULT_ARGS ?= --vault-password-file vault_password.txt",
        [f"{T}.Makefile.test_run_on_the_nas_asks_for_the_vault_password",
         f"{T}.Makefile.test_no_target_still_names_the_old_default_password_file"],
    ),
    "run-remote-calls-flock-on-the-laptop": (
        MAKEFILE, "misc/with-nas-lock.sh $(NAS_HOST) $(NAS_LOCK) --)", "flock -n $(NAS_LOCK))",
        [f"{T}.Makefile.test_run_remote_keeps_the_keychain_and_the_ssh_lock_not_a_local_flock"],
    ),
}


def run_tests(env_name, path, names):
    env = {**os.environ, env_name: str(path)}
    return subprocess.run([sys.executable, "-m", "unittest", *names], cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=500)


class Mutants(unittest.TestCase):
    def copy(self, tmp, source):
        target = Path(tmp) / source.name
        shutil.copy2(source, target)
        return target

    def test_control_unmodified_copies_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            for (env_name, source), tests in {
                RUNNER: [f"{T}.PositiveControl.test_signed_auto_only_tag_applies_with_the_right_flags"],
                WITH_LOCK: [f"{T}.RemoteLockWrapper.test_busy_lock_refuses_with_75_and_runs_nothing"],
                MAKEFILE: [f"{T}.Makefile.test_run_on_the_nas_asks_for_the_vault_password"],
            }.items():
                copy = self.copy(tmp, source)
                if env_name == "NAS_APPLY_MAKEFILE":  # the Makefile runs in its own folder
                    copy = source
                done = run_tests(env_name, copy, tests)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_every_mutant_goes_red(self):
        survivors = []
        for name, ((env_name, source), old, new, tests) in MUTANTS.items():
            with self.subTest(mutant=name), tempfile.TemporaryDirectory() as tmp:
                if env_name == "NAS_APPLY_MAKEFILE":
                    # The Makefile is run from its own folder: mutate a sibling copy of the repo's.
                    copy = Path(tmp) / "Makefile"
                    shutil.copy2(source, copy)
                    for extra in ("misc",):
                        shutil.copytree(REPO / extra, Path(tmp) / extra)
                else:
                    copy = self.copy(tmp, source)
                text = copy.read_text()
                self.assertEqual(text.count(old), 1, f"{name}: anchor not found exactly once")
                copy.write_text(text.replace(old, new))
                done = run_tests(env_name, copy, tests)
                if done.returncode == 0:
                    survivors.append(name)
        self.assertEqual(survivors, [], "mutants that no test caught")


if __name__ == "__main__":
    unittest.main()
