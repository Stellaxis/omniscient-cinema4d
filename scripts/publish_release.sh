#!/usr/bin/env bash
# Run from dev. Only --publish with an explicit version may change GitHub.
set -euo pipefail

fail() { printf 'Error: %s\n' "$*" >&2; exit 1; }
usage() { echo "Usage: $0 [--dry-run [X.Y.Z] | --publish X.Y.Z]"; }
case "${1:---dry-run}" in
    --dry-run) publish=false ;;
    --publish) publish=true; [[ $# == 2 ]] || { usage >&2; exit 2; } ;;
    --help|-h) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
esac
[[ $# -le 2 ]] || { usage >&2; exit 2; }
cd "$(dirname "$0")/.."
status=$(git status --porcelain --untracked-files=normal)
[[ -z "$status" ]] || fail "Clean the working tree before building a release."
version=${2:-$(awk 'NR == 1 && $1 == "#" { print $2 }' CHANGELOG.md)}
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "Expected X.Y.Z"
tag="v$version"
branch="release/c4d-$version"
rev=$(git rev-parse --verify "refs/heads/$branch^{commit}")
repo=Stellaxis/omniscient-cinema4d
identity='Sightskeye <hello@omniscient-app.com>'
[[ $(git show -s --format='%an <%ae>' "$rev") == "$identity" &&
   $(git show -s --format='%cn <%ce>' "$rev") == "$identity" ]] ||
    fail "Unexpected release author or committer."
echo "$branch $rev"
echo "Author and committer verified as $identity"

export GH_HOST=github.com
[[ $(gh api user --jq .login) == Stellaxis ]] || fail "Active GitHub account must be Stellaxis."
echo "GitHub account verified as Stellaxis"
for url in "$(git remote get-url --all origin)" "$(git remote get-url --push --all origin)"; do
    case "${url%.git}" in
        "https://github.com/$repo"|"git@github.com:$repo") ;;
        *) fail "Unexpected origin for $repo" ;;
    esac
done
refs=$(git ls-remote --refs origin refs/heads/master "refs/tags/$tag")
master=$(awk '$2 == "refs/heads/master" {print $1}' <<<"$refs")
[[ -n "$master" && "$master" == "$(git show -s --format=%P "$rev")" ]] ||
    fail "Release must be exactly one commit on top of remote master."
if git show-ref --verify --quiet "refs/tags/$tag" || grep -Fq "refs/tags/$tag" <<<"$refs"; then
    fail "$tag already exists locally or remotely."
fi
echo "Remote master $master verified, $tag available"

out="$HOME/Dev/_work/builds/omniscient-cinema4d/$version"
mkdir -p "$out"
tmp=$(mktemp -d "$out/.release.XXXXXXXX")
trap 'rm -rf "$tmp"' EXIT
asset="$out/OmniscientImporter_c4d_$tag.zip"
git archive --format=zip --output="$tmp/archive.zip" "$rev" OmniscientImporter
unzip -tq "$tmp/archive.zip"
python3 - "$rev" "$version" "$tmp/archive.zip" "$tmp/notes.md" <<'PY'
import ast
from pathlib import Path
import subprocess
import sys
import zipfile

rev, version, archive, notes = sys.argv[1:]

def check(condition, message):
    if not condition:
        raise SystemExit(message)

def git(*args):
    return subprocess.check_output(["git", *args])

root = "OmniscientImporter/"
files = git("ls-tree", "-r", "--name-only", "-z", rev, root).decode().split("\0")[:-1]
with zipfile.ZipFile(archive) as z:
    check(z.comment.decode().strip() == rev, "Archive revision mismatch")
    check([n for n in z.namelist() if not n.endswith("/")] == files, "Unexpected ZIP contents")
    for name in z.namelist():
        parts = name.split("/")
        check(name.startswith(root) and not {"..", "__pycache__", ".DS_Store"}.intersection(parts)
              and not name.endswith((".pyc", ".pyo")), "Invalid ZIP entry: " + name)
    # The entry point exposes the same PLUGIN_INFO dictionary checked by the importer.
    entry = z.read(root + "OmniscientImporter.pyp").decode().splitlines()
    check("from plugin_version import PLUGIN_INFO" in entry and
          '__version__ = PLUGIN_INFO["version"]' in entry, "Unexpected entry point version binding")
    tree = ast.parse(z.read(root + "lib/plugin_version.py"))
    metadata = [ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "PLUGIN_INFO" for t in node.targets)]
    check(len(metadata) == 1 and metadata[0]["version"] == version, "Plugin version mismatch")
changelog = git("show", rev + ":CHANGELOG.md").decode().splitlines()
check(changelog[0].split()[:2] == ["#", version], "Changelog version mismatch")
end = next((i for i, line in enumerate(changelog[1:], 1) if line.startswith("# ")), len(changelog))
body = "\n".join(changelog[1:end]).strip()
check(bool(body), "Empty release notes")
Path(notes).write_text(body + "\n", encoding="utf-8")
print(f"Verified plugin {version}, changelog and {len(files)} tracked plugin files")
PY
mv "$tmp/archive.zip" "$asset"
echo "$(wc -c < "$asset" | tr -d ' ') bytes"
shasum -a 256 "$asset"
if ! "$publish"; then
    echo "Dry run passed. No tag, push or GitHub release created."
    exit 0
fi

export GIT_COMMITTER_NAME=Sightskeye GIT_COMMITTER_EMAIL=hello@omniscient-app.com
git tag -a "$tag" "$rev" -m "Cinema 4D importer $version"
git push --atomic --no-follow-tags --force-with-lease="refs/heads/master:$master" \
    origin "$rev:refs/heads/master" "refs/tags/$tag"
gh release create "$tag" "$asset" --repo "$repo" --verify-tag --latest \
    --title "$tag" --notes-file "$tmp/notes.md"
gh release download "$tag" --repo "$repo" --pattern "${asset##*/}" --dir "$tmp"
cmp "$asset" "$tmp/${asset##*/}"
echo "Published $tag and verified the downloaded ZIP byte for byte."
