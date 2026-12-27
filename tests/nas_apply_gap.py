"""The typed gap test for roles that run by themselves (not a test; used by tests/test_nas_apply_gap.py).

Reads a role's task YAML (tasks, handlers, the files they import) and says what in it an
unattended run must never do: use a module that changes the host, write under the system's
folders, or start a risky container. It walks modules and their arguments; there is no word list
over task names or commands. What it cannot read (a templated include, another role pulled in)
is itself a violation, so a role it cannot see through is never auto.

    violations(role_dir, defaults) -> list of plain strings, empty when the role is clean
"""

import re
from pathlib import Path

import yaml

# Modules (last dotted part) whose job is to change the host rather than an application.
FORBIDDEN_MODULES = {
    "reboot", "mount", "sysctl", "ufw", "iptables", "ip6tables", "firewalld", "nmcli", "user",
    "group", "authorized_key", "parted", "filesystem", "lvol", "lvg", "systemd", "systemd_service",
    "service", "sysvinit", "cron", "apt", "apt_key", "apt_repository", "deb822_repository",
    "package", "pip", "docker_network",
}
# Modules that write a file, and the argument that names where.
WRITERS = {
    "copy": ("dest",), "template": ("dest",), "file": ("path", "dest", "name"),
    "lineinfile": ("path", "dest"), "blockinfile": ("path", "dest"), "replace": ("path", "dest"),
    "get_url": ("dest",), "unarchive": ("dest",), "ini_file": ("path", "dest"),
    "assemble": ("dest",), "synchronize": ("dest",),
}
SYSTEM_FOLDERS = ("/etc", "/usr", "/boot", "/run")
FLOATING_TAGS = {"latest", "stable", "beta"}
INCLUDES = {"import_tasks", "include_tasks"}
ROLE_PULLS = {"import_role", "include_role"}
# Task keywords: anything else in a task is its module.
KEYWORDS = {
    "name", "when", "tags", "register", "become", "become_user", "become_method", "loop", "vars",
    "notify", "listen", "until", "retries", "delay", "changed_when", "failed_when", "no_log",
    "ignore_errors", "ignore_unreachable", "args", "environment", "check_mode", "diff",
    "loop_control", "delegate_to", "delegate_facts", "run_once", "block", "rescue", "always",
    "any_errors_fatal", "throttle", "timeout", "collections", "module_defaults", "connection",
    "no_proxy", "debugger", "async", "poll", "port", "remote_user", "action", "local_action",
}
JINJA_VAR = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def merged_defaults(roles_dir, first):
    """Every role's defaults merged, with `first`'s own taking priority (role defaults of the
    roles in one play are one namespace)."""
    merged = {}
    for path in sorted(Path(roles_dir).glob("*/defaults/main.yml")):
        if path.parent.parent.name != first:
            merged.update(_load(path) or {})
    merged.update(_load(Path(roles_dir) / first / "defaults" / "main.yml") or {})
    return merged


def _load(path):
    try:
        data = yaml.safe_load(Path(path).read_text())
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def resolve(value, defaults, depth=0):
    """A string with each plain `{{ name }}` replaced by that default; anything fancier stays."""
    if not isinstance(value, str) or depth > 6:
        return value
    def sub(match):
        found = defaults.get(match.group(1))
        return resolve(found, defaults, depth + 1) if isinstance(found, str) else (
            str(found) if isinstance(found, (bool, int, float)) else match.group(0))
    out = JINJA_VAR.sub(sub, value)
    return out if out == value else resolve(out, defaults, depth + 1)


def flatten(tasks):
    """Every task of a list, blocks opened up."""
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        if "block" in task or "rescue" in task or "always" in task:
            for part in ("block", "rescue", "always"):
                yield from flatten(task.get(part))
            continue
        yield task


def module_of(task):
    """(module name, its arguments) of a task; ("", {}) when there is not exactly one."""
    keys = [k for k in task if k not in KEYWORDS and not k.startswith("with_")]
    if len(keys) != 1:
        return "", {}
    args = task[keys[0]]
    if isinstance(args, str):
        args = {"_raw_params": args}
    return keys[0], (args if isinstance(args, dict) else {})


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


