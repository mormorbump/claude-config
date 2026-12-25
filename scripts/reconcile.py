#!/usr/bin/env python3
"""同期した設定と、この PC の実際の状態を比べ、ずれを直す（ADR-0015）。

  reconcile.py enable     この PC で有効にし、すぐに 1 回直す
  reconcile.py disable    この PC で止める
  reconcile.py check      ずれを表示するだけ。ずれがあれば終了コード 1
  reconcile.py apply      ずれを直す。--force は 4 個以上の削除も行う
  reconcile.py publish    この PC で更新した版などを、同期するファイルに書く

sync-config.sh がコミットの前に publish、取り込みの後に apply --hook を呼ぶ。
"""
import argparse
import fcntl
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

HOME = Path.home()
CLAUDE = HOME / ".claude"
SKILLS = CLAUDE / "skills"
PLUGINS = CLAUDE / "plugins"
LOCK_FILE = CLAUDE / "plugin-versions.txt"
EXTERNAL = SKILLS / "external-skills.txt"
STATE_DIR = CLAUDE / "state" / "reconcile"
GIT_HOOKS = CLAUDE / "scripts" / "git-hooks"
SELF = "python3 ~/.claude/scripts/reconcile.py"

# hook から呼ばれると PATH が短いことがある
EXTRA_PATH = os.environ.get("RECONCILE_EXTRA_PATH", f"{HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin")
os.environ["PATH"] = os.pathsep.join(x for x in (os.environ.get("PATH", ""), EXTRA_PATH) if x)

# 配布元の登録を伴わない名前。claude plugin の導入と削除の対象にならない
BUILTIN = {"skills-dir", "synced", "inline", "builtin"}
SKILLS_AGENT = "com.mormorbump.claude-skills-sync"
# (ラベル, ひな形, 未登録の PC でも登録するか)
AGENTS = [
    (SKILLS_AGENT, SKILLS / "setup" / f"{SKILLS_AGENT}.plist", True),
    ("com.claude.job-knowledge-extract",
     CLAUDE / "scripts" / "jobs" / "launchd" / "com.claude.job-knowledge-extract.plist", False),
]

HOUR, DAY = 3600, 86400
MAX_REMOVALS = 3
RETRY_AFTER = 6 * HOUR
SETTLE = 60
RETRY_WAIT = float(os.environ.get("RECONCILE_RETRY_WAIT", "1"))


class Broken(Exception):
    """読めないファイルがあり、比べられない。"""


def read_json(path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Broken(f"{path.name} を読めません（{e}）") from e


def write_text(path, text):
    """変わったときだけ、途中の状態を見せずに書く。"""
    if path.exists() and path.read_bytes() == text.encode():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def run(*cmd, timeout=120):
    """(終了コード, 出力)。コマンドがない、時間切れのときも例外にしない。"""
    try:
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, str(e)


def numbers(version):
    m = re.fullmatch(r"v?(\d+(?:\.\d+)+)(?:[-+].*)?", version or "")
    return [int(x) for x in m.group(1).split(".")] if m else None


def newer(a, b):
    """a が b より新しいと分かるときだけ真。番号でない版は比べられない。"""
    x, y = numbers(a), numbers(b)
    return bool(x and y and x > y)


def read_pairs(path):
    """1 行 1 件の「名前 値」。名前が重なったら新しい版を採る。"""
    out = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) == 2 and not line.startswith("#"):
                name, value = parts
                if name not in out or not newer(out[name], value):
                    out[name] = value
    return out


def write_pairs(path, header, pairs):
    write_text(path, f"# {header}\n" + "".join(f"{k} {v}\n" for k, v in sorted(pairs.items())))


