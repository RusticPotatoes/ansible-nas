#!/bin/sh
# Approve the NAS's next change: make a signed approved/<UTC stamp> tag and push only that tag.
#   make approve KEY=~/.ssh/nas-apply-signing.pub [COMMIT=<sha>]     (run on the owner's Mac)
# The NAS applies a change only when the newest approved/* tag on develop is signed by the owner's
# key, so the key is the whole trust: this refuses a key an agent could use without you.
#   - a key held by an agent whose private half is not on disk (Secretive with Touch ID),
#   - a hardware key (sk-*), or
#   - a key file protected by a passphrase you type.
# An unprotected key file is refused unless APPROVE_ALLOW_UNENCRYPTED=yes.
# Variables: APPROVE_KEY (public or private key file), APPROVE_COMMIT (default: the tip of
# origin/develop), APPROVE_REMOTE, APPROVE_BRANCH, APPROVE_AGENT_SOCK (Secretive's socket is
# found by itself), APPROVE_SSH_KEYGEN (e.g. Homebrew's, for FIDO keys), APPROVE_MESSAGE.
set -u

die() {
	echo "approve: $1" >&2
	exit "${2:-1}"
}

key=${APPROVE_KEY:-}
[ -n "$key" ] || die "name your signing key: make approve KEY=~/.ssh/nas-apply-signing.pub (APPROVE_KEY)" 2
case $key in
*.pub) pub=$key; priv=${key%.pub} ;;
*) priv=$key; pub=$key.pub ;;
esac
[ -r "$pub" ] || die "cannot read the public key $pub" 2
keygen=${APPROVE_SSH_KEYGEN:-ssh-keygen}
keytype=$(awk '{print $1; exit}' "$pub")
keyblob=$(awk '{print $2; exit}' "$pub")
sock=

if [ -f "$priv" ]; then
	case $keytype in
	sk-*) mode=hardware ;;
	*)
		# an empty passphrase opens it only when the file is not protected
		if "$keygen" -y -P '' -f "$priv" >/dev/null 2>&1; then mode=unprotected; else mode=passphrase; fi
		;;
	esac
else
	sock=${APPROVE_AGENT_SOCK:-}
	if [ -z "$sock" ]; then
		secretive="${HOME:-/nonexistent}/Library/Containers/com.maxgoedjen.Secretive.SecretAgent/Data/socket.ssh"
		if [ -S "$secretive" ]; then sock=$secretive; else sock=${SSH_AUTH_SOCK:-}; fi
	fi
	if [ -n "$sock" ] && [ -S "$sock" ] && SSH_AUTH_SOCK=$sock ssh-add -L 2>/dev/null | grep -qF "$keyblob"; then
		mode=agent
	else
		die "no private key for $pub: not on disk and no agent holds it (open Secretive, or name the key file)" 2
	fi
fi

case $mode in
unprotected)
	if [ "${APPROVE_ALLOW_UNENCRYPTED:-}" = yes ]; then
		echo "approve: warning: signing without a passphrase; anything that can read $priv can approve changes." >&2
	else
		die "the key $priv is not protected by a passphrase, so anything that can read it could approve changes. Use a Secretive Touch ID key, a hardware key, or a passphrase key. (To accept that risk: APPROVE_ALLOW_UNENCRYPTED=yes.)" 2
	fi
	;;
hardware) echo "key: hardware key (the secret stays in the device)" ;;
agent) echo "key: held by an agent (the private half is not on disk)" ;;
passphrase) echo "key: file protected by a passphrase" ;;
esac
[ "${APPROVE_CHECK_KEY_ONLY:-}" = yes ] && exit 0

git rev-parse --show-toplevel >/dev/null 2>&1 || die "run this inside the repository"
remote=${APPROVE_REMOTE:-origin}
branch=${APPROVE_BRANCH:-develop}
git fetch --quiet --no-tags "$remote" "+refs/heads/$branch:refs/remotes/$remote/$branch" ||
	die "cannot fetch $remote/$branch"
tip=$(git rev-parse --verify --quiet "refs/remotes/$remote/$branch^{commit}") || die "no $remote/$branch"
commit=$(git rev-parse --verify --quiet "${APPROVE_COMMIT:-$tip}^{commit}") ||
	die "no such commit: ${APPROVE_COMMIT:-$tip}"
git merge-base --is-ancestor "$commit" "$tip" ||
	die "commit $commit is not on $remote/$branch: merge and push it first"

name=approved/$(date -u +%Y%m%dT%H%M%SZ)
ref=refs/tags/$name
git rev-parse --verify --quiet "$ref" >/dev/null && die "$name already exists: wait a second and run again"

case $mode in
agent) signkey=$pub; export SSH_AUTH_SOCK=$sock ;;
*) signkey=$priv ;;
esac
git -c gpg.format=ssh -c "user.signingkey=$signkey" -c "gpg.ssh.program=$keygen" \
	tag -s "$name" "$commit" -m "${APPROVE_MESSAGE:-approved by the owner}" ||
	die "signing failed; nothing was created or pushed"

drop() { git update-ref -d "$ref"; }

[ "$(git cat-file -t "$ref")" = tag ] || { drop; die "$name is not a signed tag; nothing was pushed"; }
header=$(git cat-file tag "$ref" | sed -n 's/^tag //p;/^$/q' | head -n 1)
if [ "$header" != "$name" ]; then
	drop
	die "the signed name ($header) does not match the ref name ($name); nothing was pushed"
fi
[ "$(git rev-parse "$ref^{commit}")" = "$commit" ] || { drop; die "the tag does not point at $commit; nothing was pushed"; }

signers=$(mktemp) || { drop; die "no temporary file"; }
trap 'rm -f "$signers"' EXIT
printf 'owner namespaces="git" %s %s\n' "$keytype" "$keyblob" >"$signers"
git -c gpg.format=ssh -c "gpg.ssh.allowedSignersFile=$signers" -c "gpg.ssh.program=$keygen" \
	verify-tag "$ref" >/dev/null 2>&1 || { drop; die "the new tag does not verify against your key; nothing was pushed"; }

git push --quiet "$remote" "$ref:$ref" || { drop; die "the push failed; the local tag was removed"; }
echo "$name signed and pushed for $commit."
echo "The NAS applies it at its next run."
