#!/usr/bin/env python3
"""Stop hook: 「進捗の停滞」と「期限 N 分前」を外から知らせる。CONDITIONS.md があるときだけ動く。

ISUCON2026 優勝記の hook（最高スコアが 30 分更新なし → 監査役を起こす / 終了 40 分前 → 終盤確認）を一般化したもの。
エージェントの内側からは気づきにくい量（停滞、残り時間）を、応答終了のたびに測って事実として渡す。

動作:
  - CONDITIONS.md が無い → 何もしない（exit 0、出力なし）
  - deadline を過ぎている → 何もしない（止まるのを妨げない）
  - 進捗指標が stall_minutes 以上変化していない → 停滞の知らせ（stall_minutes ごとに最大 1 回）
  - 期限まで final_check_minutes 以内 → 終盤確認の知らせ（1 回だけ）
  - autonomous: true のときだけ decision:block で続行させる。それ以外は additionalContext のみ

進捗指標 (fingerprint):
  - progress_cmd があればその stdout（例: "cat .score"、"git rev-parse HEAD"）
  - 無ければ git の HEAD + status + diff --stat のハッシュ
  - git でなければ、cwd 配下ファイルの最新 mtime（隠しディレクトリ・node_modules は除外、最大 20000 ファイル）

状態は ~/.claude/state/stall/<session_id>.json に持つ（CLAUDE_CONFIG_DIR があればその下）。

CONDITIONS.md のフロントマター:
  deadline: 2026-11-05T18:00:00+09:00   期限（省略可）
  stall_minutes: 30                      停滞とみなす分（既定 30）
  final_check_minutes: 40                終盤確認を促す残り分（既定 40）
  autonomous: false                      true で期限まで続行を促す（既定 false）
  done_marker: 【完了】                   autonomous 時、最終応答にこれがあれば止める
  progress_cmd: "cat .score"             進捗指標を出すコマンド（省略可）

本文の「## 停滞時のチェック」「## 終盤確認」の節があれば、その内容を知らせに添える。
"""
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import conditions_common as cc  # noqa: E402

DEFAULT_STALL_CHECK = """停滞時のチェック（CONDITIONS.md に節が無いときの既定）:
- これまでの判断記録を、別コンテキスト（サブエージェント）に渡して見直す
- 固定の方針と、条件に応じて変える方針を両方比べたか
- 同時に入れた変更の効果を分離できているか
- 結果のばらつきの幅を、施策の効果量と比べたか
- 自分で入れた安全装置・デバッグ処理・検証が負荷や遅延の原因になっていないか"""

DEFAULT_FINAL_CHECK = """終盤確認（CONDITIONS.md に節が無いときの既定）:
- 新しい施策は始めない
- 成果物の状態を再起動・再読込で確かめる
- 動き続ける定期処理・自動更新を止める
- 完了報告を書く（何をしたか、何が未分離・未確定か）"""


def state_dir():
    root = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    d = os.path.join(root, "state", "stall")
    os.makedirs(d, exist_ok=True)
    return d