class Reconciler:
    def __init__(self, hook=False, dry=False, force=False):
        self.hook, self.dry, self.force = hook, dry, force
        self.now = time.time()
        self.done, self.notes = [], []  # 直したこと、伝えること（キー, 文, 間隔）
        self.skipped = False  # 今回は確かめていない項目がある
        self.tried = set()  # 今回、直す必要があった項目
        self.state = self.load_state()

    # --- 記録と通知 ---
    def load_state(self):
        path = STATE_DIR / "state.json"
        try:
            state = read_json(path, {})
            if isinstance(state, dict):
                return state
        except Broken:
            pass
        if not self.dry:
            path.replace(path.with_suffix(".broken"))
        self.note("state", f"reconcile.py の記録が壊れていたので {path.with_suffix('.broken').name} に退避しました。")
        return {}

    def save(self):
        if not self.dry:
            write_text(STATE_DIR / "state.json", json.dumps(self.state, ensure_ascii=False, indent=1) + "\n")

    def note(self, key, text, every=7 * DAY):
        self.notes.append((key, text, every))

    def fix(self, key, label, action):
        """action は (成否, 説明) を返す。失敗したら、hook からは 6 時間あけて再試行する。"""
        failed = self.state.setdefault("failed", {})
        self.tried.add(key)
        if self.hook and self.now - failed.get(key, 0) < RETRY_AFTER:
            return False
        if self.dry:
            self.done.append(label)
            return False
        ok, detail = action()
        if ok:
            failed.pop(key, None)
            self.done.append(label)
        else:
            failed[key] = self.now
            last = detail.splitlines()[-1][:200] if detail else "理由は不明"
            self.note(f"failed:{key}", f"失敗: {label}（{last}）")
        return ok

    def report(self):
        """伝える文を返す。hook からは、同じ内容を間隔をあけて出す。"""
        told = self.state.setdefault("told", {})
        lines = [f"直しました: {x}" for x in self.done] if not self.dry else [f"ずれ: {x}" for x in self.done]
        for key, text, every in self.notes:
            if self.hook and self.now - told.get(key, 0) < every:
                continue
            told[key] = self.now
            lines.append(text)
        # 解消した項目は、また起きたときにすぐ伝えられるように忘れる
        if not self.skipped:
            failed = self.state["failed"] = {k: v for k, v in self.state.get("failed", {}).items() if k in self.tried}
            current = {k for k, _, _ in self.notes} | {f"failed:{k}" for k in failed} | {"auth"}
            self.state["told"] = {k: v for k, v in told.items() if k in current}
        return lines

    # --- プラグイン ---
    def load_plugins(self):
        s = read_json(CLAUDE / "settings.json", {})
        self.enabled = dict(s.get("enabledPlugins") or {})
        self.declared = dict(s.get("extraKnownMarketplaces") or {})
        self.read_installed()

    def read_installed(self):
        entries = read_json(PLUGINS / "installed_plugins.json", {}).get("plugins", {})
        self.entries = entries
        self.installed = {pid: e.get("version", "") for pid, es in entries.items() for e in es
                          if e.get("scope") == "user" and self.market(pid) not in BUILTIN}
        self.known = read_json(PLUGINS / "known_marketplaces.json", {})

    @staticmethod
    def market(pid):
        return pid.rpartition("@")[2]

    @staticmethod
    def source(entry):
        """claude plugin marketplace add に渡す文字列。扱えない種類なら None。"""
        src = entry.get("source") or {}
        if src.get("ref") or src.get("sha"):
            return None
        return {"github": src.get("repo"), "git": src.get("url")}.get(src.get("source"))

    def auto_updates(self, name):
        """Claude Code が自動で更新する配布元か。"""
        for entry in (self.declared.get(name, {}), self.known.get(name, {})):
            if "autoUpdate" in entry:
                return bool(entry["autoUpdate"])
        repo = (self.known.get(name, {}).get("source") or {}).get("repo") or ""
        return repo.startswith("anthropics/") and name not in ("knowledge-work-plugins", "first-party-plugins")

    def versioned(self):
        """版の一覧で管理するプラグイン。"""
        return [p for p in self.wanted() if not self.auto_updates(self.market(p))]

    def wanted(self):
        return [p for p, on in self.enabled.items() if on and self.market(p) not in BUILTIN]

    def cli(self, *args):
        rc, out = run("claude", "plugin", *args)
        return rc == 0, out

    def plugins(self):
        path = PLUGINS / "installed_plugins.json"
        if self.hook and path.exists() and self.now - path.stat().st_mtime < SETTLE:
            self.skipped = True  # 人が操作している途中かもしれない
            return
        self.load_plugins()
        if shutil.which("claude") is None:
            self.note("cli", "claude コマンドが見つからないので、プラグインを確かめられません。")
            return
        self.remove_leftovers()
        self.add_missing()
        self.update_versions()

    def remove_leftovers(self):
        gone = sorted(p for p in self.installed if p not in self.enabled)
        if gone and not self.force and (not self.enabled or len(gone) > MAX_REMOVALS):
            self.note("many:" + ",".join(gone), "設定にないプラグインがあります。設定の破損かもしれないので消していません: "
                      f"{', '.join(gone)}。消してよければ {SELF} apply --force を実行してください。")
            return
        for pid in gone:
            def uninstall(pid=pid):
                ok, out = self.cli("uninstall", pid, "--scope", "user", "--keep-data")
                self.read_installed()
                return ok and pid not in self.installed, out
            self.fix(f"uninstall:{pid}", f"プラグイン {pid} を外す", uninstall)

        declared_sources = {self.source(v) for v in self.declared.values()} - {None}
        for name, entry in sorted(self.known.items()):
            used = any(self.market(p) == name for p in [*self.entries, *self.enabled])
            replaced = self.source(entry) in declared_sources
            emptied = any(self.market(p) == name for p in gone)
            if name in self.declared or used or not (replaced or emptied):
                continue

            def remove(name=name):
                ok, out = self.cli("marketplace", "remove", name)
                self.read_installed()
                return ok and name not in self.known, out
            self.fix(f"unmarket:{name}", f"配布元 {name} の登録を外す", remove)

    def add_missing(self):
        for pid in self.wanted():
            if pid in self.installed:
                continue
            name = self.market(pid)
            if name not in self.known and not self.add_market(name):
                continue

            def install(pid=pid, name=name):
                ok, out = self.cli("install", pid, "--scope", "user")
                if not ok:  # 手元の一覧が古いと見つからない
                    self.cli("marketplace", "update", name)
                    ok, out = self.cli("install", pid, "--scope", "user")
                self.read_installed()
                return ok and pid in self.installed, out
            self.fix(f"install:{pid}", f"プラグイン {pid} を入れる", install)

    def add_market(self, name):
        src = self.source(self.declared.get(name, {}))
        if not src:
            self.note(f"market:{name}", f"配布元 {name} は自動で登録できません。手動で登録してください。")
            return False

        def add():
            ok, out = self.cli("marketplace", "add", src, "--scope", "user")
            self.read_installed()
            # 同じ配布元が別名で登録済みだと、成功と表示されても登録されない
            return ok and name in self.known, out
        return self.fix(f"market:{name}", f"配布元 {name} を登録する", add)

    def update_versions(self):
        lock, seen, refreshed = read_pairs(LOCK_FILE), self.state.setdefault("versions", {}), set()
        for pid in self.versioned():
            have, want = self.installed.get(pid), lock.get(pid)
            if not have or not want or have == want or newer(have, want):
                continue
            # 番号でない版は前後が分からないので、一覧が変わったときだけ更新する
            if not newer(want, have) and seen.get(pid, {}).get("listed") == want:
                continue

            def update(pid=pid, have=have, want=want):
                name = self.market(pid)
                if name not in refreshed:
                    self.cli("marketplace", "update", name)
                    refreshed.add(name)
                ok, out = self.cli("update", pid, "--scope", "user")
                self.read_installed()
                got = self.installed.get(pid, "")
                said = out.splitlines()[-1] if out else ""
                return ok and not newer(want, got), f"更新後の版は {got}。{said}"
            self.fix(f"update:{pid}", f"プラグイン {pid} を {have} から更新する（一覧の版は {want}）", update)

    def remember_versions(self):
        """次の publish で、人が更新した版と自動で入った版を見分けるために残す。"""
        lock = read_pairs(LOCK_FILE)
        failed = self.state.get("failed", {})
        old = self.state.get("versions", {})
        self.state["versions"] = {
            pid: {"installed": have,
                  "listed": old.get(pid, {}).get("listed") if f"update:{pid}" in failed else lock.get(pid)}
            for pid, have in self.installed.items()}

    def publish_versions(self):
        self.load_plugins()
        lock, seen = read_pairs(LOCK_FILE), self.state.setdefault("versions", {})
        for pid in self.versioned():
            have, want, last = self.installed.get(pid), lock.get(pid), seen.get(pid, {})
            if not have or have == want:
                continue
            by_hand = have != last.get("installed")
            if want is None or (by_hand and newer(have, want)) or (
                    by_hand and last and not newer(want, have) and last.get("listed") == want):
                lock[pid] = have
                seen[pid] = {"installed": have, "listed": have}
        write_pairs(LOCK_FILE, "人が更新したプラグインの版。reconcile.py が書く（ADR-0015）",
                    {p: v for p, v in lock.items() if p in self.enabled and not self.auto_updates(self.market(p))})

    # --- 常駐処理 ---
    def agents(self):
        if shutil.which("launchctl") is None:
            return
        domain = f"gui/{os.getuid()}"
        pending = self.state.setdefault("agents_pending", [])  # 外した後、まだ登録できていないもの
        for label, template, required in AGENTS:
            target = HOME / "Library" / "LaunchAgents" / f"{label}.plist"
            if not template.exists() or not (target.exists() or required):
                continue
            body = template.read_text(encoding="utf-8")
            if "__HOME__" not in body:
                self.note(f"template:{label}", f"{template.name} のひな形に __HOME__ がないので、確かめられません。")
                continue
            body = body.replace("__HOME__", str(HOME))
            want = plistlib.loads(body.encode())
            try:
                same = plistlib.loads(target.read_bytes()) == want
            except Exception:  # ない、または壊れている。どちらも書き直す
                same = False
            rc, out = run("launchctl", "print", f"{domain}/{label}")
            loaded = rc == 0
            wants_load = loaded or required or label in pending
            if same and (loaded or not wants_load):
                if label in pending:
                    pending.remove(label)
                code = re.search(r"last exit code = (\d+)", out)
                if required and code and code.group(1) != "0":
                    self.note(f"agent:{label}", f"常駐処理 {label} が終了コード {code.group(1)} で失敗しています。")
                continue

            if re.search(r"^\s*state = running", out, re.M):
                self.skipped = True
                continue

            def install(label=label, target=target, body=body, want=want, loaded=loaded, wants_load=wants_load):
                if wants_load and label not in pending:
                    pending.append(label)
                    self.save()
                for key in ("StandardOutPath", "StandardErrorPath"):
                    if want.get(key):
                        Path(want[key]).parent.mkdir(parents=True, exist_ok=True)
                write_text(target, body)
                if loaded:
                    run("launchctl", "bootout", f"{domain}/{label}")
                if not wants_load:
                    return True, ""
                for _ in range(5):  # 直前の登録が消えるまで少しかかる
                    rc, out = run("launchctl", "bootstrap", domain, str(target))
                    if rc == 0:
                        pending.remove(label)
                        return True, ""
                    time.sleep(RETRY_WAIT)
                return False, out
            self.fix(f"agent:{label}", f"常駐処理 {label} を登録し直す", install)

    # --- git ---
    def git_hooks(self):
        if not GIT_HOOKS.is_dir():
            return
        _, current = run("git", "config", "--global", "core.hooksPath")
        if not current:
            self.fix("hooksPath", "全リポジトリ共通の git フックを設定する",
                     lambda: self.ok("git", "config", "--global", "core.hooksPath", str(GIT_HOOKS)))
        elif Path(current).expanduser() != GIT_HOOKS:
            self.note("hooksPath", f"core.hooksPath が別の場所（{current}）を指しているので、共通の git フックが動きません。")
        if GIT_HOOKS.stat().st_mode & 0o222:
            self.fix("hooksMode", "共通の git フックを書き込み禁止にする", lambda: self.ok("chmod", "555", str(GIT_HOOKS)))
        for repo in (CLAUDE, SKILLS):
            if (repo / ".git").exists() and run("git", "-C", str(repo), "config", "security.semgrep")[0] == 1:
                self.fix(f"semgrep:{repo.name}", f"{repo.name} の semgrep 検査を切る",
                         lambda repo=repo: self.ok("git", "-C", str(repo), "config", "security.semgrep", "off"))

    @staticmethod
    def ok(*cmd):
        rc, out = run(*cmd)
        return rc == 0, out

    # --- 通知だけのもの ---
    def tools(self):
        missing = [t for t in ("gitleaks", "semgrep") if shutil.which(t) is None]
        if missing:
            self.note("tools:" + ",".join(missing), f"コミットの検査に使う {' と '.join(missing)} が入っていません。"
                      f"brew install {' '.join(missing)} を実行してください。")

    def login(self):
        if self.hook and self.now - self.state.get("auth_checked", 0) < HOUR:
            return
        rc, out = run("claude", "auth", "status", timeout=30)
        try:
            logged_in = json.loads(out)["loggedIn"]
        except (ValueError, KeyError, TypeError):
            return  # 確かめられないときは、切れていると決めつけない
        self.state["auth_checked"] = self.now
        if logged_in:
            self.state.get("told", {}).pop("auth", None)
        else:
            self.note("auth", "ターミナル版 claude のログインが切れています。compact-plus の自動保存が失敗するので、"
                      "claude auth login を実行してください。", every=DAY)

    def local_external(self):
        """git の対象外にしてある、リンクで置いたスキル。"""
        if not SKILLS.is_dir():
            return {}
        out = {}
        for p in SKILLS.iterdir():
            if p.is_symlink() and p.exists() and run("git", "-C", str(SKILLS), "check-ignore", "-q", p.name)[0] == 0:
                rc, url = run("git", "-C", str(p.resolve()), "remote", "get-url", "origin")
                out[p.name] = self.clean_url(url) if rc == 0 else "-"
        return out

    @staticmethod
    def clean_url(url):
        """認証情報を除いた https と git@ だけを残す。ほかはトークンや手元のパスを含みうる。"""
        parts = urlsplit(url)
        if parts.scheme == "https":
            return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))
        return url if re.fullmatch(r"git@[\w.-]+:[\w./-]+", url) else "-"

    def external(self):
        listed, local = read_pairs(EXTERNAL), self.local_external()
        self.state["external"] = sorted(local)
        for name, url in sorted(listed.items()):
            if name not in local:
                self.note(f"external:{name}", f"外部スキル {name} がこの PC にありません（取得元: {url}）。")

    def publish_external(self):
        listed, local = read_pairs(EXTERNAL), self.local_external()
        removed = set(self.state.get("external", [])) - set(local)
        # 一覧にある名前は書き換えない。取得元の書き方が PC ごとに違うと、書き換え合う
        merged = local | {k: v for k, v in listed.items() if k not in removed}
        if merged or EXTERNAL.exists():
            write_pairs(EXTERNAL, "同期の対象外にしている外部スキルと取得元。reconcile.py が書く", merged)

    # --- まとめ ---
    def guard(self, step):
        """1 つの確認が失敗しても、残りを続ける。"""
        try:
            step()
        except Exception as e:
            self.skipped = True
            if not isinstance(e, Broken):
                traceback.print_exc()
            self.note(f"broken:{step.__name__}", f"{step.__name__} の確認が失敗しました（{type(e).__name__}: {e}）。")

    def publish(self):
        self.guard(self.publish_versions)
        self.guard(self.publish_external)
        self.save()

    def apply(self):
        self.guard(self.plugins)
        if hasattr(self, "installed"):
            self.remember_versions()
            self.save()
        for step in (self.agents, self.git_hooks, self.tools, self.login, self.external):
            self.guard(step)
        lines = self.report()
        self.save()
        return lines