def under(path, folders):
    path = path.strip()
    return any(path == f or path.startswith(f + "/") for f in folders)


def truthy(value, defaults):
    """True / False, or None when it cannot be told."""
    value = resolve(value, defaults)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "yes", "1"):
            return True
        if text in ("false", "no", "0", ""):
            return False
        return None
    return bool(value)


def candidate_paths(task, key_args, defaults):
    """The strings a write argument can stand for: itself, resolved, and (for `{{ item... }}`)
    every string in the task's own loop."""
    out = []
    for value in key_args:
        if not isinstance(value, str):
            continue
        out.append(resolve(value, defaults))
        if "item" in value:
            loop = task.get("loop") or task.get("with_items") or task.get("with_dict") or []
            loop = resolve(loop, defaults) if isinstance(loop, str) else loop
            loop = defaults.get(loop.strip("{} ")) if isinstance(loop, str) else loop
            out.extend(resolve(s, defaults) for s in strings(loop))
    return out


def image_problem(image, defaults):
    image = resolve(image, defaults)
    if not isinstance(image, str) or "{{" in image:
        return "an image that cannot be read"
    last = image.rsplit("/", 1)[-1]
    if "@sha256:" in image:
        return None
    if ":" not in last:
        return f"image {image} has no tag (latest)"
    tag = last.rsplit(":", 1)[1]
    return f"image {image} floats ({tag})" if tag in FLOATING_TAGS else None


def container_problems(args, defaults):
    problems = []
    for key in ("privileged",):
        if key in args and truthy(args[key], defaults) is not False:
            problems.append("a privileged container")
    for key in ("network_mode", "pid_mode", "ipc_mode"):
        if key in args:
            mode = str(resolve(args[key], defaults)).strip()
            if mode == "host" or "{{" in mode:
                problems.append(f"a container with {key} host")
    for text in strings([args.get("volumes"), args.get("mounts")]):
        if "docker.sock" in resolve(text, defaults):
            problems.append("a container with the docker socket")
    if "image" in args:
        problem = image_problem(args["image"], defaults)
        if problem:
            problems.append(problem)
    return problems


def task_files(role):
    """The role's task files and handler files, and what they import by literal name."""
    pending = [role / "tasks" / "main.yml", role / "handlers" / "main.yml"]
    seen, files = set(), []
    while pending:
        path = pending.pop(0)
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        files.append(path)
        try:
            data = yaml.safe_load(path.read_text()) or []
        except yaml.YAMLError:
            continue
        for task in flatten(data):
            module, args = module_of(task)
            if module.rsplit(".", 1)[-1] in INCLUDES:
                target = args.get("file") or args.get("_raw_params")
                if isinstance(target, str) and "{{" not in target:
                    pending.append(path.parent / target)
    return files


def violations(role, defaults):
    """What in this role an unattended run must not do."""
    role = Path(role)
    found = []
    files = task_files(role)
    if not files:
        return ["no task files to read"]
    for path in files:
        try:
            tasks = yaml.safe_load(path.read_text()) or []
        except yaml.YAMLError:
            found.append(f"{path.name}: not readable YAML")
            continue
        for task in flatten(tasks):
            where = f"{path.name}: {task.get('name', '(unnamed)')}"
            module, args = module_of(task)
            short = module.rsplit(".", 1)[-1]
            if not module:
                found.append(f"{where}: cannot tell its module")
            elif short in FORBIDDEN_MODULES:
                found.append(f"{where}: module {short}")
            elif short in ROLE_PULLS:
                found.append(f"{where}: pulls in another role ({short})")
            elif short in INCLUDES:
                target = args.get("file") or args.get("_raw_params")
                if not isinstance(target, str) or "{{" in target:
                    found.append(f"{where}: {short} of a name that cannot be read")
            elif short in WRITERS:
                values = [args.get(k) for k in WRITERS[short] if k in args]
                for candidate in candidate_paths(task, values, defaults):
                    if under(candidate, SYSTEM_FOLDERS):
                        found.append(f"{where}: writes {candidate}")
            elif short == "docker_container":
                found.extend(f"{where}: {p}" for p in container_problems(args, defaults))
    return found