def load_state(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_state(path, st):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(st, fh, ensure_ascii=False)
    os.replace(tmp, path)


def log(path, msg):
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("%s %s\n" % (dt.datetime.now().astimezone().isoformat(timespec="seconds"), msg))
    except OSError:
        pass


def run(cmd, cwd, timeout=10):
    try:
        r = subprocess.run(cmd, cwd=cwd, shell=isinstance(cmd, str), capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout
    except Exception:
        return 1, ""


def fingerprint(cwd, progress_cmd):
    if progress_cmd:
        code, out = run(progress_cmd, cwd)
        if code == 0:
            return "cmd:" + hashlib.sha1(out.strip().encode("utf-8", "replace")).hexdigest()[:16]
    code, _ = run(["git", "-C", cwd, "rev-parse", "--is-inside-work-tree"], cwd)
    if code == 0:
        parts = []
        for c in (["git", "-C", cwd, "rev-parse", "HEAD"],
                  ["git", "-C", cwd, "status", "--porcelain"],
                  ["git", "-C", cwd, "diff", "--stat"]):
            parts.append(run(c, cwd)[1])
        return "git:" + hashlib.sha1("\n".join(parts).encode("utf-8", "replace")).hexdigest()[:16]
    newest = 0.0
    count = 0
    for root, dirs, files in os.walk(cwd):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("node_modules", "venv", "__pycache__")]
        for f in files:
            count += 1
            if count > 20000:
                break
            try:
                newest = max(newest, os.path.getmtime(os.path.join(root, f)))
            except OSError:
                pass
        if count > 20000:
            break
    return "mtime:%d" % int(newest)


def main():
    try:
        inp = json.load(sys.stdin)
    except Exception:
        inp = {}
    cwd = inp.get("cwd") or os.getcwd()
    session_id = inp.get("session_id") or "unknown"
    last_msg = inp.get("last_assistant_message") or ""

    path, meta, body = cc.load(cwd)
    if not path:
        return 0

    now = dt.datetime.now().astimezone()
    stall_minutes = cc.parse_int(meta.get("stall_minutes"), 30)
    final_minutes = cc.parse_int(meta.get("final_check_minutes"), 40)
    autonomous = cc.parse_bool(meta.get("autonomous"))
    done_marker = meta.get("done_marker") or "【完了】"
    deadline = cc.parse_time(meta.get("deadline"))

    sdir = state_dir()
    spath = os.path.join(sdir, "%s.json" % session_id)
    lpath = os.path.join(sdir, "%s.log" % session_id)
    st = load_state(spath)

    # 期限切れ: 止まるのを妨げない
    if deadline and deadline <= now:
        log(lpath, "deadline passed; allow stop")
        return 0

    # 進捗指標
    fp = fingerprint(cwd, meta.get("progress_cmd"))
    if st.get("fp") != fp:
        st["fp"] = fp
        st["fp_changed_at"] = now.isoformat()
    changed_at = cc.parse_time(st.get("fp_changed_at")) or now
    idle_min = (now - changed_at).total_seconds() / 60.0

    notices = []

    # 停滞
    last_stall = cc.parse_time(st.get("stall_notified_at"))
    if idle_min >= stall_minutes and (last_stall is None or (now - last_stall).total_seconds() / 60.0 >= stall_minutes):
        st["stall_notified_at"] = now.isoformat()
        check = cc.section(body, "停滞") or DEFAULT_STALL_CHECK
        notices.append("[停滞] 進捗指標（%s）が %s 変化していません（stall_minutes=%d）。\n%s"
                       % (fp.split(":")[0], cc.fmt_minutes(idle_min), stall_minutes, check))
        log(lpath, "stall notice idle=%.0fmin fp=%s" % (idle_min, fp))

    # 終盤
    if deadline:
        remaining = (deadline - now).total_seconds() / 60.0
        if remaining <= final_minutes and not st.get("final_notified_at"):
            st["final_notified_at"] = now.isoformat()
            check = cc.section(body, "終盤") or DEFAULT_FINAL_CHECK
            notices.append("[終盤] 期限 %s まで残り %s（final_check_minutes=%d）。\n%s"
                           % (deadline.strftime("%H:%M"), cc.fmt_minutes(remaining), final_minutes, check))
            log(lpath, "final notice remaining=%.0fmin" % remaining)

    save_state(spath, st)

    if autonomous:
        if done_marker in last_msg:
            log(lpath, "done marker found; allow stop")
            return 0
        reason = ["[autonomous] CONDITIONS.md の完了条件を満たすまで続けます。満たしたら最終行に %s と書いて終了します。"
                  % done_marker]
        if deadline:
            reason.append("期限 %s まで残り %s。" % (deadline.strftime("%H:%M"),
                                                  cc.fmt_minutes((deadline - now).total_seconds() / 60.0)))
        reason.extend(notices)
        print(json.dumps({"decision": "block", "reason": "\n".join(reason)}, ensure_ascii=False))
        log(lpath, "block (autonomous)")
        return 0

    if notices:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": "\n\n".join(notices)}},
                         ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # hook は決して落とさない
        print("check_stall: %s" % e, file=sys.stderr)
        sys.exit(0)
