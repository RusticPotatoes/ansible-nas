"""The nas_apply classification (slice S1b): which roles may run by themselves, and proof they can.

    python3 -m unittest tests.test_nas_apply_gap

Static checks over auto-apply.yml, nas.yml and the roles (nothing is run), plus the typed gap
test (tests/nas_apply_gap.py walks each auto role's task YAML by module and argument, no word
lists) and the tag-set walk (ansible-core's own tag selection over the loaded play, read-only:
`ansible-core` is needed, the tests skip without it). Every rule here names the broken input it
must refuse; tests/test_nas_apply_s1b_mutants.py breaks the pieces on purpose and checks the
matching test goes red. The paths below can point at a mutated copy (NAS_APPLY_* variables).
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from nas_apply_support import MIN_ANSIBLE, check_ansible_version, load_gap, load_runner, walk  # noqa: E402

gap = load_gap()

REPO = HERE.parent
ROLES = Path(os.environ.get("NAS_APPLY_ROLES", REPO / "roles"))
NAS_YML = Path(os.environ.get("NAS_APPLY_NAS_YML", REPO / "nas.yml"))
AUTO_APPLY = Path(os.environ.get("NAS_APPLY_AUTO_APPLY", REPO / "auto-apply.yml"))

# Tags that more than one role carries, or that Ansible treats specially: never skipped, never
# the one tag an auto role is selected by (ruling fix 3).
SHARED_TAGS = {"always", "ai", "gluetun", "ansible-nas", "skip_ansible_lint", "samba"}

# The ruling's seed hold list (PLAN-REV2 row 1 plus Neon's additions), as nas.yml names the roles.
SEED_HOLD = [
    "pihole", "gluetun", "traefik", "wireguard", "cloudflared", "cloudflare_ddns", "ddns_updater",
    "route53_ddns", "vpn-download-stack", "unifi", "ansible-nas-users", "ansible-nas-general",
    "vladgh.samba.server", "geerlingguy.nfs", "timemachine", "geerlingguy.docker",
    "ansible-nas-docker", "openbao", "nas_apply", "nas_maintenance", "apcupsd",
    "transmission-with-openvpn", "nomad", "watchtower", "portainer", "backrest", "duplicacy",
    "duplicati", "endora_audio", "endora.homelab.mail_mirror",
    "endora.homelab.endora_terminal_agent", "endora.homelab.endora",
]


def classification():
    return yaml.safe_load(AUTO_APPLY.read_text())["roles"]


def entries():
    """nas.yml's role entries in order: (role name, its tags)."""
    play = yaml.safe_load(NAS_YML.read_text())[0]
    return [(e["role"], list(e.get("tags", []))) for e in play["roles"]]


def play_tag_counts():
    """How many entries (roles and pre_tasks) carry each tag."""
    play = yaml.safe_load(NAS_YML.read_text())[0]
    counts = {}
    for item in [*play["roles"], *play.get("pre_tasks", []), *play.get("post_tasks", [])]:
        for tag in item.get("tags", []):
            counts[tag] = counts.get(tag, 0) + 1
    return counts


# Tasks that only read or compute: the only kind an `always`-tagged task may be.
READ_ONLY_ALWAYS = {"set_fact", "include_vars", "assert", "debug", "stat", "meta"}


def stray_tasks(selected, auto_roles):
    """Selected tasks that do not belong: from a role that is not auto, unless a read-only
    `always` task; and any `always` task that is not read-only."""
    stray = []
    for task in selected:
        short = task["action"].rsplit(".", 1)[-1]
        if "always" in task["tags"] and short not in READ_ONLY_ALWAYS:
            stray.append(f"{task['role']}: {task['name']} (always, {task['action']})")
        elif task["role"] not in auto_roles and not (
                "always" in task["tags"] and short in READ_ONLY_ALWAYS):
            stray.append(f"{task['role']}: {task['name']}")
    return stray


