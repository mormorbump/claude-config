#!/usr/bin/env python3
"""セッション料金通知 / 実モデル単価と Fable 換算の両方で、今回と累計を日本円で通知する。

Claude Code の Stop フックから stdin 経由で transcript_path を受け取り、
macOS 通知(osascript)に次を表示する:

    タイトル  : セッション名(デスクトップアプリのタイトル)
    サブタイトル: 今回の依頼文(最後に人が送ったプロンプトの先頭)
    本文      : 実モデル単価での今回/累計、Fable 換算の今回/累計、モデル内訳

手動実行:
    python3 fable-cost.py                # cwd から現在のセッションを自動検出して通知
    python3 fable-cost.py --transcript /path/to/session.jsonl
    python3 fable-cost.py --json         # 内訳を JSON で出力(通知しない)
    python3 fable-cost.py --no-notify    # 標準出力のみ

設計判断は fable-cost.README.md と adr/0012-session-cost-notification.md を参照。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

# --- 単価表 (USD / 100万トークン) ---
# 出典: https://platform.claude.com/docs/en/about-claude/pricing (2026-12-18 確認)
# 各モデルは (入力, 出力, キャッシュ読み倍率, fast入力, fast出力)。
# キャッシュ書き込みは全モデル共通で 5m=1.25x, 1h=2.0x(入力単価に対する倍率)。
# fast が無いモデルは None。
PRICES: dict[str, tuple] = {
    "fable-5-2":  (8.0, 40.0, 0.025, 16.0, 80.0),
    "mythos-5-2": (8.0, 40.0, 0.025, 16.0, 80.0),
    "fable-5-1":  (10.0, 50.0, 0.025, None, None),
    "mythos-5-1": (10.0, 50.0, 0.025, None, None),
    "fable-5":    (10.0, 50.0, 0.1, None, None),
    "mythos-5":   (10.0, 50.0, 0.1, None, None),
    "opus-5-5":   (4.0, 20.0, 0.05, 8.0, 40.0),
    "opus-5":     (5.0, 25.0, 0.1, 10.0, 50.0),
    "opus-4-8":   (5.0, 25.0, 0.1, None, None),
    "opus-4-7":   (5.0, 25.0, 0.1, None, None),
    "opus-4-6":   (5.0, 25.0, 0.1, None, None),
    "opus-4-5":   (5.0, 25.0, 0.1, None, None),
    "opus-4-1":   (15.0, 75.0, 0.1, None, None),
    "opus-4":     (15.0, 75.0, 0.1, None, None),
    "sonnet-5-5": (2.0, 10.0, 0.05, None, None),
    "sonnet-5":   (2.0, 10.0, 0.1, None, None),
    "sonnet-4-6": (3.0, 15.0, 0.1, None, None),
    "sonnet-4-5": (3.0, 15.0, 0.1, None, None),
    "sonnet-4":   (3.0, 15.0, 0.1, None, None),
    "haiku-5-5":  (0.10, 0.50, 0.1, None, None),  # プロンプト 100k 超は下の HAIKU_55_LONG
    "haiku-4-5":  (1.0, 5.0, 0.1, None, None),
}
HAIKU_55_LONG = (0.50, 2.50, 0.1, None, None)
HAIKU_55_THRESHOLD = 100_000  # 入力+キャッシュ読み+キャッシュ書きの合計
CACHE_W5M_MULT = 1.25
CACHE_W1H_MULT = 2.0
US_GEO_MULT = 1.1          # inference_geo == "us" のとき全区分に掛かる
WEB_SEARCH_USD = 10.0 / 1000  # 1 検索あたり

# Fable 換算に使うモデル。現行の Fable(実際に使っている fable-5-2)に合わせる。
FABLE_REF = os.environ.get("FABLE_COST_REF", "fable-5-2")

# 為替: ライブ取得失敗時のフォールバック
FALLBACK_USDJPY = 157.0
RATE_CACHE_TTL_SEC = 6 * 3600
RATE_CACHE_FILE = Path(__file__).with_name(".fable-cost-rate.json")
FX_URL = "https://open.er-api.com/v6/latest/USD"

PROJECTS_DIR = Path.home() / ".claude" / "projects"

TITLE_MAX = 40
TASK_MAX = 60


# ---------------------------------------------------------------- 為替
def _usd_jpy() -> tuple[float, str]:
    """USD→JPY レートを返す。(rate, source)。

    mac の Python urllib は SSL 未設定で落ちるため curl に委譲する。失敗時は
    キャッシュ→固定値の順にフォールバックし、通知は止めない。
    """
    now = time.time()
    cached = None
    try:
        cached = json.loads(RATE_CACHE_FILE.read_text())
        if now - cached.get("ts", 0) < RATE_CACHE_TTL_SEC:
            return float(cached["rate"]), "cache"
    except Exception:
        pass
    try:
        out = subprocess.run(["curl", "-fsS", "--max-time", "3", FX_URL],
                             capture_output=True, text=True, timeout=5)
        rate = float(json.loads(out.stdout)["rates"]["JPY"])
        if rate > 0:
            try:
                RATE_CACHE_FILE.write_text(json.dumps({"rate": rate, "ts": now}))
            except Exception:
                pass
            return rate, "live"
    except Exception:
        pass
    if cached and cached.get("rate"):
        return float(cached["rate"]), "cache(stale)"
    return FALLBACK_USDJPY, "fallback"


# ---------------------------------------------------------------- モデル
def model_key(model: str | None) -> str | None:
    """claude-opus-5-5 / claude-haiku-4-5-20251001 / claude-opus-5-5[1m] → 単価表のキー。"""
    if not model:
        return None
    m = model.lower().split("[", 1)[0]
    m = re.sub(r"^(anthropic\.|us\.anthropic\.)?claude-", "", m)
    m = re.sub(r"-\d{8}(-v\d+(:\d+)?)?$", "", m)  # 日付サフィックス
    if m in PRICES:
        return m
    # 前方一致(長いキー優先)で吸収する
    for k in sorted(PRICES, key=len, reverse=True):
        if m.startswith(k + "-"):
            return k
    return None


def display_name(key: str | None, raw: str | None = None) -> str:
    if not key:
        return raw or "?"
    family, *ver = key.split("-")
    return f"{family.capitalize()} {'.'.join(ver)}"


def price_usage(key: str, u: dict) -> float | None:
    """1 リクエストの usage を key のモデル単価で USD にする。単価不明なら None。"""
    p = PRICES.get(key)
    if p is None:
        return None
    inp = u.get("input_tokens", 0) or 0
    out = u.get("output_tokens", 0) or 0
    cr = u.get("cache_read_input_tokens", 0) or 0
    cc = u.get("cache_creation") or {}
    w5, w1 = cc.get("ephemeral_5m_input_tokens"), cc.get("ephemeral_1h_input_tokens")
    if w5 is None and w1 is None:  # 内訳が無い古い形式は 5m 扱い
        w5, w1 = u.get("cache_creation_input_tokens", 0) or 0, 0
    w5, w1 = w5 or 0, w1 or 0

    if key == "haiku-5-5" and inp + cr + w5 + w1 > HAIKU_55_THRESHOLD:
        p = HAIKU_55_LONG
    rin, rout, crm, fin, fout = p
    if u.get("speed") == "fast" and fin is not None:
        rin, rout = fin, fout

    usd = (inp * rin + out * rout + cr * rin * crm
           + w5 * rin * CACHE_W5M_MULT + w1 * rin * CACHE_W1H_MULT) / 1_000_000
    if u.get("inference_geo") == "us":
        usd *= US_GEO_MULT
    ws = (u.get("server_tool_use") or {}).get("web_search_requests", 0) or 0
    return usd + ws * WEB_SEARCH_USD


# ---------------------------------------------------------------- transcript
def _resolve_transcript(explicit: str | None) -> Path | None:
    """明示指定 > cwd に対応する projects ディレクトリの最新 jsonl。"""
    if explicit:
        p = Path(explicit)
        return p if p.exists() else None
    cwd = os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    proj = PROJECTS_DIR / cwd.replace("/", "-").replace(".", "-")
    if not proj.is_dir():
        return None
    jsonls = sorted(proj.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    return jsonls[0] if jsonls else None


def _ts(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _human_prompt_text(obj: dict) -> str | None:
    """人が送ったプロンプトなら本文を返す。ツール結果・通知・meta は None。"""
    if obj.get("type") != "user" or obj.get("isMeta"):
        return None
    origin = (obj.get("origin") or {}).get("kind")
    if origin not in (None, "human"):
        return None
    content = (obj.get("message") or {}).get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        if any(c.get("type") == "tool_result" for c in content):
            return None
        text = "\n".join(c.get("text", "") for c in content if c.get("type") == "text")
        if not text and any(c.get("type") == "image" for c in content):
            text = "[画像]"
    else:
        return None
    # アプリが本文に差し込む system-reminder 等は依頼文ではない
    text = re.sub(r"<(system-reminder|ide_[a-z_]+)>.*?</\1>", "", text, flags=re.S).strip()
    if origin is None and (not text or text.startswith("<")):
        return None  # origin の無い古い形式では、コマンド出力などのタグ付き行を除く
    return text or None


def scan(transcript: Path) -> dict:
    """本体とサブエージェントの transcript を走査する。

    返り値: requests(message.id で重複排除した usage 一覧), title, task, task_ts
    """
    files = [transcript]
    sub_dir = transcript.with_suffix("")
    if sub_dir.is_dir():
        files += sorted(sub_dir.rglob("*.jsonl"))

    reqs: dict[str, dict] = {}
    title = None
    task = None
    task_ts = None
    for f in files:
        is_main = f == transcript
        try:
            fh = f.open()
        except Exception:
            continue
        with fh:
            for line in fh:
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                t = obj.get("type")
                if is_main and t == "custom-title" and obj.get("customTitle"):
                    title = obj["customTitle"]
                elif is_main and t == "summary" and obj.get("summary") and not title:
                    title = obj["summary"]
                elif is_main and t == "user":
                    text = _human_prompt_text(obj)
                    if text:
                        task, task_ts = text, _ts(obj.get("timestamp"))
                elif t == "assistant":
                    msg = obj.get("message") or {}
                    usage, mid = msg.get("usage"), msg.get("id")
                    if not usage or not mid:
                        continue
                    # 同じ id は複数行に分かれて書かれる。最初の時刻と最終 usage を使う
                    prev = reqs.get(mid)
                    reqs[mid] = {
                        "model": msg.get("model"),
                        "usage": usage,
                        "ts": prev["ts"] if prev else _ts(obj.get("timestamp")),
                        "sub": not is_main,
                    }
    return {"requests": list(reqs.values()), "title": title, "task": task,
            "task_ts": task_ts, "files": len(files)}


def aggregate(scan_result: dict) -> dict:
    """実モデル単価と Fable 換算で、累計と今回(最後の依頼以降)を集計する。"""
    task_ts = scan_result["task_ts"]
    z = lambda: {"usd": 0.0, "fable_usd": 0.0, "requests": 0}
    total, turn, sub_total = z(), z(), z()
    by_model: dict[str, dict] = {}
    turn_by_model: dict[str, dict] = {}
    tokens = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    unpriced: set[str] = set()

    for r in scan_result["requests"]:
        raw = r["model"]
        if raw == "<synthetic>":
            continue
        key = model_key(raw)
        u = r["usage"]
        actual = price_usage(key, u) if key else None
        fable = price_usage(FABLE_REF, u) or 0.0
        if actual is None:
            unpriced.add(raw or "?")
            actual = 0.0
        name = display_name(key, raw)
        in_turn = task_ts is not None and r["ts"] is not None and r["ts"] >= task_ts

        buckets = [total, by_model.setdefault(name, z())]
        if r["sub"]:
            buckets.append(sub_total)
        if in_turn:
            buckets += [turn, turn_by_model.setdefault(name, z())]
        for b in buckets:
            b["usd"] += actual
            b["fable_usd"] += fable
            b["requests"] += 1

        tokens["input"] += u.get("input_tokens", 0) or 0
        tokens["output"] += u.get("output_tokens", 0) or 0
        tokens["cache_read"] += u.get("cache_read_input_tokens", 0) or 0
        tokens["cache_write"] += u.get("cache_creation_input_tokens", 0) or 0

    return {"total": total, "turn": turn, "subagents": sub_total,
            "by_model": by_model, "turn_by_model": turn_by_model,
            "tokens": tokens, "unpriced": sorted(unpriced)}


# ---------------------------------------------------------------- 表示
def _clip(s: str, n: int) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _yen(usd: float, fx: float) -> str:
    jpy = usd * fx
    return f"¥{jpy:,.1f}" if jpy < 10 else f"¥{jpy:,.0f}"


def _models_label(by_model: dict) -> str:
    names = sorted(by_model, key=lambda k: by_model[k]["usd"], reverse=True)
    return "+".join(names) if names else "-"


def build_message(s: dict, agg: dict, fx: float) -> dict:
    title = _clip(s["title"] or "Claude Code", TITLE_MAX)
    subtitle = _clip(s["task"] or "", TASK_MAX)
    t, tt = agg["total"], agg["turn"]
    ref = display_name(FABLE_REF)
    lines = [
        f"実額 今回 {_yen(tt['usd'], fx)} / 累計 {_yen(t['usd'], fx)}（{_models_label(agg['turn_by_model'] or agg['by_model'])}）",
        f"{ref}換算 今回 {_yen(tt['fable_usd'], fx)} / 累計 {_yen(t['fable_usd'], fx)}",
    ]
    detail = [f"{t['requests']}応答", f"${t['usd']:,.2f}", f"@¥{fx:.1f}"]
    if agg["subagents"]["requests"]:
        detail.insert(1, f"サブ{_yen(agg['subagents']['usd'], fx)}")
    if len(agg["by_model"]) > 1:
        detail.insert(0, " ".join(f"{k} {_yen(v['usd'], fx)}" for k, v in
                                  sorted(agg["by_model"].items(), key=lambda kv: -kv[1]["usd"])))
    if agg["unpriced"]:
        detail.append("単価不明: " + ",".join(agg["unpriced"]))
    lines.append(" · ".join(detail))
    return {"title": title, "subtitle": subtitle, "body": "\n".join(lines)}


def notify(msg: dict) -> None:
    # 文字列は argv で渡す。AppleScript リテラルに埋め込むと引用符でスクリプトが壊れる
    script = [
        "-e", "on run argv",
        "-e", "display notification (item 1 of argv) with title (item 2 of argv) subtitle (item 3 of argv)",
        "-e", "end run",
    ]
    try:
        subprocess.run(["/usr/bin/osascript", *script, msg["body"], msg["title"], msg["subtitle"]],
                       timeout=5, capture_output=True)
    except Exception:
        pass


def read_hook_stdin() -> dict:
    # フックは JSON を書いて stdin を閉じる。手動実行で stdin が開いたままでも止まらないよう
    # 1 秒だけ待つ
    import select
    if sys.stdin.isatty():
        return {}
    try:
        if not select.select([sys.stdin], [], [], 1.0)[0]:
            return {}
        raw = sys.stdin.read()
        return json.loads(raw) if raw.strip() else {}
    except Exception:
        return {}


def main() -> int:
    ap = argparse.ArgumentParser(description="セッション料金通知(実モデル + Fable 換算)")
    ap.add_argument("--transcript", help="セッション jsonl のパス")
    ap.add_argument("--json", action="store_true", help="内訳を JSON 出力(通知しない)")
    ap.add_argument("--no-notify", action="store_true", help="通知せず標準出力のみ")
    args = ap.parse_args()

    try:
        hook = read_hook_stdin()
        transcript = _resolve_transcript(args.transcript or hook.get("transcript_path"))
        if not transcript:
            if args.json:
                print("{}")
            return 0
        s = scan(transcript)
        agg = aggregate(s)
        fx, src = _usd_jpy()
        msg = build_message(s, agg, fx)
    except Exception as e:  # フックは絶対に失敗させない
        print(f"fable-cost: {e}", file=sys.stderr)
        return 0

    if args.json:
        print(json.dumps({"title": s["title"], "task": s["task"], "fable_ref": FABLE_REF,
                          "usdjpy": fx, "fx_source": src, "transcript": str(transcript),
                          "transcript_files": s["files"], **agg, "notification": msg},
                         ensure_ascii=False, indent=2))
        return 0

    print(f"{msg['title']}\n{msg['subtitle']}\n{msg['body']}")
    if not args.no_notify:
        notify(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
