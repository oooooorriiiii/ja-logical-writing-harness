from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from engine.linter import RE_BLOCK_ENV_END, RE_BLOCK_ENV_START, JapaneseAcademicLinter, LintFinding
from engine.patch_gate import DeterministicPatchGate, GateDecision, PatchProposal


# =====================================================================
# Data Models
# =====================================================================
@dataclass(frozen=True)
class TextSlice:
    slice_id: int
    start_line: int  # 1-indexed global line number
    end_line: int    # 1-indexed global line number
    lines: tuple[str, ...]

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def numbered_text(self) -> str:
        return "\n".join(f"{idx}: {line}" for idx, line in enumerate(self.lines, start=1))


@dataclass(frozen=True)
class RuleShard:
    tier: int
    shard_group: str
    routing: str
    rules: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class DetectedIssue:
    rule_id: str
    tier: int
    rel_line: int
    global_line: int
    span: str
    reason: str
    failed_qids: list[str] = field(default_factory=list)
    source: str = "llm_checkeval"


@dataclass(frozen=True)
class PatchRecord:
    patch_id: str
    rule_id: str
    global_lines: list[int]
    status: str  # "APPLIED" | "ROLLBACK_HARD_GATE" | "ROLLBACK_LLM_VERIFY" | "SKIPPED_OVERLAP"
    reason: str
    before_lines: list[str]
    after_lines: list[str]


@dataclass
class OrchestratorReport:
    profile: str
    dry_run: bool
    slice_count: int
    shard_plan: list[dict[str, Any]]
    static_findings: list[dict[str, Any]]
    detected_issues: list[dict[str, Any]]
    patch_records: list[dict[str, Any]]
    final_text: str


