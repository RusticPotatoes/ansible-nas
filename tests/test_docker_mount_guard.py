"""Docker never starts on an unmounted data disk; the host takes `iommu=pt` at its next boot.

    python3 -m unittest discover -s tests -p 'test_*.py'

On 20 Dec 2026 a PCIe SATA card dropped every drive on it after IOMMU page faults. The disk holding
Docker's data-root had no `nofail` in /etc/fstab, so the next failure could also have held up boot;
`nofail` alone would let Docker start on an empty folder on the root disk and write there. So the
`ansible-nas-docker` role adds `nofail` and `RequiresMountsFor=<data-root>` as one pair
(`docker_data_mount_guard`), and `ansible-nas-general` writes `iommu=pt` as a GRUB drop-in.

The fstab and drop-in tasks are run for real by ansible-playbook against files in a temporary
directory (skipped when ansible-playbook is not installed); the GRUB task, which writes under
/etc, is checked by rendering its content. Nothing here touches the machine running the tests.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import jinja2
import yaml

REPO = Path(__file__).resolve().parent.parent
DOCKER = REPO / "roles" / "ansible-nas-docker"
GENERAL = REPO / "roles" / "ansible-nas-general"
ANSIBLE = shutil.which("ansible-playbook")

FSTAB = """\
# <file system> <mount point> <type> <options> <dump> <pass>
UUID=00000000-0000-0000-0000-000000000001 / ext4 defaults 0 1
# /mnt/docker was moved here on purpose
UUID=00000000-0000-0000-0000-000000000002 /mnt/docker ext4 defaults 0 2
UUID=00000000-0000-0000-0000-000000000003 /mnt/media btrfs defaults,noatime 0 0
"""


def load(path):
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def tasks_of(role, name="main.yml"):
    return load(role / "tasks" / name)


@unittest.skipUnless(ANSIBLE, "ansible-playbook is not installed")
class MountGuardRuns(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.fstab = self.dir / "fstab"
        self.dropin = self.dir / "docker.service.d" / "ansible-nas-mount.conf"
        self.dropin.parent.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def run_guard(self, fstab_text=FSTAB, **extra):
        """Run mount_guard.yml for real (not the daemon reload) and return the recap's counts."""
        self.fstab.write_text(fstab_text)
        play = [{
            "hosts": "localhost",
            "connection": "local",
            "gather_facts": False,
            "vars": {
                "docker_home": "/mnt/docker",
                "docker_image_directory": "/mnt/docker/docker-data/",
                "docker_daemon_json": {"data-root": "{{ docker_image_directory }}"},
                "docker_data_mount_points": ["{{ docker_home }}"],
                "docker_data_mount_options": ["nofail", "x-systemd.device-timeout=30s"],
                "docker_data_mount_fstab": str(self.fstab),
                "docker_data_mount_dropin": str(self.dropin),
                **extra,
            },
            "tasks": [{"ansible.builtin.include_tasks": str(DOCKER / "tasks" / "mount_guard.yml")}],
        }]
        playbook = self.dir / "play.yml"
        playbook.write_text(yaml.safe_dump(play))
        env = {**os.environ, "ANSIBLE_LOCALHOST_WARNING": "False",
               "ANSIBLE_INVENTORY_UNPARSED_WARNING": "False",
               "ANSIBLE_HOME": str(self.dir / "home")}
        done = subprocess.run(
            [ANSIBLE, "-i", "localhost,", "--skip-tags", "docker_data_mount_guard_reload", str(playbook)],
            cwd=self.dir, env=env, capture_output=True, text=True, check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        recap = re.search(r"^localhost\s*:(.*)$", done.stdout, re.MULTILINE).group(1)
        return {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", recap)}

    def test_the_data_mount_gains_nofail_and_a_timeout_and_nothing_else_changes(self):
        stats = self.run_guard()
        self.assertGreater(stats["changed"], 0)
        lines = self.fstab.read_text().splitlines()
        self.assertEqual(lines[3], "UUID=00000000-0000-0000-0000-000000000002 /mnt/docker ext4 "
                                   "defaults,nofail,x-systemd.device-timeout=30s 0 2")
        self.assertEqual([lines[0], lines[1], lines[2], lines[4]],
                         [FSTAB.splitlines()[0], FSTAB.splitlines()[1], FSTAB.splitlines()[2], FSTAB.splitlines()[4]])

    def test_a_second_run_changes_nothing(self):
        self.run_guard()
        first = self.fstab.read_text()
        again = self.run_guard(fstab_text=first)
        self.assertEqual(again["changed"], 0)
        self.assertEqual(self.fstab.read_text(), first)

    def test_an_option_already_present_is_not_added_twice(self):
        text = FSTAB.replace("/mnt/docker ext4 defaults", "/mnt/docker ext4 defaults,x-systemd.device-timeout=10s,nofail")
        self.run_guard(fstab_text=text)
        self.assertEqual(self.fstab.read_text(), text)

    def test_only_the_missing_option_is_added(self):
        text = FSTAB.replace("/mnt/docker ext4 defaults", "/mnt/docker ext4 defaults,x-systemd.device-timeout=10s")
        self.run_guard(fstab_text=text)
        self.assertIn("/mnt/docker ext4 defaults,x-systemd.device-timeout=10s,nofail 0 2", self.fstab.read_text())

    def test_a_mount_point_with_no_fstab_line_is_left_alone(self):
        text = FSTAB.replace("/mnt/docker ", "/mnt/elsewhere ")
        self.run_guard(fstab_text=text)
        self.assertEqual(self.fstab.read_text(), text)

    def test_a_longer_path_that_starts_the_same_is_not_matched(self):
        text = FSTAB.replace("/mnt/docker ", "/mnt/docker-old ")
        self.run_guard(fstab_text=text)
        self.assertEqual(self.fstab.read_text(), text)

    def test_the_dropin_requires_the_mounts_of_the_data_root(self):
        self.run_guard()
        self.assertEqual(self.dropin.read_text(), "[Unit]\nRequiresMountsFor=/mnt/docker/docker-data/\n")

    def test_the_dropin_follows_a_moved_data_root(self):
        self.run_guard(docker_image_directory="/srv/containers/")
        self.assertEqual(self.dropin.read_text(), "[Unit]\nRequiresMountsFor=/srv/containers/\n")


class TheTwoGoTogether(unittest.TestCase):
    """nofail is only ever written by the pair, never alone."""

    def test_the_role_includes_the_pair_only_under_its_one_switch(self):
        includes = [t for t in tasks_of(DOCKER) if "mount_guard.yml" in json.dumps(t)]
        self.assertEqual(len(includes), 1)
        self.assertEqual(includes[0]["when"], "docker_data_mount_guard | bool")
        self.assertTrue(load(DOCKER / "defaults" / "main.yml")["docker_data_mount_guard"])

    def test_the_dropin_comes_before_nofail_and_nofail_is_written_nowhere_else(self):
        names = [t["name"] for t in tasks_of(DOCKER, "mount_guard.yml")]
        self.assertLess(names.index("Make docker.service require the mount of its data-root"),
                        names.index("Add nofail and a device timeout to the data mount in fstab"))
        self.assertEqual(
            [p.name for p in (DOCKER / "tasks").iterdir() if "fstab" in p.read_text()],
            ["mount_guard.yml"])

    def test_the_role_restarts_nothing_for_the_dropin(self):
        guard = tasks_of(DOCKER, "mount_guard.yml")
        for task in guard:
            self.assertNotIn("restarted", json.dumps(task))
            self.assertNotIn("reboot", json.dumps(task).lower())


class TheKernelArguments(unittest.TestCase):
    def test_iommu_pt_is_the_default_and_lands_in_a_grub_dropin(self):
        defaults = load(GENERAL / "defaults" / "main.yml")
        self.assertEqual(defaults["ansible_nas_kernel_cmdline_args"], ["iommu=pt"])
        task = next(t for t in tasks_of(GENERAL) if t.get("name") == "Write the extra kernel arguments for GRUB")
        self.assertEqual(task["ansible.builtin.copy"]["dest"], "/etc/default/grub.d/90-ansible-nas.cfg")
        content = jinja2.Template(task["ansible.builtin.copy"]["content"]).render(
            ansible_nas_kernel_cmdline_args=defaults["ansible_nas_kernel_cmdline_args"])
        self.assertIn('GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT iommu=pt"', content)

    def test_a_change_updates_grub_and_flags_a_reboot_but_never_reboots(self):
        handlers = {h["name"]: h for h in load(GENERAL / "handlers" / "main.yml")}
        self.assertEqual(handlers["Update GRUB"]["ansible.builtin.command"], "update-grub")
        flag = handlers["Flag reboot required"]
        self.assertEqual(flag["ansible.builtin.copy"]["dest"], "/var/run/reboot-required")
        self.assertNotIn("reboot", [k.rsplit(".", 1)[-1] for k in flag if k.startswith("ansible.")
                                    and k != "ansible.builtin.copy"])
        for task in tasks_of(GENERAL):
            if "kernel arguments" in task.get("name", ""):
                self.assertTrue(set(task.get("notify", [])) <= set(handlers) or "notify" not in task)

    def test_grub_is_left_alone_on_a_host_without_it(self):
        for task in tasks_of(GENERAL):
            if "kernel arguments" in task.get("name", ""):
                self.assertIn("ansible_nas_grub_defaults.stat.exists", task["when"])


if __name__ == "__main__":
    unittest.main()
