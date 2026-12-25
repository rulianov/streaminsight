# Shared by services/*/prepare-context.sh (sourced, not run). A build context is assembled from the WORKING TREE:
# what you see in the files is what goes into the image. There is one product version (the VERSION file at the repository
# root); the commit is recorded in the image labels, never typed by hand.
# Variables set here: ROOT, VERSION, COMMIT.

ROOT="$(git -C "$(dirname "${BASH_SOURCE[0]}")" rev-parse --show-toplevel)"
VERSION="$(tr -d '[:space:]' < "$ROOT/VERSION")"
COMMIT="$(git -C "$ROOT" rev-parse --short=12 HEAD)"
# "-dirty": the tree has changes that are not committed, so the commit alone does not describe the image.
[[ -z "$(git -C "$ROOT" status --porcelain)" ]] || COMMIT="$COMMIT-dirty"

# si_copy <dest> <path relative to the repository root>...
# Copies files and folders, keeping their relative paths. Files that git ignores (caches, egg-info, local files) are left out.
si_copy() {
  local dest="$1"; shift
  mkdir -p "$dest"
  git -C "$ROOT" ls-files -z --cached --others --exclude-standard -- "$@" |
    while IFS= read -r -d '' f; do [[ -e "$ROOT/$f" ]] && printf '%s\0' "$f"; done |
    COPYFILE_DISABLE=1 tar -C "$ROOT" --null -T - -cf - | tar -C "$dest" -xf -
}

# si_shared <out> [path...]: the shared product code, installed by the image from baseline/ ("baseline" = what the service is built on).
si_shared() { local out="$1"; shift; si_copy "$out/baseline" pyproject.toml src "$@"; }

# si_service <out> <name> <path inside services/<name>>...
si_service() {
  local out="$1" name="$2" p; shift 2
  for p in "$@"; do
    [[ -e "$ROOT/services/$name/$p" ]] || { echo "services/$name/$p not found" >&2; return 1; }
    si_copy "$out/.svc" "services/$name/$p"
  done
  cp -R "$out/.svc/services/$name/." "$out/"
  rm -rf "$out/.svc"
}

# si_stamp <context dir>: record the product version and the commit in the context and in the image.
si_stamp() {
  echo "$VERSION" > "$1/VERSION"
  echo "$COMMIT" > "$1/COMMIT"
  printf '\nLABEL org.opencontainers.image.version="%s" org.opencontainers.image.revision="%s"\n' "$VERSION" "$COMMIT" >> "$1/Dockerfile"
}
