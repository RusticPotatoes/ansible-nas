INVENTORY ?= inventories/inventory.ini
PLAYBOOK ?= nas.yml
VAULT_FILE ?= vault.yml
# By hand on the NAS the vault password is asked for (no password file is kept there);
# run-remote reads it from the macOS Keychain; the scheduled runner gets it as a credential.
VAULT_ARGS ?= --ask-vault-pass
# The one lock the scheduled runner, `make run` on the NAS and `make run-remote` all take (the
# role's tmpfiles rule creates it). Before the nas_apply role is installed the file is not there
# yet: the first install runs `make run-remote TAGS=nas_apply LOCKCMD=` (no lock).
NAS_HOST ?= nas.home.arpa
NAS_LOCK ?= /run/nas-apply/apply.lock
LOCKCMD ?= flock -n $(NAS_LOCK)
# From another machine the NAS takes the lock over ssh, so a laptop never calls flock itself.
# Not written as $(MAKE) in the recipe: `make -n run` then only shows the line, never takes the lock.
RUN_STEPS = $(MAKE) --no-print-directory run-steps TAGS="$(TAGS)"
REMOTE_LOCKCMD = $(if $(filter command line,$(origin LOCKCMD)),$(LOCKCMD),misc/with-nas-lock.sh $(NAS_HOST) $(NAS_LOCK) --)

.PHONY: deploy syntax tags run run-steps run-remote venv t3 builders approve collection-cache

# Where the ansible commands come from: the system's (empty, on the NAS) or the venv's.
BIN ?=
PLAY = $(BIN)ansible-playbook -i $(INVENTORY) $(PLAYBOOK) -e @$(VAULT_FILE) $(VAULT_ARGS)

# One step for a change: pull, install the pinned roles and collections, a dry run of TAGS
# showing what would change, then apply only on a yes. EXTRA passes more flags; by default -K,
# so sudo's password is asked for (once for the dry run, once for the real one).
#   make run TAGS=openbao,pihole
# OFFLINE=1 skips the two ansible-galaxy installs (the nas_apply role installs the runner's own set
# from the local hash-pinned cache; use it when Galaxy is down and the roles are already installed).
EXTRA ?= -K
run:
	@test -n "$(TAGS)" || { echo "usage: make run TAGS=openbao,pihole"; exit 1; }
	$(LOCKCMD) $(RUN_STEPS)

run-steps:
	git pull --ff-only
	$(if $(OFFLINE),@echo "OFFLINE: not installing collections and roles from the internet",$(BIN)ansible-galaxy collection install -r requirements.yml --force)
	$(if $(OFFLINE),,$(BIN)ansible-galaxy role install -r requirements.yml)
	$(PLAY) --tags "$(TAGS)" --check --diff $(EXTRA)
	@printf 'Apply these changes? [y/N] '; read answer; \
		[ "$$answer" = y ] || [ "$$answer" = Y ] || { echo "Nothing applied."; exit 1; }
	$(PLAY) --tags "$(TAGS)" $(EXTRA)

# The same from another machine (a laptop) over SSH: the NAS's ansible version from a venv here,
# the encrypted vault.yml copied here (git-ignored), its password from the macOS Keychain.
#   make run-remote TAGS=openbao,pihole
run-remote: venv
	@test -f $(VAULT_FILE) || { echo "copy the encrypted vault.yml here first: scp nas.home.arpa:ansible-nas/vault.yml ."; exit 1; }
	$(MAKE) run INVENTORY=inventories/remote.ini VAULT_ARGS="--vault-password-file misc/vault-pass-keychain.sh" BIN=.venv/bin/ LOCKCMD="$(REMOTE_LOCKCMD)"

# Approve the NAS's next change (on the owner's Mac): a signed approved/<UTC stamp> tag on the tip of
# origin/develop (or COMMIT), pushed alone. KEY is the public key of a key that needs you present
# (Secretive with Touch ID, a hardware key, or a passphrase key); see misc/approve.sh.
#   make approve KEY=~/.ssh/nas-apply-signing.pub
KEY ?= $(APPROVE_KEY)
COMMIT ?=
approve:
	@test -n "$(KEY)" || { echo "usage: make approve KEY=~/.ssh/nas-apply-signing.pub [COMMIT=<sha>]"; exit 1; }
	APPROVE_KEY="$(KEY)" $(if $(COMMIT),APPROVE_COMMIT="$(COMMIT)") sh misc/approve.sh

