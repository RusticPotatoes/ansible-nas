# Managed by Ansible (nas_apply). The scheduled runner's stdout callback.
#
# Prints one JSON document at the end of a run with an allowlist of fields per task and host:
# what the task is (name as written, role, module), what became of it (changed, failed, skipped,
# unreachable, and whether a skip was the task's own `when`), the paths it wrote and, for a
# container, its image before and after. Nothing else is ever printed: no invocation, module
# arguments, diff, environment, stdout, stderr, message or container detail, so a role that
# forgot `no_log` still cannot put a secret into the runner's log. The runner reads this JSON.

from __future__ import annotations

import json

from ansible.plugins.callback import CallbackBase

DOCUMENTATION = """
    name: nas_apply_json
    type: stdout
    short_description: a minimal, secret-free JSON result for the nas_apply runner
    description:
      - Prints task, role, module, changed, failed, skipped, unreachable, written paths and image
        changes only.
"""

PATH_KEYS = ("dest", "path")


class CallbackModule(CallbackBase):
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = "stdout"
    CALLBACK_NAME = "nas_apply_json"

    def __init__(self):
        super().__init__()
        self.tasks = []
        self.index = {}

    # ---- what to keep ------------------------------------------------------------------------

    @staticmethod
    def _paths(result):
        """Only strings under dest/path: of the result, of each loop item, of the task's arguments."""
        found = []
        sources = [result._result, *[i for i in result._result.get("results", []) if isinstance(i, dict)]]
        args = (getattr(result, "_task_fields", None) or {}).get("args") or {}
        for source in [*sources, args]:
            for key in PATH_KEYS:
                value = source.get(key) if isinstance(source, dict) else None
                if isinstance(value, str) and value not in found:
                    found.append(value)
        return sorted(found)

    @staticmethod
    def _image(result):
        """The image parameter's old and new value, from a container's `differences`; nothing else."""
        items = [result._result, *[i for i in result._result.get("results", []) if isinstance(i, dict)]]
        for item in items:
            for difference in item.get("differences") or []:
                if isinstance(difference, dict) and difference.get("parameter") == "image":
                    old, new = difference.get("container_value"), difference.get("parameter_value")
                    if isinstance(old, str) and isinstance(new, str):
                        return {"from": old, "to": new}
        return None

    def _record(self, result, **flags):
        task = result._task
        host = result._host.get_name()
        key = task._uuid
        if key not in self.index:
            self.index[key] = {
                "task": {"name": task.name or task.action, "id": task._uuid,
                         "role": task._role.get_name() if task._role else None,
                         "action": task.action},
                "hosts": {},
            }
            self.tasks.append(self.index[key])
        entry = {"changed": bool(result._result.get("changed")), "failed": False, "skipped": False,
                 "unreachable": False, "by_condition": False, "paths": self._paths(result)}
        image = self._image(result)
        if image:
            entry["image"] = image
        entry.update(flags)
        self.index[key]["hosts"][host] = entry

    # ---- events ------------------------------------------------------------------------------

    def v2_runner_on_ok(self, result):
        self._record(result)

    def v2_runner_on_failed(self, result, ignore_errors=False):
        self._record(result, failed=True)

    def v2_runner_on_skipped(self, result):
        # a skip by the task's own `when` carries false_condition; any other skip (check mode) does not
        self._record(result, skipped=True, changed=False,
                     by_condition="false_condition" in result._result)

    def v2_runner_on_unreachable(self, result):
        self._record(result, unreachable=True)

    def v2_playbook_on_stats(self, stats):
        summary = {host: {key: stats.summarize(host).get(key, 0)
                          for key in ("ok", "changed", "failures", "unreachable", "skipped",
                                      "rescued", "ignored")}
                   for host in sorted(stats.processed)}
        self._display.display(json.dumps({"plays": [{"tasks": self.tasks}], "stats": summary}, indent=1))
