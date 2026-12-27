"""Mutation checks for slice S1d (the offline, hash-pinned install): break each piece on purpose,
one named mutant per rule, and the test that guards it must go red.

    python3 -m unittest tests.test_nas_apply_s1d_mutants

A control first: the same tests against unmodified copies pass, so a red mutant means the break was
caught, not that the wiring is off. Each mutant is a copy in a temporary directory (originals are
never touched); the tests read the copy through NAS_APPLY_* variables. "Red" means the named tests
fail (not proven to fail on one assertion alone). `old`/`new` may be lists (several edits at once).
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
T = "tests.test_nas_apply_s1d"

TOOL = ("NAS_APPLY_CACHE_TOOL", REPO / "misc" / "collection-cache.py")
INSTALL = ("NAS_APPLY_INSTALL_TASKS", ROLE / "tasks" / "install_pinned.yml")
MAIN = ("NAS_APPLY_MAIN_TASKS", ROLE / "tasks" / "main.yml")
LOCK = ("NAS_APPLY_LOCK", REPO / "collections.lock")
CONFIG = ("NAS_APPLY_CONFIG_TPL", ROLE / "templates" / "config.ini.j2")
RUNNER = ("NAS_APPLY_RUNNER", ROLE / "files" / "nas-apply")

INSTALL_CASE = f"{T}.OfflineInstall"
CHECK_CASE = f"{T}.CacheCheck"
FILL_CASE = f"{T}.CacheFill"
PRE_CASE = f"{T}.PreflightLock"
STATIC = f"{T}.RoleStatic"
LOCKED = f"{T}.RepoLock"

# name: (file, old text(s), new text(s), the tests that must go red)
MUTANTS = {
    # --- the role: hashes, network, coverage ---
    "hash-not-checked": (
        INSTALL, ["        that: item.stat.checksum == item.item.sha256\n        fail_msg: \"{{ item.item.file }} does not match the lock (sha256). Nothing was installed.\"",
                  "        that: item.stat.checksum == item.item.sha256\n        fail_msg: \"{{ item.item.file }} does not match the lock after the copy (sha256). Nothing was installed.\""],
        ["        that: true\n        fail_msg: \"x\"", "        that: true\n        fail_msg: \"x\""],
        [f"{INSTALL_CASE}.test_a_tarball_that_does_not_match_the_lock_fails_closed"]),
    "hash-not-checked-after-the-copy": (
        INSTALL, "        that: item.stat.checksum == item.item.sha256\n        fail_msg: \"{{ item.item.file }} does not match the lock after the copy (sha256).",
        "        that: true\n        fail_msg: \"{{ item.item.file }} x (sha256).",
        [f"{STATIC}.test_the_hash_is_compared_with_the_lock_before_and_after_the_copy"]),
    "hash-not-checked-before-the-copy": (
        INSTALL, "        that: item.stat.checksum == item.item.sha256\n        fail_msg: \"{{ item.item.file }} does not match the lock (sha256).",
        "        that: true\n        fail_msg: \"{{ item.item.file }} x (sha256).",
        [f"{STATIC}.test_the_hash_is_compared_with_the_lock_before_and_after_the_copy"]),
    "missing-tarball-not-noticed": (
        INSTALL, "        that: item.stat.exists\n", "        that: true\n",
        [f"{INSTALL_CASE}.test_a_tarball_missing_from_the_cache_fails_closed"]),
    "network-install-attempted-from-requirements": (
        INSTALL, "{% for e in nas_apply_lock if e.kind == 'collection' %}{{ nas_apply_cache_path }}/{{ e.file }} {% endfor %}",
        "-r {{ nas_apply_ansible_dir }}/requirements.yml",
        [f"{INSTALL_CASE}.test_the_pinned_set_installs_from_the_cache_and_never_touches_the_network",
         f"{STATIC}.test_the_galaxy_commands_are_offline_tarball_installs_only"]),
    "install-not-offline": (
        INSTALL, "collection install --offline --no-deps", "collection install --no-deps",
        [f"{STATIC}.test_the_galaxy_commands_are_offline_tarball_installs_only"]),
    "installs-dependencies": (
        INSTALL, "collection install --offline --no-deps", "collection install --offline",
        [f"{STATIC}.test_the_galaxy_commands_are_offline_tarball_installs_only"]),
    "installs-from-the-users-cache-not-the-root-owned-copy": (
        INSTALL, "{% for e in nas_apply_lock if e.kind == 'collection' %}{{ nas_apply_cache_path }}/",
        "{% for e in nas_apply_lock if e.kind == 'collection' %}{{ nas_apply_cache_dir }}/",
        [f"{STATIC}.test_installs_read_only_the_root_owned_copies_never_the_users_cache"]),
    "role-version-not-pinned": (
        INSTALL, ",{{ item.version }},{{ item.name }}", ",,{{ item.name }}",
        [f"{INSTALL_CASE}.test_the_pinned_set_installs_from_the_cache_and_never_touches_the_network"]),
    "lock-coverage-not-checked": (
        INSTALL, "        (nas_apply_wanted | map(attribute='name')", "        true or (nas_apply_wanted | map(attribute='name')",
        [f"{INSTALL_CASE}.test_a_lock_that_misses_a_requirement_fails_closed",
         f"{INSTALL_CASE}.test_a_lock_of_another_version_than_requirements_fails_closed"]),
    "main-no-longer-installs": (
        MAIN, "install_pinned.yml", "other.yml",
        [f"{STATIC}.test_main_no_longer_installs_anything_from_requirements"]),
    "config-forgets-the-installed-lock": (
        CONFIG, "lock_installed = {{ nas_apply_ansible_dir }}/collections.lock\n", "",
        [f"{STATIC}.test_the_config_names_the_installed_lock_for_the_runner"]),
    # --- the lock in the repository ---
    "lock-missing-an-entry": (
        LOCK, '"requirement": "geerlingguy.nfs",', '"requirement": "geerlingguy.nfs-gone",',
        [f"{LOCKED}.test_the_lock_covers_requirements_exactly_with_the_same_versions"]),
    "lock-version-differs-from-requirements": (
        LOCK, '''"requirement": "ansible.posix",
      "version": "2.2.2",''', '''"requirement": "ansible.posix",
      "version": "2.2.3",''',
        [f"{LOCKED}.test_the_lock_covers_requirements_exactly_with_the_same_versions"]),
    "private-repo-content-in-the-lock": (
        LOCK, '"installed_version": "0.14.0",', '"installed_version": "0.14.0",\n      "galaxy_yml": "namespace: endora",',
        [f"{LOCKED}.test_the_lock_holds_hashes_names_and_versions_only"]),
    "lock-hash-not-a-hash": (
        LOCK, '"sha256": "044e522d5740caff63c169dc23ab03eed1c2fb4999eec97b2a25d8ab9f255065"', '"sha256": "044e522d"',
        [f"{LOCKED}.test_the_lock_holds_hashes_names_and_versions_only"]),
    # --- the cache tool ---
    "tool-accepts-a-new-hash-silently": (
        TOOL, "            if have and have[\"sha256\"] != digest and not args.relock:", "            if False:",
        [f"{FILL_CASE}.test_a_refetched_item_with_a_different_hash_is_refused_unless_relocked"]),
    "tool-trusts-a-tampered-cache-file": (
        TOOL, "                if sha256(path) != have[\"sha256\"]:", "                if False:",
        [f"{FILL_CASE}.test_a_cache_file_that_does_not_match_the_lock_is_refused_and_the_lock_is_kept"]),
    "tool-check-ignores-the-hash": (
        TOOL, "        elif sha256(path) != entry[\"sha256\"]:", "        elif False:",
        [f"{CHECK_CASE}.test_a_changed_tarball_fails"]),
    "tool-check-accepts-a-mismatched-version": (
        TOOL, "        if not entry or entry[\"version\"] != item[\"version\"]:", "        if not entry:",
        [f"{CHECK_CASE}.test_a_lock_entry_of_another_version_than_the_pin_fails"]),
    "tool-check-ignores-an-uncovered-lock-entry": (
        TOOL, "        if not any(i[\"requirement\"] == entry[\"requirement\"]", "        if False and not any(i[\"requirement\"] == entry[\"requirement\"]",
        [f"{CHECK_CASE}.test_a_lock_entry_that_nothing_asks_for_fails"]),
    "tool-accepts-a-tag-of-another-version": (
        TOOL, "    if want_version and version != want_version:", "    if False:",
        [f"{FILL_CASE}.test_a_tag_whose_version_is_not_the_pin_is_refused_and_no_lock_is_written"]),
    "tool-builds-the-private-collection-at-the-tip": (
        TOOL, "\"-o\", str(archive), commit, fragment]", "\"-o\", str(archive), \"HEAD\", fragment]",
        [f"{FILL_CASE}.test_the_private_collection_is_built_at_the_pinned_commit_not_the_tip"]),
    "tool-asks-galaxy-first-even-when-cached": (
        TOOL, "            if path.exists():\n                if sha256", "            if False:\n                if sha256",
        [f"{FILL_CASE}.test_a_second_run_changes_nothing_and_fetches_nothing"]),
    "tool-takes-any-source-name": (
        TOOL, "            if name not in SOURCES_USED:", "            if False:",
        [f"{FILL_CASE}.test_an_item_with_no_known_source_is_refused"]),
    "tool-records-the-wrong-source": (
        TOOL, "        return \"endora-local\", detail, path", "        return \"galaxy\", detail, path",
        [f"{FILL_CASE}.test_galaxy_down_fills_every_item_from_a_verified_fallback_and_locks_the_hashes"]),
    # --- the runner's pre-flight ---
    "runner-ignores-the-installed-lock": (
        RUNNER, "        if cfg.get(\"lock_installed\"):", "        if False:",
        [f"{PRE_CASE}.test_an_installed_lock_that_differs_from_the_approved_one_stops",
         f"{PRE_CASE}.test_a_missing_installed_lock_stops"]),
    "runner-accepts-requirements-the-lock-does-not-cover": (
        RUNNER, "        if sorted((e[\"requirement\"], str(e[\"version\"])) for e in entries) != wanted:", "        if False:",
        [f"{PRE_CASE}.test_requirements_that_the_lock_does_not_cover_stop"]),
    "runner-does-not-look-at-the-disk": (
        RUNNER, "            if not self.installed_matches(cfg, entry):", "            if False:",
        [f"{PRE_CASE}.test_a_collection_on_disk_of_another_version_stops",
         f"{PRE_CASE}.test_a_role_on_disk_of_another_version_stops"]),
}

CONTROL = {
    TOOL: [FILL_CASE, CHECK_CASE],
    INSTALL: [INSTALL_CASE, STATIC],
    MAIN: [STATIC],
    LOCK: [LOCKED],
    CONFIG: [STATIC],
    RUNNER: [PRE_CASE],
}


def run_tests(env_name, path, names):
    env = {**os.environ, env_name: str(path)}
    return subprocess.run([sys.executable, "-m", "unittest", *names], cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=560)


class Mutants(unittest.TestCase):
    def test_control_unmodified_copies_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            for (env_name, source), tests in CONTROL.items():
                copy = Path(tmp) / source.name
                shutil.copy2(source, copy)
                done = run_tests(env_name, copy, tests)
                self.assertEqual(done.returncode, 0, f"{env_name}\n{done.stdout}{done.stderr}")

    def test_every_mutant_goes_red(self):
        only = os.environ.get("S1D_MUTANTS")  # comma list, to split a long run
        survivors = []
        for name, ((env_name, source), old, new, tests) in MUTANTS.items():
            if only and name not in only.split(","):
                continue
            with self.subTest(mutant=name), tempfile.TemporaryDirectory() as tmp:
                copy = Path(tmp) / source.name
                shutil.copy2(source, copy)
                text = copy.read_text()
                olds, news = (old, new) if isinstance(old, list) else ([old], [new])
                for o, n in zip(olds, news):
                    self.assertEqual(text.count(o), 1, f"{name}: anchor not found exactly once: {o[:60]!r}")
                    text = text.replace(o, n)
                copy.write_text(text)
                done = run_tests(env_name, copy, tests)
                if done.returncode == 0:
                    survivors.append(name)
        self.assertEqual(survivors, [], "mutants that no test caught")


if __name__ == "__main__":
    unittest.main()
