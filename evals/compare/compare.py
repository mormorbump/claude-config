#!/usr/bin/env python3
"""CLAUDE.md の案どうしを、同じ課題で比べる。

  python3 compare.py --variant now=~/.claude/CLAUDE.md --variant short=./short.md --out result.json

variant の値を空にすると（none=）、CLAUDE.md なしの対照になる。
各案は、その CLAUDE.md だけを置いた空のフォルダで claude -p を動かす。利用者の設定、フック、スキル、MCP は読まない。
採点は、どの案の出力かを伏せて、別の claude -p に確認項目ごとの はい・いいえ で答えさせる。

課題は tasks/*.md。「## 依頼」が渡す文、「## 確認」が採点の項目で、[字数 400] の行だけは機械で数える。
"""
import argparse
import json
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent


def ask(prompt: str, model: str, claude_md: str = "") -> str:
    with tempfile.TemporaryDirectory() as d:
        if claude_md:
            (Path(d) / "CLAUDE.md").write_text(claude_md, encoding="utf-8")
        for _ in range(2):
            r = subprocess.run(
                ["claude", "-p", "--setting-sources", "project", "--strict-mcp-config", "--tools", "",
                 "--no-session-persistence", "--model", model, "--output-format", "json"],
                cwd=d, input=prompt, capture_output=True, text=True, timeout=240)
            try:
                d_ = json.loads(r.stdout)
                if not d_.get("is_error"):
                    return d_["result"]
            except (json.JSONDecodeError, KeyError):
                pass
    raise RuntimeError(f"claude -p が失敗した: {r.stdout[:200]} {r.stderr[:200]}")


def load(path: Path) -> dict:
    t = path.read_text(encoding="utf-8")
    prompt, checks = re.search(r"## 依頼\n(.*?)\n## 確認\n(.*)", t, re.S).groups()
    items = [x[2:].strip() for x in checks.splitlines() if x.startswith("- ")]
    limit = [int(m[1]) for x in items if (m := re.match(r"\[字数 (\d+)\]", x))]
    return {"name": path.stem, "prompt": prompt.strip(), "limit": limit[0] if limit else None,
            "checks": [x for x in items if not x.startswith("[字数")]}


def judge(task: dict, output: str, model: str) -> list:
    listed = "\n".join(f"{i + 1}. {c}" for i, c in enumerate(task["checks"]))
    text = ask(
        "ある依頼と、それへの返答がある。返答が確認項目を満たすかを、項目ごとに判定する。甘く見ない。迷ったら false にする。\n"
        f"JSON の配列だけを返す。長さは {len(task['checks'])}、各要素は {{\"ok\": true か false, \"why\": \"20字以内\"}}。\n\n"
        f"<依頼>\n{task['prompt']}\n</依頼>\n\n<返答>\n{output}\n</返答>\n\n<確認項目>\n{listed}\n</確認項目>", model)
    got = json.loads(re.search(r"\[.*\]", text, re.S)[0])
    if len(got) != len(task["checks"]):
        raise RuntimeError(f"採点の数が合わない: {task['name']}")
    return got


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--variant", action="append", required=True, metavar="名前=ファイル")
    ap.add_argument("--task", action="append", help="課題の名前。省くと全部")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--model", default="claude-opus-5-6")
    ap.add_argument("--jobs", type=int, default=8)
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    variants = {}
    for v in a.variant:
        name, _, file = v.partition("=")
        variants[name] = Path(file).expanduser().read_text(encoding="utf-8") if file else ""
    tasks = [t for t in map(load, sorted((HERE / "tasks").glob("*.md"))) if not a.task or t["name"] in a.task]

    def one(job):
        name, task, run = job
        output = ask(task["prompt"], a.model, variants[name])
        marks = judge(task, output, a.model)
        checks = [{"item": c, **m} for c, m in zip(task["checks"], marks)]
        size = len(re.sub(r"\s", "", output))
        if task["limit"]:
            checks.append({"item": f"{task['limit']}字以内", "ok": size <= task["limit"], "why": f"{size}字"})
        return {"variant": name, "task": task["name"], "run": run, "chars": size, "checks": checks, "output": output}

    with ThreadPoolExecutor(a.jobs) as pool:
        rows = list(pool.map(one, [(v, t, r) for r in range(a.runs) for t in tasks for v in variants]))
    a.out.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")

    print("| 案 | 文字数 | " + " | ".join(t["name"] for t in tasks) + " | 合計 | 平均の長さ |")
    print("|" + "---|" * (len(tasks) + 4))
    for v, text in variants.items():
        mine = [r for r in rows if r["variant"] == v]
        rate = lambda rs: f"{sum(c['ok'] for r in rs for c in r['checks'])}/{sum(len(r['checks']) for r in rs)}"
        print(f"| {v} | {len(text)} | " + " | ".join(rate([r for r in mine if r["task"] == t["name"]]) for t in tasks)
              + f" | {rate(mine)} | {sum(r['chars'] for r in mine) // len(mine)}字 |")


if __name__ == "__main__":
    main()