def notify(lines):
    """非同期の hook の systemMessage は Claude にだけ届くので、macOS の通知も出す。"""
    text = "\n".join(lines)
    print(json.dumps({"systemMessage": f"PC の状態の確認（reconcile.py）。ユーザーに伝えてください。\n{text}"},
                     ensure_ascii=False))
    if shutil.which("osascript"):
        run("osascript", "-e", "on run argv", "-e", 'display notification (item 1 of argv) with title "Claude Code の設定"',
            "-e", "end run", "--", text[:200], timeout=10)


def main():
    p = argparse.ArgumentParser(description="同期した設定をこの PC に適用する（ADR-0015）")
    p.add_argument("command", choices=["enable", "disable", "check", "apply", "publish"])
    p.add_argument("--hook", action="store_true", help="sync-config.sh から呼ぶときに付ける")
    p.add_argument("--force", action="store_true", help="4 個以上の削除も行う")
    a = p.parse_args()

    if a.command == "check":
        lines = Reconciler(dry=True).apply()
        print("\n".join(lines) or "ずれはありません。")
        return 1 if lines else 0

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if a.hook or a.command == "publish" else 0))
        except BlockingIOError:
            return 0  # 別のセッションが処理中
        r = Reconciler(hook=a.hook, force=a.force)
        if a.command in ("enable", "disable"):
            r.state["enabled"] = a.command == "enable"
            r.save()
        if a.command == "disable":
            print("この PC では自動で直しません。")
            return 0
        if not r.state.get("enabled"):
            if a.command == "apply":
                r.note("disabled", f"この PC では、設定の自動適用が有効になっていません。{SELF} enable を実行してください。")
                lines = r.report()
                r.save()
                if lines:
                    notify(lines) if a.hook else print("\n".join(lines))
            return 0
        if a.command in ("enable", "publish"):
            r.publish()
        if a.command == "publish":
            return 0
        lines = r.apply()
        if a.hook:
            if lines:
                notify(lines)
        else:
            print("\n".join(lines) or "ずれはありません。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
