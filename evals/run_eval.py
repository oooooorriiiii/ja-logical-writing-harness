from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

import yaml

# リポジトリルートからの実行に対応
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from engine.linter import JapaneseAcademicLinter
from engine.patch_gate import DeterministicPatchGate, PatchProposal


@dataclass
class EvalMetrics:
    defect_detection_rate: float       # 欠陥検出率 (1.0 = 100%)
    false_positive_rate: float         # 誤検知率 (0.0 = 0%)
    rollback_protection_rate: float    # 意味保存・ロールバック率 (1.0 = 100%)
    non_fabrication_rate: float        # 欠損時の非創作率 (1.0 = 100%)
    passed_cases: int
    total_cases: int


def run_evaluation(dataset_path: Path, lexicon_path: Path) -> tuple[EvalMetrics, list[dict]]:
    dataset = yaml.safe_load(dataset_path.read_text(encoding="utf-8"))
    linter = JapaneseAcademicLinter(lexicon_path)
    gate = DeterministicPatchGate(lexicon_path)

    failures: list[dict] = []
    passed_cases = 0
    total_cases = 0

    # 1. Linter 評価（欠陥検出率 & 誤検知率）
    defect_total = 0
    defect_detected = 0
    clean_total = 0
    clean_false_positives = 0

    for case in dataset.get("linter_cases", []):
        total_cases += 1
        findings = linter.lint_text(case["text"])
        found_rules = {f.rule_id for f in findings}
        found_spans = {f.span for f in findings}

        if case["category"] == "defect_detection":
            defect_total += 1
            expected_rules = set(case.get("expected_rules", []))
            expected_spans = set(case.get("expected_spans", []))

            rules_ok = expected_rules.issubset(found_rules)
            spans_ok = expected_spans.issubset(found_spans)
            if rules_ok and spans_ok:
                defect_detected += 1
                passed_cases += 1
            else:
                failures.append(
                    {
                        "id": case["id"],
                        "type": "MISSED_DEFECT",
                        "missing_rules": sorted(expected_rules - found_rules),
                        "missing_spans": sorted(expected_spans - found_spans),
                        "actual_findings": [asdict(f) for f in findings],
                    }
                )

        elif case["category"] == "false_positive_control":
            clean_total += 1
            if len(findings) == 0:
                passed_cases += 1
            else:
                clean_false_positives += 1
                failures.append(
                    {
                        "id": case["id"],
                        "type": "FALSE_POSITIVE",
                        "actual_findings": [asdict(f) for f in findings],
                    }
                )

    # 2. PatchGate 評価（意味保存ロールバック率 & 欠損時非創作率）
    rollback_total = 0
    rollback_caught = 0
    non_fab_total = 0
    non_fab_passed = 0

    for case in dataset.get("gate_cases", []):
        total_cases += 1
        proposal = PatchProposal(
            patch_id=case["id"],
            rule_id=case["rule_id"],
            target_lines=tuple(case["target_lines"]),
            original_text=case["original_text"],
            proposed_text=case["proposed_text"],
            require_placeholder=bool(case.get("require_placeholder", False)),
        )
        decision = gate.evaluate(proposal)
        expected_accepted = bool(case["expected_accepted"])

        is_non_fab_case = case["category"] == "non_fabrication"
        if is_non_fab_case:
            non_fab_total += 1

        if not expected_accepted:
            rollback_total += 1

        if decision.accepted == expected_accepted:
            # 期待通り ROLLBACK した場合、想定違反コードが含まれているかも検証
            expected_codes = set(case.get("expected_violation_codes", []))
            actual_codes = {v.code for v in decision.violations}
            if expected_codes.issubset(actual_codes):
                passed_cases += 1
                if not expected_accepted:
                    rollback_caught += 1
                if is_non_fab_case:
                    non_fab_passed += 1
            else:
                failures.append(
                    {
                        "id": case["id"],
                        "type": "WRONG_VIOLATION_REASON",
                        "missing_codes": sorted(expected_codes - actual_codes),
                        "actual_violations": [asdict(v) for v in decision.violations],
                    }
                )
        else:
            failures.append(
                {
                    "id": case["id"],
                    "type": "GATE_DECISION_MISMATCH",
                    "expected_accepted": expected_accepted,
                    "actual_accepted": decision.accepted,
                    "actual_violations": [asdict(v) for v in decision.violations],
                }
            )

    metrics = EvalMetrics(
        defect_detection_rate=(defect_detected / defect_total) if defect_total else 1.0,
        false_positive_rate=(clean_false_positives / clean_total) if clean_total else 0.0,
        rollback_protection_rate=(rollback_caught / rollback_total) if rollback_total else 1.0,
        non_fabrication_rate=(non_fab_passed / non_fab_total) if non_fab_total else 1.0,
        passed_cases=passed_cases,
        total_cases=total_cases,
    )
    return metrics, failures


def main() -> int:
    parser = argparse.ArgumentParser(description="Run regression evaluation for ja-logical-writing-harness.")
    parser.add_argument(
        "--dataset",
        type=Path,
        default=REPO_ROOT / "evals" / "dataset" / "cases.yaml",
        help="Path to evaluation dataset YAML.",
    )
    parser.add_argument(
        "--lexicon",
        type=Path,
        default=REPO_ROOT / "spec" / "lexicon_allowlist.yaml",
        help="Path to lexicon allowlist YAML.",
    )
    args = parser.parse_args()

    metrics, failures = run_evaluation(args.dataset, args.lexicon)

    report = {
        "metrics": asdict(metrics),
        "failures": failures,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))

    # 全ケース通過かつ4指標が目標値を満たした場合のみ成功 (exit 0)
    is_healthy = (
        metrics.defect_detection_rate == 1.0
        and metrics.false_positive_rate == 0.0
        and metrics.rollback_protection_rate == 1.0
        and metrics.non_fabrication_rate == 1.0
        and len(failures) == 0
    )
    return 0 if is_healthy else 1


if __name__ == "__main__":
    raise SystemExit(main())
