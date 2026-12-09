# usage: check-commits.sh <tmp-worktree> <tag> <sha>...
# Runs the full suite (`runner.py check`) on each commit in turn, in <tmp-worktree>: a temporary detached
# worktree you create first (`git worktree add --detach <path> <first-sha>`) and remove afterwards.
# Stops at the first failure. Run it with run_in_background; you are told when it ends.
here=$(cd "$(dirname "$0")" && pwd)
wt=$1; tag=$2; shift 2
for sha in "$@"; do
  git -C "$wt" checkout -q --detach "$sha" || { echo "=== $tag checkout $sha failed"; exit 1; }
  echo "=== $tag commit $sha $(git -C "$wt" log -1 --format=%s)"
  python3 -I "$here/runner.py" check "$wt" "$tag-$sha" --wait 86400; rc=$?
  if [ $rc -ne 0 ]; then echo "=== $tag commit $sha FAILED rc=$rc"; exit $rc; fi
done
echo "=== $tag all commits green"
