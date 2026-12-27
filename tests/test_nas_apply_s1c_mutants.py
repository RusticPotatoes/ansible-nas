"""Mutation checks for slice S1c (approve, venv and collections, inventory, known_hosts, pre-flight):
break each piece on purpose, one named mutant per rule, and the test that guards it must go red.

    python3 -m unittest tests.test_nas_apply_s1c_mutants

A control first: the same tests against unmodified copies pass, so a red mutant means the break was
caught, not that the wiring is off. Each mutant is a copy in a temporary directory (originals are
never touched); the tests read the copy through NAS_APPLY_* variables. "Red" means the named tests
fail (not proven to fail on one assertion alone).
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
T = "tests.test_nas_apply_s1c"

APPROVE = ("NAS_APPLY_APPROVE", REPO / "misc" / "approve.sh")
TASKS = ("NAS_APPLY_TASKS", ROLE / "tasks" / "main.yml")
DEFAULTS = ("NAS_APPLY_ROLE_DEFAULTS", ROLE / "defaults" / "main.yml")
CONFIG = ("NAS_APPLY_CONFIG_TPL", ROLE / "templates" / "config.ini.j2")
REQS = ("NAS_APPLY_REQUIREMENTS", REPO / "requirements.yml")
INSTALL = ("NAS_APPLY_INSTALL_TASKS", ROLE / "tasks" / "install_pinned.yml")
INVENTORY = ("NAS_APPLY_INVENTORY", ROLE / "files" / "inventory.ini")
RUNNER = ("NAS_APPLY_RUNNER", ROLE / "files" / "nas-apply")

# name: (file, old text, new text, the tests that must go red); new text may be an appended string
# when old is "" (the whole file plus that text).
MUTANTS = {
    # --- make approve ---
    "approve-signs-a-mismatched-ref": (
        APPROVE, 'if [ "$header" != "$name" ]; then', "if false; then",
        [f"{T}.ApproveSigns.test_a_mismatched_ref_and_signed_header_is_refused_and_never_pushed"]),
    "approve-accepts-an-unencrypted-key-silently": (
        APPROVE, "if \"$keygen\" -y -P '' -f \"$priv\" >/dev/null 2>&1; then mode=unprotected; else mode=passphrase; fi",
        "mode=passphrase",
        [f"{T}.ApproveKeyRules.test_an_unencrypted_file_key_is_refused_without_the_override"]),
    "approve-override-is-any-value": (
        APPROVE, '[ "${APPROVE_ALLOW_UNENCRYPTED:-}" = yes ]', '[ -n "${APPROVE_ALLOW_UNENCRYPTED:-}" ]',
        [f"{T}.ApproveKeyRules.test_the_override_must_be_exactly_yes"]),
    "approve-pushes-every-tag": (
        APPROVE, 'git push --quiet "$remote" "$ref:$ref"', 'git push --quiet "$remote" --tags',
        [f"{T}.ApproveSigns.test_an_encrypted_key_signs_and_only_the_tag_is_pushed",
         f"{T}.ApproveKeyRules.test_the_script_never_pushes_more_than_one_named_tag"]),
    "approve-skips-the-develop-check": (
        APPROVE, 'git merge-base --is-ancestor "$commit" "$tip" ||', 'true ||',
        [f"{T}.ApproveSigns.test_a_commit_that_is_not_on_develop_is_refused"]),
    "approve-trusts-any-agent-key-name": (
        APPROVE, 'grep -qF "$keyblob"; then', 'grep -q .; then',
        [f"{T}.ApproveKeyRules.test_an_agent_that_holds_a_different_key_does_not_count"]),
    # --- the venv, collections, inventory and known_hosts the role installs ---
    "venv-unpinned": (
        TASKS, 'name: "ansible-core=={{ nas_apply_ansible_core_version }}"', 'name: "ansible-core"',
        [f"{T}.VenvAndCollections.test_ansible_core_is_pinned_exactly_and_equals_the_repos_pin"]),
    "venv-always-latest": (
        TASKS, "        virtualenv_command: \"{{ nas_apply_python }} -m venv\"\n        state: present",
        "        virtualenv_command: \"{{ nas_apply_python }} -m venv\"\n        state: latest",
        [f"{T}.VenvAndCollections.test_the_venv_is_a_plain_one_of_its_own_and_is_not_upgraded"]),
    "venv-version-drifts-from-the-repo-pin": (
        DEFAULTS, 'nas_apply_ansible_core_version: "2.16.3"', 'nas_apply_ansible_core_version: "2.16.9"',
        [f"{T}.VenvAndCollections.test_ansible_core_is_pinned_exactly_and_equals_the_repos_pin"]),
    "collection-unpinned": (
        REQS, "  - name: ansible.posix\n    version: 2.2.2\n", "  - name: ansible.posix\n",
        [f"{T}.VenvAndCollections.test_every_collection_and_role_in_requirements_is_pinned"]),
    "collections-refreshed-with-force": (
        INSTALL, "collection install --offline --no-deps",
        "collection install --offline --no-deps --force",
        [f"{T}.VenvAndCollections.test_the_role_installs_the_pinned_requirements_into_root_owned_folders_once_per_change"]),
    "config-forgets-the-stamp": (
        CONFIG, "requirements_stamp = {{ nas_apply_requirements_stamp }}\n", "",
        [f"{T}.VenvAndCollections.test_the_config_names_the_collections_roles_and_stamp"]),
    "inventory-not-installed": (
        TASKS, 'dest: "{{ nas_apply_config_dir }}/inventory.ini"', 'dest: "{{ nas_apply_config_dir }}/inventory.old"',
        [f"{T}.Inventory.test_the_role_installs_a_root_owned_local_inventory_and_the_config_names_it"]),
    "inventory-names-another-machine": (
        INVENTORY, "[nas]\nlocalhost\n", "[nas]\nlocalhost\n\n[t3]\nother-machine\n",
        [f"{T}.Inventory.test_it_is_the_local_host_only_in_the_nas_group_and_names_no_other_machine"]),
    "known-hosts-missing": (
        TASKS, 'dest: "{{ nas_apply_config_dir }}/known_hosts"', 'dest: "{{ nas_apply_config_dir }}/other"',
        [f"{T}.KnownHosts.test_the_pinned_github_key_has_the_published_fingerprint"]),
    "known-hosts-wrong-key": (
        DEFAULTS, "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0", "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm1",
        [f"{T}.KnownHosts.test_the_pinned_github_key_has_the_published_fingerprint"]),
    "ssh-ignores-the-pinned-file": (
        CONFIG, " -o UserKnownHostsFile={{ nas_apply_config_dir }}/known_hosts", "",
        [f"{T}.KnownHosts.test_the_runners_ssh_trusts_only_that_file_and_checks_strictly"]),
    "remote-host-not-checked": (
        TASKS, "    that: >-\n      (nas_apply_remote | regex_replace", "    that: >-\n      true or (nas_apply_remote | regex_replace",
        [f"{T}.KnownHosts.test_the_role_check_passes_the_pinned_host_and_fails_any_other"]),
    # --- the runner's pre-flight ---
    "runner-goes-on-without-an-inventory": (
        RUNNER, "        if not os.path.isfile(inventory):", "        if False:",
        [f"{T}.Preflight.test_a_missing_inventory_stops_instead_of_running_on_no_hosts"]),
    "runner-goes-on-without-ansible": (
        RUNNER, "        if not (os.path.isfile(binary) and os.access(binary, os.X_OK)):", "        if False:",
        [f"{T}.Preflight.test_a_missing_ansible_stops"]),
    "runner-ignores-the-pinned-version": (
        RUNNER, "        if want:\n", "        if False:\n",
        [f"{T}.Preflight.test_the_wrong_ansible_version_stops"]),
    "runner-ignores-the-stamp": (
        RUNNER, "        if stamp:\n", "        if False:\n",
        [f"{T}.Preflight.test_requirements_that_changed_since_the_install_stop_the_run",
         f"{T}.Preflight.test_a_missing_stamp_stops_the_run"]),
    "runner-ignores-the-installed-collections": (
        RUNNER, '        if self.cfg.get("collections_path"):', "        if False:",
        [f"{T}.Preflight.test_a_matching_stamp_runs_with_the_installed_collections_and_roles"]),
    "runner-ignores-the-installed-roles": (
        RUNNER, '        if self.cfg.get("roles_path"):', "        if False:",
        [f"{T}.Preflight.test_a_matching_stamp_runs_with_the_installed_collections_and_roles"]),
}

CONTROL = {
    APPROVE: [f"{T}.ApproveSigns.test_an_encrypted_key_signs_and_only_the_tag_is_pushed"],
    TASKS: [f"{T}.VenvAndCollections", f"{T}.KnownHosts"],
    INSTALL: [f"{T}.VenvAndCollections.test_the_role_installs_the_pinned_requirements_into_root_owned_folders_once_per_change"],
    RUNNER: [f"{T}.Preflight"],
}


def run_tests(env_name, path, names):
    env = {**os.environ, env_name: str(path)}
    return subprocess.run([sys.executable, "-m", "unittest", *names], cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=500)


class Mutants(unittest.TestCase):
    def test_control_unmodified_copies_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            for (env_name, source), tests in CONTROL.items():
                copy = Path(tmp) / source.name
                shutil.copy2(source, copy)
                done = run_tests(env_name, copy, tests)
                self.assertEqual(done.returncode, 0, f"{env_name}\n{done.stdout}{done.stderr}")

    def test_every_mutant_goes_red(self):
        survivors = []
        for name, ((env_name, source), old, new, tests) in MUTANTS.items():
            with self.subTest(mutant=name), tempfile.TemporaryDirectory() as tmp:
                copy = Path(tmp) / source.name
                shutil.copy2(source, copy)
                text = copy.read_text()
                self.assertEqual(text.count(old), 1, f"{name}: anchor not found exactly once")
                copy.write_text(text.replace(old, new))
                done = run_tests(env_name, copy, tests)
                if done.returncode == 0:
                    survivors.append(name)
        self.assertEqual(survivors, [], "mutants that no test caught")


if __name__ == "__main__":
    unittest.main()
