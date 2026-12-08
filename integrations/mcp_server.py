from __future__ import annotations

import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

import yaml
try:
    from mcp.server.mcpserver import MCPServer
except ModuleNotFoundError:
    from mcp.server.fastmcp import FastMCP as MCPServer

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from engine.linter import JapaneseAcademicLinter
from engine.orchestrator import WritingHarnessOrchestrator
from engine.patch_gate import DeterministicPatchGate, PatchProposal

RULES_PATH = REPO_ROOT / "spec" / "rules.yaml"
LEXICON_PATH = REPO_ROOT / "spec" / "lexicon_allowlist.yaml"

mcp = MCPServer("ja-logical-writing-harness")
_linter = JapaneseAcademicLinter(LEXICON_PATH)
_gate = DeterministicPatchGate(LEXICON_PATH)


def _load_spec() -> dict[str, Any]:
    return yaml.safe_load(RULES_PATH.read_text(encoding="utf-8")) or {}


@mcp.tool()
def lint_japanese_text(text: str) -> str:
    """日本語の学術・技術文書に対し、SudachiPy による圧縮造語検出と決定論的ルール検査を実行する。"""
    findings = _linter.lint_text(text)
    payload = {
        "finding_count": len(findings),
        "findings": [asdict(f) for f in findings],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


@mcp.tool()
def slice_document(text: str, max_chars: int = 1200) -> str:
    """長文をコードフェンスを壊さずに段落境界でスライスし、行番号付きチャンクの JSON を返す。"""
    slices = WritingHarnessOrchestrator._slice_paragraphs(text, max_chars=max_chars)
    payload = {
        "slice_count": len(slices),
        "slices": [
            {
                "slice_id": s.slice_id,
                "start_line": s.start_line,
                "end_line": s.end_line,
                "numbered_text": s.numbered_text(),
            }
            for s in slices
        ],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


@mcp.tool()
def get_checkeval_shards(profile: str = "academic") -> str:
    """指定プロファイル（academic / tech-blog / marp）のルールを最大4制約単位のシャードに分割して返す。"""
    spec = _load_spec()
    max_rules = int(spec.get("execution_policy", {}).get("max_rules_per_llm_call", 4))
    active_rules = [
        r for r in spec.get("rules", []) if profile in r.get("profiles", [])
    ]

    grouped: dict[tuple[int, str, str], list[dict[str, Any]]] = {}
    for r in active_rules:
        if r.get("detection_mode") not in {"llm_checkeval", "hybrid"}:
            continue
        key = (int(r["tier"]), str(r["shard_group"]), str(r.get("routing", "standard")))
        grouped.setdefault(key, []).append(r)

    shards: list[dict[str, Any]] = []
    for tier, group, routing in sorted(grouped.keys()):
        bucket = grouped[(tier, group, routing)]
        for idx in range(0, len(bucket), max_rules):
            chunk = bucket[idx : idx + max_rules]
            shards.append(
                {
                    "tier": tier,
                    "shard_group": group,
                    "recommended_routing": routing,
                    "rules": [
                        {
                            "id": r["id"],
                            "category": r["category"],
                            "on_violation": r["on_violation"],
                            "positive_rule": r["positive_rule"].strip(),
                            "checkeval_questions": r.get("checkeval_questions", []),
                            "contrastive_examples": r.get("contrastive_examples", {}),
                        }
                        for r in chunk
                    ],
                }
            )

    payload = {
        "profile": profile,
        "tier_hierarchy": spec.get("tier_hierarchy", {}),
        "shard_count": len(shards),
        "shards": shards,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


@mcp.tool()
def verify_patch_gate(
    patch_id: str,
    rule_id: str,
    target_lines: list[int],
    original_text: str,
    proposed_text: str,
    require_placeholder: bool = False,
) -> str:
    """局所編集パッチを決定論的ゲートで検証する。編集範囲外の変更・数値改変・引用欠損・断定化があれば ROLLBACK を返す。"""
    proposal = PatchProposal(
        patch_id=patch_id,
        rule_id=rule_id,
        target_lines=tuple(target_lines),
        original_text=original_text,
        proposed_text=proposed_text,
        require_placeholder=require_placeholder,
    )
    decision = _gate.evaluate(proposal)
    payload = {
        "patch_id": decision.patch_id,
        "status": "PASS" if decision.accepted else "ROLLBACK",
        "accepted": decision.accepted,
        "violations": [asdict(v) for v in decision.violations],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()