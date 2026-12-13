"""The weekly Docker prune keeps the images the owner lists, and still prunes the rest.

    python3 -m unittest discover -s tests -p 'test_*.py'

The job's all-images prune removes every image no container uses. Core runs its adapters with
`--pull never` from a pinned image that carries no label and runs only while a job does, so the
prune removed it (13 Dec 2026). The role variable `docker_prune_keep_images` lists references
to keep; the job gives each a temporary, never-started container for the length of the image
prune (Docker counts an image any container uses as in use) and removes it afterwards.

The template is rendered and run against a fake `docker` that holds a small image and
container store and applies the prune rule, so the test shows what survives. It never reaches
a real Docker daemon. The digests are made up at run time.
"""

import fcntl
import hashlib
import json
import os
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path

import jinja2

REPO = Path(__file__).resolve().parent.parent
TEMPLATE = REPO / "roles" / "nas_maintenance" / "templates" / "jobs" / "ansible-nas-docker-prune.sh.j2"
DEFAULTS = REPO / "roles" / "ansible-nas-docker" / "defaults" / "main.yml"
KEEP_LABEL = "ansible-nas.docker-prune-keep=true"

FAKE_DOCKER = r'''#!/usr/bin/env python3
"""A fake docker: images and containers in a JSON file; only what the prune job calls."""
import json, os, sys
state_file = os.environ["FAKE_DOCKER_STATE"]
state = json.load(open(state_file))
args = sys.argv[1:]
state["calls"].append(" ".join(args))


def value(name):
    return args[args.index(name) + 1] if name in args else None


def save():
    json.dump(state, open(state_file, "w"))


cmd = args[:2]
if args[0] == "create":
    ref = args[-1]
    if ref not in state["images"]:
        print("Error: No such image: " + ref, file=sys.stderr)
        save()
        sys.exit(1)
    state["containers"].append({"name": value("--name"), "image": ref, "running": False,
                                "labels": [value("--label")]})
elif cmd == ["container", "ls"]:
    label = value("--filter").split("=", 1)[1]
    for c in state["containers"]:
        if label in c["labels"]:
            print(c["name"])
elif cmd == ["container", "rm"]:
    names = [a for a in args[2:] if not a.startswith("-")]
    state["containers"] = [c for c in state["containers"] if c["name"] not in names]
elif cmd == ["container", "prune"]:
    # a created container that never ran is "stopped" too, so an old keeper would go here
    state["containers"] = [c for c in state["containers"] if c["running"]]
elif cmd == ["image", "prune"]:
    used = {c["image"] for c in state["containers"]}
    state["images"] = [i for i in state["images"] if i in used]
save()
'''


def digest(seed):
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


def render(**overrides):
    variables = {
        "docker_prune_until": "168h",
        "docker_prune_images": True,
        "docker_prune_containers": True,
        "docker_prune_networks": True,
        "docker_prune_build_cache": True,
        "docker_prune_volumes": False,
        "docker_prune_keep_images": [],
    }
    variables.update(overrides)
    env = jinja2.Environment()
    env.filters["bool"] = bool  # Ansible's `bool` filter; the values here are real booleans
    env.filters["quote"] = lambda value: shlex.quote(str(value))  # and its `quote` filter
    return env.from_string(TEMPLATE.read_text(encoding="utf-8")).render(**variables)


def run_script(script_text, images, containers=(), env_extra=None, lock_held=None):
    """Run a rendered script on a fake store; return (final state, completed process).

    The job's lock file is always a file in the temp directory (never /run). `lock_held` holds
    that lock from this process for the run, as an overlapping job would.
    """
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        fake = tmp / "docker"
        fake.write_text(FAKE_DOCKER)
        fake.chmod(0o755)
        state_file = tmp / "state.json"
        state_file.write_text(
            json.dumps({"images": list(images), "containers": list(containers), "calls": []})
        )
        script = tmp / "job.sh"
        script.write_text(script_text)
        lock_file = tmp / "prune.lock"
        env = {"PATH": f"{tmp}:{os.environ['PATH']}", "FAKE_DOCKER_STATE": str(state_file),
               "DOCKER_PRUNE_LOCK_FILE": str(lock_file)}
        env.update(env_extra or {})
        holder = None
        if lock_held:
            holder = open(lock_file, "w")
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            result = subprocess.run(
                ["bash", str(script)], env=env, capture_output=True, text=True, timeout=60
            )
        finally:
            if holder:
                holder.close()
        return json.loads(state_file.read_text()), result


