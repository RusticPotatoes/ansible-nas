"""The nas_apply runner's safety layer (slice S1b): the backstop, the redaction and the callback.

    python3 -m unittest tests.test_nas_apply_safety

Plan rows 2, 3 and 8. The backstop and the scrub are first tested on their own, then with a real
`ansible-playbook` (ansible-core is needed; those tests skip without it) over a fixture repository
made at test time: a fake vault, a token that a role passes along without `no_log`, a check-mode
run that exits 0 while it would change the host. Nothing here touches a real host, vault or key.
Each test names the broken input it must refuse; tests/test_nas_apply_s1b_mutants.py breaks the
pieces on purpose and checks the matching test goes red (paths can point at a mutated copy).
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import test_nas_apply as base  # noqa: E402
from nas_apply_support import CALLBACK, ansible_bin, load_runner, need_ansible  # noqa: E402

TOKEN = "tok-4f9c1d7a2b8e6053-fixture"


def setUpModule():
    base.setUpModule()


def tearDownModule():
    base.tearDownModule()


def host_result(**fields):
    return {"changed": False, "failed": False, "skipped": False, "unreachable": False,
            "by_condition": False, **fields}


def check_json(*tasks):
    """What the callback prints, for the tasks given: {action, name?, role?, **host fields}."""
    plays = []
    changed = 0
    for t in tasks:
        fields = {k: v for k, v in t.items() if k not in ("action", "name", "role")}
        changed += 1 if fields.get("changed") else 0
        plays.append({"task": {"name": t.get("name", "a task"), "role": t.get("role", "auto_role"),
                               "action": t["action"], "id": "x"},
                      "hosts": {"nas": host_result(**fields)}})
    stats = {"nas": {"ok": len(tasks), "changed": changed, "failures": 0, "unreachable": 0,
                     "skipped": 0}}
    return load_runner().Result(0, json.dumps({"plays": [{"tasks": plays}], "stats": stats}))


class Backstop(unittest.TestCase):
    """Row 3: a check that exits 0 can still hide a change. Stricter only: it adds stops."""

    def stops(self, *tasks):
        return load_runner().backstop(check_json(*tasks))

    def test_positive_control_a_changed_copy_in_the_container_folder_goes_on(self):
        self.assertIsNone(self.stops({"action": "ansible.builtin.copy", "changed": True,
                                      "paths": ["/mnt/docker/app/x.conf"]}))

    def test_a_command_task_that_check_mode_skipped_stops(self):
        for module in ("command", "shell", "raw", "script"):
            for prefix in ("ansible.builtin.", "ansible.legacy.", ""):
                with self.subTest(module=prefix + module):
                    self.assertTrue(self.stops({"action": prefix + module, "skipped": True}))

    def test_a_command_task_skipped_by_its_own_when_does_not_stop(self):
        self.assertIsNone(self.stops({"action": "ansible.builtin.command", "skipped": True,
                                      "by_condition": True}))

    def test_a_changed_command_task_stops(self):
        for module in ("command", "shell", "raw", "script"):
            with self.subTest(module=module):
                self.assertTrue(self.stops({"action": f"ansible.builtin.{module}", "changed": True}))

    def test_a_changed_task_of_a_host_changing_module_stops(self):
        names = ["reboot", "mount", "sysctl", "ufw", "iptables", "firewalld", "nmcli", "user",
                 "group", "authorized_key", "parted", "filesystem", "lvol", "systemd", "service",
                 "cron", "apt", "package", "pip", "docker_network"]
        for name in names:
            with self.subTest(module=name):
                self.assertTrue(self.stops({"action": f"community.general.{name}", "changed": True}))

    def test_the_same_modules_unchanged_go_on(self):
        self.assertIsNone(self.stops({"action": "ansible.builtin.user", "changed": False},
                                     {"action": "ansible.builtin.systemd", "changed": False}))

    def test_a_changed_file_under_a_system_folder_stops(self):
        for path in ("/etc/ssh/sshd_config", "/usr/local/sbin/x", "/boot/grub/x", "/run/x",
                     "/var/lib/nas-apply/private/x", "/etc"):
            with self.subTest(path=path):
                self.assertTrue(self.stops({"action": "ansible.builtin.copy", "changed": True,
                                            "paths": ["/mnt/docker/ok", path]}))

    def test_a_folder_that_only_starts_with_the_same_letters_goes_on(self):
        self.assertIsNone(self.stops({"action": "ansible.builtin.copy", "changed": True,
                                      "paths": ["/etcetera/x", "/usrdata/x", "/var/lib/nas-apply2/x"]}))

    def test_an_unchanged_file_under_a_system_folder_goes_on(self):
        self.assertIsNone(self.stops({"action": "ansible.builtin.copy", "changed": False,
                                      "paths": ["/etc/ssh/sshd_config"]}))

    def test_an_image_whose_major_version_differs_stops(self):
        self.assertTrue(self.stops({"action": "community.docker.docker_container", "changed": True,
                                    "image": {"from": "app/web:1.9.4", "to": "app/web:2.0.0"}}))
        self.assertTrue(self.stops({"action": "community.docker.docker_container", "changed": True,
                                    "image": {"from": "app:v3.41.3", "to": "app:v4.0.0"}}))

    def test_an_image_in_the_same_major_goes_on(self):
        self.assertIsNone(self.stops({"action": "community.docker.docker_container", "changed": True,
                                      "image": {"from": "app/web:1.9.4", "to": "app/web:1.10.0"}}))

    def test_an_image_move_that_cannot_be_compared_stops(self):
        for old, new in (("app:1.2", "app:latest"), ("app:stable", "app:2.0"), ("app", "app:3")):
            with self.subTest(old=old, new=new):
                self.assertTrue(self.stops({"action": "community.docker.docker_container",
                                            "changed": True, "image": {"from": old, "to": new}}))

    def test_a_task_that_failed_is_not_the_backstops_business(self):
        self.assertIsNone(self.stops({"action": "ansible.builtin.copy", "failed": True}))


class Scrub(unittest.TestCase):
    """Row 2: a vault string of 8 or more characters in a log withholds the log."""

    def test_the_secrets_are_every_scalar_of_8_or_more_characters(self):
        runner = load_runner()
        found = runner.secret_strings({"a": "short", "b": "long-enough-1", "c": ["x" * 8, {"d": "y" * 20}],
                                       "e": 123456789012, "f": True})
        self.assertEqual(found, {"long-enough-1", "x" * 8, "y" * 20, "123456789012"})

    def test_a_secret_in_the_text_is_a_leak_and_clean_text_is_not(self):
        runner = load_runner()
        self.assertTrue(runner.leaks(f"changed: token={TOKEN}!", {TOKEN}))
        self.assertFalse(runner.leaks("changed: nothing here", {TOKEN}))
        self.assertFalse(runner.leaks("anything", set()))

    def test_the_threshold_is_eight_characters(self):
        runner = load_runner()
        self.assertEqual(runner.secret_strings({"a": "1234567"}), set())
        self.assertEqual(runner.secret_strings({"a": "12345678"}), {"12345678"})


class RealWorld(base.World):
    """The fixture repository for a real ansible-playbook: one auto role, a fake encrypted vault."""

    def __init__(self, root):
        super().__init__(root)
        self.env.update(LANG="C.UTF-8", LC_ALL="C.UTF-8")
        self.shim_log = self.root / "shim.jsonl"
        self.target = self.root / "mnt" / "docker" / "canary.txt"
        self.target.parent.mkdir(parents=True)
        real = ansible_bin()
        self.stub.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"open({str(self.shim_log)!r}, 'a').write(json.dumps({{'argv': sys.argv[1:], 'env': {{k: os.environ.get(k) for k in "
            "('ANSIBLE_STDOUT_CALLBACK', 'ANSIBLE_CALLBACK_PLUGINS', 'ANSIBLE_DIFF_ALWAYS')}}) + '\\n')\n"
            f"os.execv({real!r}, [{real!r}] + sys.argv[1:])\n")
        self.stub.chmod(0o755)
        # a real encrypted vault with a token inside, under a fake password
        plain = self.root / "vault-plain.yml"
        plain.write_text(f"vault_token: {TOKEN}\n")
        (self.creds / "nas-apply.vault-pass").write_text("fixture-vault-password\n")
        subprocess.run([ansible_bin("ansible-vault"), "encrypt", "--vault-password-file",
                        str(self.creds / "nas-apply.vault-pass"), "--output",
                        str(self.creds / "nas-apply.vault.yml"), str(plain)],
                       check=True, capture_output=True)
        plain.unlink()
        self.write_config(callback_plugins=CALLBACK.parent, stdout_callback="nas_apply_json",
                          ansible_vault=ansible_bin("ansible-vault"),
                          inventory="inventories/inventory.ini")

    def seed_real(self, role_tasks, library=None):
        # The control files are in the baseline (a change to them would hold); the tagged
        # commit changes only the auto role's tasks.
        files = {
            "nas.yml": "---\n- name: fixture\n  hosts: nas\n  gather_facts: false\n  roles:\n"
                       "    - role: auto_role\n      tags: [auto_role]\n",
            "inventories/inventory.ini":
                f"[nas]\nnas ansible_connection=local ansible_python_interpreter={sys.executable}\n",
            "auto-apply.yml": "roles:\n  auto_role: {class: auto, tag: auto_role, reason: test}\n",
            "roles/auto_role/tasks/main.yml": "---\n",
            "docs/readme.md": "one\n",
        }
        for name, text in (library or {}).items():
            files[f"library/{name}"] = text
        base_commit = self.commit(files)
        out = self.runner("baseline", base_commit)
        assert out.returncode == 0, out.stdout + out.stderr
        change = self.commit({"roles/auto_role/tasks/main.yml": role_tasks}, message="fixture")
        self.tag("approved/20261226T010000Z", change, message="approved")
        return base_commit, change

    def phases(self):
        out = []
        for line in self.shim_log.read_text().splitlines() if self.shim_log.exists() else []:
            argv = json.loads(line)["argv"]
            out.append("syntax" if "--syntax-check" in argv else "check" if "--check" in argv else "apply")
        return out

    def everything_written(self):
        """All the text the runner left behind or printed, to look for a secret in."""
        seen = []
        for path in self.home.rglob("*"):
            if path.is_file() and ".git" not in path.parts and "clone.git" not in path.parts:
                seen.append(path.read_text(errors="replace"))
        return "\n".join(seen)


COPY_TOKEN = (
    "---\n- name: Write the managed file\n  ansible.builtin.copy:\n"
    "    content: '{{ vault_token }}'\n    dest: {target}\n    mode: '0644'\n")


class RealAnsible(unittest.TestCase):
    def setUp(self):
        need_ansible()
        self.tmp = tempfile.TemporaryDirectory()
        self.w = RealWorld(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def tasks(self, text):
        return text.replace("{target}", str(self.w.target))

    def test_positive_control_a_changed_copy_converges_and_leaks_nothing(self):
        _, change = self.w.seed_real(self.tasks(COPY_TOKEN))
        done = self.w.run()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.w.phases(), ["syntax", "check", "apply", "check"])
        self.assertEqual(self.w.target.read_text(), TOKEN)  # it did apply
        self.assertIn("fixed 1 drifted thing", self.w.status())
        self.assertEqual(self.w.applied(), change)
        calls = [json.loads(line) for line in self.w.shim_log.read_text().splitlines()]
        for call in calls:
            self.assertNotIn("--diff", call["argv"])
            self.assertEqual(call["env"]["ANSIBLE_STDOUT_CALLBACK"], "nas_apply_json")
            self.assertEqual(call["env"]["ANSIBLE_DIFF_ALWAYS"], "0")
        self.assertEqual(calls[2]["argv"][calls[2]["argv"].index("--tags") + 1], "auto_role")

    def test_the_token_is_in_no_log_no_status_no_last_run_and_not_in_the_output(self):
        """Row 2: a fixture role passes the vault token along without no_log."""
        self.w.seed_real(self.tasks(COPY_TOKEN))
        done = self.w.run()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        everything = self.w.everything_written()
        for place, text in (("files", everything), ("stdout", done.stdout), ("stderr", done.stderr)):
            self.assertNotIn(TOKEN, text, f"the token leaked into the {place}")
        logs = sorted((self.w.home / "private" / "logs").glob("*.log"))
        self.assertTrue(logs, "the logs are kept")
        for log in logs:
            self.assertEqual(oct(log.stat().st_mode & 0o777), "0o600")
        self.assertNotIn("invocation", everything)

    def test_a_command_task_check_mode_skips_stops_even_though_check_exits_0(self):
        self.w.seed_real("---\n- name: Probe\n  ansible.builtin.command: echo probe\n")
        done = self.w.run()
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn("apply", self.w.phases())
        self.assertIn("nothing changed", self.w.status())
        self.assertNotIn("all in step", self.w.status())
        self.assertFalse(self.w.latch().exists())

    def test_a_user_task_that_check_mode_reports_changed_stops(self):
        self.w.seed_real("---\n- name: A new account\n  ansible.builtin.user:\n"
                         "    name: nas-apply-fixture-user\n    state: present\n")
        done = self.w.run()
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.w.phases(), ["syntax", "check"])
        self.assertIn("nothing changed", self.w.status())

    def test_a_change_under_etc_stops_before_apply(self):
        self.w.seed_real("---\n- name: A system file\n  ansible.builtin.copy:\n"
                         "    content: x\n    dest: /etc/nas-apply-fixture-never-written\n")
        done = self.w.run()
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.w.phases(), ["syntax", "check"])
        self.assertFalse(Path("/etc/nas-apply-fixture-never-written").exists())

    def test_the_scrub_withholds_a_log_that_holds_a_vault_string(self):
        """Layer two on its own: a role's output that names the token (a callback that dumped
        everything would) must never reach disk, and the run says so."""
        leaky = self.w.root / "leaky-ansible-playbook"
        leaky.write_text(
            f"#!{sys.executable}\nimport json, sys\n"
            "phase = 'check' if '--check' in sys.argv else 'apply'\n"
            f"print(json.dumps({{'plays': [], 'stats': {{'nas': {{'ok': 1, 'changed': 0, 'failures': 0, "
            f"'unreachable': 0}}}}, 'invocation': {{'module_args': {{'content': '{TOKEN}'}}}}}}))\n")
        leaky.chmod(0o755)
        self.w.seed_real(self.tasks(COPY_TOKEN))
        self.w.write_config(ansible_playbook=leaky, callback_plugins=CALLBACK.parent,
                            stdout_callback="nas_apply_json",
                            ansible_vault=ansible_bin("ansible-vault"))
        done = self.w.run()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn(TOKEN, self.w.everything_written())
        self.assertNotIn(TOKEN, done.stdout + done.stderr)
        self.assertIn("log withheld", self.w.status())
        logs = sorted((self.w.home / "private" / "logs").glob("*.log"))
        self.assertTrue(logs)
        self.assertIn("withheld", logs[0].read_text())

    def test_a_vault_that_cannot_be_read_withholds_the_log_too(self):
        (self.w.creds / "nas-apply.vault-pass").write_text("a-different-password\n")
        self.w.seed_real(self.tasks(COPY_TOKEN))
        self.w.run()
        self.assertNotIn(TOKEN, self.w.everything_written())
        for log in (self.w.home / "private" / "logs").glob("*.log"):
            self.assertIn("withheld", log.read_text())


class CallbackOutput(unittest.TestCase):
    """The stdout callback keeps an allowlist of fields, so the persisted JSON never holds
    invocation, module_args, diff, env, stdout, stderr or msg (row 2)."""

    ALLOWED = {
        "plays", "tasks", "task", "hosts", "stats", "name", "id", "role", "action", "changed",
        "failed", "skipped", "unreachable", "by_condition", "paths", "image", "from", "to",
        "ok", "failures", "rescued", "ignored",
    }

    FAKE_CONTAINER = (
        "#!/usr/bin/python\nfrom ansible.module_utils.basic import AnsibleModule\n"
        "def main():\n"
        "    m = AnsibleModule(argument_spec={'image': {'type': 'str'}, 'env': {'type': 'dict'}},\n"
        "                      supports_check_mode=True)\n"
        "    m.exit_json(changed=True, container={'Config': {'Env': ['TOKEN=" + TOKEN + "']}},\n"
        "        differences=[{'parameter': 'image', 'container_value': 'app:1.2.0', 'parameter_value': 'app:2.0.0'},\n"
        "                     {'parameter': 'env', 'container_value': {'T': 'old-" + TOKEN + "'}, 'parameter_value': {'T': 'new-" + TOKEN + "'}}])\n"
        "if __name__ == '__main__':\n    main()\n")

    def run_play(self, tasks, library=None):
        need_ansible()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "pb.yml").write_text(
            "---\n- hosts: all\n  gather_facts: false\n  vars:\n"
            f"    vault_token: {TOKEN}\n  tasks:\n" + "".join(
                "    " + line + "\n" for line in tasks.strip().splitlines()))
        (root / "library").mkdir()
        for name, text in (library or {}).items():
            (root / "library" / name).write_text(text)
        env = {**os.environ, "ANSIBLE_STDOUT_CALLBACK": "nas_apply_json",
               "ANSIBLE_CALLBACK_PLUGINS": str(CALLBACK.parent), "ANSIBLE_NOCOLOR": "1",
               "HOME": str(root), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
        done = subprocess.run(
            [ansible_bin(), "-i", f"localhost, ", "-c", "local", "pb.yml", "--check"],
            cwd=root, env=env, capture_output=True, text=True, timeout=300)
        return done, json.loads(done.stdout[done.stdout.index("{"):])

    def keys(self, value):
        if isinstance(value, dict):
            for key, item in value.items():
                yield key
                yield from self.keys(item)
        elif isinstance(value, list):
            for item in value:
                yield from self.keys(item)

    def hosts_of(self, data):
        return {name: res for play in data["plays"] for task in play["tasks"]
                for name, res in task["hosts"].items()}

    def test_only_allowed_fields_appear_and_the_token_does_not(self):
        done, data = self.run_play(
            "- name: Copy the token\n  ansible.builtin.copy:\n    content: '{{ vault_token }}'\n"
            "    dest: /tmp/nas-apply-fixture-callback.txt\n"
            "- name: Probe\n  ansible.builtin.command: echo probe\n"
            "- name: Guarded\n  ansible.builtin.command: echo no\n  when: false\n"
            "- name: Container\n  fake_container:\n    image: 'app:2.0.0'\n    env: {T: '{{ vault_token }}'}\n",
            {"fake_container.py": self.FAKE_CONTAINER})
        self.assertNotIn(TOKEN, done.stdout + done.stderr)
        # task and host names are keys of `hosts` and `stats`; every other key is on the list
        names = set()
        for task in (t for play in data["plays"] for t in play["tasks"]):
            names.update(task["hosts"])
        names.update(data["stats"])
        unexpected = sorted(set(self.keys(data)) - self.ALLOWED - names)
        self.assertEqual(unexpected, [])
        for forbidden in ("invocation", "module_args", "diff", "env", "stdout", "stderr", "msg",
                          "cmd", "container", "differences"):
            self.assertNotIn(forbidden, set(self.keys(data)))

    def test_it_says_what_a_task_is_and_what_became_of_it(self):
        _, data = self.run_play(
            "- name: Copy\n  ansible.builtin.copy:\n    content: x\n    dest: /tmp/nas-apply-fixture-callback.txt\n"
            "- name: Probe\n  ansible.builtin.command: echo probe\n"
            "- name: Guarded\n  ansible.builtin.command: echo no\n  when: false\n"
            "- name: Account\n  ansible.builtin.user:\n    name: nas-apply-fixture-user\n")
        by_name = {t["task"]["name"]: t for p in data["plays"] for t in p["tasks"]}
        copy, probe = by_name["Copy"], by_name["Probe"]
        guarded, account = by_name["Guarded"], by_name["Account"]
        self.assertEqual(copy["task"]["action"], "ansible.builtin.copy")
        self.assertEqual(copy["hosts"]["localhost"]["paths"], ["/tmp/nas-apply-fixture-callback.txt"])
        self.assertTrue(probe["hosts"]["localhost"]["skipped"])
        self.assertFalse(probe["hosts"]["localhost"]["by_condition"])
        self.assertTrue(guarded["hosts"]["localhost"]["by_condition"])
        self.assertTrue(account["hosts"]["localhost"]["changed"])
        self.assertEqual(account["task"]["action"], "ansible.builtin.user")

    def test_the_image_of_a_container_change_is_kept_and_its_environment_is_not(self):
        _, data = self.run_play(
            "- name: Container\n  fake_container:\n    image: 'app:2.0.0'\n",
            {"fake_container.py": self.FAKE_CONTAINER})
        result = self.hosts_of(data)["localhost"]
        self.assertEqual(result["image"], {"from": "app:1.2.0", "to": "app:2.0.0"})
        self.assertTrue(result["changed"])


if __name__ == "__main__":
    unittest.main()
