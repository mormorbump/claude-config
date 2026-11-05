"""CONDITIONS.md を探して読む共通処理。inject_conditions.py / check_stall.py から使う。

探索順:
  1. 環境変数 CLAUDE_CONDITIONS_FILE
  2. <cwd>/.claude/CONDITIONS.md
  3. <cwd>/CONDITIONS.md

フロントマター（--- で囲まれた key: value 行）だけを簡易パースする。YAML ライブラリは使わない。
"""
import datetime as dt
import os
import re

CANDIDATES = (os.path.join(".claude", "CONDITIONS.md"), "CONDITIONS.md")


def find_conditions(cwd):
    env = os.environ.get("CLAUDE_CONDITIONS_FILE")
    if env and os.path.isfile(env):
        return env
    for rel in CANDIDATES:
        p = os.path.join(cwd, rel)
        if os.path.isfile(p):
            return p
    return None


def parse_frontmatter(text):
    """先頭の --- ... --- を key: value の dict に。本文も返す。"""
    meta = {}
    body = text
    m = re.match(r"^---[ \t]*\n(.*?)\n---[ \t]*\n?", text, re.S)
    if m:
        for line in m.group(1).splitlines():
            line = line.split(" #", 1)[0].rstrip()
            if not line or line.lstrip().startswith("#") or ":" not in line:
                continue
            k, v = line.split(":", 1)
            v = v.strip().strip('"').strip("'")
            meta[k.strip()] = v
        body = text[m.end():]
    return meta, body


def parse_time(s):
    """ISO8601 (日付のみ / 'Z' / オフセット付き) を aware datetime に。失敗時 None。"""
    if not s:
        return None
    s = s.strip()
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        if len(s) == 10:  # YYYY-MM-DD → その日の終わり (ローカル)
            d = dt.datetime.fromisoformat(s).replace(hour=23, minute=59, second=59)
        else:
            d = dt.datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.astimezone()  # naive はローカル時刻とみなす
        return d
    except Exception:
        return None


def parse_bool(s, default=False):
    if s is None:
        return default
    return str(s).strip().lower() in ("1", "true", "yes", "on")


def parse_int(s, default):
    try:
        return int(str(s).strip())
    except Exception:
        return default


def section(body, keyword):
    """見出しに keyword を含む節の本文を返す。無ければ None。"""
    lines = body.splitlines()
    out = []
    taking = False
    for line in lines:
        if re.match(r"^#{1,6}\s", line):
            if taking:
                break
            taking = keyword in line
            continue
        if taking:
            out.append(line)
    text = "\n".join(out).strip()
    return text or None


def load(cwd):
    """CONDITIONS.md を読み、(path, meta, body) を返す。無ければ (None, {}, '')。"""
    path = find_conditions(cwd)
    if not path:
        return None, {}, ""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None, {}, ""
    meta, body = parse_frontmatter(text)
    return path, meta, body


def updated_at(path, meta):
    """updated: があればそれ、無ければ mtime。aware datetime。"""
    d = parse_time(meta.get("updated"))
    if d:
        return d.replace(hour=0, minute=0, second=0) if len(str(meta.get("updated")).strip()) == 10 else d
    try:
        return dt.datetime.fromtimestamp(os.path.getmtime(path)).astimezone()
    except OSError:
        return None


def fmt_minutes(mins):
    mins = int(mins)
    if mins >= 120:
        return "%d時間%d分" % (mins // 60, mins % 60)
    return "%d分" % mins
