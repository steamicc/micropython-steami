#!/bin/bash
# Pins the lib/micropython-steami-lib submodule on the latest release of the
# library. Run by the version pin action (steamicc/epinglages), as set in
# .github/epinglages.json:
#   check : prints the pinned and the latest versions, as JSON;
#   apply : moves the submodule to the release EPINGLAGE_VERSION. A failure
#           leaves the submodule as it is and opens an issue with the message.
# The submodule does not need to be initialised.
set -euo pipefail

REPO=steamicc/micropython-steami-lib
SUBMODULE=lib/micropython-steami-lib

fail() {
    echo "$1" >&2
    exit 1
}

# Prints "<commit> <tag>" for each tag. An annotated tag has two lines, the
# second one, ending in ^{}, being its commit.
tags() {
    git ls-remote --tags "https://github.com/$REPO" | awk '
        { tag = $2; sub("^refs/tags/", "", tag); sub(/\^\{\}$/, "", tag); commit[tag] = $1 }
        END { for (tag in commit) print commit[tag], tag }'
}

# Position of a release against the pinned commit: ahead, behind, identical,
# diverged, or unknown when the library does not have the pinned commit.
compare() {
    local answer
    if answer=$(gh api "repos/$REPO/compare/$pinned...$1" --jq .status 2>&1); then
        echo "$answer"
    elif [[ "$answer" == *"HTTP 404"* ]]; then
        echo unknown
    else
        fail "$answer"
    fi
}

pinned=$(git rev-parse "HEAD:$SUBMODULE")

case "${1:-}" in
check)
    latest=$(gh api "repos/$REPO/releases/latest" --jq .tag_name)
    [[ "$latest" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "Unexpected release tag: $latest"
    all=$(tags)
    current=$(awk -v commit="$pinned" '$1 == commit { print $2 }' <<<"$all" | sort -V | tail -n 1)
    current=${current:-${pinned:0:12}}
    status=$(compare "$latest")
    case "$status" in
    identical | behind) latest=$current ;; # Never a step back.
    ahead | diverged | unknown) ;;
    *) fail "Unexpected comparison status: $status" ;;
    esac
    jq -n --arg old "$current" --arg new "$latest" '{ancienne: $old, nouvelle: $new}'
    ;;
apply)
    version=$EPINGLAGE_VERSION
    status=$(compare "$version")
    [ "$status" = ahead ] ||
        fail "$version is not ahead of the pinned commit $pinned ($status): pin $SUBMODULE by hand."
    others=$(gh pr list -R steamicc/micropython-steami --base stm32-steami-rev1d-final --limit 100 \
        --json number,headRefName,files | jq -r --arg path "$SUBMODULE" '
        [.[] | select(.headRefName != "chore/epinglages" and any(.files[]; .path == $path))
        | "#\(.number)"] | join(", ")')
    [ -z "$others" ] || fail "$SUBMODULE is already changed by $others: merge or close it first."
    all=$(tags)
    commit=$(awk -v tag="$version" '$2 == tag { print $1 }' <<<"$all")
    [[ "$commit" =~ ^[0-9a-f]{40}$ ]] || fail "Commit of $version not found."
    git update-index --cacheinfo "160000,$commit,$SUBMODULE"
    {
        echo "[Changes since the pinned commit](https://github.com/$REPO/compare/$pinned...$version)."
        echo
        echo "\`build_steami32\` builds the firmware with this release frozen in: it fails when the firmware no longer fits in the flash."
    } >>"$EPINGLAGE_NOTE"
    ;;
*)
    echo "Usage: pin_steami_lib.sh check|apply" >&2
    exit 2
    ;;
esac
