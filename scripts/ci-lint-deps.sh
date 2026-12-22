#!/usr/bin/env bash
# Installs what `ansible-lint nas.yml` needs on a CI runner that holds no credentials.
#
# requirements.yml also pins Endora's private collection (endora.homelab). A runner cannot clone
# it without a token, and ansible-lint's own install of requirements.yml then failed every push.
# So: install the public requirements only, and put an empty stand-in collection in place for
# each endora.homelab role the playbooks name, so the play still resolves. Every other role is
# linted for real; the stand-in roles have no tasks (their code is linted in Endora itself).
#
#   scripts/ci-lint-deps.sh            install into ~/.ansible
#   CI_LINT_DEPS_SKIP_GALAXY=1 ...     only write the stand-in (offline tests)
set -euo pipefail

cd "$(dirname "$0")/.."
collections_root="${CI_LINT_COLLECTIONS_ROOT:-${HOME}/.ansible/collections/ansible_collections}"
work="$(mktemp -d)"
trap 'rm -rf "${work}"' EXIT

if [ -z "${CI_LINT_DEPS_SKIP_GALAXY:-}" ]; then
  python3 - "${work}/requirements.public.yml" <<'PY'
import sys
import yaml

with open("requirements.yml", encoding="utf-8") as handle:
    data = yaml.safe_load(handle)

def is_private(entry):
    name = entry.get("name", "") if isinstance(entry, dict) else str(entry)
    kind = entry.get("type", "") if isinstance(entry, dict) else ""
    return kind == "git" or "://" in name or name.endswith(".git")

data["collections"] = [e for e in data.get("collections", []) if not is_private(e)]
with open(sys.argv[1], "w", encoding="utf-8") as handle:
    yaml.safe_dump(data, handle)
PY
  ansible-galaxy role install -r "${work}/requirements.public.yml"
  ansible-galaxy collection install -r "${work}/requirements.public.yml"
fi

roles="$(grep -rhoE 'endora\.homelab\.[a-z_0-9]+' --include='*.yml' . | sed 's/^endora\.homelab\.//' | sort -u)"
[ -n "${roles}" ] || { echo "no endora.homelab role is named anywhere; nothing to stand in for"; exit 0; }

stand_in="${collections_root}/endora/homelab"
if [ -e "${stand_in}/MANIFEST.json" ]; then
  echo "endora.homelab is installed for real; no stand-in written"
  exit 0
fi
mkdir -p "${stand_in}"
cat > "${stand_in}/galaxy.yml" <<'Y'
namespace: endora
name: homelab
version: 0.0.0
readme: README.md
authors:
  - ci
Y
printf '%s\n' 'CI stand-in for the private collection; no tasks.' > "${stand_in}/README.md"
for role in ${roles}; do
  mkdir -p "${stand_in}/roles/${role}/tasks"
  printf -- '---\n- name: Stand-in for the private %s role\n  ansible.builtin.meta: noop\n' "${role}" > "${stand_in}/roles/${role}/tasks/main.yml"
done
echo "wrote stand-in endora.homelab with roles: ${roles//$'\n'/ }"
