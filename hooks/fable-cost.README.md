# fable-cost — セッション料金通知

Claude が応答を終えるたびに、現在のセッションの料金を macOS 通知で日本円表示する。
実際に動いたモデルの API 単価での額と、Fable 換算額の両方を、今回（最後の依頼以降）と累計で出す。
サブスクリプション利用中でも、従量課金だったらいくらかを示す試算値である。

## 表示

```
fable換算料金モーダル                               ← セッション名（アプリのタイトル）
今、セッションのタスクが完了するたびに…              ← 今回の依頼文の先頭
実額 今回 ¥341 / 累計 ¥341（Opus 5.5）               ← 実モデル単価。括弧は今回使ったモデル
Fable 5.2換算 今回 ¥604 / 累計 ¥604                  ← 全トークンを Fable 単価で再計算
20応答 · $2.11 · @¥161.6                             ← 詳細行
```

詳細行には、複数モデルを使ったセッションではモデル別の累計、サブエージェントがあればその累計
（`サブ¥…`）、単価表に無いモデルがあれば `単価不明: <id>` が加わる。

## 使い方

Stop フックに配線済み。手動:

```bash
python3 ~/.claude/hooks/fable-cost.py              # cwd のセッションを自動検出して通知
python3 ~/.claude/hooks/fable-cost.py --no-notify  # 標準出力のみ
python3 ~/.claude/hooks/fable-cost.py --json       # モデル別・今回・サブエージェントの内訳を JSON 出力
python3 ~/.claude/hooks/fable-cost.py --transcript <path.jsonl>
```

Fable 換算の基準モデルは環境変数 `FABLE_COST_REF`（既定 `fable-5-2`）で変えられる。例: `fable-5`。

## 計算

- 単価は `PRICES`（公式 pricing ページ、2026-12-18 確認）。モデルごとに入力・出力・キャッシュ読み倍率・fast 単価を持つ
- キャッシュ書き込みは入力単価の 5m=1.25x / 1h=2.0x。キャッシュ読みはモデル別倍率（Fable 5.1/5.2 は 0.025x、Opus 5.5 / Sonnet 5.5 は 0.05x、他は 0.1x）
- `usage.speed == "fast"` は fast 単価、`inference_geo == "us"` は 1.1 倍、Web 検索は 1 件 $0.01 を加算
- Haiku 5.5 はプロンプト（入力+キャッシュ読み+書き込み）が 100k を超えるリクエストだけ高い単価
- 集計対象は本体 transcript と `<session>/subagents/` 以下の jsonl。`message.id` で重複排除する
- 「今回」は、最後に人が送ったプロンプト（`origin.kind == "human"`）の時刻以降のリクエスト
- 為替は `https://open.er-api.com/v6/latest/USD` を curl で取得し 6 時間キャッシュ（`.fable-cost-rate.json`）。失敗時はキャッシュ→¥157

新しいモデルが出たら `PRICES` に 1 行足す。足し忘れると詳細行に `単価不明` が出る。

設計判断は `adr/0012-session-cost-notification.md`。

## 無効化

settings.json の Stop 配列から fable-cost.py のエントリを削除する。
