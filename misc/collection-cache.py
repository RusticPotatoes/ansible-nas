#!/usr/bin/env python3
"""Fill (or check) the local cache of the tarballs the NAS runner installs from.

    make collection-cache            # run as the normal user, never root

The runner never installs from the internet when it applies: the nas_apply role copies tarballs from
this cache into a root-owned folder, checks every sha256 against `collections.lock` and installs
them offline. This script is the one place that reaches out, once, by hand:

  * a collection: Galaxy when it answers, else a verified fallback (the upstream repository's tag,
    built with `ansible-galaxy collection build`);
  * a role: the upstream repository's tag, as a `git archive` (the bytes depend only on the commit);
  * the Endora collection (a git source in requirements.yml, from a private repository): built from a
    LOCAL clone at the pinned commit (`git archive` of the collection folder, then
    `ansible-galaxy collection build`). Nothing is downloaded and nothing is pushed.

`collections.lock` holds only names, versions, file names and sha256: no code from any repository.
Where each item came from is written to <cache>/SOURCES.tsv (outside the repository).

A cache file or a freshly fetched item whose hash differs from the lock is refused (fail closed);
`--relock` accepts the new hash on purpose. `--check` verifies the cache against the lock and
requirements without touching the network.
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

import yaml

# Public upstream of every non-git requirement: only github.com repositories, one tag each. The
# tag is a template over the pinned version. New requirements need a line here (a test says so).
SOURCES = {
    "ansible.posix": {"kind": "collection", "repo": "https://github.com/ansible-collections/ansible.posix",
                      "tag": "{version}"},
    "community.docker": {"kind": "collection", "repo": "https://github.com/ansible-collections/community.docker",
                         "tag": "{version}"},
    "community.general": {"kind": "collection", "repo": "https://github.com/ansible-collections/community.general",
                          "tag": "{version}"},
    # upstream's galaxy.yml keeps the previous number at tag v3.5.1 (3.5.0) and its release job stamps
    # the published version, so the build does the same (and says so in SOURCES.tsv).
    "vladgh.samba": {"kind": "collection", "repo": "https://github.com/vladgh/ansible-collection-vladgh-samba",
                     "tag": "v{version}", "stamp_version": True},
    "geerlingguy.docker": {"kind": "role", "repo": "https://github.com/geerlingguy/ansible-role-docker",
                           "tag": "{version}"},
    "geerlingguy.nfs": {"kind": "role", "repo": "https://github.com/geerlingguy/ansible-role-nfs",
                        "tag": "{version}"},
}

LOCK_KEYS = ("kind", "name", "requirement", "version", "installed_version", "file", "sha256")
GALAXY_SECONDS = 60


class Refuse(Exception):
    """A plain, one-line reason; the script stops and nothing half-done enters the lock."""


def say(text):
    print(text, flush=True)


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run(cmd, cwd=None, timeout=600):
    done = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if done.returncode:
        tail = (done.stderr or done.stdout).strip().splitlines()[-3:]
        raise Refuse(f"{' '.join(str(c) for c in cmd[:3])} failed: {' / '.join(tail)}")
    return done.stdout


def load_requirements(path):
    data = yaml.safe_load(Path(path).read_text()) or {}
    items = []
    for entry in data.get("roles") or []:
        items.append({"kind": "role", "requirement": entry["name"], "version": str(entry["version"]),
                      "type": entry.get("type", "galaxy")})
    for entry in data.get("collections") or []:
        items.append({"kind": "collection", "requirement": entry["name"], "version": str(entry["version"]),
                      "type": entry.get("type", "galaxy")})
    return items


def load_lock(path):
    path = Path(path)
    if not path.exists():
        return []
    data = json.loads(path.read_text())
    return data.get("entries", [])


def write_lock(path, entries):
    entries = sorted(entries, key=lambda e: (e["kind"], e["name"]))
    body = {"entries": [{k: e[k] for k in LOCK_KEYS} for e in entries]}
    text = json.dumps(body, indent=2) + "\n"
    tmp = Path(str(path) + ".new")
    tmp.write_text(text)
    os.replace(tmp, path)


def find_lock(lock, item):
    for entry in lock:
        if entry["requirement"] == item["requirement"] and entry["kind"] == item["kind"]:
            return entry
    return None


def read_sources_table(cache):
    path = Path(cache) / "SOURCES.tsv"
    rows = {}
    if path.exists():
        for line in path.read_text().splitlines():
            if line and not line.startswith("#"):
                parts = line.split("\t")
                rows[parts[0]] = parts
    return rows


def write_sources_table(cache, rows):
    lines = ["# file\tsha256\tsource\tdetail"]
    lines += ["\t".join(rows[k]) for k in sorted(rows)]
    path = Path(cache) / "SOURCES.tsv"
    tmp = Path(str(path) + ".new")
    tmp.write_text("\n".join(lines) + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


# ---- verification of what was fetched ----------------------------------------------------------


def verify_collection(tarball, galaxy, want_name=None, want_version=None):
    """The tarball's MANIFEST names the collection and version, and it installs offline (which
    checks every file's checksum against FILES.json). Returns (name, version)."""
    try:
        with tarfile.open(tarball) as tar:
            info = json.load(tar.extractfile("MANIFEST.json"))["collection_info"]
    except (OSError, KeyError, tarfile.TarError, ValueError, TypeError) as err:
        raise Refuse(f"{Path(tarball).name} is not a collection tarball ({err})")
    name, version = f"{info['namespace']}.{info['name']}", str(info["version"])
    if want_name and name != want_name:
        raise Refuse(f"{Path(tarball).name} is {name}, not {want_name}")
    if want_version and version != want_version:
        raise Refuse(f"{name} from the source is version {version}, the pin is {want_version}")
    with tempfile.TemporaryDirectory() as probe:
        run([galaxy, "collection", "install", "--offline", "--no-deps", "-p", probe, str(tarball)])
    return name, version


