#!/bin/bash
# git フックを置く道具（grepathy、lefthook、git lfs など）を、このリポジトリの .git/hooks に書かせる
# 使い方: ~/.claude/scripts/with-local-hooks.sh npx grepathy init --self-only
#
# 共通フック（ADR-0013）の core.hooksPath があると、これらの道具は共通フックを書き換えようとする。
# .git/hooks に置かれたフックは、共通フックの最後に呼ばれる。
set -euo pipefail
[ "$#" -gt 0 ] || { sed -n '2,3p' "$0" >&2; exit 2; }
hooks="$(cd "$(git rev-parse --git-common-dir)" && pwd)/hooks"
mkdir -p "$hooks"
GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0="$hooks" exec "$@"