class ThePruneJob(unittest.TestCase):
    def test_a_listed_image_survives_and_an_unlisted_one_is_pruned(self):
        kept = "python@" + digest("kept")
        dangling = "example/old@" + digest("old")
        state, result = run_script(render(docker_prune_keep_images=[kept]), [kept, dangling])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(state["images"], [kept])

    def test_the_keeper_containers_are_gone_afterwards(self):
        kept = "python@" + digest("kept")
        state, _ = run_script(render(docker_prune_keep_images=[kept]), [kept])
        self.assertEqual(state["containers"], [])

    def test_with_no_list_everything_unused_is_pruned_as_before(self):
        images = ["python@" + digest("a"), "example/old@" + digest("b")]
        state, result = run_script(render(), images)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(state["images"], [])
        self.assertFalse(any(c.startswith("create") for c in state["calls"]))

    def test_a_listed_image_that_is_missing_stops_the_image_prune_and_fails_the_job(self):
        present = "example/old@" + digest("old")
        missing = "python@" + digest("missing")
        state, result = run_script(render(docker_prune_keep_images=[missing]), [present])
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(state["images"], [present], "no image may be pruned when a keep fails")
        self.assertFalse(any(c.startswith("image prune") for c in state["calls"]))
        self.assertTrue(any(c.startswith("builder prune") for c in state["calls"]))

    def test_keepers_come_before_the_image_prune_and_the_other_prunes_still_run(self):
        kept = "python@" + digest("kept")
        state, _ = run_script(render(docker_prune_keep_images=[kept]), [kept])
        calls = state["calls"]
        create = next(i for i, c in enumerate(calls) if c.startswith("create"))
        prune = next(i for i, c in enumerate(calls) if c.startswith("image prune"))
        self.assertLess(create, prune)
        for other in ("container prune", "network prune", "builder prune"):
            self.assertTrue(any(c.startswith(other) for c in calls), other)

    def test_the_keepers_are_removed_with_their_volumes_before_the_slow_prunes(self):
        kept = "python@" + digest("kept")
        state, _ = run_script(render(docker_prune_keep_images=[kept]), [kept])
        calls = state["calls"]
        remove = next(i for i, c in enumerate(calls) if c.startswith("container rm"))
        self.assertIn("--volumes", calls[remove].split())
        self.assertIn("--force", calls[remove].split())
        prune = next(i for i, c in enumerate(calls) if c.startswith("image prune"))
        builder = next(i for i, c in enumerate(calls) if c.startswith("builder prune"))
        self.assertLess(prune, remove, "the keeper must outlive the image prune")
        self.assertLess(remove, builder, "a created container left across the slow prunes pages")
        self.assertEqual(sum(c.startswith("container rm") for c in calls), 1)

    def test_the_keepers_are_removed_even_when_a_later_step_fails(self):
        kept = "python@" + digest("kept")
        text = render(docker_prune_keep_images=[kept]).replace(
            "docker builder prune", "false # docker builder prune"
        )
        state, result = run_script(text, [kept])
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(state["containers"], [])

    def test_an_overlapping_run_exits_cleanly_and_touches_nothing(self):
        kept = "python@" + digest("kept")
        active = {"name": "ansible-nas-prune-keep-1", "image": kept, "running": False,
                  "labels": [KEEP_LABEL]}
        state, result = run_script(
            render(docker_prune_keep_images=[kept]), [kept], [active], lock_held=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(state["containers"], [active], "the active run's keeper must stay")
        self.assertEqual(state["images"], [kept])
        self.assertEqual(state["calls"], [], "an overlapping run must not call docker at all")

    def test_the_lock_is_released_when_a_run_ends(self):
        kept = "python@" + digest("kept")
        text = render(docker_prune_keep_images=[kept])
        for _ in range(2):
            state, result = run_script(text, [kept])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(state["calls"])

    def test_with_no_list_there_is_no_lock(self):
        self.assertNotIn("flock", render())

    def test_leftover_keepers_from_a_killed_run_are_removed(self):
        kept = "python@" + digest("kept")
        stale = {"name": "ansible-nas-prune-keep-9", "image": "gone", "running": False,
                 "labels": [KEEP_LABEL]}
        state, result = run_script(render(docker_prune_keep_images=[kept]), [kept], [stale])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(state["containers"], [])
        self.assertEqual(state["images"], [kept])

    def test_image_prune_off_creates_no_keepers(self):
        kept = "python@" + digest("kept")
        state, result = run_script(
            render(docker_prune_keep_images=[kept], docker_prune_images=False), [kept]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c.startswith(("create", "image prune")) for c in state["calls"]))

    def test_an_unset_variable_means_no_list(self):
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.filters["bool"] = bool
        env.filters["quote"] = shlex.quote
        names = {"docker_prune_until": "168h", "docker_prune_images": True,
                 "docker_prune_containers": False, "docker_prune_networks": False,
                 "docker_prune_build_cache": False, "docker_prune_volumes": False}
        text = env.from_string(TEMPLATE.read_text(encoding="utf-8")).render(**names)
        image = "python@" + digest("a")
        state, result = run_script(text, [image])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(state["images"], [])

    def test_the_role_default_is_an_empty_list(self):
        import yaml

        defaults = yaml.safe_load(DEFAULTS.read_text(encoding="utf-8"))
        self.assertEqual(defaults["docker_prune_keep_images"], [])


if __name__ == "__main__":
    unittest.main()