def verify_role(tarball, name):
    try:
        with tarfile.open(tarball) as tar:
            members = tar.getnames()
    except (OSError, tarfile.TarError) as err:
        raise Refuse(f"{Path(tarball).name} is not a tarball ({err})")
    if not any(m.count("/") == 2 and m.endswith("/meta/main.yml") for m in members):
        raise Refuse(f"{name}: the tarball has no meta/main.yml (not a role)")


# ---- the sources -------------------------------------------------------------------------------


def clone_tag(repo, tag, dest):
    run(["git", "clone", "--quiet", "--depth", "1", "--branch", tag, "--", repo, str(dest)])
    return run(["git", "rev-parse", "HEAD"], cwd=dest).strip()


def from_galaxy(item, name, galaxy, out):
    """Galaxy's own tarball, if Galaxy answers. Returns the file or None."""
    with tempfile.TemporaryDirectory() as tmp:
        try:
            run([galaxy, "collection", "download", "--no-deps", "--timeout", "20", "-p", tmp,
                 f"{name}:{item['version']}"], timeout=GALAXY_SECONDS)
        except (Refuse, subprocess.TimeoutExpired):
            return None
        found = sorted(Path(tmp).glob("*.tar.gz"))
        if not found:
            return None
        dest = Path(out) / f"{name.replace('.', '-')}-{item['version']}.tar.gz"
        shutil.copy2(found[0], dest)
        return dest


def collection_from_tag(item, name, spec, galaxy, out):
    tag = spec["tag"].format(version=item["version"])
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "src"
        commit = clone_tag(spec["repo"], tag, src)
        note = ""
        if spec.get("stamp_version"):
            note = stamp_version(src / "galaxy.yml", item["version"])
        built = Path(tmp) / "built"
        built.mkdir()
        run([galaxy, "collection", "build", "--output-path", str(built), str(src)])
        tars = sorted(built.glob("*.tar.gz"))
        if len(tars) != 1:
            raise Refuse(f"{name}: the build gave {len(tars)} tarballs, expected one")
        dest = Path(out) / tars[0].name
        shutil.copy2(tars[0], dest)
    return dest, f"{spec['repo']} tag {tag} commit {commit}{note}"


