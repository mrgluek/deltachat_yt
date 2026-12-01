#!/bin/sh
# Start as root only long enough to hand the data directories to the bot user, then drop privileges.
# BOT_UID / BOT_GID (default 10001) set the user; BOT_UID=0 skips the drop and runs as root.
set -eu

uid="${BOT_UID:-10001}"
gid="${BOT_GID:-$uid}"

if [ "$(id -u)" = "0" ] && [ "$uid" != "0" ]; then
    for dir in /app/data /home/bot/.config/ytbot; do
        [ -d "$dir" ] || continue
        # One-time: only when something in the directory belongs to someone else (a restart is a no-op).
        # -h: never follow or modify what a symlink points at.
        if [ "$(stat -c %u "$dir")" != "$uid" ] || [ -n "$(find "$dir" -xdev ! -user "$uid" -print -quit)" ]; then
            echo "entrypoint: giving $dir to uid $uid:$gid (one-time chown)"
            chown -hR "$uid:$gid" "$dir"
        fi
    done
    exec setpriv --reuid="$uid" --regid="$gid" --clear-groups --inh-caps=-all --bounding-set=-all --no-new-privs "$@"
fi

exec "$@"
