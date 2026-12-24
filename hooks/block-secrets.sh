#!/bin/bash
# .claude/hooks/block-secrets.sh v2
# PreToolUse hook. matcher: Bash|Read|Grep
#
# 設計思想（ambient-hardening-design.md Component 1）:
#   - fail-closed: 予期しない失敗は「黙って許可」せず exit 2 でブロック。
#     PreToolUse 仕様: exit 0(+JSONなし)=通常フロー(実質allow), exit 2=確実にブロック(stderrが理由)。
#   - set -euo pipefail を使う。ただし grep は必ず条件文脈(if grep ...)に置き、
#     裸の grep がマッチなし exit 1 で set -e 即死するのを防ぐ。$(...)代入は || true で受ける。
#   - 判定は JSON({permissionDecision:deny|ask}) を出して exit 0。最終防衛線のみ exit 2。

set -euo pipefail

# --- fail-closed: EXIT trap ---
# 1行目で rc を捕捉（後続で上書きされる前に）。0/2 以外なら stderr へ理由 + exit 2。
trap '
  rc=$?
  if [ "$rc" != "0" ] && [ "$rc" != "2" ]; then
    echo "block-secrets.sh: 予期しない終了 (rc=$rc)。fail-closed によりブロックします。" >&2
    exit 2
  fi
' EXIT

# --- jq 不在チェック ---
if ! command -v jq >/dev/null 2>&1; then
  echo "block-secrets.sh: jq が見つかりません。fail-closed によりブロックします。" >&2
  exit 2
fi

# --- 入力読み込み ---
INPUT=$(cat) || true

# 入力 JSON の妥当性チェック（壊れた入力は fail-closed でブロック）。
# 空入力は「対象なし」として通常フロー(exit 0)を許すが、非空かつ不正 JSON は exit 2。
if [ -n "$INPUT" ]; then
  if ! printf '%s' "$INPUT" | jq -e . >/dev/null 2>&1; then
    echo "block-secrets.sh: 入力 JSON が不正です。fail-closed によりブロックします。" >&2
    exit 2
  fi
fi

TOOL_NAME=$(printf '%s' "$INPUT" | jq -r '.tool_name // empty') || true
CWD=$(printf '%s' "$INPUT" | jq -r '.cwd // empty') || true

# ------------------------------------------------------------------
# ヘルパ: JSON 出力（v1 deny() と同じネスト形）
# ------------------------------------------------------------------
emit_decision() {
  # $1 = deny|ask, $2 = reason
  jq -n --arg decision "$1" --arg reason "$2" '{
    hookSpecificOutput: {
      hookEventName: "PreToolUse",
      permissionDecision: $decision,
      permissionDecisionReason: $reason
    }
  }'
  exit 0
}

deny() { emit_decision "deny" "$1"; }
ask()  { emit_decision "ask"  "$1"; }