# Fill (or check) the local cache of the tarballs the NAS runner installs its collections and roles
# from, and write their hashes to collections.lock. Run it ON THE NAS as the normal user (never
# root). Galaxy when it answers, else each project's own tag; the private Endora collection is built
# from your local clone of it at the pinned commit (ENDORA_REPO, read only). CHECK=1 only verifies.
#   make collection-cache ENDORA_REPO=~/repos/<your Endora clone>
CACHE ?= /mnt/archive/ansible-cache
ENDORA_REPO ?=
collection-cache:
	python3 misc/collection-cache.py --cache "$(CACHE)" $(if $(ENDORA_REPO),--local-repo "$(ENDORA_REPO)") $(if $(CHECK),--check) $(CACHE_ARGS)

# T3 Code remotes: Node.js, the Claude, Codex and Antigravity CLIs and T3 Code's service on every
# machine in the [t3] group of inventories/t3.ini (git-ignored; see
# website/docs/applications/development-tools/t3-host.md). Applies straight away; DRY=1 for a
# dry run first, then apply only on a yes.
# Runs as each machine's user; sudo's password (-K) is asked only for linger.
T3_INVENTORY ?= inventories/t3.ini
T3_PLAY = .venv/bin/ansible-playbook -i $(T3_INVENTORY) t3.yml
t3: venv
	@test -f $(T3_INVENTORY) || { echo "list your machines in $(T3_INVENTORY) first (see the t3-host docs page)"; exit 1; }
ifdef DRY
	$(T3_PLAY) --check --diff $(EXTRA)
	@printf 'Apply these changes? [y/N] '; read answer; \
		[ "$$answer" = y ] || [ "$$answer" = Y ] || { echo "Nothing applied."; exit 1; }
endif
	$(T3_PLAY) --diff $(EXTRA)

# Build machines: Docker and Rust on every machine in the [builders] group of
# $(T3_INVENTORY). Docker's install needs sudo, so -K is passed (the default EXTRA). Applies
# straight away; DRY=1 for a dry run first.
builders: venv
	@test -f $(T3_INVENTORY) || { echo "list your machines in $(T3_INVENTORY) first (see the build-host docs page)"; exit 1; }
	.venv/bin/ansible-galaxy role install -r requirements.yml
ifdef DRY
	.venv/bin/ansible-playbook -i $(T3_INVENTORY) builders.yml --check --diff $(EXTRA) \
		|| echo "(a dry run stops early on a new machine: Docker's apt source isn't there yet)"
	@printf 'Apply these changes? [y/N] '; read answer; \
		[ "$$answer" = y ] || [ "$$answer" = Y ] || { echo "Nothing applied."; exit 1; }
endif
	.venv/bin/ansible-playbook -i $(T3_INVENTORY) builders.yml $(EXTRA)

# ansible-core as the NAS runs it (requirements-ansible.txt), in .venv, made once, on the NAS's
# Python (3.12: ansible-core 2.16 does not run on newer ones).
PYTHON ?= python3.12
venv: .venv/bin/ansible-playbook
.venv/bin/ansible-playbook: requirements-ansible.txt
	$(PYTHON) -m venv .venv
	.venv/bin/pip install --quiet -r requirements-ansible.txt
	@touch $@

deploy:
	ansible-playbook -i $(INVENTORY) $(PLAYBOOK) -e @$(VAULT_FILE) $(VAULT_ARGS)

syntax:
	ansible-playbook -i $(INVENTORY) --syntax-check $(PLAYBOOK) -e @$(VAULT_FILE) $(VAULT_ARGS)

tags:
	ansible-playbook -i $(INVENTORY) $(PLAYBOOK) -e @$(VAULT_FILE) $(VAULT_ARGS) --tags "$(TAGS)"
decrypt:
	ansible-vault decrypt $(VAULT_FILE) $(VAULT_ARGS)

encrypt:
	ansible-vault encrypt $(VAULT_FILE) $(VAULT_ARGS)
