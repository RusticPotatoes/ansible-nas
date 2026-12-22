"""The Docker prune job keeps the lab's sealed images.

    python3 -m unittest discover -s tests -p 'test_*.py'

The weekly prune removes images no container uses, and the lab's experiment images are used
only while a job runs. They carry the label `lab.keep=true`; the prune must exclude them
(RCA of 29 Nov 2026). The template is rendered with its default settings and run with a
fake `docker` that records its arguments, so the test shows what the job asks Docker to do.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import jinja2

REPO = Path(__file__).resolve().parent.parent
TEMPLATE = REPO / "roles" / "nas_maintenance" / "templates" / "jobs" / "ansible-nas-docker-prune.sh.j2"
KEEP = "label!=lab.keep=true"


def render(**overrides):
    variables = {
        "docker_prune_until": "168h",
        "docker_prune_images": True,
        "docker_prune_containers": True,
        "docker_prune_networks": True,
        "docker_prune_build_cache": True,
        "docker_prune_volumes": False,
    }
    variables.update(overrides)
    env = jinja2.Environment()
    env.filters["bool"] = bool  # Ansible's `bool` filter; the values here are real booleans
    env.filters["quote"] = lambda value: shlex.quote(str(value))  # and its `quote` filter
    return env.from_string(TEMPLATE.read_text(encoding="utf-8")).render(**variables)


class ThePruneJob(unittest.TestCase):
    def run_job(self, **overrides):
        """Run the rendered script with a fake docker; return the argument lines it got."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            log = tmp / "calls"
            fake = tmp / "docker"
            fake.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n')
            fake.chmod(0o755)
            script = tmp / "job.sh"
            script.write_text(render(**overrides))
            subprocess.run(
                ["bash", str(script)],
                env={"PATH": f"{tmp}:{os.environ['PATH']}"},
                check=True,
                capture_output=True,
            )
            return log.read_text().splitlines()

    def test_image_prune_exempts_lab_images(self):
        calls = [c for c in self.run_job() if c.startswith("image prune")]
        self.assertEqual(len(calls), 1)
        self.assertIn(KEEP, calls[0])
        self.assertIn("until=168h", calls[0])

    def test_no_prune_that_removes_images_lacks_the_label(self):
        for call in self.run_job():
            removes_images = call.startswith("system prune") or call.startswith("image prune")
            if removes_images and ("--all" in call or "-a " in call):
                self.assertIn(KEEP, call, call)

    def test_build_cache_prune_still_runs(self):
        calls = self.run_job()
        self.assertTrue(any(c.startswith("builder prune") for c in calls))

    def test_image_prune_off_runs_no_image_prune(self):
        calls = self.run_job(docker_prune_images=False)
        self.assertFalse(any(c.startswith("image prune") for c in calls))


if __name__ == "__main__":
    unittest.main()