# ------------------------------------------------------------------
# 秘密ファイル判定: basename ベースのパターン照合
# 戻り値 0 = 秘密ファイルパターンに合致
# ------------------------------------------------------------------
is_secret_pathlike() {
  # $1 = パス様トークン（ディレクトリを含みうる）
  local p="$1"
  # basename(1) と同じ結果を、プロセスを起動せずに求める（全トークンで呼ばれるため）。
  local base="${p%"${p##*[!/]}"}"          # 末尾の / を除く
  if [ "${#base}" -gt 1024 ]; then
    # bash 3.2 の ${x##*/} は長さの二乗の時間がかかるので、末尾だけを見る。
    # 1 要素が 1024 文字を超えるパスは存在しえない（NAME_MAX は 255）。
    base="${base: -1024}"
    case "$base" in */*) ;; *) return 1 ;; esac
  fi
  base="${base##*/}"
  base="${base%"${base##*[!$'\n']}"}"      # $(basename) と同じく末尾の改行を除く

  # --- 許可（誤検知回避）: これらは秘密扱いしない ---
  case "$base" in
    .env.example|.env.sample|.env.template|.env.dist|.env.test) return 1 ;;
    *.pub) return 1 ;;
  esac

  # --- .env 完全一致 / .env.* ---
  if [ "$base" = ".env" ]; then return 0; fi
  case "$base" in
    .env.*) return 0 ;;
  esac

  # --- 拡張子ベース: *.pem *.key *.p12 *.pfx ---
  case "$base" in
    *.pem|*.key|*.p12|*.pfx) return 0 ;;
  esac

  # --- credentials*.json / service-account*.json / service_account*.json ---
  case "$base" in
    credentials*.json|service-account*.json|service_account*.json) return 0 ;;
  esac

  # --- 個別の既知ファイル名 ---
  case "$base" in
    credentials|.netrc|.npmrc|.pypirc) return 0 ;;
    id_*) case "$base" in *.pub) return 1 ;; *) return 0 ;; esac ;;
    environ) case "$p" in /proc/*/environ) return 0 ;; esac ;;
  esac

  return 1
}

# ------------------------------------------------------------------
# パス絶対化: cwd 基準 + チルダ/$HOME 展開。純文字列処理のみ（プロセス起動なし）。
# 毎 Bash コマンドの全トークンに対して呼ばれるため、ここで readlink/python3 を
# 起動してはならない（1コマンド1秒超の遅延実測あり）。
# 結果は変数 ABS に入れる。$(...) で受けるとトークンごとに fork するため。
# ------------------------------------------------------------------
ABS=""
absolutize() {
  local p="$1"
  # チルダ展開
  case "$p" in
    "~") p="$HOME" ;;
    "~/"*) p="$HOME/${p#\~/}" ;;
  esac
  # $HOME リテラル展開
  case "$p" in
    '$HOME'|'${HOME}') p="$HOME" ;;
    '$HOME/'*) p="$HOME/${p#\$HOME/}" ;;
    '${HOME}/'*) p="$HOME/${p#\$\{HOME\}/}" ;;
  esac
  # cwd 基準で絶対パス化
  case "$p" in
    /*) : ;;
    *) [ -n "$CWD" ] && p="$CWD/$p" ;;
  esac
  ABS="$p"
}

# ------------------------------------------------------------------
# symlink 解決: 絶対パスを受け取り実体パスを返す。
# 呼び出し側が [ -L ] で symlink と確認したときだけ呼ぶこと（プロセス起動を伴う）。
# ------------------------------------------------------------------
resolve_symlink() {
  local p="$1"
  local resolved=""
  if resolved=$(readlink -f -- "$p" 2>/dev/null) && [ -n "$resolved" ]; then
    printf '%s' "$resolved"
  elif command -v python3 >/dev/null 2>&1 && \
       resolved=$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$p" 2>/dev/null) && \
       [ -n "$resolved" ]; then
    printf '%s' "$resolved"
  else
    printf '%s' "$p"
  fi
}

# 互換ラッパ（絶対化 + symlink のときのみ解決）
resolve_path() {
  absolutize "$1"
  if [ -L "$ABS" ]; then
    resolve_symlink "$ABS"
  else
    printf '%s' "$ABS"
  fi
}

# ------------------------------------------------------------------
# 候補の列挙: コマンドを語に分け、引用符を外し、ブレースとグロブを展開して
# 1 行 1 件で出力する。
#
# 全体を 1 つのサブシェルで動かす。語ごとに $(...) や < <(...) を使ってはならない:
#   - fork が語数に比例して増え、20KB のコマンドで 10 秒以上かかる。
#   - bash 3.2 は関数内の < <(...) の fd を関数が返るまで閉じない。約 250 語で fd が
#     256 に届くとヒープを壊し、子プロセスが CPU 100% の無限ループに入る。
# ------------------------------------------------------------------

# 展開済みの 1 件を出力する。グロブは一致したパスに置き換える（なければそのまま）。
emit_candidate() {
  case "$1" in
    "") return 0 ;;
    *$'\n'*)
      # 改行を含むファイル名が混ざったときは行ごとに扱う
      emit_candidate "${1%%$'\n'*}"
      emit_candidate "${1#*$'\n'}"
      return 0
      ;;
    *"*"*|*"?"*|*"["*)
      compgen -G "$1" 2>/dev/null && return 0
      ;;
  esac
  # OS のパス長の上限（macOS 1024、Linux 4096）を超えるものは実在しないので出さない。
  # 8192 は ~ や ${HOME} の展開で縮む分を見込んだ値。
  [ "${#1}" -gt 8192 ] || printf '%s\n' "$1"
}

# 最低限のブレース展開: {a,b,c} を1組だけ含む単純ケースに対応
emit_brace_expanded() {
  local tok="$1" pre rest inner post part
  case "$tok" in
    *"{"*) ;;
    *) emit_candidate "$tok"; return ;;
  esac
  pre="${tok%%\{*}"
  rest="${tok:$((${#pre} + 1))}"           # 最初の { より後ろ
  # { の後に , があり、その後に } があるときだけ展開する。
  # *"{"*","*"}"* と一度に照合すると、閉じない {, が続く入力で長さの三乗の時間がかかる。
  inner="${rest%%,*}"
  case "${rest:${#inner}}" in
    *"}"*) ;;
    *) emit_candidate "$tok"; return ;;
  esac
  inner="${rest%%\}*}"
  post="${tok%%\}*}"
  post="${tok:$((${#post} + 1))}"
  local IFS=','
  for part in $inner; do
    emit_candidate "${pre}${part}${post}"
  done
}

list_candidates() {
  local words tok
  # 同じ語は何度調べても結果が同じなので、最初の 1 回だけ残す（順序は保つ）。
  # 語の区切りは bash の IFS と同じ空白・タブ・改行。
  words=$(printf '%s\n' "$1" | LC_ALL=C awk '{ for (i = 1; i <= NF; i++) if (!seen[$i]++) print $i }') || return 1
  # shellcheck disable=SC2086
  for tok in $words; do
    case "$tok" in
      -*|"") continue ;;
      [\"\'\(]*|*[\"\'\;,\)])
        tok="${tok%\"}"; tok="${tok#\"}"
        tok="${tok%\'}"; tok="${tok#\'}"
        tok="${tok%;}"; tok="${tok%,}"; tok="${tok%)}"; tok="${tok#(}"
        ;;
    esac
    emit_brace_expanded "$tok"
  done
  return 0
}

# ------------------------------------------------------------------
# Bash コマンドから「パス様トークン」を抽出し、実在する秘密ファイルなら ask
# ------------------------------------------------------------------
check_bash_read() {
  local candidates cand resolved
  # 列挙が途中で落ちたら set -e と EXIT trap で exit 2 になる（local と分けて代入する）。
  candidates=$(list_candidates "$1")

  set -f   # 展開は済んでいる。以降は候補を再展開しない
  local IFS=$'\n'
  for cand in $candidates; do
    absolutize "$cand"
    # 1) トークン basename が秘密パターンに合致 → 実在チェック → ask
    if is_secret_pathlike "$cand"; then
      if [ -f "$ABS" ]; then
        ask "秘密ファイルの読み取りの可能性があります: $cand"
      fi
    elif [ -L "$ABS" ]; then
      # 2) トークン名は秘密パターンでないが symlink → リンク先を解決し
      #    リンク先 basename が秘密パターンなら ask（symlink 回避経路対策）。
      #    -L 確認後にのみ resolve_symlink（プロセス起動）を呼ぶ — 全トークンで
      #    起動すると1コマンド1秒超の遅延になる。
      resolved=$(resolve_symlink "$ABS") || true
      if [ -f "$resolved" ] && is_secret_pathlike "$resolved"; then
        ask "秘密ファイル(シンボリックリンク経由)の読み取りの可能性があります: $cand"
      fi
    fi
  done
}

# ==================================================================
# main: tool_name で分岐
# ==================================================================

if [ "$TOOL_NAME" = "Read" ]; then
  FILE_PATH=$(printf '%s' "$INPUT" | jq -r '.tool_input.file_path // empty') || true
  if [ -n "$FILE_PATH" ] && is_secret_pathlike "$FILE_PATH"; then
    ask "秘密ファイルの読み取りの可能性があります: $FILE_PATH"
  fi
  exit 0
fi

if [ "$TOOL_NAME" = "Grep" ]; then
  GREP_PATH=$(printf '%s' "$INPUT" | jq -r '.tool_input.path // empty') || true
  # path が秘密ファイルそのものを指すときのみ ask。ディレクトリ指定は対象外。
  if [ -n "$GREP_PATH" ] && is_secret_pathlike "$GREP_PATH"; then
    RESOLVED=$(resolve_path "$GREP_PATH") || true
    if [ -f "$RESOLVED" ]; then
      ask "秘密ファイルへの grep の可能性があります: $GREP_PATH"
    fi
    # 実在しなくても basename が明確に秘密ファイルなら ask（Read と揃える）
    # ただしディレクトリを指す場合は上の -f で弾かれる。
    if [ ! -e "$RESOLVED" ]; then
      ask "秘密ファイルへの grep の可能性があります: $GREP_PATH"
    fi
  fi
  exit 0
fi

# --- 以降 Bash ---
COMMAND=$(printf '%s' "$INPUT" | jq -r '.tool_input.command // empty') || true

# コマンドが空なら何もしない
[ -z "$COMMAND" ] && exit 0

# ==================================================================
# v1 既存保護（維持）
# ==================================================================

# 先頭コマンド判定（読み取り系免除は「送信/削除系」判定にのみ使う。read検査には適用しない）
FIRST_CMD=$(printf '%s' "$COMMAND" | sed 's/|.*//' | awk '{print $1}' | xargs basename 2>/dev/null) || true
READONLY_CMDS="cat grep rg less head tail read vim vi code nano view wc diff"

