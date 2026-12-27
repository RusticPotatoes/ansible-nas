"""Mutation checks for slice S1b (classification and safety): break each piece on purpose, one
named mutant per rule, and the test that guards the rule must go red.

    python3 -m unittest tests.test_nas_apply_s1b_mutants

A control first: the same tests against unmodified copies must pass, so a red mutant means the
break was caught, not that the wiring is off. Each mutant is a copy in a temporary directory (the
originals are never touched); the tests read the copy through NAS_APPLY_* variables. The mutants
run in groups so one command stays short; a mutant is "red" when its named tests fail (it is not
proven to fail on the named assertion alone).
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
GAPT = "tests.test_nas_apply_gap"
SAFE = "tests.test_nas_apply_safety"

RUNNER = ("NAS_APPLY_RUNNER", ROLE / "files" / "nas-apply")
CALLBACK = ("NAS_APPLY_CALLBACK", ROLE / "files" / "callback_plugins" / "nas_apply_json.py")
AUTO = ("NAS_APPLY_AUTO_APPLY", REPO / "auto-apply.yml")
GAP = ("NAS_APPLY_GAP", REPO / "tests" / "nas_apply_gap.py")
ROLES = ("NAS_APPLY_ROLES", REPO / "roles")  # a copy of the whole roles folder

# group: {name: ([(file, old text, new text), ...], [tests that must go red])}
MUTANTS = {
    "classification": {
        "pihole-flipped-to-auto": (
            [(AUTO, "  pihole: {class: hold", "  pihole: {class: auto")],
            [f"{GAPT}.TypedGap.test_every_auto_role_passes_the_gap_test",
             f"{GAPT}.Classification.test_the_seed_hold_list_is_held"]),
        "a-gluetun-app-flipped-to-auto": (
            [(AUTO, "  sonarr: {class: hold", "  sonarr: {class: auto")],
            [f"{GAPT}.Classification.test_every_gluetun_tagged_role_is_held_and_the_vpn_stack_is_never_skipped"]),
        "a-role-left-unclassified": (
            [(AUTO, "  wireshark: {", "  wireshark_gone: {")],
            [f"{GAPT}.Classification.test_every_role_of_nas_yml_is_classified_and_nothing_else"]),
        "vpn-stack-gets-a-skip-tag": (
            [(AUTO, "  vpn-download-stack: {class: hold, tag: null", "  vpn-download-stack: {class: hold, tag: vpn-download-stack")],
            [f"{GAPT}.Classification.test_every_gluetun_tagged_role_is_held_and_the_vpn_stack_is_never_skipped"]),
        "auto-role-selected-by-a-shared-tag": (
            [(AUTO, "nas_apply_canary: {class: auto, tag: nas_apply_canary", "nas_apply_canary: {class: auto, tag: ansible-nas")],
            [f"{GAPT}.Classification.test_a_role_is_selected_by_its_own_unique_tag_never_a_shared_one"]),
        "held-role-skipped-by-a-shared-tag": (
            [(AUTO, "  gluetun: {class: hold, tag: null", "  gluetun: {class: hold, tag: gluetun")],
            [f"{GAPT}.Classification.test_a_role_is_selected_by_its_own_unique_tag_never_a_shared_one"]),
        "canary-not-auto": (
            [(AUTO, "nas_apply_canary: {class: auto", "nas_apply_canary: {class: hold")],
            [f"{GAPT}.Classification.test_the_canary_is_auto_and_the_runner_itself_is_held"]),
    },
    "gap": {
        "gap-forgets-docker-network": (
            [(GAP, '    "package", "pip", "docker_network",\n}', '    "package", "pip",\n}')],
            [f"{GAPT}.TypedGap.test_every_host_changing_module_is_refused",
             f"{GAPT}.TypedGap.test_the_gap_test_does_refuse_real_roles_that_must_stay_held"]),
        "gap-forgets-etc": (
            [(GAP, 'SYSTEM_FOLDERS = ("/etc", "/usr", "/boot", "/run")', 'SYSTEM_FOLDERS = ("/usr", "/boot", "/run")')],
            [f"{GAPT}.TypedGap.test_writes_under_the_systems_folders_are_refused"]),
        "gap-lets-floating-images-through": (
            [(GAP, 'FLOATING_TAGS = {"latest", "stable", "beta"}', "FLOATING_TAGS = set()")],
            [f"{GAPT}.TypedGap.test_images_that_float_are_refused"]),
        "gap-lets-privileged-through": (
            [(GAP, 'if key in args and truthy(args[key], defaults) is not False:', "if False:")],
            [f"{GAPT}.TypedGap.test_risky_containers_are_refused"]),
        "gap-does-not-read-handlers": (
            [(GAP, 'pending = [role / "tasks" / "main.yml", role / "handlers" / "main.yml"]', 'pending = [role / "tasks" / "main.yml"]')],
            [f"{GAPT}.TypedGap.test_a_forbidden_module_inside_a_block_a_handler_or_an_included_file_is_refused"]),
        "gap-ignores-defaults-in-paths": (
            [(GAP, "        out.append(resolve(value, defaults))\n", "        out.append(value)\n")],
            [f"{GAPT}.TypedGap.test_a_path_that_resolves_through_defaults_or_a_loop_is_still_seen"]),
        "gap-ignores-includes-it-cannot-read": (
            [(GAP, 'if not isinstance(target, str) or "{{" in target:', "if False:")],
            [f"{GAPT}.TypedGap.test_what_cannot_be_walked_is_refused"]),
    },
    "tags": {
        "skip-tags-dropped": (
            [(RUNNER, '    skip = sorted({tag for tag in hold.values() if tag and tag not in SHARED_TAGS} - set(tags))',
              "    skip = []")],
            [f"{GAPT}.TagSets.test_tags_are_the_auto_roles_and_skip_is_each_held_roles_own_tag",
             f"{GAPT}.Walk.test_a_held_role_task_that_carries_an_auto_tag_is_not_selected",
             f"{GAPT}.Walk.test_the_real_bleed_through_nas_maintenance_is_contained"]),
        "shared-tags-skipped": (
            [(RUNNER, "if tag and tag not in SHARED_TAGS}", "if tag}")],
            [f"{GAPT}.TagSets.test_shared_tags_are_never_skipped"]),
        "auto-role-may-use-a-shared-tag": (
            [(RUNNER, "    if any(tag in SHARED_TAGS for tag in tags):", "    if False:")],
            [f"{GAPT}.TagSets.test_an_auto_role_cannot_be_selected_by_a_shared_tag"]),
        "auto-tag-also-skipped": (
            [(RUNNER, " - set(tags))", ")")],
            [f"{GAPT}.TagSets.test_the_auto_roles_tag_is_never_skipped"]),
    },
    "backstop": {
        "backstop-off": (
            [(RUNNER, "    for task, result in check.results():\n        if result.get", "    for task, result in []:\n        if result.get")],
            [f"{SAFE}.Backstop.test_a_command_task_that_check_mode_skipped_stops",
             f"{SAFE}.RealAnsible.test_a_command_task_check_mode_skips_stops_even_though_check_exits_0",
             f"{SAFE}.RealAnsible.test_a_user_task_that_check_mode_reports_changed_stops"]),
        "backstop-after-the-in-step-shortcut": (
            [(RUNNER, "        reason = backstop(check)  # also when nothing changed", "        reason = backstop(check) if check.changed else None  # also when nothing changed")],
            [f"{SAFE}.RealAnsible.test_a_command_task_check_mode_skips_stops_even_though_check_exits_0"]),
        "check-skipped-command-not-counted": (
            [(RUNNER, '(result.get("skipped") and not result.get("by_condition"))', "False")],
            [f"{SAFE}.Backstop.test_a_command_task_that_check_mode_skipped_stops",
             f"{SAFE}.RealAnsible.test_a_command_task_check_mode_skips_stops_even_though_check_exits_0"]),
        "own-when-skip-counted-too": (
            [(RUNNER, 'and not result.get("by_condition"))', ")")],
            [f"{SAFE}.Backstop.test_a_command_task_skipped_by_its_own_when_does_not_stop"]),
        "changed-command-not-counted": (
            [(RUNNER, "if short in COMMANDS and (changed or (", "if short in COMMANDS and (False or (")],
            [f"{SAFE}.Backstop.test_a_changed_command_task_stops"]),
        "user-module-not-in-the-set": (
            [(RUNNER, '"nmcli", "user",', '"nmcli",')],
            [f"{SAFE}.Backstop.test_a_changed_task_of_a_host_changing_module_stops",
             f"{SAFE}.RealAnsible.test_a_user_task_that_check_mode_reports_changed_stops"]),
        "folder-prefix-match-too-loose": (
            [(RUNNER, 'if path == folder or path.startswith(folder + "/"):', "if path.startswith(folder):")],
            [f"{SAFE}.Backstop.test_a_folder_that_only_starts_with_the_same_letters_goes_on"]),
        "etc-not-guarded": (
            [(RUNNER, 'SYSTEM_FOLDERS = ("/etc", "/usr", "/boot", "/run", "/var/lib/nas-apply")', 'SYSTEM_FOLDERS = ("/usr", "/boot", "/run", "/var/lib/nas-apply")')],
            [f"{SAFE}.Backstop.test_a_changed_file_under_a_system_folder_stops",
             f"{SAFE}.RealAnsible.test_a_change_under_etc_stops_before_apply"]),
        "runner-state-not-guarded": (
            [(RUNNER, ', "/run", "/var/lib/nas-apply")', ', "/run")')],
            [f"{SAFE}.Backstop.test_a_changed_file_under_a_system_folder_stops"]),
        "image-major-ignored": (
            [(RUNNER, "if old is None or new is None or old != new:", "if False:")],
            [f"{SAFE}.Backstop.test_an_image_whose_major_version_differs_stops"]),
        "image-that-cannot-be-compared-goes-on": (
            [(RUNNER, "if old is None or new is None or old != new:", "if old is not None and new is not None and old != new:")],
            [f"{SAFE}.Backstop.test_an_image_move_that_cannot_be_compared_stops"]),
    },
    "scrub": {
        "scrub-off": (
            [(RUNNER, "        if secrets is None or leaks(text, secrets):", "        if False:")],
            [f"{SAFE}.RealAnsible.test_the_scrub_withholds_a_log_that_holds_a_vault_string",
             f"{SAFE}.RealAnsible.test_a_vault_that_cannot_be_read_withholds_the_log_too"]),
        "scrub-threshold-nine": (
            [(RUNNER, "SECRET_MIN = 8 ", "SECRET_MIN = 9 ")],
            [f"{SAFE}.Scrub.test_the_threshold_is_eight_characters"]),
        "unreadable-vault-goes-on": (
            [(RUNNER, "        if secrets is None or leaks(text, secrets):", "        if secrets is not None and leaks(text, secrets):")],
            [f"{SAFE}.RealAnsible.test_a_vault_that_cannot_be_read_withholds_the_log_too"]),
        "withheld-log-not-said": (
            [(RUNNER, '        if self.withheld:\n            line = line.rstrip()', '        if False:\n            line = line.rstrip()')],
            [f"{SAFE}.RealAnsible.test_the_scrub_withholds_a_log_that_holds_a_vault_string"]),
        "diff-always-on": (
            [(RUNNER, '"ANSIBLE_DIFF_ALWAYS": "0"', '"ANSIBLE_DIFF_ALWAYS": "1"')],
            [f"{SAFE}.RealAnsible.test_positive_control_a_changed_copy_converges_and_leaks_nothing"]),
        "scrub-off-and-invocation-kept": (
            [(RUNNER, "        if secrets is None or leaks(text, secrets):", "        if False:"),
             (CALLBACK, '        entry.update(flags)\n', '        entry["invocation"] = dict((getattr(result, "_task_fields", None) or {}).get("args") or {})\n        entry.update(flags)\n')],
            [f"{SAFE}.RealAnsible.test_the_token_is_in_no_log_no_status_no_last_run_and_not_in_the_output"]),
    },
    "callback": {
        "callback-keeps-invocation": (
            [(CALLBACK, '        entry.update(flags)\n', '        entry["invocation"] = dict((getattr(result, "_task_fields", None) or {}).get("args") or {})\n        entry.update(flags)\n')],
            [f"{SAFE}.CallbackOutput.test_only_allowed_fields_appear_and_the_token_does_not"]),
        "callback-keeps-the-message": (
            [(CALLBACK, '        entry.update(flags)\n', '        entry["msg"] = result._result.get("msg")\n        entry.update(flags)\n')],
            [f"{SAFE}.CallbackOutput.test_only_allowed_fields_appear_and_the_token_does_not"]),
        "callback-keeps-the-container-detail": (
            [(CALLBACK, '        entry.update(flags)\n', '        entry["container"] = result._result.get("differences")\n        entry.update(flags)\n')],
            [f"{SAFE}.CallbackOutput.test_only_allowed_fields_appear_and_the_token_does_not"]),
        "every-skip-looks-like-its-own-when": (
            [(CALLBACK, 'by_condition="false_condition" in result._result)', "by_condition=True)")],
            [f"{SAFE}.CallbackOutput.test_it_says_what_a_task_is_and_what_became_of_it",
             f"{SAFE}.RealAnsible.test_a_command_task_check_mode_skips_stops_even_though_check_exits_0"]),
        "callback-drops-the-paths": (
            [(CALLBACK, '"paths": self._paths(result)}', '"paths": []}')],
            [f"{SAFE}.CallbackOutput.test_it_says_what_a_task_is_and_what_became_of_it",
             f"{SAFE}.RealAnsible.test_a_change_under_etc_stops_before_apply"]),
        "callback-drops-the-image": (
            [(CALLBACK, "        if image:\n            entry[\"image\"] = image\n", "")],
            [f"{SAFE}.CallbackOutput.test_the_image_of_a_container_change_is_kept_and_its_environment_is_not"]),
    },
    "roles": {
        "credstore-filled-from-a-home-folder": (
            [(ROLES, "roles/nas_apply/tasks/main.yml",
              "    - name: Install the runner\n",
              "    - name: Copy the vault password\n      ansible.builtin.copy:\n        src: ~/ansible-nas/vault_password.txt\n"
              "        dest: \"{{ nas_apply_credstore_dir }}/nas-apply.vault-pass\"\n        mode: \"0600\"\n\n"
              "    - name: Install the runner\n")],
            [f"{GAPT}.CredentialWiring.test_only_a_folder_is_created_under_the_credstore",
             f"{GAPT}.CredentialWiring.test_nothing_is_copied_from_a_home_folder_or_a_password_file"]),
        "vault-yml-credential-dropped": (
            [(ROLES, "roles/nas_apply/templates/nas-apply.service.j2",
              "LoadCredential=nas-apply.vault.yml:{{ nas_apply_credstore_dir }}/nas-apply.vault.yml\n", "")],
            [f"{GAPT}.CredentialWiring.test_the_service_passes_both_files_as_credentials"]),
        "callback-not-shipped": (
            [(ROLES, "roles/nas_apply/tasks/main.yml",
              "    - name: Install the callback plugin (it prints only task, role, module, changed, failed and paths)\n"
              "      ansible.builtin.copy:\n        src: callback_plugins/nas_apply_json.py\n"
              "        dest: \"{{ nas_apply_lib_dir }}/callback_plugins/nas_apply_json.py\"\n"
              "        owner: root\n        group: root\n        mode: \"0644\"\n\n", "")],
            [f"{GAPT}.CredentialWiring.test_the_role_ships_the_scrubbing_callback"]),
        "gluetun-reads-the-old-password-file": (
            [(ROLES, "roles/gluetun/defaults/main.yml",
              "gluetun_ansible_vault_password_file: /etc/credstore/nas-apply.vault-pass",
              'gluetun_ansible_vault_password_file: "{{ playbook_dir }}/vault_password.txt"')],
            [f"{GAPT}.GluetunReadsTheVaultLikeTheRest.test_the_gluetun_job_reads_the_credstore_password",
             f"{GAPT}.GluetunReadsTheVaultLikeTheRest.test_the_rendered_restart_job_passes_that_file",
             f"{GAPT}.GluetunReadsTheVaultLikeTheRest.test_no_role_or_make_target_names_the_old_password_file"]),
        "canary-in-a-home-folder": (
            [(ROLES, "roles/nas_apply_canary/defaults/main.yml",
              'nas_apply_canary_directory: "{{ docker_home }}/nas-apply-canary"',
              "nas_apply_canary_directory: /home/john/nas-apply-canary")],
            [f"{GAPT}.Canary.test_it_manages_one_file_under_the_docker_folder"]),
        "canary-writes-with-a-command": (
            [(ROLES, "roles/nas_apply_canary/tasks/main.yml",
              "      ansible.builtin.copy:\n        content:", "      ansible.builtin.command:\n        content:")],
            [f"{GAPT}.Canary.test_it_manages_one_file_under_the_docker_folder"]),
    },
}

CONTROL_TESTS = [
    f"{GAPT}.TypedGap.test_every_auto_role_passes_the_gap_test",
    f"{GAPT}.Classification.test_every_role_of_nas_yml_is_classified_and_nothing_else",
    f"{GAPT}.TagSets.test_shared_tags_are_never_skipped",
    f"{GAPT}.CredentialWiring.test_the_service_passes_both_files_as_credentials",
    f"{GAPT}.Canary.test_it_manages_one_file_under_the_docker_folder",
    f"{SAFE}.Backstop.test_a_command_task_that_check_mode_skipped_stops",
    f"{SAFE}.Scrub.test_the_threshold_is_eight_characters",
    f"{SAFE}.CallbackOutput.test_only_allowed_fields_appear_and_the_token_does_not",
    f"{SAFE}.RealAnsible.test_a_user_task_that_check_mode_reports_changed_stops",
]


def run_tests(env, names):
    return subprocess.run([sys.executable, "-m", "unittest", *names], cwd=REPO,
                          env={**os.environ, **env}, capture_output=True, text=True, timeout=500)


def build(tmp, edits):
    """Copies of what the edits touch, mutated; the environment pointing the tests at them."""
    env, copies = {}, {}
    for edit in edits:
        if edit[0] is ROLES or edit[0] == ROLES:
            _, relative, old, new = edit
            if "roles" not in copies:
                copies["roles"] = Path(tmp) / "roles"
                shutil.copytree(REPO / "roles", copies["roles"])
                env[ROLES[0]] = str(copies["roles"])
            target = Path(tmp) / relative
        else:
            (name, source), old, new = edit
            if name not in copies:
                copies[name] = Path(tmp) / name / Path(source).name  # the plugin keeps its file name
                copies[name].parent.mkdir()
                shutil.copy2(source, copies[name])
                env[name] = str(copies[name])
            target = copies[name]
        text = target.read_text()
        assert text.count(old) == 1, f"anchor {old!r} found {text.count(old)} times in {target.name}"
        target.write_text(text.replace(old, new))
    return env


class Mutants(unittest.TestCase):
    def test_control_unmodified_copies_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {}
            for name, source in (RUNNER, CALLBACK, AUTO, GAP):
                copy = Path(tmp) / name / Path(source).name
                copy.parent.mkdir()
                shutil.copy2(source, copy)
                env[name] = str(copy)
            roles = Path(tmp) / "roles"
            shutil.copytree(REPO / "roles", roles)
            env[ROLES[0]] = str(roles)
            done = run_tests(env, CONTROL_TESTS)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def red(self, group):
        survivors = []
        for name, (edits, tests) in MUTANTS[group].items():
            with self.subTest(mutant=name), tempfile.TemporaryDirectory() as tmp:
                env = build(tmp, edits)
                if run_tests(env, tests).returncode == 0:
                    survivors.append(name)
        self.assertEqual(survivors, [], "mutants that no test caught")

    def test_classification_mutants_go_red(self):
        self.red("classification")

    def test_gap_mutants_go_red(self):
        self.red("gap")

    def test_tag_set_mutants_go_red(self):
        self.red("tags")

    def test_backstop_mutants_go_red(self):
        self.red("backstop")

    def test_scrub_mutants_go_red(self):
        self.red("scrub")

    def test_callback_mutants_go_red(self):
        self.red("callback")

    def test_role_mutants_go_red(self):
        self.red("roles")


if __name__ == "__main__":
    unittest.main()
