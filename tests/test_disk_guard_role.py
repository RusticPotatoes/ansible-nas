"""The disk_guard role: caps build output, prunes old logs and alerts before a disk fills.

    python3 -m unittest discover -s tests -p 'test_*.py'

The script is run for real against folders made in a temporary directory, with a fake `df`
and a fake ntfy server (a file the script's request lands in), so the tests show what it
deletes and when it alerts, not only how the role is wired.
"""

import importlib.machinery
import json
import os
import shlex
import subprocess
import tempfile
import time
import types
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
ROLE = REPO / "roles" / "disk_guard"
SCRIPT = ROLE / "files" / "disk-guard"
CACHEDIR_TAG = "Signature: 8a477f597d28d172789f06886806bc55\n# cargo build output\n"
DAY = 86400


def load(path):
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def make_target(root, name, size_kb, age_days, tag=CACHEDIR_TAG):
    """A cargo target folder `root/name/target` whose files are `age_days` old."""
    target = Path(root) / name / "target"
    (target / "debug").mkdir(parents=True)
    if tag is not None:
        (target / "CACHEDIR.TAG").write_text(tag)
    (target / "debug" / "blob").write_bytes(b"x" * size_kb * 1024)
    when = time.time() - age_days * DAY
    for path in [*target.rglob("*"), target]:
        os.utime(path, (when, when))
    return target