# =====================================================================
# LLM Client Protocol & Zero-Dependency Implementations
# =====================================================================
class LLMClient(Protocol):
    def complete_json(self, model: str, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        """モデルを呼び出し、JSON オブジェクトとしてパースした結果を返す。"""
        ...


class DryRunClient:
    """API を呼ばずにシャーディングとプロンプト構造を確認するためのダミークライアント。"""

    def complete_json(self, model: str, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        return {"dry_run": True, "model": model, "issues": [], "pass": True}


class OpenAICompatibleClient:
    """標準ライブラリのみで OpenAI / LiteLLM / Ollama (v1) を呼び出すクライアント。"""

    def __init__(self, base_url: str, api_key: str | None = None, timeout: int = 120) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key or ""
        self.timeout = timeout

    def complete_json(self, model: str, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        url = f"{self.base_url}/chat/completions"
        payload = {
            "model": model,
            "temperature": 0.0,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))

        content = body["choices"][0]["message"]["content"]
        return _extract_json_object(content)


def _extract_json_object(raw: str) -> dict[str, Any]:
    """Markdown コードフェンスに包まれた出力からも安全に JSON を抽出する。"""
    cleaned = raw.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, flags=re.DOTALL)
    if fence_match:
        cleaned = fence_match.group(1)
    else:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


# =====================================================================
# Orchestrator Core
# =====================================================================
class WritingHarnessOrchestrator:
    def __init__(
        self,
        rules_path: Path,
        lexicon_path: Path,
        client: LLMClient,
        reasoning_model: str = "reasoning-default",
        standard_model: str = "standard-default",
        verify_model: str = "verify-default",
        allow_same_model_verify: bool = False,
    ) -> None:
        self.spec = yaml.safe_load(rules_path.read_text(encoding="utf-8"))
        self.policy = self.spec.get("execution_policy", {})
        self.max_rules_per_call = int(self.policy.get("max_rules_per_llm_call", 4))
        self.window_chars = int(self.policy.get("paragraph_window_chars", 1200))
        self.cross_model_verify = bool(self.policy.get("cross_model_verify", True))

        self.linter = JapaneseAcademicLinter(lexicon_path)
        self.gate = DeterministicPatchGate(lexicon_path)
        self.client = client

        self.model_map = {
            "reasoning": reasoning_model,
            "standard": standard_model,
        }
        self.verify_model = verify_model
        self.allow_same_model_verify = allow_same_model_verify

    def run(self, text: str, profile: str = "academic", dry_run: bool = False) -> OrchestratorReport:
        if not dry_run and self.cross_model_verify and not self.allow_same_model_verify:
            if self.verify_model in set(self.model_map.values()):
                raise ValueError(
                    "cross_model_verify が有効なため、verify_model には reasoning/standard とは別のモデルを指定してください"
                    "（テスト目的で許可する場合は --allow-same-model-verify を付与）。"
                )

        active_rules = self._filter_rules(profile)
        rules_by_id = {r["id"]: r for r in active_rules}
        shards = self._build_shards(active_rules)
        slices = self._slice_paragraphs(text, self.window_chars)

        # Stage 0: 決定論的静的リント（全本文に対して一括実行）
        static_findings = self.linter.lint_text(text)

        all_detected: list[DetectedIssue] = []
        all_patch_records: list[PatchRecord] = []
        reconstructed_slices: list[str] = []

        for sl in slices:
            slice_static = [
                f for f in static_findings if sl.start_line <= f.line <= sl.end_line
            ]
            slice_issues: list[DetectedIssue] = [
                DetectedIssue(
                    rule_id=f.rule_id,
                    tier=f.tier,
                    rel_line=f.line - sl.start_line + 1,
                    global_line=f.line,
                    span=f.span,
                    reason=f.reason,
                    source="static",
                )
                for f in slice_static
            ]

            if not dry_run:
                # Stage 1: Sharded CheckEval Detect（1呼び出し最大4制約）
                for shard in shards:
                    detected = self._detect_shard(sl, shard, slice_static)
                    slice_issues.extend(detected)

                all_detected.extend(slice_issues)

                # Stage 2〜4: Edit -> Hard Gate -> Cross-Model Atomic Verify
                updated_slice_text, records = self._edit_and_verify_slice(
                    sl, slice_issues, rules_by_id
                )
                all_patch_records.extend(records)
                reconstructed_slices.append(updated_slice_text)
            else:
                all_detected.extend(slice_issues)
                reconstructed_slices.append(sl.text)

        return OrchestratorReport(
            profile=profile,
            dry_run=dry_run,
            slice_count=len(slices),
            shard_plan=[
                {
                    "tier": s.tier,
                    "shard_group": s.shard_group,
                    "routing": s.routing,
                    "rule_ids": [r["id"] for r in s.rules],
                }
                for s in shards
            ],
            static_findings=[asdict(f) for f in static_findings],
            detected_issues=[asdict(i) for i in all_detected],
            patch_records=[asdict(r) for r in all_patch_records],
            final_text="\n".join(reconstructed_slices),
        )

    def _filter_rules(self, profile: str) -> list[dict[str, Any]]:
        return [
            r
            for r in self.spec.get("rules", [])
            if profile in r.get("profiles", [])
        ]

    def _build_shards(self, rules: list[dict[str, Any]]) -> list[RuleShard]:
        """LLM/hybrid ルールを (tier, shard_group, routing) 単位で最大 max_rules_per_call 件へ分割する。"""
        grouped: dict[tuple[int, str, str], list[dict[str, Any]]] = {}
        for r in rules:
            if r.get("detection_mode") not in {"llm_checkeval", "hybrid"}:
                continue
            key = (int(r["tier"]), str(r["shard_group"]), str(r.get("routing", "standard")))
            grouped.setdefault(key, []).append(r)

        shards: list[RuleShard] = []
        for (tier, group, routing) in sorted(grouped.keys()):
            bucket = grouped[(tier, group, routing)]
            for idx in range(0, len(bucket), self.max_rules_per_call):
                chunk = bucket[idx : idx + self.max_rules_per_call]
                shards.append(
                    RuleShard(
                        tier=tier,
                        shard_group=group,
                        routing=routing,
                        rules=tuple(chunk),
                    )
                )
        return shards

    @staticmethod
    def _slice_paragraphs(text: str, max_chars: int) -> list[TextSlice]:
        """コードフェンス・数式ブロック・LaTeX 数式環境を分断せず、段落境界を保ったまま文字数上限でスライスする。"""
        lines = text.splitlines()
        if not lines:
            return []

        blocks: list[tuple[int, list[str]]] = []
        cur_start = 1
        cur_lines: list[str] = []
        in_fence = False
        in_math = False
        in_env = False

        for line_no, line in enumerate(lines, start=1):
            s = line.strip()
            if s.startswith("```"):
                in_fence = not in_fence
            elif in_fence:
                pass
            elif s == "$$":
                in_math = not in_math
            elif RE_BLOCK_ENV_START.match(s):
                in_env = RE_BLOCK_ENV_END.search(s) is None
            elif in_env and RE_BLOCK_ENV_END.search(s):
                in_env = False

            cur_lines.append(line)
            if not (in_fence or in_math or in_env) and s == "":
                blocks.append((cur_start, cur_lines))
                cur_start = line_no + 1
                cur_lines = []

        if cur_lines:
            blocks.append((cur_start, cur_lines))

        slices: list[TextSlice] = []
        buf_start = blocks[0][0]
        buf_lines: list[str] = []
        buf_len = 0

        for b_start, b_lines in blocks:
            b_len = sum(len(x) + 1 for x in b_lines)
            if buf_lines and (buf_len + b_len > max_chars):
                slices.append(
                    TextSlice(
                        slice_id=len(slices) + 1,
                        start_line=buf_start,
                        end_line=buf_start + len(buf_lines) - 1,
                        lines=tuple(buf_lines),
                    )
                )
                buf_start = b_start
                buf_lines = list(b_lines)
                buf_len = b_len
            else:
                buf_lines.extend(b_lines)
                buf_len += b_len

        if buf_lines:
            slices.append(
                TextSlice(
                    slice_id=len(slices) + 1,
                    start_line=buf_start,
                    end_line=buf_start + len(buf_lines) - 1,
                    lines=tuple(buf_lines),
                )
            )
        return slices

    def _detect_shard(
        self,
        sl: TextSlice,
        shard: RuleShard,
        static_hints: list[LintFinding],
    ) -> list[DetectedIssue]:
        """宣言的コントラクトと CheckEval 二値質問のみで欠陥箇所を検出する。"""
        model = self.model_map.get(shard.routing, self.model_map["standard"])

        rule_payload = [
            {
                "id": r["id"],
                "tier": r["tier"],
                "positive_rule": r["positive_rule"].strip(),
                "checkeval_questions": r.get("checkeval_questions", []),
            }
            for r in shard.rules
        ]
        hints_payload = [
            {
                "rel_line": h.line - sl.start_line + 1,
                "rule_id": h.rule_id,
                "span": h.span,
                "reason": h.reason,
            }
            for h in static_hints
        ]

        system_prompt = (
            "あなたは日本語学術・技術文書の監査器である。"
            "各ルールの checkeval_questions に対して二値判定を行い、"
            "expected_answer に反した行だけを JSON で返せ。問題のない行は出力しない。"
        )
        user_prompt = json.dumps(
            {
                "task": "detect_violations",
                "rules": rule_payload,
                "static_hints": hints_payload,
                "numbered_text": sl.numbered_text(),
                "output_schema": {
                    "issues": [
                        {
                            "rule_id": "string",
                            "rel_line": "int (1-indexed within numbered_text)",
                            "span": "string (exact substring)",
                            "failed_qids": ["Q1"],
                            "reason": "string",
                        }
                    ]
                },
            },
            ensure_ascii=False,
            indent=2,
        )

        resp = self.client.complete_json(model, system_prompt, user_prompt)
        issues: list[DetectedIssue] = []
        rule_tiers = {r["id"]: int(r["tier"]) for r in shard.rules}

        for item in resp.get("issues", []):
            rid = item.get("rule_id")
            rel_line = int(item.get("rel_line", 0))
            if rid not in rule_tiers or not (1 <= rel_line <= len(sl.lines)):
                continue
            issues.append(
                DetectedIssue(
                    rule_id=rid,
                    tier=rule_tiers[rid],
                    rel_line=rel_line,
                    global_line=sl.start_line + rel_line - 1,
                    span=str(item.get("span", "")),
                    reason=str(item.get("reason", "")),
                    failed_qids=list(item.get("failed_qids", [])),
                    source="llm_checkeval",
                )
            )
        return issues

    def _edit_and_verify_slice(
        self,
        sl: TextSlice,
        issues: list[DetectedIssue],
        rules_by_id: dict[str, dict[str, Any]],
    ) -> tuple[str, list[PatchRecord]]:
        """行単位で局所修正し、Hard Gate と Cross-Model Verify を通過したパッチだけを降順適用する。"""
        # 行ごとに優先度の高い（Tier 数値が小さい）課題を集約
        issues_by_line: dict[int, list[DetectedIssue]] = {}
        for issue in issues:
            issues_by_line.setdefault(issue.rel_line, []).append(issue)

        records: list[PatchRecord] = []
        accepted_replacements: dict[int, list[str]] = {}
        orig_lines = list(sl.lines)

        # 下の行から順に処理し、行分割が起きても上位の行番号がずれないようにする
        for rel_line in sorted(issues_by_line.keys(), reverse=True):
            line_issues = sorted(issues_by_line[rel_line], key=lambda x: x.tier)
            primary_issue = line_issues[0]
            rule = rules_by_id.get(primary_issue.rule_id, {})
            routing = str(rule.get("routing", "standard"))
            edit_model = self.model_map.get(routing, self.model_map["standard"])
            require_placeholder = rule.get("on_violation") == "flag_placeholder"

            # Stage 2: 局所編集（対象行のみ置換案を生成）
            edited_lines = self._request_local_edit(
                edit_model, sl, rel_line, line_issues, rule, require_placeholder
            )
            if not edited_lines or edited_lines == [orig_lines[rel_line - 1]]:
                continue

            # 評価用の候補テキストを構築（他行は1文字も変えない）
            proposed_lines = list(orig_lines)
            proposed_lines[rel_line - 1 : rel_line] = edited_lines

            patch_id = f"S{sl.slice_id}_L{primary_issue.global_line}_{primary_issue.rule_id}"
            proposal = PatchProposal(
                patch_id=patch_id,
                rule_id=primary_issue.rule_id,
                target_lines=(rel_line,),
                original_text=sl.text,
                proposed_text="\n".join(proposed_lines),
                require_placeholder=require_placeholder,
            )

            # Stage 3: 決定論的ハードゲート
            gate_decision: GateDecision = self.gate.evaluate(proposal)
            if not gate_decision.accepted:
                reasons = "; ".join(f"[{v.code}] {v.message}" for v in gate_decision.violations)
                records.append(
                    PatchRecord(
                        patch_id=patch_id,
                        rule_id=primary_issue.rule_id,
                        global_lines=[primary_issue.global_line],
                        status="ROLLBACK_HARD_GATE",
                        reason=reasons,
                        before_lines=[orig_lines[rel_line - 1]],
                        after_lines=edited_lines,
                    )
                )
                continue

            # Stage 4: Cross-Model 最小主張単位の双方向意味検証
            verify_ok, verify_reason = self._verify_atomic_claims(
                before_text=orig_lines[rel_line - 1],
                after_text="\n".join(edited_lines),
                require_placeholder=require_placeholder,
            )
            if not verify_ok:
                records.append(
                    PatchRecord(
                        patch_id=patch_id,
                        rule_id=primary_issue.rule_id,
                        global_lines=[primary_issue.global_line],
                        status="ROLLBACK_LLM_VERIFY",
                        reason=verify_reason,
                        before_lines=[orig_lines[rel_line - 1]],
                        after_lines=edited_lines,
                    )
                )
                continue

            accepted_replacements[rel_line] = edited_lines
            records.append(
                PatchRecord(
                    patch_id=patch_id,
                    rule_id=primary_issue.rule_id,
                    global_lines=[primary_issue.global_line],
                    status="APPLIED",
                    reason="PASS (Hard Gate + Atomic Claim Verify)",
                    before_lines=[orig_lines[rel_line - 1]],
                    after_lines=edited_lines,
                )
            )

        # 通過したパッチのみ降順に適用
        final_lines = list(orig_lines)
        for rel_line in sorted(accepted_replacements.keys(), reverse=True):
            final_lines[rel_line - 1 : rel_line] = accepted_replacements[rel_line]

        return "\n".join(final_lines), records

    def _request_local_edit(
        self,
        model: str,
        sl: TextSlice,
        rel_line: int,
        line_issues: list[DetectedIssue],
        primary_rule: dict[str, Any],
        require_placeholder: bool,
    ) -> list[str]:
        system_prompt = (
            "あなたは日本語学術・技術文書の局所編集器である。"
            "指定された1行のみを最小限修正し、新しい事実・数値・経緯を一切創作するな。"
            "根拠や比較の分母が原文に欠けている場合は、推測で埋めず [要補記: ...] を付与せよ。"
        )
        user_prompt = json.dumps(
            {
                "task": "local_edit_line",
                "context_slice": sl.numbered_text(),
                "target_rel_line": rel_line,
                "target_line_text": sl.lines[rel_line - 1],
                "issues": [asdict(i) for i in line_issues],
                "positive_rule": primary_rule.get("positive_rule", ""),
                "contrastive_example": primary_rule.get("contrastive_examples", {}),
                "require_placeholder": require_placeholder,
                "output_schema": {
                    "replacement_lines": ["修正後の行（懸念と検証の分離等で2文に分ける場合のみ複数要素可）"]
                },
            },
            ensure_ascii=False,
            indent=2,
        )
        resp = self.client.complete_json(model, system_prompt, user_prompt)
        lines = resp.get("replacement_lines", [])
        return [str(x) for x in lines] if isinstance(lines, list) else []

    def _verify_atomic_claims(
        self,
        before_text: str,
        after_text: str,
        require_placeholder: bool,
    ) -> tuple[bool, str]:
        """修正前後を最小主張単位へ分解し、双方向の意味保存を独立モデルで検証する。"""
        system_prompt = (
            "あなたは事実・意味保存の厳格な独立検証器である。"
            "Before と After を最小の主張単位（Atomic Claims）へ分解し、"
            "(1) Before の事実・前提・限定条件・数値が After で1つも欠落・変質していないか、"
            "(2) After に原文にない断定・因果・経緯・数値が勝手に加えられていないか、"
            "の2点を判定し JSON のみを返せ。"
        )
        user_prompt = json.dumps(
            {
                "before": before_text,
                "after": after_text,
                "require_placeholder_allowed": require_placeholder,
                "output_schema": {
                    "before_claims": ["string"],
                    "after_claims": ["string"],
                    "all_before_preserved": "bool",
                    "no_ungrounded_additions": "bool",
                    "pass": "bool",
                    "reason": "string",
                },
            },
            ensure_ascii=False,
            indent=2,
        )
        resp = self.client.complete_json(self.verify_model, system_prompt, user_prompt)
        passed = bool(
            resp.get("pass")
            and resp.get("all_before_preserved", True)
            and resp.get("no_ungrounded_additions", True)
        )
        return passed, str(resp.get("reason", "Verification failed"))


def main() -> int:
    parser = argparse.ArgumentParser(description="Run sharded MELT writing harness locally.")
    parser.add_argument("input_file", type=Path, help="Target Markdown or text file.")
    parser.add_argument("--profile", choices=["academic", "tech-blog", "marp"], default="academic")
    parser.add_argument("--rules", type=Path, default=REPO_ROOT / "spec" / "rules.yaml")
    parser.add_argument("--lexicon", type=Path, default=REPO_ROOT / "spec" / "lexicon_allowlist.yaml")
    parser.add_argument("--dry-run", action="store_true", help="Run static lint and shard planning without LLM calls.")
    parser.add_argument("--base-url", default=os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1"))
    parser.add_argument("--api-key-env", default="LLM_API_KEY")
    parser.add_argument("--reasoning-model", default=os.environ.get("HARNESS_REASONING_MODEL", "gpt-5"))
    parser.add_argument("--standard-model", default=os.environ.get("HARNESS_STANDARD_MODEL", "claude-sonnet-4-5"))
    parser.add_argument("--verify-model", default=os.environ.get("HARNESS_VERIFY_MODEL", "gemini-2.5-pro"))
    parser.add_argument("--allow-same-model-verify", action="store_true")
    parser.add_argument("--out", type=Path, default=None, help="Optional path to write refined text.")
    args = parser.parse_args()

    text = args.input_file.read_text(encoding="utf-8")
    if args.dry_run:
        client: LLMClient = DryRunClient()
    else:
        api_key = os.environ.get(args.api_key_env, "")
        client = OpenAICompatibleClient(base_url=args.base_url, api_key=api_key)

    orchestrator = WritingHarnessOrchestrator(
        rules_path=args.rules,
        lexicon_path=args.lexicon,
        client=client,
        reasoning_model=args.reasoning_model,
        standard_model=args.standard_model,
        verify_model=args.verify_model,
        allow_same_model_verify=args.allow_same_model_verify,
    )
    report = orchestrator.run(text, profile=args.profile, dry_run=args.dry_run)

    if args.out and not args.dry_run:
        args.out.write_text(report.final_text, encoding="utf-8")

    summary = asdict(report)
    if args.out:
        summary.pop("final_text", None)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())