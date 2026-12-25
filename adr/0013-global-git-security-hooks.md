# ADR-0013: 全リポジトリ共通の git フックで秘密情報と脆弱性を検査する

- 日付: 2026-12-24
- 状態: 採用

## 背景

秘密情報の検査は、Claude Code の `block-secrets.sh`（読み取りの制限）と、`sync-config.sh` の正規表現（このリポジトリのコミットだけ）にしかなかった。ほかのリポジトリのコミットは検査していない。
元にした記事は、リポジトリごとに pre-commit フレームワークと GitHub Actions を置く方法を採っている。この方法では、入れ忘れたリポジトリが検査されず、客先のリポジトリに設定ファイルを足すことにもなる。

## 決定

- `git config --global core.hooksPath` に `scripts/git-hooks/` を指定する。中身は `dispatch` 1本で、フック名ごとのシンボリックリンクから呼ばれる。
- `pre-commit` は gitleaks でステージ済みの差分を調べ、検出したらコミットを止める。1MB を超える変更は検査から外し、ファイル名を表示する。圧縮済み JS 3MB の検査に 60 秒以上かかり、Obsidian の自動コミットが詰まるため。
- `pre-push` は semgrep（`p/default`、重大度 ERROR）で push するファイルを調べ、結果を表示する。既定では止めない。誤検知で push が止まると、フックごと無効にされやすいためである。
- 検査の道具がない、または道具自体が失敗したときは、表示だけして続ける。
- 最後にリポジトリ自身の `.git/hooks/<名前>` を呼ぶ。Git LFS を使うリポジトリでは `git lfs <名前>` も呼ぶ。
- リポジトリごとに `git config security.gitleaks off`、`git config security.semgrep off` または `block` で切り替える。
- 自動同期の2つのスクリプトは、コミットが止まったことを通知するように直した。以前の書き方では、rebase の競合と誤って表示された。

## 制約

- フックを置く道具（grepathy、lefthook、`git lfs install` など）は、`core.hooksPath` の先を書き換える。grepathy を試したときに実際に起きた。防ぐために `scripts/git-hooks/` を書き込み禁止（`chmod 555`）にし、道具は `scripts/with-local-hooks.sh <コマンド>` を通して実行する。こうするとフックは `.git/hooks` に置かれ、共通フックから呼ばれる。
- 書き込み禁止なので、`dispatch` を直すときは先に `chmod 755` にする。ほかのマシンでの変更を同期で受け取るときは、`sync-config.sh` が一時的に書き込みを許す（ADR-0015）。
- リポジトリが自分で `core.hooksPath` を設定している場合（husky など）は、そちらが優先され、この検査は動かない。
- pre-commit フレームワークの `pre-commit install` は、`core.hooksPath` があると拒否する。使うリポジトリでは `git config --local core.hooksPath .git/hooks` を先に実行する。
- `reference-transaction` などの頻繁に呼ばれるフックは引き継がない。
- `git commit --no-verify` で飛ばせる。強制が必要なリポジトリでは CI でも検査する。
- semgrep は規則の取得で semgrep.dev に接続する。`--metrics=off` にしていて、コードは送らない。

## 見送った案

- リポジトリごとの pre-commit フレームワーク。背景に書いた理由による。
- `init.templateDir`。すでにあるリポジトリに効かず、フックの更新も反映されない。
- gitleaks の後継とされる betterleaks。導入実績が増えてから比べる。

## 検証

使い捨てリポジトリで15項目を確かめた。検出、伏せ字、`gitleaks:allow`、設定での無効化、リポジトリ自身のフックへの引き継ぎ、最初の push、semgrep の表示と停止、worktree、大きなファイルの扱いである。
