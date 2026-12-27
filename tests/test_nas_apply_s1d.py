"""Slice S1d of the nas_apply auto-apply work: the runner installs its collections and roles from a
local, hash-pinned cache, never from the internet at apply time.

  1. `collections.lock`: every role and collection of requirements.yml with its version and the
     sha256 of its tarball. Hashes only: no code from any private repository enters this public repo.
  2. `misc/collection-cache.py` (`make collection-cache`, run as the normal user): fills a cache
     folder with the tarballs (Galaxy when it answers, else a verified fallback: upstream tag, or
     the local Endora clone at the pinned commit) and writes or checks the lock.
  3. The role copies the tarballs from the cache into a root-owned folder, checks every sha256
     against the lock and installs them offline; any mismatch or missing tarball fails closed.
  4. The runner's pre-flight: the installed set must equal the lock.

Everything is a fixture built at run time: upstream repositories, tarballs, a fake Galaxy, a
listener that counts connection attempts. Paths can point at a mutated copy (NAS_APPLY_* variables).
"""

import hashlib
import json
import os
import pwd
import grp
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path

import yaml

from tests import test_nas_apply as base
from tests.nas_apply_support import REPO, ROLE, need_ansible
from tests.test_nas_apply_s1c import WRAPPER

TOOL = Path(os.environ.get("NAS_APPLY_CACHE_TOOL", REPO / "misc" / "collection-cache.py"))
INSTALL = Path(os.environ.get("NAS_APPLY_INSTALL_TASKS", ROLE / "tasks" / "install_pinned.yml"))
MAIN = Path(os.environ.get("NAS_APPLY_MAIN_TASKS", ROLE / "tasks" / "main.yml"))
DEFAULTS = Path(os.environ.get("NAS_APPLY_ROLE_DEFAULTS", ROLE / "defaults" / "main.yml"))
CONFIG_TPL = Path(os.environ.get("NAS_APPLY_CONFIG_TPL", ROLE / "templates" / "config.ini.j2"))
LOCK = Path(os.environ.get("NAS_APPLY_LOCK", REPO / "collections.lock"))
REQUIREMENTS = Path(os.environ.get("NAS_APPLY_REQUIREMENTS", REPO / "requirements.yml"))
RUNNER = Path(os.environ.get("NAS_APPLY_RUNNER", ROLE / "files" / "nas-apply"))

LOCK_KEYS = {"kind", "name", "requirement", "version", "installed_version", "file", "sha256"}
GIT = shutil.which("git")
GALAXY = shutil.which("ansible-galaxy")
TMP = None
FX = {}


def sh(*cmd, cwd=None, env=None):
    done = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=env)
    if done.returncode:
        raise RuntimeError(f"{cmd}: {done.stdout}{done.stderr}")
    return done.stdout.strip()


