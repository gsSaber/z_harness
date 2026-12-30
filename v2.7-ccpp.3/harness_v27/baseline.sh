#!/bin/sh
# Executed only inside a new disposable task container.
set -eu
test -f /.dockerenv
cd /testbed
test "$(git rev-parse --show-toplevel)" = /testbed
test -d .git
base=$(git rev-parse HEAD)
# Discard test/build transcripts left from image creation, retaining installed dependencies.
rm -rf /tmp/pytest-of-root /tmp/tmp*conans /root/.bash_history /root/.python_history /testbed/.pytest_cache
find /testbed -type d -name .venv -prune -o -type d -name __pycache__ -prune -exec rm -rf -- {} +
tmpgit=$(mktemp -d)
git -C "$tmpgit" init -q
git -C "$tmpgit" -c protocol.file.allow=always fetch -q --depth=1 --no-tags --no-recurse-submodules file:///testbed "$base"
git -C "$tmpgit" update-ref refs/heads/task-base "$base"
git -C "$tmpgit" symbolic-ref HEAD refs/heads/task-base
git -C "$tmpgit" read-tree "$base"
rm -f "$tmpgit/.git/FETCH_HEAD"
# C/C++ checkouts can include initialized submodules. The parent .git/modules
# will disappear. Remove stale child git links and history, keeping their sources.
find /testbed -mindepth 2 -name .git -prune -exec rm -rf -- {} +
rm -rf -- /testbed/.git
mv "$tmpgit/.git" /testbed/.git
rmdir "$tmpgit"
test "$(git rev-parse HEAD)" = "$base"
test "$(git cat-file --batch-all-objects --batch-check='%(objecttype)' | grep -cx commit)" = 1
test -z "$(git remote)"
test ! -e .git/objects/info/alternates
# Image creation sometimes modified a lockfile or left generated artifacts. Record
# these before rollout so the patch contains only agent changes.
if test -n "$(git status --porcelain)"; then
    git add -A
    stamp=$(git log -1 --format=%cI)
    GIT_AUTHOR_DATE="$stamp" GIT_COMMITTER_DATE="$stamp" git -c user.name="Image setup" \
        -c user.email=image@localhost -c commit.gpgsign=false commit -qm "Record task image setup"
fi