is_readonly() {
  local c
  for c in $READONLY_CMDS; do
    [ "$1" = "$c" ] && return 0
  done
  return 1
}

# COMMAND が正規表現に一致するか（引数は grep へ渡す）。
# grep -q は一致した時点でパイプを閉じるので、入力が長いと printf が SIGPIPE で失敗する。
# pipefail の下でそれを「一致なし」と読むと検査が素通りするため、grep の終了コードだけを見る。
# grep 自体の失敗（2 以上）は fail-closed でブロックする。
command_matches() {
  local rc=0
  printf '%s' "$COMMAND" 2>/dev/null | grep -q "$@" || rc=${PIPESTATUS[1]}
  if [ "$rc" -gt 1 ]; then
    echo "block-secrets.sh: grep が失敗しました (rc=$rc)。fail-closed によりブロックします。" >&2
    exit 2
  fi
  return "$rc"
}

# --- 秘密情報の漏洩・設定をブロック ---
if ! is_readonly "$FIRST_CMD"; then
  if command_matches -Ei \
    '(export|set)\s+\w*(PASSWORD|SECRET|TOKEN|API_KEY)\w*=|'\
'(curl|wget|http)\b.*(-H|--header)\s.*\b(Authorization|Bearer|X-API-Key)\b|'\
'echo\s.*\$(PASSWORD|SECRET|TOKEN|API_KEY)\b'; then
    deny "秘密情報の代入・送信を含む可能性のあるコマンドがブロックされました"
  fi