def git(cwd, *args):
    return sh(GIT, "-c", "user.name=T", "-c", "user.email=t@example.com",
              "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args, cwd=cwd)


def put(root, files):
    for rel, text in files.items():
        path = Path(root) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


GALAXY_YML = ("namespace: {ns}\nname: {name}\nversion: {version}\nreadme: README.md\n"
              "authors:\n  - Someone\ndescription: fixture\nlicense:\n  - MIT\n")


def setUpModule():
    """Fixture upstreams: a collection and a role with tags, and a stand-in for the private repo."""
    global TMP
    base.setUpModule()
    TMP = tempfile.TemporaryDirectory()
    root = Path(TMP.name)
    # a collection with a tag
    coll = root / "up" / "fx-coll"
    coll.mkdir(parents=True)
    git(coll, "init", "-q", "-b", "main")
    put(coll, {"galaxy.yml": GALAXY_YML.format(ns="fx", name="coll", version="1.2.3"),
               "README.md": "fixture\n", "plugins/README.md": "x\n"})
    git(coll, "add", "-A")
    git(coll, "commit", "-q", "-m", "release")
    git(coll, "tag", "1.2.3")
    # a role with a tag
    role = root / "up" / "fx-role"
    role.mkdir(parents=True)
    git(role, "init", "-q", "-b", "main")
    put(role, {"meta/main.yml": "galaxy_info:\n  author: x\n  description: x\n  license: MIT\n"
                                "  min_ansible_version: '2.1'\n  platforms: []\ndependencies: []\n",
               "tasks/main.yml": "---\n- name: noop\n  ansible.builtin.debug:\n    msg: hi\n"})
    git(role, "add", "-A")
    git(role, "commit", "-q", "-m", "release")
    git(role, "tag", "2.0.0")
    # the stand-in for the private repository: one pinned commit, then a later one
    private = root / "up" / "private-repo"
    private.mkdir(parents=True)
    git(private, "init", "-q", "-b", "main")
    put(private, {"deploy/ansible/collection/galaxy.yml":
                  GALAXY_YML.format(ns="endora", name="homelab", version="0.9.0"),
                  "deploy/ansible/collection/README.md": "fixture\n",
                  "deploy/ansible/collection/roles/pinned_marker/tasks/main.yml": "---\n- meta: noop\n"})
    git(private, "add", "-A")
    git(private, "commit", "-q", "-m", "pinned")
    pinned = git(private, "rev-parse", "HEAD")
    put(private, {"deploy/ansible/collection/roles/later_marker/tasks/main.yml": "---\n- meta: noop\n"})
    git(private, "add", "-A")
    git(private, "commit", "-q", "-m", "later")
    FX.update(coll=coll, role=role, private=private, pinned=pinned, root=root)
    requirements = {
        "roles": [{"name": "fx.role", "version": "2.0.0"}],
        "collections": [
            {"name": "fx.coll", "version": "1.2.3"},
            {"name": "https://example.invalid/Endora.git#/deploy/ansible/collection/",
             "type": "git", "version": pinned},
        ],
    }
    FX["requirements"] = requirements
    FX["sources"] = {"fx.coll": {"kind": "collection", "repo": str(coll), "tag": "{version}"},
                     "fx.role": {"kind": "role", "repo": str(role), "tag": "{version}"}}
    # a prebuilt "Galaxy answer" for the collection
    built = root / "galaxy-answer"
    built.mkdir()
    sh(GALAXY, "collection", "build", "--output-path", str(built), str(coll))
    FX["galaxy_tar"] = next(built.glob("fx-coll-*.tar.gz"))
    FX["shim_up"] = shim(root / "shim-up", up=True)
    FX["shim_down"] = shim(root / "shim-down", up=False)


def tearDownModule():
    TMP.cleanup()
    base.tearDownModule()


def shim(folder, up):
    """A stand-in ansible-galaxy: `collection download` is the fake Galaxy (answers or is down, 503);
    anything else goes to the real one. Every call is logged to <folder>/calls.log."""
    folder.mkdir(parents=True)
    script = folder / "ansible-galaxy"
    answer = (f'cp "{FX["galaxy_tar"]}" "$out/fx-coll-1.2.3.tar.gz"; exit 0' if up
              else 'echo "ERROR! HTTP Error 503: Service Unavailable" >&2; exit 1')
    script.write_text(f'''#!/bin/sh
echo "$*" >> "{folder}/calls.log"
if [ "$1" = collection ] && [ "$2" = download ]; then
  out=""; while [ $# -gt 0 ]; do [ "$1" = -p ] && out="$2"; shift; done
  {answer}
fi
exec "{GALAXY}" "$@"
''')
    script.chmod(0o755)
    return script


def calls(shim_path):
    log = Path(shim_path).parent / "calls.log"
    return log.read_text().splitlines() if log.exists() else []


def clear_calls(shim_path):
    log = Path(shim_path).parent / "calls.log"
    if log.exists():
        log.unlink()


class Work:
    """One scratch folder per test: requirements.yml, sources.json, lock, cache."""

    def __init__(self, test):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.requirements = self.root / "requirements.yml"
        self.requirements.write_text(yaml.safe_dump(FX["requirements"]))
        self.sources = self.root / "sources.json"
        self.sources.write_text(json.dumps(FX["sources"]))
        self.lock = self.root / "collections.lock"
        self.cache = self.root / "cache"

    def tool(self, *extra, galaxy=None, local_repo=True, requirements=None, sources=None):
        cmd = [sys.executable, str(TOOL),
               "--requirements", str(requirements or self.requirements),
               "--lock", str(self.lock), "--cache", str(self.cache),
               "--sources", str(sources or self.sources),
               "--ansible-galaxy", str(galaxy or FX["shim_down"])]
        if local_repo:
            cmd += ["--local-repo", str(FX["private"])]
        return subprocess.run([*cmd, *extra], capture_output=True, text=True, timeout=300)

    def entries(self):
        return json.loads(self.lock.read_text())["entries"]

    def entry(self, name):
        return next(e for e in self.entries() if e["name"] == name)

    def sources_tsv(self):
        rows = [line.split("\t") for line in (self.cache / "SOURCES.tsv").read_text().splitlines()]
        return {row[0]: row for row in rows if row and not row[0].startswith("#")}


# ---- the cache tool ------------------------------------------------------------------------------


class CacheFill(unittest.TestCase):
    def setUp(self):
        self.w = Work(self)
        clear_calls(FX["shim_up"])
        clear_calls(FX["shim_down"])

    def fill(self, **kw):
        done = self.w.tool(**kw)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done

    def test_galaxy_down_fills_every_item_from_a_verified_fallback_and_locks_the_hashes(self):
        done = self.fill()
        self.assertIn("Galaxy is not answering", done.stdout)
        entries = {e["name"]: e for e in self.w.entries()}
        self.assertEqual(set(entries), {"fx.coll", "fx.role", "endora.homelab"})
        for entry in entries.values():
            self.assertEqual(set(entry), LOCK_KEYS)
            self.assertEqual(entry["sha256"], sha256(self.w.cache / entry["file"]), entry)
        self.assertEqual(entries["endora.homelab"]["requirement"],
                         "https://example.invalid/Endora.git#/deploy/ansible/collection/")
        self.assertEqual(entries["endora.homelab"]["version"], FX["pinned"])
        self.assertEqual(entries["endora.homelab"]["installed_version"], "0.9.0")
        self.assertEqual(entries["fx.coll"]["installed_version"], "1.2.3")
        self.assertEqual(entries["fx.role"]["kind"], "role")
        sources = {Path(r[0]).name: r[2] for r in self.w.sources_tsv().values()}
        self.assertEqual(sources[entries["fx.coll"]["file"]], "github-tag")
        self.assertEqual(sources[entries["fx.role"]["file"]], "github-tag")
        self.assertEqual(sources[entries["endora.homelab"]["file"]], "endora-local")

    def test_the_private_collection_is_built_at_the_pinned_commit_not_the_tip(self):
        self.fill()
        tar = self.w.cache / self.w.entry("endora.homelab")["file"]
        with tarfile.open(tar) as t:
            names = t.getnames()
        self.assertTrue(any("pinned_marker" in n for n in names), names)
        self.assertFalse(any("later_marker" in n for n in names), names)

    def test_a_galaxy_answer_is_used_and_recorded_as_galaxy(self):
        self.fill(galaxy=FX["shim_up"])
        entry = self.w.entry("fx.coll")
        self.assertEqual(entry["sha256"], sha256(FX["galaxy_tar"]))
        row = self.w.sources_tsv()[entry["file"]]
        self.assertEqual(row[2], "galaxy")

    def test_a_second_run_changes_nothing_and_fetches_nothing(self):
        self.fill()
        before = self.w.lock.read_bytes()
        clear_calls(FX["shim_down"])
        done = self.fill()
        self.assertEqual(self.w.lock.read_bytes(), before)
        self.assertEqual([c for c in calls(FX["shim_down"]) if c.startswith("collection download")], [])
        self.assertIn("already in the cache", done.stdout)

    def test_every_tarball_installs_offline_into_an_empty_folder(self):
        self.fill()
        out = self.w.root / "probe"
        files = [str(self.w.cache / e["file"]) for e in self.w.entries() if e["kind"] == "collection"]
        sh(GALAXY, "collection", "install", "--offline", "--no-deps", "-p", str(out), *files)
        self.assertTrue((out / "ansible_collections" / "endora" / "homelab" / "MANIFEST.json").is_file())

    def test_a_cache_file_that_does_not_match_the_lock_is_refused_and_the_lock_is_kept(self):
        self.fill()
        before = self.w.lock.read_bytes()
        victim = self.w.cache / self.w.entry("fx.role")["file"]
        victim.write_bytes(victim.read_bytes() + b"tamper")
        done = self.w.tool()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("does not match the lock", done.stdout + done.stderr)
        self.assertEqual(self.w.lock.read_bytes(), before)

    def test_a_refetched_item_with_a_different_hash_is_refused_unless_relocked(self):
        self.fill()
        entries = json.loads(self.w.lock.read_text())
        for e in entries["entries"]:
            if e["name"] == "fx.role":
                e["sha256"] = "0" * 64
                (self.w.cache / e["file"]).unlink()
        self.w.lock.write_text(json.dumps(entries))
        refused = self.w.tool()
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("differs from the lock", refused.stdout + refused.stderr)
        self.assertEqual(self.w.entry("fx.role")["sha256"], "0" * 64)
        self.assertFalse((self.w.cache / "fx.role-2.0.0.tar.gz").exists(), "a refused item entered the cache")
        self.assertEqual(self.w.tool("--relock").returncode, 0)
        self.assertNotEqual(self.w.entry("fx.role")["sha256"], "0" * 64)

    def test_a_tag_whose_version_is_not_the_pin_is_refused_and_no_lock_is_written(self):
        reqs = {"collections": [{"name": "fx.coll", "version": "1.2.4"}]}
        self.w.requirements.write_text(yaml.safe_dump(reqs))
        self.w.sources.write_text(json.dumps(
            {"fx.coll": {"kind": "collection", "repo": str(FX["coll"]), "tag": "1.2.3"}}))
        done = self.w.tool()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("1.2.3", done.stdout + done.stderr)
        self.assertFalse(self.w.lock.exists())

    def test_a_source_marked_stamp_version_builds_the_pinned_version_and_says_so(self):
        reqs = {"collections": [{"name": "fx.coll", "version": "1.2.4"}]}
        self.w.requirements.write_text(yaml.safe_dump(reqs))
        marked = {"fx.coll": {**FX["sources"]["fx.coll"], "tag": "1.2.3", "stamp_version": True}}
        self.w.sources.write_text(json.dumps(marked))
        self.fill()
        self.assertEqual(self.w.entry("fx.coll")["installed_version"], "1.2.4")
        row = self.w.sources_tsv()[self.w.entry("fx.coll")["file"]]
        self.assertIn("galaxy.yml said 1.2.3, stamped 1.2.4", row[3])

    def test_a_pinned_commit_missing_from_the_local_clone_is_refused(self):
        reqs = {"collections": [{"name": "https://example.invalid/E.git#/deploy/ansible/collection/",
                                 "type": "git", "version": "1" * 40}]}
        self.w.requirements.write_text(yaml.safe_dump(reqs))
        done = self.w.tool()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("pinned commit", done.stdout + done.stderr)
        self.assertFalse(self.w.lock.exists())

    def test_the_private_collection_with_no_local_clone_named_is_a_plain_refusal(self):
        done = self.w.tool(local_repo=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("--local-repo", done.stdout + done.stderr)

    def test_an_item_with_no_known_source_is_refused(self):
        self.w.sources.write_text(json.dumps({"fx.coll": FX["sources"]["fx.coll"]}))
        done = self.w.tool()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("fx.role", done.stdout + done.stderr)
        self.assertIn("no known source", done.stdout + done.stderr)

    def test_the_lock_holds_hashes_and_names_only(self):
        self.fill()
        for entry in self.w.entries():
            self.assertEqual(set(entry), LOCK_KEYS)
            for value in entry.values():
                self.assertLess(len(value), 200)
        self.assertEqual([e["name"] for e in self.w.entries()],
                         sorted(e["name"] for e in self.w.entries()), "not in a stable order")

    def test_the_cache_is_filled_by_the_normal_user_and_files_are_not_group_writable(self):
        self.fill()
        for p in self.w.cache.iterdir():
            self.assertEqual(p.stat().st_uid, os.getuid())
            self.assertFalse(p.stat().st_mode & (stat.S_IWGRP | stat.S_IWOTH), p)


class CacheCheck(unittest.TestCase):
    def setUp(self):
        self.w = Work(self)
        done = self.w.tool()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        clear_calls(FX["shim_down"])

    def check(self):
        return self.w.tool("--check")

    def test_a_good_cache_passes_and_makes_no_network_call(self):
        done = self.check()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(calls(FX["shim_down"]), [])

    def test_a_missing_tarball_fails(self):
        (self.w.cache / self.w.entry("fx.coll")["file"]).unlink()
        done = self.check()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("missing", done.stdout + done.stderr)

    def test_a_changed_tarball_fails(self):
        victim = self.w.cache / self.w.entry("endora.homelab")["file"]
        victim.write_bytes(b"not the collection")
        done = self.check()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("does not match the lock", done.stdout + done.stderr)

    def test_a_lock_missing_an_entry_fails(self):
        data = json.loads(self.w.lock.read_text())
        data["entries"] = [e for e in data["entries"] if e["name"] != "fx.role"]
        self.w.lock.write_text(json.dumps(data))
        done = self.check()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("not in the lock", done.stdout + done.stderr)

    def test_a_lock_entry_of_another_version_than_the_pin_fails(self):
        data = json.loads(self.w.lock.read_text())
        for e in data["entries"]:
            if e["name"] == "fx.coll":
                e["version"] = "1.2.9"
        self.w.lock.write_text(json.dumps(data))
        done = self.check()
        self.assertNotEqual(done.returncode, 0)

    def test_a_lock_entry_that_nothing_asks_for_fails(self):
        data = json.loads(self.w.lock.read_text())
        data["entries"].append({**data["entries"][0], "name": "x.extra", "requirement": "x.extra"})
        self.w.lock.write_text(json.dumps(data))
        done = self.check()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("nothing asks for", done.stdout + done.stderr)

    def test_a_missing_lock_fails(self):
        self.w.lock.unlink()
        self.assertNotEqual(self.check().returncode, 0)


# ---- the repository's own lock and the tool's source table ---------------------------------------


def requirement_pairs():
    data = yaml.safe_load(REQUIREMENTS.read_text())
    return sorted((e["name"], str(e["version"]))
                  for e in (data.get("roles") or []) + (data.get("collections") or []))


class RepoLock(unittest.TestCase):
    def test_the_lock_covers_requirements_exactly_with_the_same_versions(self):
        data = json.loads(LOCK.read_text())
        pairs = sorted((e["requirement"], e["version"]) for e in data["entries"])
        self.assertEqual(pairs, requirement_pairs())

    def test_the_lock_holds_hashes_names_and_versions_only(self):
        data = json.loads(LOCK.read_text())
        self.assertEqual(set(data), {"entries"})
        for e in data["entries"]:
            self.assertEqual(set(e), LOCK_KEYS, e)
            self.assertRegex(e["sha256"], r"^[0-9a-f]{64}$")
            self.assertRegex(e["file"], r"^[A-Za-z0-9._+-]+\.tar\.gz$")
            self.assertIn(e["kind"], ("collection", "role"))
            for value in e.values():
                self.assertLess(len(value), 200, "a lock value is too long to be a name or a hash")
        files = [e["file"] for e in data["entries"]]
        self.assertEqual(len(files), len(set(files)))
        self.assertRegex(LOCK.read_text(), r"\A\{\n")

    def test_no_tarball_or_collection_code_is_tracked_in_this_public_repo(self):
        listed = subprocess.run([GIT, "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                                cwd=REPO, capture_output=True, text=True).stdout.split("\0")
        tarballs = [p for p in listed if p.endswith((".tar.gz", ".tgz", ".tar"))]
        self.assertEqual(tarballs, [])
        self.assertFalse([p for p in listed if p.startswith(("collections/", "cache/", "ansible_collections/"))])

    def test_the_tools_table_knows_a_source_for_every_non_git_requirement(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("collection_cache_under_test", str(TOOL))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        data = yaml.safe_load(REQUIREMENTS.read_text())
        for entry in (data.get("roles") or []) + (data.get("collections") or []):
            if entry.get("type") == "git":
                continue
            self.assertIn(entry["name"], module.SOURCES, entry)
        for name, spec in module.SOURCES.items():
            self.assertTrue(spec["repo"].startswith("https://github.com/"), name)

    def test_the_cache_folder_and_tarballs_are_not_committed_by_accident(self):
        self.assertIn("ansible-cache", (REPO / ".gitignore").read_text())


# ---- the role's offline install ------------------------------------------------------------------


def current_owner():
    return pwd.getpwuid(os.getuid()).pw_name, grp.getgrgid(os.getgid()).gr_name


class Listener:
    """Counts connection attempts to a local port: the stand-in for 'the internet'."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.count = 0
        self.stop = False
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        self.sock.settimeout(0.2)
        while not self.stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                continue
            self.count += 1
            conn.close()

    def close(self):
        self.stop = True
        self.thread.join(2)
        self.sock.close()


class OfflineInstall(unittest.TestCase):
    """Run the role's install tasks (as the owner of a scratch folder, no root) on localhost."""

    def setUp(self):
        need_ansible()
        self.w = Work(self)
        done = self.w.tool()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.venv = self.w.root / "venv"
        (self.venv / "bin").mkdir(parents=True)
        (self.venv / "bin" / "ansible-galaxy").symlink_to(GALAXY)
        self.lib = self.w.root / "lib"
        self.lib.mkdir()
        user, group = current_owner()
        self.vars = {
            "nas_apply_requirements_file": str(self.w.requirements),
            "nas_apply_lock_file": str(self.w.lock),
            "nas_apply_cache_dir": str(self.w.cache),
            "nas_apply_lib_dir": str(self.lib),
            "nas_apply_ansible_dir": str(self.lib / "ansible"),
            "nas_apply_collections_path": str(self.lib / "ansible" / "collections"),
            "nas_apply_roles_path": str(self.lib / "ansible" / "roles"),
            "nas_apply_cache_path": str(self.lib / "cache"),
            "nas_apply_requirements_stamp": str(self.lib / "ansible" / "requirements.sha256"),
            "nas_apply_venv": str(self.venv),
            "nas_apply_file_owner": user,
            "nas_apply_file_group": group,
        }
        (self.lib / "ansible").mkdir()
        self.listener = Listener()
        self.addCleanup(self.listener.close)

    def play(self, extra=None):
        play = [{"hosts": "localhost", "connection": "local", "gather_facts": False,
                 "vars": {**self.vars, **(extra or {})},
                 "tasks": [{"ansible.builtin.include_tasks": str(INSTALL)}]}]
        path = self.w.root / "play.yml"
        path.write_text(yaml.safe_dump(play))
        proxy = f"http://127.0.0.1:{self.listener.port}"
        env = {**os.environ, "ANSIBLE_NOCOLOR": "1", "HOME": str(self.w.root),
               "HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "http_proxy": proxy, "https_proxy": proxy,
               "ALL_PROXY": proxy, "NO_PROXY": "", "no_proxy": "",
               "ANSIBLE_LOCALHOST_WARNING": "False", "ANSIBLE_INVENTORY_UNPARSED_WARNING": "False"}
        return subprocess.run(
            [shutil.which("ansible-playbook"), "-i", "localhost,", str(path)],
            capture_output=True, text=True, env=env, timeout=300)

    def installed(self, *parts):
        return (self.lib / "ansible" / Path(*parts))

    def assertFailedClosed(self, done, words):
        self.assertNotEqual(done.returncode, 0, done.stdout)
        # the words must be in the failure message itself, not in the task excerpt ansible prints
        failures = "\n".join(line for line in done.stdout.splitlines()
                             if line.startswith(("fatal:", "failed:")))
        self.assertIn(words, failures, done.stdout)
        self.assertFalse(self.installed("collections", "ansible_collections").exists(),
                         "something was installed from a failed check")
        self.assertFalse(self.installed("roles", "fx.role").exists())
        self.assertFalse((self.lib / "ansible" / "collections.lock").exists())
        self.assertFalse((self.lib / "ansible" / "requirements.sha256").exists())

    def test_the_pinned_set_installs_from_the_cache_and_never_touches_the_network(self):
        done = self.play()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        for ns, name, version in (("fx", "coll", "1.2.3"), ("endora", "homelab", "0.9.0")):
            manifest = self.installed("collections", "ansible_collections", ns, name, "MANIFEST.json")
            self.assertEqual(json.loads(manifest.read_text())["collection_info"]["version"], version)
        info = self.installed("roles", "fx.role", "meta", ".galaxy_install_info").read_text()
        self.assertIn("version: 2.0.0", info)
        self.assertEqual(self.installed("collections.lock").read_bytes(), self.w.lock.read_bytes())
        self.assertEqual(sorted(p.name for p in (self.lib / "cache").iterdir()),
                         sorted(e["file"] for e in self.w.entries()))
        self.assertEqual(self.listener.count, 0, "the install tried to reach the network")

    def test_a_second_run_changes_nothing(self):
        self.assertEqual(self.play().returncode, 0)
        done = self.play()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("changed=0", done.stdout)

    def test_a_tarball_that_does_not_match_the_lock_fails_closed(self):
        victim = self.w.cache / self.w.entry("fx.coll")["file"]
        victim.write_bytes(victim.read_bytes() + b"x")
        done = self.play()
        self.assertFailedClosed(done, "does not match the lock")

    def test_a_tarball_missing_from_the_cache_fails_closed(self):
        (self.w.cache / self.w.entry("endora.homelab")["file"]).unlink()
        done = self.play()
        self.assertFailedClosed(done, "missing from the cache")

    def test_a_lock_that_misses_a_requirement_fails_closed(self):
        data = json.loads(self.w.lock.read_text())
        data["entries"] = [e for e in data["entries"] if e["name"] != "fx.role"]
        self.w.lock.write_text(json.dumps(data))
        done = self.play()
        self.assertFailedClosed(done, "does not cover")

    def test_a_lock_of_another_version_than_requirements_fails_closed(self):
        data = json.loads(self.w.lock.read_text())
        for e in data["entries"]:
            if e["name"] == "fx.coll":
                e["version"] = "1.2.9"
        self.w.lock.write_text(json.dumps(data))
        done = self.play()
        self.assertFailedClosed(done, "does not cover")

    def test_a_missing_lock_fails_closed_with_a_plain_line(self):
        self.w.lock.unlink()
        done = self.play()
        self.assertFailedClosed(done, "collections.lock is missing")

    def test_a_changed_lock_replaces_the_old_install_from_empty_folders(self):
        self.assertEqual(self.play().returncode, 0)
        stale = self.installed("collections", "ansible_collections", "stale")
        stale.mkdir(parents=True)
        (stale / "x").write_text("x")
        # a new lock hash for the same pins (as after a relock)
        self.w.lock.write_text(self.w.lock.read_text() + "\n")
        done = self.play()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse(stale.exists(), "old install not replaced")


class RoleStatic(unittest.TestCase):
    def tasks(self, path):
        def walk(items):
            for task in items:
                if "block" in task:
                    yield from walk(task["block"])
                yield task
        return list(walk(yaml.safe_load(path.read_text())))

    def test_main_no_longer_installs_anything_from_requirements(self):
        text = MAIN.read_text()
        self.assertNotIn("ansible-galaxy", text)
        self.assertIn("install_pinned.yml", text)

    def test_the_galaxy_commands_are_offline_tarball_installs_only(self):
        commands = [json.dumps(t) for t in self.tasks(INSTALL)
                    if "ansible-galaxy" in json.dumps(t) and "ansible.builtin.command" in t]
        joined = "\n".join(commands)
        self.assertIn("collection install", joined)
        self.assertIn("role install", joined)
        self.assertIn("--offline", joined)
        self.assertIn("--no-deps", joined)
        for banned in ("--force", "-r ", "--upgrade", "requirements.yml", "http://", "https://", "git+"):
            self.assertNotIn(banned, joined)

    def test_installs_read_only_the_root_owned_copies_never_the_users_cache(self):
        for task in self.tasks(INSTALL):
            if "ansible.builtin.command" in task and "ansible-galaxy" in json.dumps(task):
                text = json.dumps(task)
                self.assertIn("nas_apply_cache_path", text)
                self.assertNotIn("nas_apply_cache_dir", text)

    def test_every_install_waits_for_the_hash_check_of_the_root_owned_copy(self):
        names = [t.get("name", "") for t in self.tasks(INSTALL)]
        checked = max(i for i, n in enumerate(names) if "copies in the root-owned folder" in n)
        for i, task in enumerate(self.tasks(INSTALL)):
            if "ansible.builtin.command" in task and "ansible-galaxy" in json.dumps(task):
                self.assertGreater(i, checked)

    def test_the_hash_is_compared_with_the_lock_before_and_after_the_copy(self):
        tasks = self.tasks(INSTALL)
        copy = next(i for i, t in enumerate(tasks) if "ansible.builtin.copy" in t
                    and t["ansible.builtin.copy"].get("remote_src"))
        hashed = [i for i, t in enumerate(tasks) if "ansible.builtin.assert" in t
                  and "checksum" in json.dumps(t["ansible.builtin.assert"]["that"])
                  and "sha256" in json.dumps(t["ansible.builtin.assert"]["that"])]
        self.assertTrue([i for i in hashed if i < copy], "no hash check before the copy")
        self.assertTrue([i for i in hashed if i > copy], "no hash check after the copy")

    def test_the_config_names_the_installed_lock_for_the_runner(self):
        self.assertRegex(CONFIG_TPL.read_text(),
                         r"(?m)^lock_installed = \{\{ nas_apply_ansible_dir \}\}/collections\.lock$")

    def test_the_cache_dir_default_and_the_root_owned_copy_folder(self):
        defaults = yaml.safe_load(DEFAULTS.read_text())
        self.assertEqual(defaults["nas_apply_cache_dir"], "/mnt/archive/ansible-cache")
        self.assertEqual(defaults["nas_apply_cache_path"], "{{ nas_apply_lib_dir }}/cache")
        self.assertEqual(defaults["nas_apply_lib_dir"], "/usr/local/lib/nas-apply")
        self.assertEqual(defaults["nas_apply_file_owner"], "root")

    def test_make_run_skips_the_internet_installs_only_when_offline_is_asked(self):
        online = subprocess.run(["make", "-n", "run-steps", "TAGS=x"], cwd=REPO, capture_output=True, text=True)
        offline = subprocess.run(["make", "-n", "run-steps", "TAGS=x", "OFFLINE=1"], cwd=REPO,
                                 capture_output=True, text=True)
        self.assertIn("ansible-galaxy collection install -r requirements.yml --force", online.stdout)
        self.assertIn("ansible-galaxy role install -r requirements.yml", online.stdout)
        self.assertNotIn("ansible-galaxy", offline.stdout.replace("not installing", ""))
        self.assertIn("git pull --ff-only", offline.stdout)
        self.assertIn("--check", offline.stdout)

    def test_make_target_runs_the_tool_with_a_cache_and_a_local_clone(self):
        makefile = (REPO / "Makefile").read_text()
        self.assertIn("collection-cache:", makefile)
        self.assertIn("misc/collection-cache.py", makefile)
        self.assertIn("/mnt/archive/ansible-cache", makefile)
        self.assertIn("--local-repo", makefile)


# ---- the runner's pre-flight: the installed set equals the lock ----------------------------------

REQS = ("---\nroles:\n  - name: fx.role\n    version: 2.0.0\ncollections:\n"
        "  - name: fx.coll\n    version: 1.2.3\n"
        "  - name: https://example.invalid/E.git#/deploy/ansible/collection/\n    type: git\n"
        f"    version: {'a' * 40}\n")


def lock_text(**changes):
    entries = [
        {"kind": "collection", "name": "endora.homelab", "version": "a" * 40,
         "requirement": "https://example.invalid/E.git#/deploy/ansible/collection/",
         "installed_version": "0.9.0", "file": "endora-homelab-0.9.0-aaaaaaaaaaaa.tar.gz",
         "sha256": "1" * 64},
        {"kind": "collection", "name": "fx.coll", "version": "1.2.3", "requirement": "fx.coll",
         "installed_version": "1.2.3", "file": "fx-coll-1.2.3.tar.gz", "sha256": "2" * 64},
        {"kind": "role", "name": "fx.role", "version": "2.0.0", "requirement": "fx.role",
         "installed_version": "2.0.0", "file": "fx.role-2.0.0.tar.gz", "sha256": "3" * 64},
    ]
    for entry in entries:
        entry.update(changes.get(entry["name"], {}))
    return json.dumps({"entries": entries}, indent=2) + "\n"


class PreflightLock(base.RunnerCase):
    def setUp(self):
        super().setUp()
        self.lock = lock_text()
        self.base = self.w.commit({"requirements.yml": REQS, "collections.lock": self.lock})
        self.w.runner("baseline", self.base)
        self.wrapper = self.w.root / "wrapper"
        self.wrapper.write_text(WRAPPER)
        self.wrapper.chmod(0o755)
        self.env_log = self.w.root / "env.log"
        self.w.env.update(STUB=str(self.w.stub), FAKE_ENV_LOG=str(self.env_log))
        self.collections = self.w.root / "collections"
        self.roles = self.w.root / "roles-installed"
        self.installed_lock = self.w.root / "installed.lock"
        self.installed_lock.write_text(self.lock)
        self.install_set("fx", "coll", "1.2.3")
        self.install_set("endora", "homelab", "0.9.0")
        self.install_role("fx.role", "2.0.0")
        self.change = {"roles/auto_role/tasks/main.yml": "---\n# new\n"}

    def install_set(self, ns, name, version):
        folder = self.collections / "ansible_collections" / ns / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "MANIFEST.json").write_text(json.dumps({"collection_info": {"version": version}}))

    def install_role(self, name, version):
        folder = self.roles / name / "meta"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / ".galaxy_install_info").write_text(f"install_date: x\nversion: {version}\n")

    def go(self, files=None, trailer=None, **config):
        config.setdefault("ansible_playbook", self.wrapper)
        config.setdefault("lock_installed", self.installed_lock)
        config.setdefault("collections_path", self.collections)
        config.setdefault("roles_path", self.roles)
        self.w.write_config(**config)
        self.w.set_scenario(check_changed=1)
        self.approve({**self.change, **(files or {})}, "approved/20261226T010000Z", trailer=trailer)
        return self.w.run()

    def stops(self, done):
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.w.called(), [], "ansible ran")
        self.assertEqual(self.w.applied(), self.base)
        self.assertIn("collections check", self.w.status())
        self.assertIn("nothing changed", self.w.status())

    def test_the_installed_set_equal_to_the_lock_runs(self):
        done = self.go()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("apply", [c["phase"] for c in self.w.called()])

    def test_an_installed_lock_that_differs_from_the_approved_one_stops(self):
        self.installed_lock.write_text(lock_text(**{"fx.coll": {"sha256": "9" * 64}}))
        self.stops(self.go())

    def test_a_missing_installed_lock_stops(self):
        self.installed_lock.unlink()
        self.stops(self.go())

    def test_an_approved_change_of_the_lock_not_yet_installed_stops(self):
        new = lock_text(**{"fx.coll": {"sha256": "9" * 64}})
        self.stops(self.go(files={"collections.lock": new}, trailer="Hold-cleared: yes"))

    def test_requirements_that_the_lock_does_not_cover_stop(self):
        changed = REQS.replace("version: 1.2.3", "version: 1.2.4")
        self.stops(self.go(files={"requirements.yml": changed}, trailer="Hold-cleared: yes"))

    def test_a_missing_lock_in_the_approved_commit_stops(self):
        self.base = self.w.commit({"collections.lock": None})
        self.w.runner("baseline", self.base)
        self.stops(self.go())

    def test_a_collection_on_disk_of_another_version_stops(self):
        self.install_set("fx", "coll", "1.2.0")
        self.stops(self.go())

    def test_a_collection_missing_on_disk_stops(self):
        shutil.rmtree(self.collections / "ansible_collections" / "endora")
        self.stops(self.go())

    def test_a_role_on_disk_of_another_version_stops(self):
        self.install_role("fx.role", "1.0.0")
        self.stops(self.go())

    def test_a_role_missing_on_disk_stops(self):
        shutil.rmtree(self.roles / "fx.role")
        self.stops(self.go())

    def test_without_the_new_key_nothing_new_is_asked(self):
        self.w.write_config(ansible_playbook=self.wrapper)
        self.w.set_scenario(check_changed=1)
        self.approve(self.change, "approved/20261226T010000Z")
        done = self.w.run()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
