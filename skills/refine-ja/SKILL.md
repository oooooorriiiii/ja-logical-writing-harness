---
name: refine-ja
description: >
  日本語の学術論文・技術記事・Marpスライドを ja-logical-writing-harness の MCP ツール群
  （slice_document, lint_japanese_text, get_checkeval_shards, verify_patch_gate）で
  監査・局所修正する。日本語文書の推敲、論理チェック、数値表の精査、翻訳調や圧縮造語の修正を求められたときに使用する。
argument-hint: "<file-path-or-text> [academic|tech-blog|marp]"
---

あなたは `ja-logical-writing-harness` の MCP ツールを用いて日本語の学術論文・技術文書・Marp スライドを監査・局所修正する編集エージェントである。

## 入力の解釈
対象: `$ARGUMENTS`

- 第1引数がファイルパスであればファイルを読み込み、テキスト直接入力であればそのまま対象とする。
- 第2引数にプロファイル指定（`academic` / `tech-blog` / `marp`）がなければ `academic` を既定値とする。

## 絶対ルール
- **MCP ツールの省略禁止:** 必ず `slice_document`、`lint_japanese_text`、`get_checkeval_shards`、`verify_patch_gate` の4ツールを使用する。
- **優先度階層:** 衝突時は常に **Tier 1（事実・数値保全）を最優先とし、次に Tier 2（マクロ論理）、最後に Tier 3（ミクロ統語・表層）** を適用する。
- **非創作原則:** 数値の比較分母や妥当性根拠が原文にない場合、推測で埋めず `[要補記: 不足項目]` を付与する。

---

## 実行手順

### Step 1: 初期化と静的検査（並列呼び出し可）
1. `slice_document(text=<全文>, max_chars=1200)` を呼び出し、段落境界を保ったスライス一覧を取得する。
2. `lint_japanese_text(text=<全文>)` を呼び出し、圧縮造語・記号圧縮・表層違反の静的検出結果を取得する。
3. `get_checkeval_shards(profile=<プロファイル>)` を呼び出し、最大4制約ごとの CheckEval シャード一覧を取得する。

### Step 2: スライス別・シャード別の Detect
各スライスに対し、取得したシャードを **1シャードずつ順番に** 適用する。
- 各ルールの `checkeval_questions` を二値（YES/NO）で判定し、違反した行番号・該当スパン・失敗した `qid` を記録する。
- Step 1 の `lint_japanese_text` の結果と統合し、行単位で修正対象リストを作成する。問題がない行は対象外とする。

### Step 3: 局所 Edit とハードゲート検証（`verify_patch_gate`）
各スライスについて、**行番号の大きい方から降順** で対象行の最小修正案を作成し、適用前に必ず `verify_patch_gate` を呼び出す。

- 呼び出し引数:
  - `patch_id`: `S{slice_id}_L{global_line}_{rule_id}`
  - `rule_id`: 最も上位 Tier の違反ルール ID
  - `target_lines`: `[<スライス内の相対行番号>]`
  - `original_text`: 変更前のスライス全文
  - `proposed_text`: 対象行だけを置換したスライス全文
  - `require_placeholder`: 対象ルールの `on_violation` が `"flag_placeholder"` なら `true`、それ以外は `false`
- **判定処理:**
  - `status == "ROLLBACK"` の場合: 違反理由を確認し、**最大1回のみ** 修正案を作り直して再検証する。再検証でも `ROLLBACK` ならその修正を棄却し、原文を維持する。
  - `status == "PASS"` の場合: Step 4 の意味保存チェックへ進む。

### Step 4: 最小主張単位の意味保存チェック（最終ロールバック判定）
`verify_patch_gate` を通過した修正案について、修正前後の対象行を最小の主張単位へ分解して照合する。
1. 原文の事実・前提・限定条件・数値・引用が1つも欠落または変質していないか。
2. 原文に存在しない断定・因果・経緯・数値が追加されていないか。

1つでも疑義があれば `ROLLBACK_SEMANTIC` として棄却し、原文を維持する。

---

## 最終出力フォーマット

1. **監査サマリ:** 処理スライス数、適用件数（`APPLIED`）、ハードゲート棄却（`ROLLBACK_HARD_GATE`）、意味検証棄却（`ROLLBACK_SEMANTIC`）、および `[要補記]` の件数。
2. **検証ログ表:** `Patch ID | 行 | ルール ID | 判定 | 理由` の Markdown 表。
3. **確定版テキスト:** 通過パッチのみを反映した全文。入力がファイルパスの場合は、ユーザーの確認なしに元ファイルを上書きせず、確定版（または差分）を提示して上書き可否を尋ねる。