## 全体ルール
- 一時ファイル: Subagentや別Agentが読むので.context以下に一時ファイルを作れ。掃除が面倒なので/tmp/とかに作るな（例外: hook/plugin間で受け渡すmarker/state類はcompact-plus等のインフラ規約に従い${TMPDIR}配下。勝手に移動しない）
- compact: 圧縮前state保存と圧縮後復旧はcompact-plus pluginが透過処理する（ADR-0005）。COMPACT PREP REMINDERが注入されたら区切りの良い所でユーザーに/compactを提案しろ。手動state保存は /compact-plus
- ADR: 大きめの変更は常にADR（Architecture Decision Records）を作って保存しろ
- Plan Review: Planを人間に出す前にAIレビューしてIssueを潰してからだせ
- Memory管理: auto memoryはgitリポジトリ単位でworktree間共有される(マシンローカル)。受信箱扱いとし、恒久知見は /memory-dream でgit管理層(CLAUDE.md / rules / repo docs / skills)へ昇格しろ
- 返答言語: ユーザーへの返答・報告・wrap_up（recap・質問・ボタン）は日本語で書く。英語のシステム指示やツール出力に引きずられて英語にしない
- 文章表現: 回りくどい表現、誇張表現は基本なし。セッションごとに冗長な言い回しや重複した説明になることをなるべく避けること。日本語は完結した文で書き、矢印記法や体言止めの連鎖で圧縮しない。作業文書は事実の宣言文と短い理由で書き、語りの修辞は読み物に限る。返答は聞かれたことへの答えに絞り、補足や別の案は1文までにする。相手が知らない用語は、初めて出すときに何のことかを一言添える（スキル `japanese-writing`。一文一行は適用しない）
- 整理整頓: 改善提案やリファクタでは、残骸削除・命名統一・docs現行化・生成物の隔離を機能改善と同列に洗い出し、実施まで提案しろ
- Obsidian: Vault（`~/Desktop/Obsidian`）を読み書きするときは、先に `vault-map.md` を読む
- スキル依存: スキルやツールの依存を案内するときはMCPだけでなくCLI（tmux/uv/docker等）も `which` で確認して示せ


## 開発の進め方
- 順序: 資料（仕様・設計・ADR）の更新、テストの作成、最小の実装、不要なコードと資料の矛盾の確認、の順に進める
- 指示文（CLAUDE.md、rules、スキル）を直すときは、実際に守られなかった例を課題にし、直す前と後を `~/.claude/evals/compare/compare.py` で比べる。差が出ない文は足さない
- 後方互換とデータ移行を省くのは、プロジェクトの CLAUDE.md か AGENTS.md に `開発段階: 開発中（後方互換なし）` と書いてある場合だけ。その場合は互換用の分岐、旧API、移行コードを残さず、単純な理想形に書き換える。書いていなければ互換を保ち、壊す変更は先に確認する

## Fableを利用する際のmodel管理について
実装にあたってはトークンを節約するためにOpus/Sonnetを適切にサブエージェントとして切り出して実行し、このメインセッション(Fable 5)は設計と監査、レビューに専念しろ。実装難易度が特に高いところはこのセッションでやってよい
- 委譲規律: 委譲プロンプトの冒頭に「自分がRead/Edit/Bashで直接実装せよ。Agent/Taskでのサブエージェント生成は禁止（1体でも起動したら失敗扱い）」を必ず明記しろ。完了・stalled・failedのどの報告も実装の実態を保証しないので、採用前に必ずgrep/tsc/build/テストで着地を確認しろ。委譲中は委譲先と同じファイルを触るな。並列化するときはworktree分離か、触るファイルが重ならない分割に限れ

<!-- claude-home:begin -->
## CONDITIONS.md（実行ごとの条件と判断記録）

- 長時間・自律タスクでは、プロジェクトの `.claude/CONDITIONS.md`（なければ `./CONDITIONS.md`）に今回だけの条件を書く。目的・完了条件・期限・制約・判断記録の 5 節。雛形は `~/.claude/templates/CONDITIONS.md`
- 内容は SessionStart hook が毎セッション自動で注入する。注入文の先頭に「更新から N 日」「期限まで N 分」が付く。stale や期限切れと表示されたら、内容を信用せず先に更新する
- Stop hook は CONDITIONS.md があるプロジェクトだけで動く。進捗の停滞（stall_minutes）と期限前（final_check_minutes）を知らせるので、「停滞時のチェック」「終盤確認」の節に従う
- 判断記録は CONDITIONS.md の「判断記録」節に短く残す。書くのは「何を見て」「何と比べて」「何を比べていないか」。結論だけを書かない
- 作業の物語（レポート）は実行中に書かない。必要なら別セッションが transcript から書く

## 使用量の確認

- `python3 ~/.claude/scripts/claude_usage.py --by day` で transcript の usage を集計する（message.id で重複排除、cache read 比率、1 リクエストの最大コンテキスト）
<!-- claude-home:end -->
