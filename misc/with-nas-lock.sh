#!/bin/sh
# Hold the NAS's apply lock for the length of a command, from another machine (make run-remote).
#   misc/with-nas-lock.sh <ssh-destination> <lock-file> -- <command> [args...]
# It asks the NAS (over ssh) to take `flock -n` on the same file the nightly runner and `make run`
# use, waits to hear "locked", runs the command here, then closes ssh: the lock is released, and a
# dropped ssh frees it too. Busy means exit 75 and nothing is run. Only the NAS ever runs flock, so
# this works from macOS. NAS_LOCK_SSH names another ssh command (the tests use a fake).
set -u
if [ "$#" -lt 4 ] || [ "$3" != "--" ]; then
	echo "usage: with-nas-lock.sh <ssh-destination> <lock-file> -- <command> [args...]" >&2
	exit 2
fi
dest=$1
lock=$2
shift 3
ssh=${NAS_LOCK_SSH:-ssh}
dir=$(mktemp -d) || exit 2
mkfifo "$dir/in" || exit 2
cleanup() { exec 3>&- 2>/dev/null; rm -rf "$dir"; }
trap cleanup EXIT

"$ssh" "$dest" "flock -n -E 75 $lock sh -c 'echo locked; read _'" <"$dir/in" >"$dir/out" 2>"$dir/err" &
pid=$!
exec 3>"$dir/in"

waited=0
until grep -q '^locked$' "$dir/out" 2>/dev/null; do
	if ! kill -0 "$pid" 2>/dev/null; then
		wait "$pid"
		code=$?
		if [ "$code" -eq 75 ]; then
			echo "someone else is applying: the NAS's apply lock is busy; nothing was run" >&2
			exit 75
		fi
		cat "$dir/err" >&2
		echo "could not take the NAS's apply lock (exit $code); nothing was run" >&2
		exit 1
	fi
	waited=$((waited + 1))
	if [ "$waited" -gt 150 ]; then
		echo "timed out taking the NAS's apply lock; nothing was run" >&2
		exit 1
	fi
	sleep 0.2
done

"$@"
status=$?
exec 3>&-
wait "$pid" 2>/dev/null
exit "$status"