class Classification(unittest.TestCase):
    """auto-apply.yml: every role of nas.yml classified, tags unique, the seed hold list held."""

    def test_every_role_of_nas_yml_is_classified_and_nothing_else(self):
        names = [name for name, _ in entries()]
        self.assertEqual(sorted(classification()), sorted(names))

    def test_each_entry_has_a_class_and_a_reason(self):
        for name, entry in classification().items():
            with self.subTest(role=name):
                self.assertIn(entry.get("class"), ("auto", "hold"))
                self.assertTrue(str(entry.get("reason", "")).strip(), "a one-line reason")

    def test_a_role_is_selected_by_its_own_unique_tag_never_a_shared_one(self):
        counts, tags_of = play_tag_counts(), dict(entries())
        for name, entry in classification().items():
            tag = entry.get("tag")
            if tag is None:
                continue
            with self.subTest(role=name):
                self.assertIn(tag, tags_of[name], "the tag is one of the role's own")
                self.assertEqual(counts[tag], 1, "no other role or pre-task carries it")
                self.assertNotIn(tag, SHARED_TAGS)

    def test_an_auto_role_has_a_tag(self):
        for name, entry in classification().items():
            if entry["class"] == "auto":
                self.assertTrue(entry.get("tag"), name)

    def test_the_seed_hold_list_is_held(self):
        roles = classification()
        for name in SEED_HOLD:
            with self.subTest(role=name):
                self.assertEqual(roles[name]["class"], "hold")

    def test_every_gluetun_tagged_role_is_held_and_the_vpn_stack_is_never_skipped(self):
        roles = classification()
        for name, tags in entries():
            if "gluetun" in tags:
                with self.subTest(role=name):
                    self.assertEqual(roles[name]["class"], "hold")
        self.assertIsNone(roles["vpn-download-stack"]["tag"], "out of --skip-tags")

    def test_the_canary_is_auto_and_the_runner_itself_is_held(self):
        roles = classification()
        self.assertEqual(roles["nas_apply_canary"]["class"], "auto")
        self.assertEqual(roles["nas_apply"]["class"], "hold")

    def test_at_least_one_role_runs_by_itself(self):
        self.assertTrue([n for n, e in classification().items() if e["class"] == "auto"])