def stamp_version(galaxy_yml, version):
    """Set galaxy.yml's version to the pin (only for a source marked stamp_version); returns a note."""
    lines = Path(galaxy_yml).read_text().splitlines(keepends=True)
    for i, line in enumerate(lines):
        if line.startswith("version:"):
            seen = line.split(":", 1)[1].strip()
            if seen == version:
                return ""
            lines[i] = f"version: {version}\n"
            Path(galaxy_yml).write_text("".join(lines))
            return f"; galaxy.yml said {seen}, stamped {version}"
    raise Refuse("galaxy.yml has no version line to stamp")


def role_from_tag(item, name, spec, out):
    tag = spec["tag"].format(version=item["version"])
    with tempfile.TemporaryDirectory() as tmp:
        commit = clone_tag(spec["repo"], tag, Path(tmp) / "src")
        dest = Path(out) / f"{name}-{item['version']}.tar.gz"
        run(["git", "archive", "--format=tar.gz", f"--prefix={name}-{item['version']}/",
             "-o", str(dest), "HEAD"], cwd=Path(tmp) / "src")
    return dest, f"{spec['repo']} tag {tag} commit {commit}"


def collection_from_local_clone(item, local_repo, galaxy, out):
    """The private collection: the pinned commit of a local clone, collection folder only."""
    if not local_repo:
        raise Refuse(f"{item['requirement']} is a git source: name a local clone of it with --local-repo")
    commit = item["version"]
    fragment = item["requirement"].partition("#")[2].strip("/")
    if not fragment:
        raise Refuse(f"{item['requirement']} names no collection folder after '#'")
    have = subprocess.run(["git", "cat-file", "-e", f"{commit}^{{commit}}"], cwd=local_repo,
                          capture_output=True, text=True)
    if have.returncode:
        raise Refuse(f"the pinned commit {commit[:12]} is not in the local clone {local_repo}")
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp) / "tree"
        tree.mkdir()
        archive = Path(tmp) / "tree.tar"
        run(["git", "archive", "--format=tar", "-o", str(archive), commit, fragment], cwd=local_repo)
        with tarfile.open(archive) as tar:
            tar.extractall(tree, filter="data")
        built = Path(tmp) / "built"
        built.mkdir()
        run([galaxy, "collection", "build", "--output-path", str(built), str(tree / fragment)])
        tars = sorted(built.glob("*.tar.gz"))
        if len(tars) != 1:
            raise Refuse("the build of the private collection gave no single tarball")
        with tarfile.open(tars[0]) as tar:
            info = json.load(tar.extractfile("MANIFEST.json"))["collection_info"]
        dest = Path(out) / f"{info['namespace']}-{info['name']}-{info['version']}-{commit[:12]}.tar.gz"
        shutil.copy2(tars[0], dest)
    return dest, f"local clone, commit {commit}"


# ---- fill and check ----------------------------------------------------------------------------


def lock_entry_for(item, name, installed_version, file, digest):
    return {"kind": item["kind"], "name": name, "requirement": item["requirement"],
            "version": item["version"], "installed_version": installed_version,
            "file": file, "sha256": digest}


def check(args, items, lock):
    """Cache against lock against requirements; no network, nothing written."""
    problems = []
    for entry in lock:
        if not any(i["requirement"] == entry["requirement"] and i["kind"] == entry["kind"] for i in items):
            problems.append(f"{entry['requirement']} is in the lock but nothing asks for it")
    for item in items:
        entry = find_lock(lock, item)
        if not entry or entry["version"] != item["version"]:
            problems.append(f"{item['requirement']} {item['version']} is not in the lock")
            continue
        path = Path(args.cache) / entry["file"]
        if not path.is_file():
            problems.append(f"{entry['file']} is missing from the cache")
        elif sha256(path) != entry["sha256"]:
            problems.append(f"{entry['file']} does not match the lock")
    if problems:
        raise Refuse("; ".join(problems))
    say(f"cache ok: {len(items)} items match the lock")