fi

# --- .env / credentials ファイルへの書き込みをブロック（openssl 除外） ---
IS_OPENSSL=false
if command_matches -E '\bopenssl\b'; then IS_OPENSSL=true; fi

if [ "$IS_OPENSSL" = "false" ]; then
  if command_matches -E '(>|tee|cp|mv)\s+\S*\.(env|credentials|pem|key)\b'; then
    deny ".env / 認証ファイルへの書き込みがブロックされました（openssl での鍵/証明書生成は除外）"
  fi
fi

# --- 危険な削除コマンドをブロック ---
IS_AWS_S3=false
if command_matches -E '\baws\s+s3\b'; then IS_AWS_S3=true; fi

if ! is_readonly "$FIRST_CMD" && [ "$IS_AWS_S3" = "false" ]; then
  # フラグは「空白の直後に - で始まるトークン」に限定する。
  # 素の -[a-zA-Z]*r だと job-runner-test のようなハイフン入りパス名の
  # 「-runner」を -r フラグと誤検知する。また [rR] で rm -Rf（大文字R=再帰）も捕捉。
  # セグメント区切りに & を含め、`rm -r x && foo -f` の跨ぎマッチも防ぐ。
  if command_matches -E '\brm\b' && \
     command_matches -E '\brm\b[^|;&]*[[:space:]]-[a-zA-Z]*[rR]' && \
     command_matches -E '\brm\b[^|;&]*[[:space:]]-[a-zA-Z]*f'; then
    deny "rm -rf (再帰的強制削除) は禁止されています"
  fi
  if command_matches -E '\brm\b[^|;&]*[[:space:]]--recursive\b.*[[:space:]]--force\b|\brm\b[^|;&]*[[:space:]]--force\b.*[[:space:]]--recursive\b'; then
    deny "rm --recursive --force は禁止されています"
  fi
fi

# ==================================================================
# 新規: 秘密ファイル読み取り検出（ask）— 実在チェック方式
# 読み取り系こそ判定対象なので is_readonly 免除は適用しない。
# ==================================================================
check_bash_read "$COMMAND"

exit 0