class TypedGap(unittest.TestCase):
    """Row 1: an auto role may not use a module that changes the host, write the system's
    folders, or start a risky container. Walks task YAML by module and argument."""

    def role(self, tasks, defaults="", handlers=None, extra=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        role = Path(tmp.name) / "fixture"
        (role / "tasks").mkdir(parents=True)
        (role / "tasks" / "main.yml").write_text(tasks)
        (role / "defaults").mkdir()
        (role / "defaults" / "main.yml").write_text("---\n" + defaults)
        if handlers:
            (role / "handlers").mkdir()
            (role / "handlers" / "main.yml").write_text(handlers)
        for name, text in (extra or {}).items():
            (role / name).write_text(text)
        return role

    def found(self, role):
        return gap.violations(role, gap.merged_defaults(role.parent, "fixture"))

    def test_a_clean_role_passes(self):
        """Positive control: a copy under the container folder and a pinned container."""
        role = self.role(
            "---\n"
            "- name: folder\n  ansible.builtin.file:\n    path: /mnt/docker/app\n    state: directory\n"
            "- name: conf\n  ansible.builtin.copy:\n    content: x\n    dest: '{{ app_dir }}/x'\n"
            "- name: run\n  community.docker.docker_container:\n    name: app\n"
            "    image: 'app:{{ app_version }}'\n    network_mode: bridge\n"
            "    privileged: '{{ app_privileged }}'\n"
            "    volumes:\n      - '{{ app_dir }}:/data:rw'\n",
            "app_dir: /mnt/docker/app\napp_version: 1.2.3\napp_privileged: false\n")
        self.assertEqual(self.found(role), [])

    def test_every_host_changing_module_is_refused(self):
        forbidden = ["reboot", "mount", "sysctl", "ufw", "iptables", "firewalld", "nmcli", "user",
                     "group", "authorized_key", "parted", "filesystem", "lvol", "systemd",
                     "service", "cron", "apt", "package", "pip", "docker_network"]
        for name in forbidden:
            for form in (f"ansible.builtin.{name}", f"community.general.{name}", name):
                with self.subTest(module=form):
                    role = self.role(f"---\n- name: t\n  {form}:\n    name: x\n")
                    self.assertTrue(self.found(role), form)

    def test_a_forbidden_module_inside_a_block_a_handler_or_an_included_file_is_refused(self):
        block = self.role("---\n- name: b\n  block:\n    - name: t\n      ansible.builtin.user:\n"
                          "        name: x\n  when: true\n")
        handler = self.role("---\n- name: n\n  ansible.builtin.debug:\n    msg: x\n",
                            handlers="---\n- name: h\n  ansible.builtin.systemd:\n    name: x\n")
        included = self.role(
            "---\n- name: i\n  ansible.builtin.import_tasks: more.yml\n",
            extra={"tasks/more.yml": "---\n- name: t\n  ansible.builtin.cron:\n    name: x\n"})
        for role in (block, handler, included):
            self.assertTrue(self.found(role))

    def test_writes_under_the_systems_folders_are_refused(self):
        for module, key in (("copy", "dest"), ("template", "dest"), ("file", "path"),
                            ("lineinfile", "path"), ("blockinfile", "path"), ("get_url", "dest")):
            for folder in ("/etc/x", "/usr/local/bin/x", "/boot/x", "/run/x"):
                with self.subTest(module=module, folder=folder):
                    role = self.role(f"---\n- name: t\n  ansible.builtin.{module}:\n"
                                     f"    {key}: {folder}\n    state: present\n")
                    self.assertTrue(self.found(role))

    def test_a_path_that_resolves_through_defaults_or_a_loop_is_still_seen(self):
        via_default = self.role(
            "---\n- name: t\n  ansible.builtin.copy:\n    content: x\n    dest: '{{ conf_dir }}/a'\n",
            "conf_dir: /etc/app\n")
        via_loop = self.role(
            "---\n- name: t\n  ansible.builtin.template:\n    src: a.j2\n    dest: '{{ item.dest }}'\n"
            "  loop:\n    - { src: a, dest: /usr/local/sbin/a }\n")
        for role in (via_default, via_loop):
            self.assertTrue(self.found(role))

    def test_risky_containers_are_refused(self):
        cases = {
            "privileged": "    privileged: true\n",
            "privileged by default": "    privileged: '{{ p }}'\n",
            "host network": "    network_mode: host\n",
            "docker socket": "    volumes:\n      - /var/run/docker.sock:/var/run/docker.sock\n",
            "host pid": "    pid_mode: host\n",
        }
        for label, extra in cases.items():
            with self.subTest(case=label):
                role = self.role(
                    "---\n- name: t\n  community.docker.docker_container:\n    name: a\n"
                    "    image: 'a:1.0'\n" + extra, "p: true\n")
                self.assertTrue(self.found(role))

    def test_images_that_float_are_refused(self):
        for image, defaults in (("a:latest", ""), ("a", ""), ("a:stable", ""), ("a:beta", ""),
                                ("'a:{{ v }}'", "v: latest\n"), ("'a:{{ v }}'", "v: stable\n"),
                                ("'{{ img }}'", "img: a:beta\n")):
            with self.subTest(image=image):
                role = self.role("---\n- name: t\n  community.docker.docker_container:\n"
                                 f"    name: a\n    image: {image}\n", defaults)
                self.assertTrue(self.found(role))

    def test_what_cannot_be_walked_is_refused(self):
        for text in ("---\n- name: t\n  ansible.builtin.include_tasks: '{{ f }}.yml'\n",
                     "---\n- name: t\n  ansible.builtin.include_role:\n    name: other\n",
                     "---\n- name: t\n  ansible.builtin.import_role:\n    name: other\n"):
            with self.subTest(text=text):
                self.assertTrue(self.found(self.role(text)))

    def test_every_auto_role_passes_the_gap_test(self):
        defaults_of = gap.merged_defaults
        for name, entry in classification().items():
            if entry["class"] != "auto":
                continue
            with self.subTest(role=name):
                found = gap.violations(ROLES / name, defaults_of(ROLES, name))
                self.assertEqual(found, [], f"{name} is auto but the gap test refuses it")

    def test_the_gap_test_does_refuse_real_roles_that_must_stay_held(self):
        """Flipping pihole (macvlan network, root-level changes) to auto must be caught."""
        found = gap.violations(ROLES / "pihole", gap.merged_defaults(ROLES, "pihole"))
        self.assertTrue(found, "pihole would pass the gap test")


class Walk(unittest.TestCase):
    """Row 3: the tags the runner passes select only auto roles' tasks (ansible-core's own
    selection over the loaded play); every `always` task only reads; every auto role runs one."""

    def sets(self, roles):
        runner = load_runner()
        auto = {n: e["tag"] for n, e in roles.items() if e["class"] == "auto"}
        hold = {n: e["tag"] for n, e in roles.items() if e["class"] != "auto"}
        return auto, runner.tag_sets(auto, hold)

    def test_real_play_selects_nothing_from_held_roles_and_only_read_only_always_tasks(self):
        auto, (tags, skip) = self.sets(classification())
        selected = [t for t in walk(NAS_YML, REPO, tags, skip) if t["selected"]]
        self.assertEqual(stray_tasks(selected, set(auto)), [])

    def test_every_auto_role_selects_at_least_one_task(self):
        auto, (tags, skip) = self.sets(classification())
        selected = [t for t in walk(NAS_YML, REPO, tags, skip)
                    if t["selected"] and t["action"] != "meta"]
        for name in auto:
            with self.subTest(role=name):
                self.assertTrue([t for t in selected if t["role"] == name],
                                f"{name} is auto but its tag selects no task")

    def test_the_real_bleed_through_nas_maintenance_is_contained(self):
        """ebook2audiobook's tag also sits on nas_maintenance's root job installer. Made auto
        (in memory), the runner's skip list must still keep that installer from running; without
        it the walk shows it (the broken input)."""
        roles = classification()
        roles["ebook2audiobook"] = {**roles["ebook2audiobook"], "class": "auto"}
        auto, (tags, skip) = self.sets(roles)
        selected = [t for t in walk(NAS_YML, REPO, tags, skip) if t["selected"]]
        self.assertEqual(stray_tasks(selected, set(auto)), [])
        bled = [t for t in walk(NAS_YML, REPO, tags, []) if t["selected"]]
        self.assertTrue([s for s in stray_tasks(bled, set(auto)) if s.startswith("nas_maintenance")])

    def fixture(self, held_job_tags, hold_tag="held_b"):
        """auto_a, and held_b whose scheduled-jobs import carries a tag of auto_a (the
        nas_maintenance bleed), plus a read-only always task."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "nas.yml").write_text(yaml.safe_dump([{
            "name": "f", "hosts": "all", "gather_facts": False,
            "pre_tasks": [{"name": "facts", "ansible.builtin.set_fact": {"x": 1},
                           "tags": ["always"]}],
            "roles": [{"role": "auto_a", "tags": ["auto_a"]},
                      {"role": "held_b", "tags": ["held_b", "ansible-nas"]}]}]))
        for role, text in (("auto_a", "- name: a1\n  ansible.builtin.debug:\n    msg: a\n"),
                           ("held_b", "- name: b1\n  ansible.builtin.debug:\n    msg: b\n"
                                      "- name: jobs\n  ansible.builtin.import_tasks: jobs.yml\n"
                                      f"  tags: {json.dumps(held_job_tags)}\n")):
            (root / "roles" / role / "tasks").mkdir(parents=True)
            (root / "roles" / role / "tasks" / "main.yml").write_text("---\n" + text)
        (root / "roles" / "held_b" / "tasks" / "jobs.yml").write_text(
            "---\n- name: root job\n  ansible.builtin.debug:\n    msg: job\n")
        return root

    def test_a_held_role_task_that_carries_an_auto_tag_is_not_selected(self):
        root = self.fixture(["auto_a"])
        runner = load_runner()
        auto, hold = {"auto_a": "auto_a"}, {"held_b": "held_b"}
        tags, skip = runner.tag_sets(auto, hold)
        selected = [t for t in walk(root / "nas.yml", root, tags, skip) if t["selected"]]
        self.assertEqual(stray_tasks(selected, {"auto_a"}), [])
        self.assertTrue([t for t in selected if t["role"] == "auto_a"])

    def test_the_walk_sees_the_bleed_when_nothing_is_skipped(self):
        """The broken input: the same play without --skip-tags selects the held role's job."""
        root = self.fixture(["auto_a"])
        selected = [t for t in walk(root / "nas.yml", root, ["auto_a"], []) if t["selected"]]
        self.assertEqual(stray_tasks(selected, {"auto_a"}), ["held_b: root job"])

    def test_an_always_task_that_changes_things_is_flagged(self):
        root = self.fixture(["held_b"])
        text = (root / "nas.yml").read_text().replace("ansible.builtin.set_fact", "ansible.builtin.copy")
        (root / "nas.yml").write_text(text)
        selected = [t for t in walk(root / "nas.yml", root, ["auto_a"], ["held_b"]) if t["selected"]]
        self.assertTrue([s for s in stray_tasks(selected, {"auto_a"}) if "always" in s])


class TagSets(unittest.TestCase):
    """The runner's --tags and --skip-tags (fix 3), as a pure function."""

    def test_tags_are_the_auto_roles_and_skip_is_each_held_roles_own_tag(self):
        tags, skip = load_runner().tag_sets({"a": "a_tag", "b": "b_tag"},
                                            {"h": "h_tag", "i": "i_tag"})
        self.assertEqual((tags, skip), (["a_tag", "b_tag"], ["h_tag", "i_tag"]))

    def test_a_held_role_with_no_own_tag_adds_nothing_to_skip(self):
        tags, skip = load_runner().tag_sets({"a": "a_tag"}, {"vpn": None, "h": "h_tag"})
        self.assertEqual(skip, ["h_tag"])

    def test_shared_tags_are_never_skipped(self):
        _, skip = load_runner().tag_sets(
            {"a": "a_tag"}, {name: tag for name, tag in (
                ("w", "ai"), ("x", "gluetun"), ("y", "ansible-nas"), ("z", "skip_ansible_lint"),
                ("v", "always"), ("u", "h_tag"))})
        self.assertEqual(skip, ["h_tag"])

    def test_an_auto_role_cannot_be_selected_by_a_shared_tag(self):
        with self.assertRaises(Exception):
            load_runner().tag_sets({"a": "ai"}, {})

    def test_the_auto_roles_tag_is_never_skipped(self):
        _, skip = load_runner().tag_sets({"a": "x"}, {"h": "x"})
        self.assertEqual(skip, [])


class Canary(unittest.TestCase):
    """The positive control role (row 8): one file outside /home that the runner restores."""

    def test_it_manages_one_file_under_the_docker_folder(self):
        role = ROLES / "nas_apply_canary"
        text = (role / "tasks" / "main.yml").read_text()
        tasks = list(gap.flatten(yaml.safe_load(text)))
        self.assertTrue(tasks)
        modules = {gap.module_of(t)[0].rsplit(".", 1)[-1] for t in tasks}
        self.assertLessEqual(modules, {"file", "copy", "assert", "set_fact"})
        resolved = gap.resolve("{{ nas_apply_canary_path }}",
                               gap.merged_defaults(ROLES, "nas_apply_canary"))
        self.assertEqual(resolved, "/mnt/docker/nas-apply-canary/canary.txt")
        self.assertFalse(resolved.startswith(("/home", "/root", "/etc", "/usr")))

    def test_it_has_a_readme_and_an_on_switch_that_defaults_on(self):
        role = ROLES / "nas_apply_canary"
        self.assertTrue((role / "README.md").is_file())
        defaults = yaml.safe_load((role / "defaults" / "main.yml").read_text())
        self.assertIs(defaults["nas_apply_canary_enabled"], True)

    def test_nas_yml_runs_it_under_its_own_tag(self):
        self.assertIn(("nas_apply_canary", ["nas_apply_canary"]), entries())


class CredentialWiring(unittest.TestCase):
    """Fix 2: the role creates /etc/credstore and passes both files with LoadCredential=; the
    owner copies them by hand; nothing is ever copied from a home folder."""

    role = ROLES / "nas_apply"

    def tasks(self):
        return list(gap.flatten(yaml.safe_load((self.role / "tasks" / "main.yml").read_text())))

    def strings(self, value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, dict):
            for item in value.values():
                yield from self.strings(item)
        elif isinstance(value, list):
            for item in value:
                yield from self.strings(item)

    def test_only_a_folder_is_created_under_the_credstore(self):
        touching = [t for t in self.tasks()
                    if any("credstore" in s for s in self.strings(t))]
        self.assertEqual(len(touching), 1, touching)
        module, args = gap.module_of(touching[0])
        self.assertEqual(module.rsplit(".", 1)[-1], "file")
        loop_text = json.dumps(touching[0])
        self.assertIn("nas_apply_credstore_dir", loop_text)
        self.assertIn("directory", loop_text)
        self.assertNotIn("copy", module)

    def test_nothing_is_copied_from_a_home_folder_or_a_password_file(self):
        for task in self.tasks():
            for text in self.strings(task):
                with self.subTest(task=task.get("name")):
                    for bad in ("~", "/home", "vault_password", "playbook_dir", "lookup("):
                        self.assertNotIn(bad, text)

    def test_the_service_passes_both_files_as_credentials(self):
        text = (self.role / "templates" / "nas-apply.service.j2").read_text()
        self.assertIn("LoadCredential=nas-apply.vault-pass:{{ nas_apply_credstore_dir }}/nas-apply.vault-pass", text)
        self.assertIn("LoadCredential=nas-apply.vault.yml:{{ nas_apply_credstore_dir }}/nas-apply.vault.yml", text)
        self.assertIn("ProtectHome=yes", text)

    def test_the_credstore_folder_is_root_only(self):
        task = [t for t in self.tasks() if any("credstore" in s for s in self.strings(t))][0]
        text = json.dumps(task)
        self.assertIn('"owner": "root"', text)
        self.assertIn('"group": "root"', text)
        self.assertIn("0700", text)

    def test_the_role_ships_the_scrubbing_callback(self):
        copies = [gap.module_of(t)[1] for t in self.tasks()
                  if gap.module_of(t)[0].rsplit(".", 1)[-1] == "copy"
                  and gap.module_of(t)[1].get("src") == "callback_plugins/nas_apply_json.py"]
        self.assertEqual(len(copies), 1)
        self.assertTrue(copies[0]["dest"].endswith("/callback_plugins/nas_apply_json.py"))
        self.assertEqual((copies[0]["owner"], copies[0]["group"]), ("root", "root"))
        self.assertTrue((self.role / "files" / "callback_plugins" / "nas_apply_json.py").is_file())
        config = (self.role / "templates" / "config.ini.j2").read_text()
        self.assertIn("stdout_callback = nas_apply_json", config)
        self.assertIn("callback_plugins = {{ nas_apply_lib_dir }}/callback_plugins", config)


class GluetunReadsTheVaultLikeTheRest(unittest.TestCase):
    """Director note from S1a: deleting vault_password.txt must not break the gluetun job."""

    def test_no_role_or_make_target_names_the_old_password_file(self):
        offenders = []
        for folder in ("roles", "misc", "website", "inventories"):
            for path in (REPO / folder).rglob("*"):
                if path.is_file() and not path.is_symlink():
                    try:
                        text = path.read_text()
                    except (UnicodeDecodeError, OSError):
                        continue
                    if "vault_password.txt" in text:
                        offenders.append(str(path.relative_to(REPO)))
        for name in ("Makefile", "AGENTS.md", "README.md"):
            if "vault_password.txt" in (REPO / name).read_text():
                offenders.append(name)
        self.assertEqual(offenders, [])

    def test_the_gluetun_job_reads_the_credstore_password(self):
        defaults = yaml.safe_load((ROLES / "gluetun" / "defaults" / "main.yml").read_text())
        self.assertEqual(defaults["gluetun_ansible_vault_password_file"],
                         "/etc/credstore/nas-apply.vault-pass")

    def test_the_rendered_restart_job_passes_that_file(self):
        import jinja2
        template = (ROLES / "nas_maintenance" / "templates" / "jobs"
                    / "gluetun-stack-restart.sh.j2").read_text()
        defaults = yaml.safe_load((ROLES / "gluetun" / "defaults" / "main.yml").read_text())
        env = jinja2.Environment()
        env.filters["bool"] = bool  # Ansible's filter, enough for these values
        out = env.from_string(template).render(
            **{**defaults, "gluetun_recover_with_ansible_enabled": True,
               "gluetun_routed_containers": [], "playbook_dir": "/laptop/ansible-nas"})
        self.assertIn('--vault-password-file "/etc/credstore/nas-apply.vault-pass"', out)
        self.assertNotIn("vault_password.txt", out)


class AnsibleVersionGuard(unittest.TestCase):
    """The walker and callback tests need ansible-core 2.15+ (the repo pins 2.16.3); an older
    one must fail with a clear message, not with an ImportError from inside the walker."""

    def test_an_old_ansible_core_is_refused_by_name(self):
        with self.assertRaises(AssertionError) as caught:
            check_ansible_version("2.14.18")
        self.assertIn("2.14.18", str(caught.exception))
        self.assertIn("requirements-ansible.txt", str(caught.exception))

    def test_the_pinned_and_newer_versions_pass(self):
        check_ansible_version("2.16.3")
        check_ansible_version(".".join(str(n) for n in MIN_ANSIBLE) + ".0")
        check_ansible_version("2.18.0")


if __name__ == "__main__":
    unittest.main()