def fill(args, items, lock):
    cache = Path(args.cache)
    cache.mkdir(parents=True, exist_ok=True)
    table = read_sources_table(cache)
    new_entries = []
    galaxy_down = False
    for item in items:
        have = find_lock(lock, item)
        if item["type"] == "git":
            name = None
        else:
            name = item["requirement"]
            if name not in SOURCES_USED:
                raise Refuse(f"{name} has no known source (add it to the table in this script)")
        if have and have["version"] == item["version"]:
            path = cache / have["file"]
            if path.exists():
                if sha256(path) != have["sha256"]:
                    raise Refuse(f"{have['file']} in the cache does not match the lock; "
                                 "remove it (or use --relock if the change is on purpose)")
                say(f"{have['name']} {have['installed_version']}: already in the cache")
                new_entries.append(have)
                continue
        with tempfile.TemporaryDirectory(dir=cache) as stage:
            galaxy_state = {"down": galaxy_down}
            source, detail, path = fetch(args, item, name, stage, galaxy_state)
            galaxy_down = galaxy_state["down"]
            digest = sha256(path)
            if item["kind"] == "role":
                verify_role(path, name)
                installed = item["version"]
                lock_name = name
            else:
                want_name = name  # None for a git source: the tarball says who it is
                lock_name, installed = verify_collection(path, args.ansible_galaxy, want_name,
                                                         item["version"] if item["type"] != "git" else None)
            if have and have["sha256"] != digest and not args.relock:
                raise Refuse(f"{lock_name} {installed} from {source} differs from the lock "
                             "(use --relock if a new hash is on purpose)")
            final = cache / path.name
            os.replace(path, final)
            os.chmod(final, 0o644)
            table[final.name] = [final.name, digest, source, detail]
            new_entries.append(lock_entry_for(item, lock_name, installed, final.name, digest))
            say(f"{lock_name} {installed}: {source}")
    write_sources_table(cache, table)
    write_lock(args.lock, new_entries)
    say(f"lock written: {len(new_entries)} items")


def fetch(args, item, name, stage, state):
    """One item into `stage`; returns (source, detail, path)."""
    if item["type"] == "git":
        path, detail = collection_from_local_clone(item, args.local_repo, args.ansible_galaxy, stage)
        return "endora-local", detail, path
    spec = SOURCES_USED[name]
    if item["kind"] == "role":
        path, detail = role_from_tag(item, name, spec, stage)
        return "github-tag", detail, path
    if not args.no_galaxy and not state["down"]:
        path = from_galaxy(item, name, args.ansible_galaxy, stage)
        if path:
            return "galaxy", "galaxy.ansible.com", path
        state["down"] = True
        say("Galaxy is not answering: using each project's own tag instead")
    path, detail = collection_from_tag(item, name, spec, args.ansible_galaxy, stage)
    return "github-tag", detail, path


SOURCES_USED = SOURCES


def main(argv=None):
    global SOURCES_USED
    here = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--requirements", default=str(here / "requirements.yml"))
    parser.add_argument("--lock", default=str(here / "collections.lock"))
    parser.add_argument("--cache", default="/mnt/archive/ansible-cache")
    parser.add_argument("--sources", help="JSON file replacing the table of upstream repositories (tests)")
    parser.add_argument("--local-repo", help="a local clone of the private repository (git sources)")
    parser.add_argument("--ansible-galaxy", default=shutil.which("ansible-galaxy") or "ansible-galaxy")
    parser.add_argument("--no-galaxy", action="store_true", help="never ask Galaxy")
    parser.add_argument("--check", action="store_true", help="verify the cache against the lock only")
    parser.add_argument("--relock", action="store_true", help="accept new hashes on purpose")
    args = parser.parse_args(argv)
    if args.sources:
        SOURCES_USED = json.loads(Path(args.sources).read_text())
    try:
        items = load_requirements(args.requirements)
        lock = load_lock(args.lock)
        if args.check:
            if not Path(args.lock).exists():
                raise Refuse(f"{args.lock} is missing")
            check(args, items, lock)
        else:
            fill(args, items, lock)
    except Refuse as err:
        print(f"collection-cache: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
