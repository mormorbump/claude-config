# ADR-0011: CONDITIONS.md の自動注入・停滞/期限前 hook・transcript usage 集計

Date: 2026-11-05
Status: Accepted

## 背景

kawasy 氏の ISUCON2026 優勝記（https://zenn.dev/luvtechno/articles/isucon2026-competition-day ）にある HOOTL 型エージェント運用のうち、Claude Code の公式機能だけで再現できる 3 つの仕組みをグローバルに入れる。整理は Obsidian Vault の PermanentNote「2026-11-05-ISUCON2026優勝記から学ぶHOOTLエージェント運用と記録の設計」にある。実装と手順はクラウドセッションで作成・テスト済みの指示書（`claude-home-local-session-instructions.md`）に従った。

実行ごとの条件（期限・完了条件・判断記録）を CLAUDE.md に書くと、恒久ルールと混ざり、古くなっても気づけない。「CLAUDE.md に参照先を書く」だけでは、エージェントが開かない・中身が古くなるの 2 点で形骸化する。

## 決定

1. 実行ごとの条件はプロジェクトの `.claude/CONDITIONS.md`（なければ `./CONDITIONS.md`）に置く。CLAUDE.md には契約（置き場所・自動注入される・stale なら先に更新する）だけを書く
2. SessionStart hook（`hooks/inject_conditions.py`）が毎セッション・再開・コンパクション後に本文を注入し、先頭に「更新から N 日」「期限まで N 分」を付ける。stale_days（既定 7）超過を明記し、期限切れなら本文を注入しない
3. Stop hook（`hooks/check_stall.py`）が進捗指標（progress_cmd、なければ git 状態、なければ mtime）の停滞と期限前を知らせる。`autonomous: true` のときだけ `decision: block` で続行させる
4. 両 hook とも CONDITIONS.md が無いプロジェクトでは何も出さない。グローバル hook が通常作業に影響しないようにするため
5. `scripts/claude_usage.py` で transcript の usage を message.id で重複排除して集計する（手動実行）
6. 雛形 `templates/CONDITIONS.md` は CLAUDE.md から参照されるので、`.gitignore` の whitelist に `templates/` を追加して全マシンへ同期する。hook の import で生成される `__pycache__/` は ignore する。停滞 hook の状態 `state/stall/` はマシンローカルのため同期しない（ADR-0006）

## 結果・制約

- transcript の JSONL 形式は非公開仕様で、将来変わりうる。集計結果が 0 件になったら形式変更を疑う
- Stop hook の続行には Claude Code 側の連続上限がある。`autonomous: true` は完了条件と期限を書いたときだけ使う
- 既存の Stop hook（notify / sync-skills / sync-config / fable-cost）とは別エントリで登録した。check_stall.py は同期実行（timeout 30s）だが、CONDITIONS.md が無ければファイル探索だけで終わる
- 入れていないもの: 監査役サブエージェント、transcript から日報を書くスキル。停滞時の「別コンテキストで見直す」は当面手動で行う
