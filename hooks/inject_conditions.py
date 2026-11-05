#!/usr/bin/env python3
"""SessionStart hook: CONDITIONS.md を毎セッション自動で注入し、鮮度を事実として添える。

形骸化対策の中身:
  - 読むかどうかをエージェントの判断に任せない（hook が必ず注入する。コンパクション後の再開でも入る）
  - 「更新から N 日」「期限まで N 分」を毎回出す。stale_days を超えたら、その旨を明記する
  - 期限 (deadline) を過ぎた CONDITIONS.md は本文を注入しない。古い条件が黙って効き続けないようにする
  - CONDITIONS.md が無いプロジェクトでは何も出さない（グローバル hook なので通常作業を汚さない）

stdin: Claude Code の SessionStart 入力 JSON (session_id, cwd, source など)
stdout: {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "..."}}

環境変数:
  CLAUDE_CONDITIONS_FILE          探索順を無視して固定パスを使う
  CLAUDE_CONDITIONS_STALE_DAYS    stale とみなす日数 (既定 7)
  CLAUDE_CONDITIONS_MAX_CHARS     注入する本文の上限 (既定 4000)
  CLAUDE_CONDITIONS_NOTICE_ABSENT 1 にすると、無いときも 1 行だけ知らせる (既定 0)
"""
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import conditions_common as cc  # noqa: E402


def emit(text):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}},
                     ensure_ascii=False))


def main():
    try:
        inp = json.load(sys.stdin)
    except Exception:
        inp = {}
    cwd = inp.get("cwd") or os.getcwd()
    source = inp.get("source") or "startup"
    stale_days = cc.parse_int(os.environ.get("CLAUDE_CONDITIONS_STALE_DAYS"), 7)
    max_chars = cc.parse_int(os.environ.get("CLAUDE_CONDITIONS_MAX_CHARS"), 4000)

    path, meta, body = cc.load(cwd)
    if not path:
        if cc.parse_bool(os.environ.get("CLAUDE_CONDITIONS_NOTICE_ABSENT")):
            emit("CONDITIONS.md はこのプロジェクトにありません（.claude/CONDITIONS.md または ./CONDITIONS.md）。"
                 "長時間・自律タスクを始める場合は ~/.claude/templates/CONDITIONS.md から作成します。")
        return 0

    now = dt.datetime.now().astimezone()
    rel = os.path.relpath(path, cwd) if path.startswith(cwd) else path
    header = ["[CONDITIONS] %s（SessionStart: %s）" % (rel, source)]

    upd = cc.updated_at(path, meta)
    age_days = (now - upd).days if upd else None
    if age_days is not None:
        header.append("更新から %d 日経過（%s）" % (age_days, upd.strftime("%Y-%m-%d")))
        if age_days > stale_days:
            header.append("stale_days=%d を超えています。内容が現状と合っているか確認してから使います" % stale_days)

    deadline = cc.parse_time(meta.get("deadline"))
    if deadline:
        remaining = (deadline - now).total_seconds() / 60.0
        if remaining <= 0:
            header.append("期限 %s を過ぎています（%s 前）。この CONDITIONS.md は無効として扱い、本文は注入しません。"
                          "続ける場合は updated と deadline を更新します" % (deadline.strftime("%Y-%m-%d %H:%M"),
                                                                     cc.fmt_minutes(-remaining)))
            emit("\n".join(header))
            return 0
        header.append("期限 %s まで残り %s" % (deadline.strftime("%Y-%m-%d %H:%M"), cc.fmt_minutes(remaining)))
    if cc.parse_bool(meta.get("autonomous")):
        header.append("autonomous=true: Stop hook が期限まで続行を促します。完了したら最終行に %s と書きます"
                      % (meta.get("done_marker") or "【完了】"))

    text = body.strip()
    if len(text) > max_chars:
        text = text[:max_chars] + "\n…（%d 文字で切り詰め。全文は %s）" % (max_chars, rel)
    emit("\n".join(header) + "\n\n" + text)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # hook は決して落とさない
        print("inject_conditions: %s" % e, file=sys.stderr)
        sys.exit(0)
