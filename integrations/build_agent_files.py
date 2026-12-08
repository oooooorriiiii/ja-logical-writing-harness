from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
AUTO_GEN_HEADER = "<!-- AUTO-GENERATED FROM spec/rules.yaml BY integrations/build_agent_files.py. DO NOT EDIT DIRECTLY. -->\n\n"


def load_ssot(rules_path: Path, lexicon_path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    spec = yaml.safe_load(rules_path.read_text(encoding="utf-8"))
    lexicon = yaml.safe_load(lexicon_path.read_text(encoding="utf-8")) if lexicon_path.exists() else {}
    return spec, lexicon or {}


def filter_rules(spec: dict[str, Any], profile: str) -> list[dict[str, Any]]:
    rules = spec.get("rules", [])
    if profile == "all":
        return sorted(rules, key=lambda r: (int(r["tier"]), r["id"]))
    return sorted(
        [r for r in rules if profile in r.get("profiles", [])],
        key=lambda r: (int(r["tier"]), r["id"]),
    )


def render_claude_md(spec: dict[str, Any], lexicon: dict[str, Any], profile: str) -> str:
    """Claude Code 向けの構造化ルール（肯定規則＋対比事例＋ローカル検証コマンド）。"""
    rules = filter_rules(spec, profile)
    tiers = spec.get("tier_hierarchy", {})
    allowlist = lexicon.get("academic_allowlist", [])
    watchlist = lexicon.get("coined_watchlist", {})

    lines: list[str] = [
        AUTO_GEN_HEADER.rstrip(),
        "",
        f"# 日本語論理・学術執筆ルール（Profile: `{profile}`）",
        "",
        "## 1. 優先度階層と衝突解決規則",
        "ルール間で衝突が生じた場合は、**常に上位 Tier（番号が小さい方）を優先**する。"
        "下位 Tier の流暢さのために上位 Tier の事実・数値・限定条件を削ることは禁止する。",
        "",
    ]

    for key in ("tier_1", "tier_2", "tier_3"):
        if key in tiers:
            t = tiers[key]
            lines.append(f"- **{key.upper()} ({t['name']})**: {t['description']}")

    lines.extend(["", "## 2. 適用ルールと対比事例", ""])

    for tier_num in (1, 2, 3):
        tier_rules = [r for r in rules if int(r["tier"]) == tier_num]
        if not tier_rules:
            continue
        lines.append(f"### Tier {tier_num}")
        lines.append("")
        for r in tier_rules:
            lines.append(f"#### `{r['id']}` ({r['category']})")
            lines.append(f"- **原則:** {r['positive_rule'].strip()}")
            if r.get("on_violation") == "flag_placeholder":
                fmt = r.get("placeholder_format", "[要補記: 不足項目]")
                lines.append(f"- **根拠欠損時の挙動:** 推測で補完せず `{fmt}` を挿入する。")
            ex = r.get("contrastive_examples")
            if ex:
                lines.append(f"- **Bad:** {ex['bad']}")
                lines.append(f"- **Good:** {ex['good']}")
            lines.append("")

    if allowlist:
        lines.extend(
            [
                "## 3. 定着済み学術用語（保護対象）",
                "以下の語はそのまま使用し、平易化・改変しない。",
                "",
                ", ".join(f"`{term}`" for term in allowlist),
                "",
            ]
        )

    if watchlist:
        lines.extend(
            [
                "## 4. 要注意の圧縮造語・誤用置換表",
                "",
                "| 避ける語 | 推奨表現 |",
                "| :--- | :--- |",
            ]
        )
        for bad_term, good_term in watchlist.items():
            lines.append(f"| `{bad_term}` | {good_term} |")
        lines.append("")

    lines.extend(
        [
            "## 5. ローカル検証コマンド",
            "執筆・修正後は必ず静的チェッカーを実行して違反スパンを確認すること。",
            "",
            "```bash",
            "uv run python engine/orchestrator.py <target.md> --profile " + (profile if profile != "all" else "academic") + " --dry-run",
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def render_agents_md(spec: dict[str, Any], lexicon: dict[str, Any], profile: str) -> str:
    """推論モデル・Codex・Gemini CLI 向けの宣言的コントラクト（思考手順を強制しない）。"""
    rules = filter_rules(spec, profile)
    tiers = spec.get("tier_hierarchy", {})
    allowlist = lexicon.get("academic_allowlist", [])

    lines: list[str] = [
        AUTO_GEN_HEADER.rstrip(),
        "",
        f"# AGENTS.md — Japanese Logical Writing Contract (`{profile}`)",
        "",
        "## Invariants & Priority",
        "When constraints conflict, higher priority strictly overrides lower priority:",
        "",
    ]

    for idx, key in enumerate(("tier_1", "tier_2", "tier_3"), start=1):
        if key in tiers:
            lines.append(f"{idx}. **{tiers[key]['name']}**: {tiers[key]['description']}")

    lines.extend(["", "## Binary Acceptance Criteria (CheckEval)", ""])
    for r in rules:
        lines.append(f"### `{r['id']}` (Tier {r['tier']})")
        lines.append(f"- Specification: {r['positive_rule'].strip()}")
        for q in r.get("checkeval_questions", []):
            expected = "YES" if q.get("expected_answer", True) else "NO"
            lines.append(f"- [{q['qid']}] {q['question']} -> Expected: **{expected}**")
        if r.get("on_violation") == "flag_placeholder":
            lines.append("- Missing ground truth must NEVER be fabricated; mark with `[要補記: ...]`.")
        lines.append("")

    if allowlist:
        lines.extend(
            [
                "## Protected Academic Terms",
                ", ".join(allowlist),
                "",
            ]
        )

    return "\n".join(lines)


def render_refine_command(spec: dict[str, Any], profile: str) -> str:
    """Claude Code スラッシュコマンド (.claude/commands/refine-ja.md) を生成する。"""
    rules = filter_rules(spec, profile)
    max_rules = spec.get("execution_policy", {}).get("max_rules_per_llm_call", 4)

    lines: list[str] = [
        AUTO_GEN_HEADER.rstrip(),
        "",
        f"あなたは日本語学術・技術文書専門の監査・局所編集者である（適用プロファイル: `{profile}`）。",
        "全文の自由な書き換えを禁止し、以下の契約に従って対象テキストを検証・局所修正せよ。",
        "",
        "## 対象テキスト",
        "$ARGUMENTS",
        "",
        "## 不変条件（衝突時は常に Tier 1 > Tier 2 > Tier 3）",
        "- 原文の事実・前提・限定条件・数値・引用キーを1つも欠落・変質させない。",
        "- 比較の分母や妥当性根拠が原文に欠けている場合は創作せず `[要補記: 不足項目]` を挿入する。",
        f"- 1パスあたり最大 {max_rules} ルールずつ確認し、見落としを防ぐ。",
        "",
        "## Step 1: Detect（CheckEval 二値判定）",
        "以下の質問のうち、期待回答（YES）を満たさない箇所だけを ID・行番号・原文スパン付きで抽出せよ。",
        "",
    ]

    for r in rules:
        lines.append(f"### `{r['id']}` (Tier {r['tier']} / {r['on_violation']})")
        for q in r.get("checkeval_questions", []):
            lines.append(f"- `{r['id']}.{q['qid']}`: {q['question']}")
        lines.append("")

    lines.extend(
        [
            "## Step 2: Edit（スパン限定の局所修正）",
            "- Step 1 で検出した行・スパンのみを最小限修正し、未検出の行は1文字も変更しない。",
            "- `flag_placeholder` 指定のルール違反は数値や理由を推測せず `[要補記: ...]` を付与する。",
            "",
            "## Step 3: Verify & Rollback（最小主張単位の双方向照合）",
            "各修正案について Before と After を最小主張単位へ分解し、以下を検証せよ。",
            "1. **情報保存 (Before -> After):** 原文の事実・前提・限定条件・数値・引用がすべて残っているか。",
            "2. **無追加 (After -> Before):** 原文にない断定・因果・経緯・数値が追加されていないか。",
            "- 両方を満たす場合のみ `PASS` とし、1つでも疑義があれば `ROLLBACK` として原文へ戻せ。",
            "",
            "## 出力形式",
            "1. 検証ログ表（ID | 行 | 判定 PASS/ROLLBACK | 理由）",
            "2. `PASS` のみ反映し、`ROLLBACK` 箇所は原文維持した最終テキスト（コードブロック）",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build CLAUDE.md, AGENTS.md, and slash commands from spec/rules.yaml.")
    parser.add_argument("--rules", type=Path, default=REPO_ROOT / "spec" / "rules.yaml")
    parser.add_argument("--lexicon", type=Path, default=REPO_ROOT / "spec" / "lexicon_allowlist.yaml")
    parser.add_argument("--profile", choices=["academic", "tech-blog", "marp", "all"], default="all")
    parser.add_argument("--out-dir", type=Path, default=REPO_ROOT / "dist")
    args = parser.parse_args()

    spec, lexicon = load_ssot(args.rules, args.lexicon)
    out_dir: Path = args.out_dir
    cmd_dir = out_dir / ".claude" / "commands"
    cmd_dir.mkdir(parents=True, exist_ok=True)

    claude_path = out_dir / "CLAUDE.md"
    agents_path = out_dir / "AGENTS.md"
    cmd_path = cmd_dir / "refine-ja.md"

    claude_path.write_text(render_claude_md(spec, lexicon, args.profile), encoding="utf-8")
    agents_path.write_text(render_agents_md(spec, lexicon, args.profile), encoding="utf-8")
    cmd_path.write_text(render_refine_command(spec, args.profile), encoding="utf-8")

    print(f"Generated:\n- {claude_path}\n- {agents_path}\n- {cmd_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())