class TheScript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.root = self.dir / "repos"
        self.root.mkdir()
        self.logs = self.dir / "logs"
        self.logs.mkdir()
        self.state = self.dir / "state"
        self.sent = self.dir / "sent"

    def tearDown(self):
        self.tmp.cleanup()

    def run_guard(self, use_percent=50, cwd=None, **env):
        base = {
            "PATH": os.environ["PATH"],
            "DISK_GUARD_ROOTS": str(self.root),
            "DISK_GUARD_TARGET_MAX_AGE_DAYS": "3",
            "DISK_GUARD_TARGET_CAP_MB": "1000",
            "DISK_GUARD_ACTIVE_MINUTES": "30",
            "DISK_GUARD_LOG_DIRS": str(self.logs),
            "DISK_GUARD_LOG_MAX_AGE_DAYS": "30",
            "DISK_GUARD_MOUNTS": "/",
            "DISK_GUARD_ALERT_PERCENT": "80",
            "DISK_GUARD_ALERT_EVERY_HOURS": "6",
            "DISK_GUARD_NTFY_TOPIC": "",
            "DISK_GUARD_STATE": str(self.state),
            # Test hooks: the disk use to report, and a file instead of the ntfy server.
            "DISK_GUARD_FAKE_USE_PERCENT": str(use_percent),
            "DISK_GUARD_FAKE_NTFY_FILE": str(self.sent),
            "HOSTNAME": "testhost",
        }
        base.update(env)
        return subprocess.run(
            ["python3", str(SCRIPT)], env=base, capture_output=True, text=True, check=True,
            cwd=cwd or self.dir,
        )

    def test_old_build_output_is_deleted_and_recent_output_kept(self):
        old = make_target(self.root, "old", 10, age_days=5)
        recent = make_target(self.root, "recent", 10, age_days=1)
        self.run_guard()
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())

    def test_over_the_cap_the_least_recent_go_first_until_under_it(self):
        a = make_target(self.root, "a", 400, age_days=2.5)
        b = make_target(self.root, "b", 400, age_days=2)
        c = make_target(self.root, "c", 400, age_days=1)
        self.run_guard(DISK_GUARD_TARGET_CAP_MB="1")
        self.assertFalse(a.exists())
        self.assertTrue(b.exists() and c.exists())

    def test_a_folder_being_built_now_is_never_deleted(self):
        busy = make_target(self.root, "busy", 10, age_days=10)
        (busy / "debug" / "fresh").write_text("being written")
        self.run_guard(DISK_GUARD_TARGET_CAP_MB="0")
        self.assertTrue(busy.exists())

    def test_only_cargo_folders_are_touched(self):
        untagged = make_target(self.root, "mine", 10, age_days=30, tag=None)
        wrong = make_target(self.root, "other", 10, age_days=30, tag="not cargo\n")
        self.run_guard(DISK_GUARD_TARGET_CAP_MB="0")
        self.assertTrue(untagged.exists())
        self.assertTrue(wrong.exists())

    def test_nothing_outside_the_roots_is_touched(self):
        outside = self.dir / "elsewhere"
        outside.mkdir()
        far = make_target(outside, "far", 10, age_days=30)
        self.run_guard(DISK_GUARD_TARGET_CAP_MB="0")
        self.assertTrue(far.exists())

    def test_build_output_moved_to_a_cargo_folder_is_capped_too(self):
        # Today's NAS layout (9 Dec 2026): cargo writes to /mnt/scratch/cargo/<worktree name>
        # (CARGO_TARGET_DIR), so the folder is not named `target` and sits outside the roots;
        # the worktree only holds a `target` link to it.
        cargo = self.dir / "scratch" / "cargo"
        old = make_target(cargo, "ignored", 10, age_days=5)
        old_moved = old.parent.parent / "t3-old-worktree"
        old.rename(old_moved)
        old.parent.rmdir()
        recent = make_target(cargo, "ignored2", 10, age_days=1)
        recent_moved = recent.parent.parent / "t3-recent-worktree"
        recent.rename(recent_moved)
        recent.parent.rmdir()
        (self.root / "t3-old-worktree").mkdir()
        (self.root / "t3-old-worktree" / "target").symlink_to(old_moved)
        self.run_guard(DISK_GUARD_CARGO_DIRS=str(cargo))
        self.assertFalse(old_moved.exists(), "old build output on scratch was kept")
        self.assertTrue(recent_moved.exists())

    def test_a_cargo_folder_child_without_the_cargo_tag_is_not_touched(self):
        cargo = self.dir / "scratch" / "cargo"
        stray = cargo / "notes"
        stray.mkdir(parents=True)
        (stray / "file").write_text("x")
        when = time.time() - 30 * DAY
        os.utime(stray / "file", (when, when))
        self.run_guard(DISK_GUARD_CARGO_DIRS=str(cargo), DISK_GUARD_TARGET_CAP_MB="0")
        self.assertTrue(stray.exists())

    def test_a_cargo_folder_child_cargo_made_without_its_tag_is_capped_too(self):
        # A wrapper that creates CARGO_TARGET_DIR before cargo runs gets no CACHEDIR.TAG
        # (cargo writes it only when it creates the folder itself); cargo's own
        # .rustc_info.json still marks the folder as its build output.
        cargo = self.dir / "scratch" / "cargo"
        old = make_target(cargo, "ignored", 10, age_days=5, tag=None)
        (old / ".rustc_info.json").write_text("{}")
        when = time.time() - 5 * DAY
        os.utime(old / ".rustc_info.json", (when, when))
        os.utime(old, (when, when))
        moved = cargo / "t3-untagged-worktree"
        old.rename(moved)
        old.parent.rmdir()
        self.run_guard(DISK_GUARD_CARGO_DIRS=str(cargo))
        self.assertFalse(moved.exists(), "untagged cargo output on scratch was kept")

    def make_aged(self, path, hours, folder=True):
        """A folder (with a file inside) or a file whose every entry is `hours` old."""
        if folder:
            (path / "sub").mkdir(parents=True)
            (path / "sub" / "out.bin").write_bytes(b"x" * 1024)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x")
        when = self.fake_now - hours * 3600
        for entry in [*path.rglob("*"), path] if folder else [path]:
            os.utime(entry, (when, when))
        return path

    # Change times cannot be set, so the guard is run a long time "in the future" and
    # make_aged dates entries relative to that: real change times then look old.
    fake_now = time.time() + 1000 * 3600

    def run_stale(self, **env):
        builds = self.dir / "scratch" / "builds"
        tmp = self.dir / "scratch" / "tmp"
        builds.mkdir(parents=True, exist_ok=True)
        tmp.mkdir(parents=True, exist_ok=True)
        env.setdefault("DISK_GUARD_STALE_DIRS", f"{builds}:24 {tmp}:6")
        env.setdefault("DISK_GUARD_FAKE_NOW", str(self.fake_now))
        return self.run_guard(**env).stdout

    def test_an_idle_build_folder_is_deleted_with_a_line_naming_it(self):
        idle = self.make_aged(self.dir / "scratch" / "builds" / "idle", hours=30)
        out = self.run_stale()
        self.assertFalse(idle.exists())
        self.assertIn(f"deleted {idle}", out)

    def test_a_recent_build_folder_is_kept(self):
        recent = self.make_aged(self.dir / "scratch" / "builds" / "recent", hours=2)
        old_dir_new_file = self.make_aged(self.dir / "scratch" / "builds" / "mixed", hours=30)
        (old_dir_new_file / "sub" / "fresh").write_text("written now")
        os.utime(old_dir_new_file / "sub" / "fresh", (self.fake_now, self.fake_now))
        self.run_stale()
        self.assertTrue(recent.exists())
        self.assertTrue(old_dir_new_file.exists(), "newest file decides, not the folder's own time")

    def test_a_build_folder_with_an_open_file_is_kept(self):
        busy = self.make_aged(self.dir / "scratch" / "builds" / "busy", hours=30)
        with open(busy / "sub" / "out.bin", "rb"):
            out = self.run_stale()
        self.assertTrue(busy.exists())
        self.assertIn(f"kept {busy}", out)

    def test_a_build_folder_a_process_works_in_is_kept(self):
        busy = self.make_aged(self.dir / "scratch" / "builds" / "cwd", hours=30)
        proc = subprocess.Popen(["sleep", "30"], cwd=busy / "sub")
        try:
            out = self.run_stale()
        finally:
            proc.kill()
            proc.wait()
        self.assertTrue(busy.exists())
        self.assertIn(f"kept {busy}", out)

    def test_a_folder_in_use_through_a_symlinked_stale_path_is_kept(self):
        real = self.dir / "real-builds"
        busy = self.make_aged(real / "busy", hours=30)
        link = self.dir / "linked-builds"
        link.symlink_to(real)
        with open(busy / "sub" / "out.bin", "rb"):
            self.run_stale(DISK_GUARD_STALE_DIRS=f"{link}:24")
        self.assertTrue(busy.exists())

    def test_a_nested_git_checkout_is_never_deleted(self):
        job = self.make_aged(self.dir / "scratch" / "builds" / "job", hours=300)
        (job / "sub" / ".git").mkdir()
        when = self.fake_now - 300 * 3600
        for entry in [job / "sub" / ".git", job / "sub", job]:
            os.utime(entry, (when, when))
        self.run_stale()
        self.assertTrue(job.exists())

    def test_old_files_copied_in_just_now_count_as_new(self):
        # cp -a / rsync -a / tar x keep old modification times; the change time is now.
        copied = self.make_aged(self.dir / "scratch" / "builds" / "copied", hours=0)
        when = time.time() - 300 * 3600
        for entry in [*copied.rglob("*"), copied]:
            os.utime(entry, (when, when))  # old times, as a copy keeps them; change time is now
        self.run_stale(DISK_GUARD_FAKE_NOW=str(time.time() + 3600))
        self.assertTrue(copied.exists())

    def test_bad_stale_settings_are_skipped_and_the_alert_still_runs(self):
        empty = self.dir / "cwd"
        empty.mkdir()
        for bad in ["/x", "/x:abc", "/x:nan", "relative:24", ":24", "/x:0"]:
            out = self.run_guard(use_percent=95, DISK_GUARD_STALE_DIRS=bad, cwd=empty).stdout
            self.assertIn("95%", out, bad)
            self.assertIn("skipped", out, bad)

    def test_an_unreadable_stale_folder_does_not_stop_the_run(self):
        if os.geteuid() == 0:
            self.skipTest("root reads every folder")
        locked = self.dir / "locked-builds"
        locked.mkdir()
        idle = self.make_aged(self.dir / "scratch" / "builds" / "idle", hours=30)
        locked.chmod(0)
        try:
            out = self.run_stale(
                use_percent=95,
                DISK_GUARD_STALE_DIRS=f"{locked}:24 {self.dir / 'scratch' / 'builds'}:24")
        finally:
            locked.chmod(0o755)
        self.assertIn("95%", out)
        self.assertFalse(idle.exists(), "one unreadable folder stopped the others")

    def test_dry_run_only_lists(self):
        idle = self.make_aged(self.dir / "scratch" / "builds" / "idle", hours=30)
        out = self.run_stale(DISK_GUARD_DRY_RUN="1")
        self.assertTrue(idle.exists())
        self.assertIn(f"would delete {idle}", out)

    def test_temp_entries_have_their_own_shorter_age(self):
        tmp = self.dir / "scratch" / "tmp"
        old_dir = self.make_aged(tmp / "tmpold", hours=8)
        old_file = self.make_aged(tmp / "tmpfile", hours=8, folder=False)
        new_dir = self.make_aged(tmp / "tmpnew", hours=2)
        build = self.make_aged(self.dir / "scratch" / "builds" / "b", hours=8)
        self.run_stale()
        self.assertFalse(old_dir.exists())
        self.assertFalse(old_file.exists())
        self.assertTrue(new_dir.exists())
        self.assertTrue(build.exists(), "a build folder went at the temp age")

    def test_a_folder_it_cannot_fully_read_is_kept(self):
        if os.geteuid() == 0:
            self.skipTest("root reads every folder")
        locked = self.make_aged(self.dir / "scratch" / "builds" / "locked", hours=30)
        (locked / "sub").chmod(0)
        try:
            out = self.run_stale(DISK_GUARD_DRY_RUN="1")
            self.assertNotIn("would delete", out, "an unread folder was judged idle")
            self.assertIn(f"kept {locked}", out)
            self.run_stale()
            self.assertTrue(locked.exists())
        finally:
            (locked / "sub").chmod(0o755)

    def test_git_checkouts_and_underscore_folders_are_never_deleted(self):
        builds = self.dir / "scratch" / "builds"
        checkout = self.make_aged(builds / "worktree", hours=300)
        (checkout / ".git").write_text("gitdir: elsewhere\n")
        kept = self.make_aged(builds / "_kept-receipts", hours=300)
        when = self.fake_now - 300 * 3600
        for entry in [checkout / ".git", checkout]:
            os.utime(entry, (when, when))
        self.run_stale()
        self.assertTrue(checkout.exists())
        self.assertTrue(kept.exists())

    def test_a_stale_folder_that_does_not_exist_is_skipped(self):
        result = self.run_guard(DISK_GUARD_STALE_DIRS=f"{self.dir / 'absent'}:24")
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("deleted", result.stdout)
        self.assertIn("/ 50% used", result.stdout)

    def test_a_mount_that_is_not_mounted_is_skipped_not_fatal(self):
        out = self.run_guard(DISK_GUARD_MOUNTS="/ " + str(self.dir / "not-mounted"),
                             DISK_GUARD_FAKE_USE_PERCENT="").stdout
        self.assertIn("not mounted", out)

    def test_old_logs_are_deleted_and_new_ones_kept(self):
        old, new = self.logs / "old.log", self.logs / "new.log"
        old.write_text("a")
        new.write_text("b")
        when = time.time() - 40 * DAY
        os.utime(old, (when, when))
        self.run_guard()
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())

    def test_no_alert_below_the_threshold(self):
        self.run_guard(use_percent=79, DISK_GUARD_NTFY_TOPIC="topic")
        self.assertFalse(self.sent.exists())

    def test_an_alert_names_the_host_mount_and_use_once_per_interval(self):
        self.run_guard(use_percent=95, DISK_GUARD_NTFY_TOPIC="topic")
        message = self.sent.read_text()
        self.assertIn("testhost", message)
        self.assertIn("/", message)
        self.assertIn("95%", message)
        self.sent.unlink()
        self.run_guard(use_percent=95, DISK_GUARD_NTFY_TOPIC="topic")
        self.assertFalse(self.sent.exists(), "a second alert within the interval")

    def test_without_a_topic_it_still_reports_in_its_output(self):
        out = self.run_guard(use_percent=95).stdout
        self.assertIn("95%", out)
        self.assertFalse(self.sent.exists())

    # The announcer: a spoken line beside the ntfy alert (the ntfy topic may be unset). The tests
    # use a fake announcer that records its arguments; the real one is never called.
    def fake_announcer(self, exit_code=0, sleep=0):
        log = self.dir / "announced.jsonl"
        script = self.dir / "fake-announce"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys, time\n"
            f"open({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
            f"time.sleep({sleep})\n"
            f"sys.exit({exit_code})\n")
        script.chmod(0o755)
        return script

    def announced(self):
        log = self.dir / "announced.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    def test_an_alert_over_the_threshold_is_spoken_once_through_the_announcer(self):
        fake = self.fake_announcer()
        self.run_guard(use_percent=85, DISK_GUARD_ANNOUNCE_COMMAND=str(fake))
        calls = self.announced()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "Disk alert: the root disk is at 85 percent.")
        self.assertIn("--source", calls[0])

    def test_a_named_mount_is_spoken_by_its_last_folder_name_not_its_path(self):
        fake = self.fake_announcer()
        self.run_guard(use_percent=91, DISK_GUARD_ANNOUNCE_COMMAND=str(fake),
                       DISK_GUARD_MOUNTS="/proc")
        self.assertEqual(self.announced()[0][0], "Disk alert: the proc disk is at 91 percent.")

    def test_a_second_alert_for_the_same_mount_within_the_interval_is_not_spoken(self):
        fake = self.fake_announcer()
        self.run_guard(use_percent=85, DISK_GUARD_ANNOUNCE_COMMAND=str(fake))
        self.run_guard(use_percent=90, DISK_GUARD_ANNOUNCE_COMMAND=str(fake))
        self.assertEqual(len(self.announced()), 1)

    def test_the_alert_is_spoken_again_once_the_interval_has_passed(self):
        fake = self.fake_announcer()
        self.run_guard(use_percent=85, DISK_GUARD_ANNOUNCE_COMMAND=str(fake))
        stamp = next(self.state.glob("announced-*"))
        old = time.time() - 7 * 3600
        os.utime(stamp, (old, old))
        self.run_guard(use_percent=85, DISK_GUARD_ANNOUNCE_COMMAND=str(fake))
        self.assertEqual(len(self.announced()), 2)

    def test_each_mount_has_its_own_interval(self):
        fake = self.fake_announcer()
        self.run_guard(use_percent=85, DISK_GUARD_ANNOUNCE_COMMAND=str(fake),
                       DISK_GUARD_MOUNTS="/")
        self.run_guard(use_percent=85, DISK_GUARD_ANNOUNCE_COMMAND=str(fake),
                       DISK_GUARD_MOUNTS="/ /proc")
        spoken = [c[0] for c in self.announced()]
        self.assertEqual(len(spoken), 2, spoken)
        self.assertIn("Disk alert: the proc disk is at 85 percent.", spoken)

    def test_mounts_whose_names_look_alike_do_not_share_an_interval(self):
        # "/" and "/root", "/mnt/a-b" and "/mnt/a/b" would collide on a name made only of slashes
        # turned into dashes; the stamp names must differ. The script is loaded as a module so the
        # mount list need not hold real mounts.
        loader = importlib.machinery.SourceFileLoader("disk_guard_under_test", str(SCRIPT))
        module = types.ModuleType(loader.name)
        loader.exec_module(module)
        fake = self.fake_announcer()
        os.environ.update({"DISK_GUARD_ANNOUNCE_COMMAND": str(fake), "DISK_GUARD_STATE": str(self.state),
                           "DISK_GUARD_ALERT_EVERY_HOURS": "6"})
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in (
            "DISK_GUARD_ANNOUNCE_COMMAND", "DISK_GUARD_STATE", "DISK_GUARD_ALERT_EVERY_HOURS")])
        for mount in ("/", "/root", "/mnt/a-b", "/mnt/a/b"):
            module.say_alert(mount, 90, [])
        self.assertEqual(len(self.announced()), 4)
        module.say_alert("/mnt/a/b", 90, [])
        self.assertEqual(len(self.announced()), 4, "the same mount twice within the interval")

    def test_say_does_not_claim_a_line_was_spoken_when_no_announcer_is_set(self):
        result = subprocess.run(
            ["python3", str(SCRIPT), "--say", "Backup alert."],
            env={"PATH": os.environ["PATH"]}, capture_output=True, text=True, cwd=self.dir)
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("spoken", result.stdout.replace("nothing spoken", ""))
        self.assertIn("nothing spoken", result.stdout)

    def test_the_spoken_line_has_no_path_because_the_announcer_turns_paths_into_a_file(self):
        # The announcer's safety filter replaces a path with "a file", which says nothing.
        loader = importlib.machinery.SourceFileLoader("disk_guard_spoken_name", str(SCRIPT))
        module = types.ModuleType(loader.name)
        loader.exec_module(module)
        for mount, said in (("/", "the root disk"), ("/mnt/scratch", "the scratch disk"),
                            ("/mnt/big_data-2/", "the big data 2 disk"), ("/srv", "the srv disk")):
            self.assertEqual(module.spoken_name(mount), said)

    def test_nothing_is_spoken_below_the_threshold(self):
        fake = self.fake_announcer()
        self.run_guard(use_percent=79, DISK_GUARD_ANNOUNCE_COMMAND=str(fake))
        self.assertEqual(self.announced(), [])

    def test_nothing_is_spoken_when_no_announcer_is_set(self):
        out = self.run_guard(use_percent=95).stdout
        self.assertIn("95%", out)
        self.assertFalse((self.dir / "announced.jsonl").exists())

    def test_a_missing_announcer_never_breaks_the_run(self):
        result = self.run_guard(use_percent=95, DISK_GUARD_ANNOUNCE_COMMAND=str(self.dir / "nope"))
        self.assertEqual(result.returncode, 0)
        self.assertIn("speech failed", result.stdout)
        self.assertIn("95%", result.stdout)

    def test_a_failing_announcer_never_breaks_the_run_and_is_tried_again_next_time(self):
        failing = self.fake_announcer(exit_code=1)
        result = self.run_guard(use_percent=95, DISK_GUARD_ANNOUNCE_COMMAND=str(failing))
        self.assertEqual(result.returncode, 0)
        self.assertIn("speech failed", result.stdout)
        working = self.fake_announcer()
        self.run_guard(use_percent=95, DISK_GUARD_ANNOUNCE_COMMAND=str(working))
        self.assertEqual(len(self.announced()), 2, "a line that was not spoken must not use the interval")

    def test_a_hung_announcer_is_given_up_on(self):
        hung = self.fake_announcer(sleep=30)
        started = time.time()
        result = self.run_guard(use_percent=95, DISK_GUARD_ANNOUNCE_COMMAND=str(hung),
                                DISK_GUARD_ANNOUNCE_TIMEOUT_SECONDS="1")
        self.assertLess(time.time() - started, 15)
        self.assertEqual(result.returncode, 0)
        self.assertIn("speech failed", result.stdout)

    def test_the_announce_command_is_run_without_a_shell(self):
        # A path with shell syntax in it is run as one file name, never interpreted.
        fake = self.fake_announcer()
        odd = self.dir / "odd;touch injected"
        fake.rename(odd)
        self.run_guard(use_percent=95, DISK_GUARD_ANNOUNCE_COMMAND=shlex.quote(str(odd)))
        self.assertEqual(len(self.announced()), 1)
        self.assertFalse((self.dir / "injected").exists())

    def test_say_speaks_a_line_for_the_backup_alert_unit(self):
        fake = self.fake_announcer()
        result = subprocess.run(
            ["python3", str(SCRIPT), "--say", "Backup alert: the NAS RAID backup failed."],
            env={"PATH": os.environ["PATH"], "DISK_GUARD_ANNOUNCE_COMMAND": str(fake)},
            capture_output=True, text=True, cwd=self.dir)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.announced()[0][0], "Backup alert: the NAS RAID backup failed.")

    def test_say_never_fails_when_the_announcer_is_missing_or_unset(self):
        for command in ("", str(self.dir / "nope")):
            result = subprocess.run(
                ["python3", str(SCRIPT), "--say", "Backup alert."],
                env={"PATH": os.environ["PATH"], "DISK_GUARD_ANNOUNCE_COMMAND": command},
                capture_output=True, text=True, cwd=self.dir)
            self.assertEqual(result.returncode, 0, command)

    # Remote hosts: a read-only `df -P /` over ssh, spoken through the same announcer path. The tests
    # use a fake ssh that records its arguments and prints a df table; example values only.
    def fake_ssh(self, use_percent=85, exit_code=0, sleep=0, output=None):
        log = self.dir / "ssh.jsonl"
        script = self.dir / "fake-ssh"
        table = output if output is not None else (
            "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
            f"/dev/sda2 1000 {use_percent * 10} {1000 - use_percent * 10} {use_percent}% /\n")
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys, time\n"
            f"open({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
            f"time.sleep({sleep})\n"
            f"sys.stdout.write({table!r})\n"
            f"sys.exit({exit_code})\n")
        script.chmod(0o755)
        return script

    def ssh_calls(self):
        log = self.dir / "ssh.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    def run_remote(self, percent=85, hosts="Example=jane@192.168.1.10", ssh=None, local_percent=50, **env):
        announcer = env.pop("announcer", None) or self.fake_announcer()
        return self.run_guard(
            use_percent=local_percent, DISK_GUARD_REMOTE_HOSTS=hosts,
            DISK_GUARD_SSH_COMMAND=str(ssh or self.fake_ssh(percent)),
            DISK_GUARD_ANNOUNCE_COMMAND=str(announcer), **env)

    def test_a_remote_root_disk_over_the_threshold_is_spoken_with_its_label(self):
        result = self.run_remote(85)
        self.assertEqual([c[0] for c in self.announced()], ["Disk alert: the Example root disk is at 85 percent."])
        self.assertIn("Example", result.stdout)
        self.assertIn("WARNING", result.stdout)

    def test_the_remote_check_is_a_read_only_df_of_root_over_batch_mode_ssh(self):
        self.run_remote(50)
        argv = self.ssh_calls()[0]
        self.assertIn("BatchMode=yes", argv)
        self.assertTrue(any(a.startswith("ConnectTimeout=") for a in argv), argv)
        self.assertEqual(argv[-3:], ["--", "jane@192.168.1.10", "df -P /"])

    def test_neither_the_spoken_line_nor_the_journal_names_the_address_or_user(self):
        result = self.run_remote(90)
        self.assertNotIn("192.168.1.10", self.announced()[0][0] + result.stdout)
        self.assertNotIn("jane", self.announced()[0][0] + result.stdout)

    def test_a_remote_disk_under_the_threshold_says_nothing(self):
        result = self.run_remote(79)
        self.assertEqual(self.announced(), [])
        self.assertIn("Example root 79% used", result.stdout)

    def test_a_second_remote_alert_within_the_interval_is_not_spoken(self):
        self.run_remote(85)
        self.run_remote(90)
        self.assertEqual(len(self.announced()), 1)

    def test_the_remote_alert_is_spoken_again_once_the_interval_has_passed(self):
        self.run_remote(85)
        old = time.time() - 7 * 3600
        for stamp in self.state.glob("announced-*"):
            os.utime(stamp, (old, old))
        self.run_remote(85)
        self.assertEqual(len(self.announced()), 2)

    def test_a_remote_and_the_local_root_have_their_own_intervals(self):
        self.run_remote(85, local_percent=85)
        spoken = sorted(c[0] for c in self.announced())
        self.assertEqual(spoken, ["Disk alert: the Example root disk is at 85 percent.",
                                  "Disk alert: the root disk is at 85 percent."])

    def test_two_remote_hosts_have_their_own_intervals(self):
        self.run_remote(85, hosts="Example=jane@192.168.1.10 Backup=jane@example.com")
        self.assertEqual(len(self.announced()), 2)
        self.run_remote(85, hosts="Example=jane@192.168.1.10 Backup=jane@example.com")
        self.assertEqual(len(self.announced()), 2)

    def test_an_unreachable_host_is_one_journal_line_and_never_fatal_or_spoken(self):
        result = self.run_remote(ssh=self.fake_ssh(exit_code=255, output=""), local_percent=85)
        self.assertEqual(result.returncode, 0)
        self.assertIn("could not check the Example disk", result.stdout)
        self.assertEqual(result.stdout.count("could not check"), 1)
        self.assertNotIn("192.168.1.10", result.stdout)
        # Only the local root line was spoken; nothing about the unreachable host.
        self.assertEqual([c[0] for c in self.announced()], ["Disk alert: the root disk is at 85 percent."])

    def test_a_table_from_a_failed_ssh_is_not_trusted(self):
        result = self.run_remote(ssh=self.fake_ssh(use_percent=95, exit_code=255))
        self.assertIn("could not check the Example disk", result.stdout)
        self.assertEqual(self.announced(), [])

    def test_a_missing_ssh_program_is_never_fatal(self):
        result = self.run_remote(ssh=self.dir / "no-such-ssh")
        self.assertEqual(result.returncode, 0)
        self.assertIn("could not check the Example disk", result.stdout)

    def test_a_hung_ssh_is_given_up_on(self):
        started = time.time()
        result = self.run_remote(ssh=self.fake_ssh(sleep=30), DISK_GUARD_REMOTE_TIMEOUT_SECONDS="1")
        self.assertLess(time.time() - started, 15)
        self.assertEqual(result.returncode, 0)
        self.assertIn("could not check the Example disk", result.stdout)
        self.assertNotIn("192.168.1.10", result.stdout)

    def test_output_that_is_not_a_df_table_is_not_fatal_and_not_spoken(self):
        result = self.run_remote(ssh=self.fake_ssh(output="Welcome!\nnothing here\n"))
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("192.168.1.10", result.stdout)
        self.assertIn("could not check the Example disk", result.stdout)
        self.assertEqual(self.announced(), [])

    def test_a_failed_remote_check_does_not_stop_the_other_remote_or_the_local_disk(self):
        result = self.run_remote(85, hosts="Bad=jane@example.net Example=jane@192.168.1.10",
                                 ssh=self._ssh_failing_for("example.net"), local_percent=85)
        self.assertEqual(result.returncode, 0)
        self.assertIn("could not check the Bad disk", result.stdout)
        self.assertEqual(sorted(c[0] for c in self.announced()),
                         ["Disk alert: the Example root disk is at 85 percent.",
                          "Disk alert: the root disk is at 85 percent."])

    def _ssh_failing_for(self, address):
        script = self.dir / "fake-ssh-picky"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            f"if {address!r} in sys.argv[-2]:\n    sys.exit(255)\n"
            "print('Filesystem 1024-blocks Used Available Capacity Mounted on')\n"
            "print('/dev/sda2 1000 850 150 85% /')\n")
        script.chmod(0o755)
        return script

    def test_no_remote_hosts_means_no_ssh_at_all(self):
        self.run_guard(use_percent=85, DISK_GUARD_SSH_COMMAND=str(self.fake_ssh()))
        self.assertEqual(self.ssh_calls(), [])

    def test_a_malformed_entry_is_skipped_and_reported_and_never_run(self):
        result = self.run_remote(85, hosts="noequals =jane@192.168.1.10 Evil=-oProxyCommand=x Example=")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.ssh_calls(), [])
        self.assertEqual(result.stdout.count("remote host entry ignored"), 4)

    def test_the_remote_label_is_spoken_as_plain_words(self):
        self.run_remote(85, hosts="Build-box_2=jane@192.168.1.10")
        self.assertEqual(self.announced()[0][0], "Disk alert: the Build box 2 root disk is at 85 percent.")

    def test_a_failing_announcer_does_not_use_up_the_remote_interval(self):
        self.run_remote(85, announcer=self.fake_announcer(exit_code=1))
        self.run_remote(85)
        self.assertEqual(len(self.announced()), 2)

    def test_the_remote_check_never_changes_the_remote(self):
        # The only command ever sent is the fixed read-only one, whatever the config says.
        self.run_remote(50, hosts="Example=jane@192.168.1.10;touch-x")
        self.assertEqual(self.ssh_calls()[0][-1], "df -P /")


