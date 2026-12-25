#!/usr/bin/env python3
"""scripts/reconcile.py と sync-config.sh の連携のテスト（ADR-0015）。

偽の claude / launchctl / osascript を使い、一時的な HOME の中だけで動く。
実行: python3 ~/.claude/hooks/tests/test_reconcile.py
"""
import json
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "reconcile.py"
SYNC = REPO / "hooks" / "sync-config.sh"
sys.path.insert(0, str(REPO / "scripts"))
sys.dont_write_bytecode = True

SKILLS_LABEL = "com.mormorbump.claude-skills-sync"
JOB_LABEL = "com.claude.job-knowledge-extract"

FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
H = Path(os.environ["HOME"]); C = H / ".claude"; P = C / "plugins"
def load(p, d): return json.loads(p.read_text()) if p.exists() else d
def save(p, v): p.write_text(json.dumps(v, indent=2))
a = sys.argv[1:]
with open(H / "calls.log", "a") as f: f.write("claude " + " ".join(a) + "\n")
fail = load(H / "fail.json", [])
if any(" ".join(a).startswith(x) for x in fail): print("boom", file=sys.stderr); sys.exit(1)
if a[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": load(H / "auth.json", True)})); sys.exit(0)
cat = load(H / "catalog.json", {}); S = C / "settings.json"
s = load(S, {}); k = load(P / "known_marketplaces.json", {}); i = load(P / "installed_plugins.json", {"plugins": {}})
def src(v): return v["source"].get("repo") or v["source"].get("url")
def put(pid):
    n, m = pid.split("@"); snap = k.get(m, {}).get("_snap", {})
    if n not in snap: print("not found in marketplace", file=sys.stderr); sys.exit(1)
    i["plugins"][pid] = [{"scope": "user", "version": snap[n]}]
def flush(): save(S, s); save(P / "known_marketplaces.json", k); save(P / "installed_plugins.json", i)
pos = [x for x in a if not x.startswith("-") and x != "user"]
if pos[:3] == ["plugin", "marketplace", "add"]:
    if any(src(v) == pos[3] for v in k.values()): print("already on disk"); sys.exit(0)
    c = cat[pos[3]]; key = "url" if "://" in pos[3] else "repo"
    k[c["name"]] = {"source": {"source": "git" if key == "url" else "github", key: pos[3]}, "_snap": c["plugins"]}
elif pos[:3] == ["plugin", "marketplace", "remove"]:
    k.pop(pos[3]); s.get("extraKnownMarketplaces", {}).pop(pos[3], None)
    i["plugins"] = {x: v for x, v in i["plugins"].items() if not x.endswith("@" + pos[3])}
elif pos[:3] == ["plugin", "marketplace", "update"]:
    k[pos[3]]["_snap"] = cat[src(k[pos[3]])]["plugins"]
elif pos[:2] == ["plugin", "uninstall"]:
    i["plugins"].pop(pos[2]); s.get("enabledPlugins", {}).pop(pos[2], None)
elif pos[:2] in (["plugin", "install"], ["plugin", "update"]): put(pos[2])
else: sys.exit(2)
flush()
'''

FAKE_LAUNCHCTL = r'''#!/usr/bin/env python3
import json, os, sys, plistlib
from pathlib import Path
H = Path(os.environ["HOME"]); F = H / "launchd.json"
d = json.loads(F.read_text()) if F.exists() else {}
a = sys.argv[1:]
with open(H / "calls.log", "a") as f: f.write("launchctl " + " ".join(a) + "\n")
fail = H / "fail.json"
if fail.exists() and "launchctl " + a[0] in json.loads(fail.read_text()): sys.exit(5)
if a[0] == "bootstrap":
    label = plistlib.loads(Path(a[2]).read_bytes())["Label"]
    if label in d: sys.exit(5)
    d[label] = "0"
elif a[0] in ("bootout", "print"):
    label = a[1].split("/")[-1]
    if label not in d: sys.exit(113)
    if a[0] == "bootout": d.pop(label)
    elif d[label] == "running": print("\tstate = running")
    else: print("\tlast exit code = " + d[label])
F.write_text(json.dumps(d))
'''

FAKE_OSASCRIPT = '#!/bin/sh\necho "osascript" >> "$HOME/calls.log"\n'
FAKE_OK = "#!/bin/sh\nexit 0\n"


def git(*args, cwd, env):
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout


class Base(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="reconcile-")).resolve()
        self.c = self.home / ".claude"
        self.addCleanup(self.clean)
        self.bin = self.home / "bin"
        for d in (self.c / "plugins", self.c / "skills" / "setup", self.c / "scripts" / "git-hooks",
                  self.c / "scripts" / "jobs" / "launchd", self.bin):
            d.mkdir(parents=True)
        for name, body in {"claude": FAKE_CLAUDE, "launchctl": FAKE_LAUNCHCTL, "osascript": FAKE_OSASCRIPT,
                           "gitleaks": FAKE_OK, "semgrep": FAKE_OK}.items():
            p = self.bin / name
            p.write_text(body)
            p.chmod(0o755)
        self.env = {"HOME": str(self.home), "PATH": f"{self.bin}:{Path(sys.executable).parent}:/usr/bin:/bin",
                    "RECONCILE_EXTRA_PATH": "", "RECONCILE_RETRY_WAIT": "0", "GIT_CONFIG_NOSYSTEM": "1", "LANG": "en_US.UTF-8",
                    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        for repo in (self.c, self.c / "skills"):
            git("init", "-q", "-b", "main", cwd=repo, env=self.env)
        self.write_template(SKILLS_LABEL, self.c / "skills" / "setup", "hooks/sync-skills.sh")
        self.write_template(JOB_LABEL, self.c / "scripts" / "jobs" / "launchd", "scripts/jobs/run-job.sh")
        # 既定は「ずれなし」: a@mk が 1.0.0 で入っている
        self.catalog({"o/mk": {"name": "mk", "plugins": {"a": "1.0.0", "b": "1.0.0"}}})
        self.settings({"a@mk": True}, {"mk": "o/mk"})
        self.known({"mk": ("o/mk", {"a": "1.0.0", "b": "1.0.0"})})
        self.installed({"a@mk": "1.0.0"})

    def clean(self):
        hooks = self.c / "scripts" / "git-hooks"
        if hooks.exists():
            hooks.chmod(0o755)  # 書き込み禁止のままだと消せない
        shutil.rmtree(self.home)

    # --- 準備 ---
    def write_template(self, label, folder, script):
        folder.joinpath(f"{label}.plist").write_bytes(plistlib.dumps(
            {"Label": label, "ProgramArguments": ["/bin/bash", f"__HOME__/.claude/{script}"],
             "StandardOutPath": f"__HOME__/.claude/logs/{label}.log"}))

    def dump(self, path, value):
        path.write_text(json.dumps(value))

    def catalog(self, v):
        self.dump(self.home / "catalog.json", v)

    def settings(self, plugins, markets):
        self.dump(self.c / "settings.json", {"enabledPlugins": plugins, "extraKnownMarketplaces": {
            n: {"source": {"source": "github", "repo": r}} for n, r in markets.items()}})

    def known(self, v):
        self.dump(self.c / "plugins" / "known_marketplaces.json",
                  {n: {"source": {"source": "github", "repo": r}, "_snap": s} for n, (r, s) in v.items()})

    def installed(self, v, scope="user"):
        p = self.c / "plugins" / "installed_plugins.json"
        self.dump(p, {"plugins": {i: [{"scope": scope, "version": ver}] for i, ver in v.items()}})
        self.age(p)

    def age(self, p, sec=3600):
        t = time.time() - sec
        os.utime(p, (t, t))

    def versions(self, text):
        (self.c / "plugin-versions.txt").write_text(text)

    # --- 実行と確認 ---
    def run_py(self, *args, rc=0):
        r = subprocess.run([sys.executable, str(SCRIPT), *args], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
        return r.stdout

    def enable(self):
        out = self.run_py("enable")
        self.clear()
        return out

    def edit_state(self, **changes):
        p = self.c / "state" / "reconcile" / "state.json"
        self.dump(p, json.loads(p.read_text()) | changes)

    def pass_retry_wait(self):
        """失敗から 6 時間たった状態にする。"""
        self.edit_state(failed={k: 1 for k in json.loads(
            (self.c / "state/reconcile/state.json").read_text())["failed"]})

    def hook(self):
        out = self.run_py("apply", "--hook").strip()
        if not out:
            return ""
        self.assertEqual(len(out.splitlines()), 1)
        return json.loads(out)["systemMessage"]

    def clear(self):
        (self.home / "calls.log").unlink(missing_ok=True)

    def calls(self, prefix="claude plugin"):
        p = self.home / "calls.log"
        return [x for x in p.read_text().splitlines() if x.startswith(prefix)] if p.exists() else []

    def now_installed(self):
        d = json.loads((self.c / "plugins" / "installed_plugins.json").read_text())["plugins"]
        return {k: v[0]["version"] for k, v in d.items()}

    def lock(self):
        p = self.c / "plugin-versions.txt"
        return dict(x.split() for x in p.read_text().splitlines() if x and x[0] != "#") if p.exists() else {}


class Switch(Base):
    def test_無効のPCでは何も変えずに有効化の方法を1回だけ伝える(self):
        self.settings({}, {"mk": "o/mk"})
        self.assertIn("reconcile.py enable", self.hook())
        self.assertEqual(self.hook(), "")
        self.run_py("publish")
        self.assertEqual(self.now_installed(), {"a@mk": "1.0.0"})
        self.assertEqual(self.lock(), {})
        self.assertEqual(self.calls() + self.calls("launchctl"), [])

    def test_checkは何も変えない(self):
        self.settings({"a@mk": True, "b@mk": True}, {"mk": "o/mk"})
        out = self.run_py("check", rc=1)
        self.assertIn("b@mk", out)
        self.assertEqual(self.now_installed(), {"a@mk": "1.0.0"})
        self.assertFalse((self.c / "state" / "reconcile").exists())
        self.assertEqual(self.calls(), [])

    def test_ずれがなければ静かに終わりCLIも呼ばない(self):
        self.enable()
        self.assertEqual(self.hook(), "")
        self.assertEqual(self.calls(), [])

    def test_disableで止まる(self):
        self.enable()
        self.run_py("disable")
        self.settings({"a@mk": True, "b@mk": True}, {"mk": "o/mk"})
        self.hook()
        self.assertNotIn("b@mk", self.now_installed())


class Plugins(Base):
    def test_足りないプラグインを入れる(self):
        self.enable()
        self.settings({"a@mk": True, "b@mk": True}, {"mk": "o/mk"})
        self.assertIn("b@mk", self.hook())
        self.assertEqual(self.now_installed(), {"a@mk": "1.0.0", "b@mk": "1.0.0"})

    def test_falseのプラグインは入れも消しもしない(self):
        self.enable()
        self.settings({"a@mk": False, "b@mk": False}, {"mk": "o/mk"})
        self.assertEqual(self.hook(), "")
        self.assertEqual(self.now_installed(), {"a@mk": "1.0.0"})

    def test_設定から消えたプラグインと配布元を外しデータは残す(self):
        self.known({"mk": ("o/mk", {"a": "1.0.0"}), "old": ("o/old", {"t": "1"})})
        self.installed({"a@mk": "1.0.0", "t@old": "1"})
        self.enable()
        self.assertEqual(self.now_installed(), {"a@mk": "1.0.0"})
        self.assertNotIn("old", json.loads((self.c / "plugins/known_marketplaces.json").read_text()))

    def test_外すときはデータを残す指定をする(self):
        self.enable()
        self.settings({}, {"mk": "o/mk"})
        self.dump(self.c / "settings.json", {"enabledPlugins": {"b@mk": False},
                  "extraKnownMarketplaces": {"mk": {"source": {"source": "github", "repo": "o/mk"}}}})
        self.hook()
        self.assertTrue(any("uninstall a@mk" in c and "--keep-data" in c for c in self.calls()))

    def test_配布元の改名に追従する(self):
        self.catalog({"o/cp": {"name": "cp", "plugins": {"cp": "1.3.2"}}})
        self.known({"cp-local": ("o/cp", {"cp": "1.0.2"})})
        self.installed({"cp@cp-local": "1.0.2"})
        self.settings({"cp@cp": True}, {"cp": "o/cp"})
        self.enable()
        self.assertEqual(self.now_installed(), {"cp@cp": "1.3.2"})
        s = json.loads((self.c / "settings.json").read_text())
        self.assertEqual((s["enabledPlugins"], list(s["extraKnownMarketplaces"])), ({"cp@cp": True}, ["cp"]))

    def test_プロジェクト単位の導入とスキル内蔵の名前には触らない(self):
        self.installed({"x@mk": "1"}, scope="project")
        self.settings({"usage-band@skills-dir": True, "z@synced": True}, {"mk": "o/mk"})
        self.enable()
        self.assertEqual(self.now_installed(), {"x@mk": "1"})

    def test_宣言のない配布元でも使っていなければ残す(self):
        self.known({"mk": ("o/mk", {"a": "1.0.0"}), "other": ("o/other", {})})
        self.enable()
        self.assertIn("other", json.loads((self.c / "plugins/known_marketplaces.json").read_text()))

    def test_一度に4個以上は消さずに通知し_forceなら消す(self):
        self.enable()
        self.installed({f"p{n}@mk": "1" for n in range(4)} | {"a@mk": "1.0.0"})
        self.assertIn("--force", self.hook())
        self.assertEqual(len(self.now_installed()), 5)
        self.run_py("apply", "--force")
        self.assertEqual(self.now_installed(), {"a@mk": "1.0.0"})

    def test_enabledPluginsが空なら消さない(self):
        self.enable()
        self.settings({}, {"mk": "o/mk"})
        self.assertIn("a@mk", self.hook())
        self.assertEqual(self.now_installed(), {"a@mk": "1.0.0"})

    def test_壊れた設定では何も変えずに通知する(self):
        self.enable()
        (self.c / "settings.json").write_text("{ broken")
        self.assertIn("settings.json", self.hook())
        self.assertEqual(self.now_installed(), {"a@mk": "1.0.0"})

    def test_操作直後は次回に回す(self):
        self.enable()
        self.settings({"a@mk": True, "b@mk": True}, {"mk": "o/mk"})
        self.age(self.c / "plugins/installed_plugins.json", 5)
        self.assertEqual(self.hook(), "")
        self.assertNotIn("b@mk", self.now_installed())
        self.age(self.c / "plugins/installed_plugins.json")
        self.hook()
        self.assertIn("b@mk", self.now_installed())

    def test_失敗は通知し6時間は再試行しない(self):
        self.enable()
        self.dump(self.home / "fail.json", ["plugin install"])
        self.settings({"a@mk": True, "b@mk": True}, {"mk": "o/mk"})
        self.assertIn("失敗", self.hook())
        n = len(self.calls("claude plugin install"))
        self.assertEqual(self.hook(), "")
        self.assertEqual(len(self.calls("claude plugin install")), n)
        self.dump(self.home / "fail.json", [])
        self.run_py("apply")  # 手動なら待たない
        self.assertIn("b@mk", self.now_installed())

    def test_直らない失敗の通知を再試行のたびに出さない(self):
        self.enable()
        self.dump(self.home / "fail.json", ["plugin install"])
        self.settings({"a@mk": True, "b@mk": True}, {"mk": "o/mk"})
        self.assertIn("失敗", self.hook())
        for _ in range(3):
            self.age(self.c / "plugins/installed_plugins.json")
            self.clear()
            self.assertEqual(self.hook(), "")  # 再試行を待つ回をはさむ
            self.assertEqual(self.calls(), [])
            self.pass_retry_wait()
            self.assertEqual(self.hook(), "")
            self.assertTrue(self.calls("claude plugin install"))


class Versions(Base):
    def upstream(self, v):
        self.catalog({"o/mk": {"name": "mk", "plugins": {"a": v, "b": "1.0.0"}}})

    def test_有効化したときに版の一覧を作る(self):
        self.enable()
        self.assertEqual(self.lock(), {"a@mk": "1.0.0"})

    def test_一覧の方が新しければ更新する(self):
        self.enable()
        self.upstream("1.10.0")
        self.versions("a@mk 1.10.0\n")
        self.assertIn("1.10.0", self.hook())
        self.assertEqual(self.now_installed()["a@mk"], "1.10.0")

    def test_一覧の方が古ければ下げない(self):
        self.installed({"a@mk": "1.10.0"})
        self.versions("a@mk 1.9.0\n")
        self.enable()
        self.assertEqual(self.now_installed()["a@mk"], "1.10.0")
        self.assertEqual(self.lock()["a@mk"], "1.10.0")

    def test_人が更新した版は一覧に書く(self):
        self.enable()
        self.installed({"a@mk": "1.1.0"})
        self.run_py("publish")
        self.assertEqual(self.lock()["a@mk"], "1.1.0")

    def test_自動で入った新しい版は一覧に書き戻さない(self):
        self.enable()
        self.upstream("3.0.0")
        self.versions("a@mk 2.0.0\n")
        self.hook()
        self.assertEqual(self.now_installed()["a@mk"], "3.0.0")
        for _ in range(2):
            self.run_py("publish")
            self.age(self.c / "plugins/installed_plugins.json")
            self.clear()
            self.assertEqual(self.hook(), "")
            self.assertEqual(self.calls(), [])
        self.assertEqual(self.lock()["a@mk"], "2.0.0")

    def test_番号でない版は一覧が変わったときだけ更新する(self):
        self.installed({"a@mk": "aaaa11112222"})
        self.enable()
        self.assertEqual(self.lock()["a@mk"], "aaaa11112222")
        self.upstream("cccc55556666")
        self.versions("a@mk bbbb33334444\n")
        self.hook()
        self.assertEqual(self.now_installed()["a@mk"], "cccc55556666")
        self.age(self.c / "plugins/installed_plugins.json")
        self.run_py("publish")
        self.clear()
        self.assertEqual(self.hook(), "")
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.lock()["a@mk"], "bbbb33334444")

    def test_重複した行は新しい方を採り次の書き込みで1行になる(self):
        self.enable()
        self.upstream("1.10.0")
        self.versions("a@mk 1.9.0\na@mk 1.10.0\n")
        self.hook()
        self.assertEqual(self.now_installed()["a@mk"], "1.10.0")
        self.run_py("publish")
        self.assertEqual((self.c / "plugin-versions.txt").read_text().count("a@mk"), 1)

    def test_設定から消えたプラグインは一覧からも消える(self):
        self.enable()
        self.versions("a@mk 1.0.0\ngone@mk 1.0.0\n")
        self.run_py("publish")
        self.assertEqual(self.lock(), {"a@mk": "1.0.0"})

    def test_自動更新される配布元のプラグインは一覧に載せない(self):
        self.catalog({"anthropics/x": {"name": "claude-plugins-official", "plugins": {"f": "1.0.0"}}})
        self.settings({"f@claude-plugins-official": True, "a@mk": True}, {"claude-plugins-official": "anthropics/x", "mk": "o/mk"})
        s = json.loads((self.c / "settings.json").read_text())
        s["extraKnownMarketplaces"]["mk"]["autoUpdate"] = True
        self.dump(self.c / "settings.json", s)
        self.known({"claude-plugins-official": ("anthropics/x", {"f": "1.0.0"}), "mk": ("o/mk", {"a": "1.0.0"})})
        self.installed({"f@claude-plugins-official": "1.0.0", "a@mk": "1.0.0"})
        self.enable()
        self.installed({"f@claude-plugins-official": "1.1.0", "a@mk": "1.1.0"})
        self.run_py("publish")
        self.assertEqual(self.lock(), {})

    def test_途中で別の確認が失敗しても自動で入った版を一覧に書かない(self):
        self.enable()
        self.upstream("3.0.0")
        self.versions("a@mk 2.0.0\n")
        (self.c / "scripts/jobs/launchd" / f"{JOB_LABEL}.plist").write_text("__HOME__ <broken")
        agent = self.home / "Library/LaunchAgents" / f"{JOB_LABEL}.plist"
        agent.write_text("x")
        self.assertIn("agents", self.hook())
        self.assertEqual(self.now_installed()["a@mk"], "3.0.0")
        self.run_py("publish")
        self.assertEqual(self.lock()["a@mk"], "2.0.0")

    def test_変化がなければ一覧を書き換えない(self):
        self.enable()
        p = self.c / "plugin-versions.txt"
        self.age(p)
        before = p.stat().st_mtime
        self.run_py("publish")
        self.assertEqual(p.stat().st_mtime, before)


class Machine(Base):
    def agent(self, label):
        return self.home / "Library" / "LaunchAgents" / f"{label}.plist"

    def loaded(self):
        p = self.home / "launchd.json"
        return json.loads(p.read_text()) if p.exists() else {}

    def test_スキルの同期は登録しジョブは勝手に登録しない(self):
        self.enable()
        args = plistlib.loads(self.agent(SKILLS_LABEL).read_bytes())["ProgramArguments"]
        self.assertEqual(args[1], f"{self.home}/.claude/hooks/sync-skills.sh")
        self.assertTrue((self.c / "logs").is_dir())
        self.assertEqual(list(self.loaded()), [SKILLS_LABEL])
        self.assertFalse(self.agent(JOB_LABEL).exists())

    def test_古い内容の常駐処理を差し替えて読み込み直す(self):
        self.enable()
        for label in (SKILLS_LABEL, JOB_LABEL):
            self.agent(label).write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": ["/bin/bash", "/old"]}))
        self.dump(self.home / "launchd.json", {SKILLS_LABEL: "127", JOB_LABEL: "0"})
        self.hook()
        self.assertEqual(self.loaded(), {SKILLS_LABEL: "0", JOB_LABEL: "0"})
        for label in (SKILLS_LABEL, JOB_LABEL):
            self.assertNotIn("/old", self.agent(label).read_text())
        self.assertEqual(self.hook(), "")

    def test_止めてあるジョブは内容だけ直して読み込まない(self):
        self.enable()
        self.agent(JOB_LABEL).write_bytes(plistlib.dumps({"Label": JOB_LABEL, "ProgramArguments": ["/old"]}))
        self.hook()
        self.assertNotIn("/old", self.agent(JOB_LABEL).read_text())
        self.assertNotIn(JOB_LABEL, self.loaded())

    def test_同期の常駐処理が失敗していたら通知する(self):
        self.enable()
        self.dump(self.home / "launchd.json", {SKILLS_LABEL: "1"})
        self.assertIn(SKILLS_LABEL, self.hook())
        self.assertEqual(self.hook(), "")

    def broken_job(self):
        self.enable()
        self.agent(JOB_LABEL).write_bytes(plistlib.dumps({"Label": JOB_LABEL, "ProgramArguments": ["/old"]}))
        self.dump(self.home / "launchd.json", {SKILLS_LABEL: "0", JOB_LABEL: "0"})

    def test_登録し直しに失敗したジョブは成功するまで再試行する(self):
        self.broken_job()
        self.dump(self.home / "fail.json", ["launchctl bootstrap"])
        self.assertIn(JOB_LABEL, self.hook())
        self.assertNotIn(JOB_LABEL, self.loaded())
        self.dump(self.home / "fail.json", [])
        self.assertIn(JOB_LABEL, self.run_py("check", rc=1))
        self.pass_retry_wait()
        self.hook()
        self.assertIn(JOB_LABEL, self.loaded())
        self.run_py("check")
        # 登録できた後に人が止めたら、戻さない
        self.dump(self.home / "launchd.json", {SKILLS_LABEL: "0"})
        self.hook()
        self.assertNotIn(JOB_LABEL, self.loaded())

    def test_実行中のジョブは止めずに次回に回す(self):
        self.broken_job()
        self.dump(self.home / "launchd.json", {SKILLS_LABEL: "0", JOB_LABEL: "running"})
        self.clear()
        self.assertEqual(self.hook(), "")
        self.assertFalse(self.calls("launchctl bootout"))
        self.assertIn("/old", self.agent(JOB_LABEL).read_text())
        self.dump(self.home / "launchd.json", {SKILLS_LABEL: "0", JOB_LABEL: "0"})
        self.hook()
        self.assertNotIn("/old", self.agent(JOB_LABEL).read_text())

    def test_壊れたplistは書き直す(self):
        self.enable()
        for body in (b"<plist><broken", plistlib.dumps({"Label": "x"}, fmt=plistlib.FMT_BINARY)):
            self.agent(SKILLS_LABEL).write_bytes(body)
            self.assertIn("直しました", self.hook())
            self.assertIn("sync-skills.sh", self.agent(SKILLS_LABEL).read_text())

    def test_ひな形に置き換える場所がなければ通知する(self):
        (self.c / "skills/setup" / f"{SKILLS_LABEL}.plist").write_bytes(plistlib.dumps({"Label": SKILLS_LABEL}))
        self.assertIn("__HOME__", self.enable())

    def test_記録が壊れていても有効にし直せる(self):
        self.enable()
        st = self.c / "state/reconcile/state.json"
        for text in ("", "[]"):
            st.write_text(text)
            self.run_py("publish")
            self.assertIn("reconcile.py enable", self.hook())
            self.enable()
            self.assertEqual(self.hook(), "")

    def test_gitの共通フックを設定し書き込み禁止にする(self):
        self.enable()
        out = git("config", "--global", "core.hooksPath", cwd=self.home, env=self.env).strip()
        self.assertEqual(out, str(self.c / "scripts" / "git-hooks"))
        self.assertEqual(stat.S_IMODE((self.c / "scripts" / "git-hooks").stat().st_mode), 0o555)
        for repo in (self.c, self.c / "skills"):
            self.assertEqual(git("config", "security.semgrep", cwd=repo, env=self.env).strip(), "off")

    def test_別のhooksPathは上書きせず通知する(self):
        git("config", "--global", "core.hooksPath", "/somewhere/else", cwd=self.home, env=self.env)
        self.assertIn("/somewhere/else", self.enable())
        out = git("config", "--global", "core.hooksPath", cwd=self.home, env=self.env).strip()
        self.assertEqual(out, "/somewhere/else")

    def test_足りない道具とログイン切れを通知し繰り返さない(self):
        self.enable()
        (self.bin / "gitleaks").unlink()
        self.dump(self.home / "auth.json", False)
        self.edit_state(auth_checked=0)  # 前回の確認から間隔をあけた状態にする
        msg = self.hook()
        self.assertIn("gitleaks", msg)
        self.assertIn("claude auth login", msg)
        self.assertTrue(self.calls("osascript"))
        self.assertEqual(self.hook(), "")

    def test_外部スキルの一覧を作り足りないPCで通知する(self):
        ext = self.home / "ext"
        ext.mkdir()
        git("init", "-q", cwd=ext, env=self.env)
        git("remote", "add", "origin", "https://user:secret@example.com/m/x.git", cwd=ext, env=self.env)
        (self.c / "skills" / ".gitignore").write_text("/mino-*\n")
        link = self.c / "skills" / "mino-x"
        link.symlink_to(ext)
        self.enable()
        listed = (self.c / "skills" / "external-skills.txt").read_text()
        self.assertIn("mino-x https://example.com/m/x.git", listed)
        self.assertNotIn("secret", listed)
        # 別の PC を再現する: 一覧はあるがリンクも記録もない
        link.unlink()
        shutil.rmtree(self.c / "state")
        self.assertIn("mino-x", self.enable())
        self.assertIn("mino-x", (self.c / "skills" / "external-skills.txt").read_text())

    def test_一覧にある外部スキルの取得元は書き換えない(self):
        ext = self.home / "ext"
        ext.mkdir()
        git("init", "-q", cwd=ext, env=self.env)
        git("remote", "add", "origin", "https://example.com/m/x.git", cwd=ext, env=self.env)
        (self.c / "skills" / ".gitignore").write_text("/mino-*\n")
        (self.c / "skills" / "mino-x").symlink_to(ext)
        (self.c / "skills" / "external-skills.txt").write_text("mino-x git@example.com:m/x.git\n")
        self.enable()
        self.assertIn("mino-x git@example.com:m/x.git\n", (self.c / "skills" / "external-skills.txt").read_text())

    def test_自分で消した外部スキルは一覧から外す(self):
        ext = self.home / "ext"
        ext.mkdir()
        (self.c / "skills" / ".gitignore").write_text("/mino-*\n")
        link = self.c / "skills" / "mino-x"
        link.symlink_to(ext)
        self.enable()
        link.unlink()
        self.run_py("publish")
        self.assertNotIn("mino-x", (self.c / "skills" / "external-skills.txt").read_text())


class Sync(Base):
    """2 台の PC を模して sync-config.sh を通しで動かす。"""

    def setUp(self):
        super().setUp()
        (self.c / "hooks").mkdir()
        shutil.copy(SYNC, self.c / "hooks" / "sync-config.sh")
        shutil.copy(SCRIPT, self.c / "scripts" / "reconcile.py")
        shutil.copy(REPO / ".gitattributes", self.c / ".gitattributes")
        (self.c / "scripts" / "git-hooks" / "dispatch").write_text("#!/bin/sh\nexit 0\n")
        shutil.copy(REPO / ".gitignore", self.c / ".gitignore")
        self.remote = self.home / "remote.git"
        git("init", "-q", "--bare", "-b", "main", str(self.remote), cwd=self.home, env=self.env)
        git("remote", "add", "origin", str(self.remote), cwd=self.c, env=self.env)
        git("add", "-A", cwd=self.c, env=self.env)
        git("commit", "-qm", "init", cwd=self.c, env=self.env)
        git("push", "-q", "origin", "main", cwd=self.c, env=self.env)
        self.enable()
        self.sync()
        self.other = self.home / "other"
        git("clone", "-q", str(self.remote), str(self.other), cwd=self.home, env=self.env)

    def sync(self):
        r = subprocess.run(["/bin/bash", str(self.c / "hooks" / "sync-config.sh")], env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.c / ".config-sync.lock").exists())
        return r.stdout

    def other_commits(self, name, text):
        (self.other / name).write_text(text)
        git("add", "-A", cwd=self.other, env=self.env)
        git("commit", "-qm", "other", cwd=self.other, env=self.env)
        git("push", "-q", "origin", "main", cwd=self.other, env=self.env)

    def test_別のPCの版の更新が届く(self):
        self.assertEqual((self.other / "plugin-versions.txt").read_text().count("a@mk 1.0.0"), 1)
        self.catalog({"o/mk": {"name": "mk", "plugins": {"a": "2.0.0"}}})
        self.other_commits("plugin-versions.txt", "a@mk 2.0.0\n")
        self.assertIn("a@mk", self.sync())
        self.assertEqual(self.now_installed()["a@mk"], "2.0.0")

    def test_両方で同時に版を上げても同期が止まらない(self):
        self.catalog({"o/mk": {"name": "mk", "plugins": {"a": "3.0.0"}}})
        self.other_commits("plugin-versions.txt", "a@mk 3.0.0\n")
        self.installed({"a@mk": "2.0.0"})
        out = self.sync()
        self.assertNotIn("競合", out)
        self.assertEqual(self.now_installed()["a@mk"], "3.0.0")
        self.sync()
        self.assertEqual(self.lock(), {"a@mk": "3.0.0"})

    def test_ずれがなければ同期は何も言わない(self):
        self.clear()
        self.assertEqual(self.sync(), "")
        self.assertEqual(self.calls("osascript"), [])

    def test_記録やログは同期されない(self):
        self.assertTrue((self.c / "state" / "reconcile" / "state.json").exists())
        names = git("ls-files", cwd=self.other, env=self.env).splitlines()
        self.assertIn("plugin-versions.txt", names)
        self.assertIn(".gitattributes", names)
        self.assertFalse([n for n in names if n.startswith(("state/", "logs/", "plugins/", "skills/"))])

    def test_別のセッションが同期中なら何もしない(self):
        (self.c / ".config-sync.lock").mkdir()
        self.clear()
        r = subprocess.run(["/bin/bash", str(self.c / "hooks" / "sync-config.sh")], env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertTrue((self.c / ".config-sync.lock").exists())
        self.assertEqual(self.calls("launchctl"), [])

    def test_書き込み禁止のフックも同期で更新され禁止に戻る(self):
        d = self.c / "scripts" / "git-hooks"
        self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o555)
        self.other_commits("scripts/git-hooks/dispatch", "#!/bin/sh\n# v2\nexit 0\n")
        self.sync()
        self.assertIn("v2", (d / "dispatch").read_text())
        self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o555)


class Pure(unittest.TestCase):
    def test_取得元URLは安全な形だけ残す(self):
        from reconcile import Reconciler
        for url, want in {"https://u:tok@h.com/a/b.git?x=1": "https://h.com/a/b.git",
                          "git@github.com:a/b.git": "git@github.com:a/b.git",
                          "ssh://u:tok@h.com/a.git": "-", "/Users/me/a": "-", "http://u:t@h/a": "-"}.items():
            self.assertEqual(Reconciler.clean_url(url), want)

    def test_比較(self):
        from reconcile import newer
        self.assertTrue(newer("1.10.0", "1.9.0"))
        self.assertTrue(newer("2.0", "1.9.9"))
        self.assertFalse(newer("1.0.0", "1.0.0"))
        self.assertFalse(newer("567886f48506", "1.0.0"))
        self.assertFalse(newer("1.0.0", "567886f48506"))


if __name__ == "__main__":
    unittest.main()
