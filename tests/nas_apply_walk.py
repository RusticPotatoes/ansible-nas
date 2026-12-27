"""Print every task of a playbook as JSON, with whether `--tags` and `--skip-tags` select it.

    python nas_apply_walk.py PLAYBOOK TAGS SKIP_TAGS      (comma lists; run with ansible-core's python)

Read-only: loads the play with ansible-core's own parser and asks each task the question the
strategy asks (`evaluate_tags`), so nothing is run and nothing is connected to. Used by
tests/test_nas_apply_gap.py; not a test itself.
"""

import json
import sys

from ansible import context
from ansible.module_utils.common.collections import ImmutableDict
from ansible.parsing.dataloader import DataLoader
from ansible.inventory.manager import InventoryManager
from ansible.playbook import Playbook
from ansible.playbook.block import Block
from ansible.plugins.loader import init_plugin_loader
from ansible.vars.manager import VariableManager


def split(text):
    return [part for part in text.split(",") if part]


def walk(items, only, skip, out):
    for item in items:
        if isinstance(item, Block):
            for part in (item.block, item.rescue, item.always):
                walk(part, only, skip, out)
            continue
        out.append({
            "role": item._role.get_name() if item._role else None,
            "name": item.name,
            "action": item.action,
            "tags": sorted(set(item.tags)),
            "selected": bool(item.evaluate_tags(only, skip, {})),
        })


def main(playbook, only, skip):
    context.CLIARGS = ImmutableDict(tags=[], skip_tags=[], verbosity=0, start_at_task=None, check=False)
    init_plugin_loader()
    loader = DataLoader()
    variables = VariableManager(loader=loader, inventory=InventoryManager(loader=loader, sources=["localhost,"]))
    out = []
    for play in Playbook.load(playbook, variable_manager=variables, loader=loader).get_plays():
        walk(play.compile(), split(only), split(skip), out)
    print(json.dumps(out))


if __name__ == "__main__":
    main(*sys.argv[1:4])
