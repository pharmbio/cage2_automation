#!/bin/bash
# Update everything this platform runs:
#   1. git pull (with automatic merge) this repo, the status DB and every SiLA server checkout
#   2. upgrade the uu* packages (uupythonlab, uulabscheduler, uulaborchestrator)
#      in the currently active Python environment
#
# Usage: activate the venv you run the platform with, then
#            ./update_all.sh
#        or point at a venv explicitly:
#            VENV=/path/to/venv ./update_all.sh
#
# The body lives in main() so bash has parsed the whole script before the git pull
# below can rewrite this file.

# Git checkouts to pull, relative to the directory of this script.
# Keep in sync with lab_adaption/terminator_config (the directories the terminals cd into).
REPOS=(
    "."
    "platform_status_db"
    "../sila_servers/genericroboticarm"
    "../sila_servers/echo"
    "../sila_servers/sealer"
    "../sila_servers/barcodereader"
    "../sila_servers/cytomat2C"
    "../sila_servers/liconic"
    "../sila_servers/multiflowfx"
    "../sila_servers/bluewasher"
    "../sila_servers/washer405"
    "../sila_servers/squid"
)

main() {
    local here
    here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

    # --- pick the Python environment ---
    local venv="${VENV:-${VIRTUAL_ENV:-}}"
    if [ -z "$venv" ]; then
        echo "❌ no Python environment active: activate the platform venv or set VENV=/path/to/venv"
        exit 1
    fi
    local py="$venv/bin/python"
    if [ ! -x "$py" ]; then
        echo "❌ no python at $py"
        exit 1
    fi
    echo "🐍 using $venv"

    local failed=() skipped=()

    # --- Step 1: git pull every checkout ---
    local rel repo branch
    for rel in "${REPOS[@]}"; do
        repo="$(realpath -m "$here/$rel")"
        if ! git -C "$repo" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
            echo "⚠️  $rel: not a git checkout ($repo), skipping"
            skipped+=("$rel")
            continue
        fi
        branch="$(git -C "$repo" branch --show-current)"
        echo "🔹 $rel [$branch]"
        # fast-forward if possible, otherwise an automatic merge commit
        if ! git -C "$repo" pull --no-rebase --no-edit; then
            if git -C "$repo" rev-parse -q --verify MERGE_HEAD >/dev/null; then
                # merge conflict: undo it so the checkout is left as it was
                git -C "$repo" merge --abort
                echo "❌ $rel: merge conflict, aborted - merge manually"
            else
                echo "❌ $rel: pull failed (uncommitted changes in the way, detached HEAD or no network?)"
            fi
            failed+=("$rel")
        fi
    done

    # --- Step 2: upgrade the uu* packages in the active environment ---
    # uv is much faster; fall back to pip when it is not installed
    local pip=() target=()
    if command -v uv >/dev/null; then
        pip=(uv pip)
        target=(--python "$py")
    else
        pip=("$py" -m pip)
    fi
    local editable
    editable="$("${pip[@]}" list "${target[@]}" --editable --format=freeze 2>/dev/null \
        | cut -d= -f1 | tr '[:upper:]_' '[:lower:]-')"

    # Read from pyproject.toml after the pull so new version pins are respected.
    # Packages installed editable (git checkouts) are already covered by step 1.
    local deps=()
    mapfile -t deps < <("$py" - "$here/pyproject.toml" <<'EOF'
import re, sys, tomllib
with open(sys.argv[1], "rb") as f:
    deps = tomllib.load(f)["project"]["dependencies"]
for d in deps:
    name = re.split(r"[\s<>=!~@\[;]", d, maxsplit=1)[0]
    if name.lower().startswith("uu"):
        print(f"{name}\t{d}")
EOF
)
    if [ ${#deps[@]} -eq 0 ]; then
        echo "❌ no uu* packages found in pyproject.toml"
        failed+=("pip upgrades")
    fi

    local line name spec norm specs=()
    for line in "${deps[@]}"; do
        name="${line%%$'\t'*}"
        spec="${line#*$'\t'}"
        norm="$(echo "$name" | tr '[:upper:]_' '[:lower:]-')"
        if grep -qx "$norm" <<<"$editable"; then
            echo "🔹 $name is installed editable, covered by git pull"
            continue
        fi
        specs+=("$spec")
    done

    # one call, so dependencies are resolved once for all packages
    if [ ${#specs[@]} -gt 0 ]; then
        echo "🔹 upgrading: ${specs[*]}"
        "${pip[@]}" install "${target[@]}" --upgrade "${specs[@]}" || failed+=("pip upgrades")
    fi

    # --- Summary ---
    echo
    [ ${#skipped[@]} -gt 0 ] && echo "⚠️  skipped: ${skipped[*]}"
    if [ ${#failed[@]} -gt 0 ]; then
        echo "❌ failed: ${failed[*]}"
        exit 1
    fi
    echo "✅ everything up to date"
}

main "$@"
exit
