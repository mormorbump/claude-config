#!/usr/bin/env python3
"""Claude Code の transcript (~/.claude/projects/**/*.jsonl) から usage を集計する。

ISUCON2026 優勝記（kawasy 氏）の集計方法に合わせる:
  - 1 回の応答が複数行に分かれて同じ usage を繰り返すため、message.id ごとに 1 回だけ数える
  - input / cache_creation / cache_read / output の 4 種をすべて出す
  - サブエージェントの transcript（<session>/subagents/*.jsonl）も含める

使い方:
  python3 ~/.claude/scripts/claude_usage.py                 # 合計 + 日別
  python3 ~/.claude/scripts/claude_usage.py --by project    # プロジェクト別
  python3 ~/.claude/scripts/claude_usage.py --by session --since 2026-11-01
  python3 ~/.claude/scripts/claude_usage.py --project obsidian --by model
  python3 ~/.claude/scripts/claude_usage.py --json

標準ライブラリのみ。Python 3.9 以上。
"""
import argparse
import datetime as dt
import glob
import json
import os
import sys
from collections import defaultdict

USAGE_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")


def parse_ts(s):
    """ISO8601 ('Z' 付き含む) をローカル時刻の datetime に。失敗時 None。"""
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        d = dt.datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.astimezone()
    except Exception:
        return None


def iter_records(projects_dir):
    """全 transcript から (project, session, is_subagent, record) を yield。"""
    pattern = os.path.join(projects_dir, "**", "*.jsonl")
    for path in glob.glob(pattern, recursive=True):
        rel = os.path.relpath(path, projects_dir)
        parts = rel.split(os.sep)
        project = parts[0]
        is_sub = "subagents" in parts
        session = parts[1] if is_sub else os.path.splitext(parts[-1])[0]
        try:
            fh = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("type") != "assistant":
                    continue
                msg = rec.get("message") or {}
                usage = msg.get("usage")
                if not isinstance(usage, dict):
                    continue
                yield project, session, is_sub, rec, msg, usage


def collect(projects_dir, since=None, until=None, project_filter=None, session_filter=None):
    """message.id で重複排除した行の一覧を返す。"""
    rows = {}
    for project, session, is_sub, rec, msg, usage in iter_records(projects_dir):
        cwd = rec.get("cwd") or project
        if project_filter and project_filter not in cwd and project_filter not in project:
            continue
        if session_filter and session_filter not in session:
            continue
        ts = parse_ts(rec.get("timestamp"))
        if since and ts and ts.date() < since:
            continue
        if until and ts and ts.date() > until:
            continue
        key = msg.get("id") or rec.get("requestId") or rec.get("uuid")
        vals = {k: int(usage.get(k) or 0) for k in USAGE_KEYS}
        cc = usage.get("cache_creation") or {}
        vals["cache_5m"] = int(cc.get("ephemeral_5m_input_tokens") or 0)
        vals["cache_1h"] = int(cc.get("ephemeral_1h_input_tokens") or 0)
        row = rows.get(key)
        if row is None:
            rows[key] = {
                "id": key,
                "project": cwd,
                "session": session,
                "subagent": is_sub,
                "model": msg.get("model") or rec.get("requestedModel") or "?",
                "ts": ts,
                **vals,
            }
        else:
            # 同じ message.id の行は同じ usage を繰り返す想定だが、念のため最大値を採る
            for k, v in vals.items():
                row[k] = max(row[k], v)
            if row["ts"] is None:
                row["ts"] = ts
    return list(rows.values())


def group_key(row, by):
    if by == "day":
        return row["ts"].strftime("%Y-%m-%d") if row["ts"] else "unknown"
    if by == "project":
        return row["project"]
    if by == "model":
        return row["model"]
    if by == "session":
        return ("%s %s" % (row["project"], row["session"][:8])) + (" (sub)" if row["subagent"] else "")
    return "total"


def aggregate(rows, by):
    agg = defaultdict(lambda: {"requests": 0, "ctx_max": 0, **{k: 0 for k in USAGE_KEYS}, "cache_5m": 0, "cache_1h": 0})
    for r in rows:
        g = agg[group_key(r, by)]
        g["requests"] += 1
        for k in USAGE_KEYS + ("cache_5m", "cache_1h"):
            g[k] += r[k]
        ctx = r["input_tokens"] + r["cache_creation_input_tokens"] + r["cache_read_input_tokens"]
        g["ctx_max"] = max(g["ctx_max"], ctx)
    return agg


def fmt(n):
    return "{:,}".format(n)


def print_table(agg, by):
    keys = sorted(agg.keys())
    header = [by, "req", "input", "cache_create", "cache_read", "output", "total", "cache_hit", "ctx_max"]
    lines = [header]
    for k in keys:
        g = agg[k]
        inp_side = g["input_tokens"] + g["cache_creation_input_tokens"] + g["cache_read_input_tokens"]
        total = inp_side + g["output_tokens"]
        hit = (100.0 * g["cache_read_input_tokens"] / inp_side) if inp_side else 0.0
        lines.append([
            k[:48], fmt(g["requests"]), fmt(g["input_tokens"]), fmt(g["cache_creation_input_tokens"]),
            fmt(g["cache_read_input_tokens"]), fmt(g["output_tokens"]), fmt(total), "%.2f%%" % hit, fmt(g["ctx_max"]),
        ])
    widths = [max(len(str(row[i])) for row in lines) for i in range(len(header))]
    for i, row in enumerate(lines):
        cells = []
        for j, cell in enumerate(row):
            cells.append(str(cell).ljust(widths[j]) if j == 0 else str(cell).rjust(widths[j]))
        print("  ".join(cells))
        if i == 0:
            print("  ".join("-" * w for w in widths))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"),
                    help="Claude Code の設定ディレクトリ (既定: $CLAUDE_CONFIG_DIR か ~/.claude)")
    ap.add_argument("--by", choices=["total", "day", "project", "model", "session"], action="append",
                    help="集計軸。複数指定可 (既定: total と day)")
    ap.add_argument("--since", help="YYYY-MM-DD (ローカル日付、この日以降)")
    ap.add_argument("--until", help="YYYY-MM-DD (ローカル日付、この日以前)")
    ap.add_argument("--project", help="プロジェクトパスの部分一致で絞る")
    ap.add_argument("--session", help="セッション ID の部分一致で絞る")
    ap.add_argument("--json", action="store_true", help="JSON で出力")
    args = ap.parse_args()

    projects_dir = os.path.join(args.root, "projects")
    if not os.path.isdir(projects_dir):
        print("transcript ディレクトリが見つかりません: %s" % projects_dir, file=sys.stderr)
        return 2
    since = dt.date.fromisoformat(args.since) if args.since else None
    until = dt.date.fromisoformat(args.until) if args.until else None
    rows = collect(projects_dir, since, until, args.project, args.session)
    bys = args.by or ["total", "day"]

    if args.json:
        out = {}
        for by in bys:
            agg = aggregate(rows, by)
            out[by] = {k: dict(v) for k, v in agg.items()}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    print("transcripts: %s" % projects_dir)
    print("dedup: message.id ごとに 1 回 (%s requests)" % fmt(len(rows)))
    for by in bys:
        print()
        print_table(aggregate(rows, by), by)
    print()
    print("cache_hit = cache_read / (input + cache_create + cache_read)。ctx_max = 1 リクエストで読んだ入力側トークンの最大値")
    return 0


if __name__ == "__main__":
    sys.exit(main())