class TheRole(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.defaults = load(ROLE / "defaults" / "main.yml")
        cls.tasks = load(ROLE / "tasks" / "main.yml")
        cls.play = load(REPO / "t3.yml")[0]

    def test_every_variable_is_named_for_the_role(self):
        for name in self.defaults:
            self.assertTrue(name.startswith("disk_guard_"), name)

    def test_the_t3_play_runs_it(self):
        roles = [r["role"] for r in self.play["roles"]]
        self.assertIn("disk_guard", roles)

    def test_only_growing_the_root_volume_needs_root(self):
        names = [t["name"] for t in self.tasks if t.get("become")]
        self.assertEqual(names, ["Grow the root volume into the volume group's free space"])

    def test_the_root_volume_is_never_shrunk(self):
        grow = [t for t in self.tasks if "community.general.lvol" in t][0]
        self.assertFalse(grow["community.general.lvol"]["shrink"])
        self.assertTrue(grow["community.general.lvol"]["resizefs"])

    def test_the_scratch_ssd_build_output_is_watched(self):
        self.assertIn("/mnt/scratch/cargo", self.defaults["disk_guard_cargo_dirs"])
        self.assertIn("/mnt/scratch", self.defaults["disk_guard_mounts"])
        template = (ROLE / "templates" / "disk-guard.env.j2").read_text()
        self.assertIn("DISK_GUARD_CARGO_DIRS=", template)

    def test_stale_scratch_builds_and_temp_files_are_cleaned(self):
        stale = {d["path"]: d["max_age_hours"] for d in self.defaults["disk_guard_stale_dirs"]}
        self.assertEqual(stale, {"/mnt/scratch/builds": 24, "/mnt/scratch/tmp": 6})
        template = (ROLE / "templates" / "disk-guard.env.j2").read_text()
        self.assertIn("DISK_GUARD_STALE_DIRS=", template)

    def test_the_ntfy_topic_comes_from_the_environment_not_a_file(self):
        self.assertIn("lookup('env'", self.defaults["disk_guard_ntfy_topic"])

    def test_the_announcer_command_comes_from_the_environment_not_a_file(self):
        self.assertIn("lookup('env'", self.defaults["disk_guard_announce_command"])
        template = (ROLE / "templates" / "disk-guard.env.j2").read_text()
        self.assertIn("DISK_GUARD_ANNOUNCE_COMMAND=", template)

    def test_a_failed_or_changed_timer_is_restarted_not_only_reloaded(self):
        tasks = [t for b in self.tasks if "block" in b for t in b["block"]]
        repair = [t for t in tasks if t.get("name") == "Restart the timer when it has failed or stopped"]
        self.assertEqual(len(repair), 1)
        self.assertEqual(repair[0]["ansible.builtin.systemd_service"]["state"], "restarted")
        self.assertIn("ActiveState", repair[0]["when"])
        write = [t for t in tasks if t.get("name") == "Write its service and timer"][0]
        handlers = load(ROLE / "handlers" / "main.yml")
        self.assertEqual(write["notify"], handlers[0]["name"])
        self.assertEqual(handlers[0]["ansible.builtin.systemd_service"]["state"], "restarted")
        self.assertEqual(handlers[0]["ansible.builtin.systemd_service"]["name"], "disk-guard.timer")

    def test_remote_hosts_come_from_the_environment_not_a_file(self):
        self.assertEqual(self.defaults["disk_guard_remote_hosts"].count("lookup('env'"), 1)
        template = (ROLE / "templates" / "disk-guard.env.j2").read_text()
        self.assertIn("DISK_GUARD_REMOTE_HOSTS=", template)

    def test_nothing_in_the_role_or_its_docs_names_a_real_host_address_user_or_key(self):
        import re
        pattern = re.compile(
            r"(?:\b(?:192\.168|10\.\d+|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.\d+|id_" + "ed25519|id_" + "rsa"
            + r"|\.home" + r"\.arpa|\.ts" + r"\.net)")
        files = [*ROLE.rglob("*"), REPO / "website/docs/applications/development-tools/disk-guard.md"]
        for path in files:
            if path.is_file():
                for line in path.read_text(errors="ignore").splitlines():
                    self.assertIsNone(pattern.search(line), f"{path.name}: {line}")


if __name__ == "__main__":
    unittest.main()
