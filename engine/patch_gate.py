from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass(frozen=True)
class PatchProposal:
    """LLM の Edit 工程が生成する局所修正パッチ。"""

    patch_id: str
    rule_id: str
    target_lines: tuple[int, ...]  # 1-indexed の編集許可行番号
    original_text: str
    proposed_text: str
    require_placeholder: bool = False  # True の場合、数値補完ではなく [要補記: ...] を要求


@dataclass(frozen=True)
class GateViolation:
    code: str
    message: str


@dataclass(frozen=True)
class GateDecision:
    patch_id: str
    accepted: bool  # True = PASS, False = ROLLBACK
    violations: list[GateViolation] = field(default_factory=list)


# 数値リテラル（整数・小数・パーセント・倍率）抽出
RE_NUMBERS = re.compile(r"(?<![A-Za-z0-9_])(\d+(?:\.\d+)?)(?:\s*(?:%|％|倍|ms|s|秒|分|時間|件|回|ドル|円|GB|MB))?")
# 引用キー・技術識別子抽出（\cite{...}, [@key], [1], 英字キャメル/スネークケース識別子）
RE_CITATIONS = re.compile(
    r"(?:\\cite[a-z]*\*?(?:\[[^\]]*\])*\{[^}]+\}|\[@[A-Za-z0-9_.,;:\s-]+\]|\[[0-9,\s-]+\])"
)
# LaTeX の相互参照・ラベルと Pandoc-crossref 参照（@fig:x 等）
RE_CROSS_REFS = re.compile(
    r"\\(?:label|ref|eqref|autoref|cref|Cref|pageref)\{[^}]+\}|@(?:fig|tbl|eq|sec):[A-Za-z0-9_:-]+"
)
RE_TECH_IDENTIFIERS = re.compile(r"\b[A-Z][A-Za-z0-9_-]{2,}\b")
# プレースホルダー形式（T1_DATA_FOUR_ELEMENTS 準拠）
RE_PLACEHOLDER = re.compile(r"\[要補記:\s*[^\]]+\]")
# 推量・限定モダリティ表現
HEDGING_MARKERS = (
    "と考えられる",
    "と推測される",
    "と仮定する",
    "可能性がある",
    "示唆される",
    "傾向がある",
    "おおむね",
)
# 「約」は「制約」「契約」等への部分一致を避けるため、数値の直前に限って推量マーカーとみなす
RE_APPROX_HEDGE = re.compile(r"約\s*\d")
# 断定への書き換え検知用（原文に推量マーカーがあるのにパッチでこれらに置換された場合）
ASSERTIVE_ENDINGS = (
    "が原因である。",
    "に起因する。",
    "である。",
    "に他ならない。",
    "と断定できる。",
)


class DeterministicPatchGate:
    """LLM の推敲パッチに対する決定論的ロールバック判定ゲート。"""

    def __init__(self, lexicon_path: Path | None = None) -> None:
        self.allowlist: set[str] = set()
        if lexicon_path and lexicon_path.exists():
            data = yaml.safe_load(lexicon_path.read_text(encoding="utf-8")) or {}
            self.allowlist = set(data.get("academic_allowlist", []))

    def evaluate(self, proposal: PatchProposal) -> GateDecision:
        violations: list[GateViolation] = []

        orig_lines = proposal.original_text.splitlines()
        prop_lines = proposal.proposed_text.splitlines()

        # 1. 編集範囲ゲート（許可された行以外が変更されていないか）
        violations.extend(self._check_edit_scope(orig_lines, prop_lines, proposal.target_lines))

        # 2. 根拠欠損時の非創作ゲート（[要補記: ...] 必須ルール）
        if proposal.require_placeholder:
            violations.extend(self._check_non_fabrication(proposal.original_text, proposal.proposed_text))

        # 3. 数値保全ゲート（原文の数値リテラル消失・改変の禁止）
        violations.extend(
            self._check_number_preservation(
                proposal.original_text,
                proposal.proposed_text,
                allow_new_numbers=not proposal.require_placeholder and proposal.rule_id == "T1_NO_SYMBOL_COMPRESSION",
            )
        )

        # 4. 引用キー・学術用語・技術識別子保全ゲート
        violations.extend(self._check_terminology_and_citations(proposal.original_text, proposal.proposed_text))

        # 5. モダリティ保全ゲート（推量・仮説の断定化禁止）
        violations.extend(self._check_modality_preservation(proposal.original_text, proposal.proposed_text))

        return GateDecision(
            patch_id=proposal.patch_id,
            accepted=(len(violations) == 0),
            violations=violations,
        )

    @staticmethod
    def _check_edit_scope(
        orig_lines: list[str],
        prop_lines: list[str],
        target_lines: tuple[int, ...],
    ) -> list[GateViolation]:
        violations: list[GateViolation] = []
        allowed = set(target_lines)

        if len(orig_lines) != len(prop_lines):
            # 行数の増減が許可行周辺以外で起きていないか厳格検査
            # 原則として1パッチ内で行数が変わる場合は単一ターゲット行の分割のみ許容
            if len(allowed) != 1:
                violations.append(
                    GateViolation(
                        code="SCOPE_LINE_COUNT_MISMATCH",
                        message=f"複数行ターゲットで全体の行数が変化しました ({len(orig_lines)} -> {len(prop_lines)})。",
                    )
                )
                return violations

            target_idx = next(iter(allowed)) - 1
            delta = len(prop_lines) - len(orig_lines)
            if delta < 0 or target_idx < 0 or target_idx >= len(orig_lines):
                violations.append(
                    GateViolation(
                        code="SCOPE_INVALID_SPLIT",
                        message="許可されていない行の削除または範囲外分割が行われました。",
                    )
                )
                return violations

            # ターゲット行より前の行が完全一致するか
            for idx in range(target_idx):
                if orig_lines[idx] != prop_lines[idx]:
                    violations.append(
                        GateViolation(
                            code="SCOPE_OUT_OF_BOUNDS",
                            message=f"編集許可外の行（{idx + 1}行目）が変更されました。",
                        )
                    )
            # ターゲット行より後の行が完全一致するか
            for idx in range(target_idx + 1, len(orig_lines)):
                if orig_lines[idx] != prop_lines[idx + delta]:
                    violations.append(
                        GateViolation(
                            code="SCOPE_OUT_OF_BOUNDS",
                            message=f"編集許可外の行（{idx + 1}行目）が変更されました。",
                        )
                    )
            return violations

        for idx, (o_line, p_line) in enumerate(zip(orig_lines, prop_lines), start=1):
            if o_line != p_line and idx not in allowed:
                violations.append(
                    GateViolation(
                        code="SCOPE_OUT_OF_BOUNDS",
                        message=f"編集許可外の行（{idx}行目）が変更されました。",
                    )
                )
        return violations

    @staticmethod
    def _check_non_fabrication(original: str, proposed: str) -> list[GateViolation]:
        violations: list[GateViolation] = []
        if not RE_PLACEHOLDER.search(proposed):
            violations.append(
                GateViolation(
                    code="MISSING_REQUIRED_PLACEHOLDER",
                    message="根拠・分母が欠損した記述に対して [要補記: ...] プレースホルダーが付与されていません。",
                )
            )

        orig_nums = [m.group(1) for m in RE_NUMBERS.finditer(original)]
        prop_nums = [m.group(1) for m in RE_NUMBERS.finditer(proposed)]
        if len(prop_nums) > len(orig_nums):
            violations.append(
                GateViolation(
                    code="FABRICATED_NUMBER_ON_MISSING_DATA",
                    message=f"根拠欠損箇所に対して新しい数値が創作されました ({orig_nums} -> {prop_nums})。",
                )
            )
        return violations

    @staticmethod
    def _check_number_preservation(
        original: str,
        proposed: str,
        allow_new_numbers: bool = False,
    ) -> list[GateViolation]:
        violations: list[GateViolation] = []
        orig_nums = [m.group(1) for m in RE_NUMBERS.finditer(original)]
        prop_nums = [m.group(1) for m in RE_NUMBERS.finditer(proposed)]

        # 原文に存在した数値が1つでも消えていれば違反
        remaining = list(prop_nums)
        missing: list[str] = []
        for num in orig_nums:
            if num in remaining:
                remaining.remove(num)
            else:
                missing.append(num)

        if missing:
            violations.append(
                GateViolation(
                    code="NUMBER_DROPPED_OR_ALTERED",
                    message=f"原文の数値リテラルが消失または改変されました: {missing}",
                )
            )

        if not allow_new_numbers and remaining:
            violations.append(
                GateViolation(
                    code="UNEXPECTED_NUMBER_ADDED",
                    message=f"原文に存在しない数値リテラルが追加されました: {remaining}",
                )
            )
        return violations

    def _check_terminology_and_citations(self, original: str, proposed: str) -> list[GateViolation]:
        violations: list[GateViolation] = []

        orig_cites = RE_CITATIONS.findall(original)
        prop_cites = RE_CITATIONS.findall(proposed)
        if orig_cites != prop_cites:
            violations.append(
                GateViolation(
                    code="CITATION_ALTERED",
                    message=f"引用キーが改変または削除されました ({orig_cites} -> {prop_cites})。",
                )
            )

        orig_refs = RE_CROSS_REFS.findall(original)
        prop_refs = RE_CROSS_REFS.findall(proposed)
        if orig_refs != prop_refs:
            violations.append(
                GateViolation(
                    code="LATEX_REF_ALTERED",
                    message=f"相互参照またはラベルが改変されました ({orig_refs} -> {prop_refs})。",
                )
            )

        for term in self.allowlist:
            if term in original and term not in proposed:
                violations.append(
                    GateViolation(
                        code="ALLOWLIST_TERM_DROPPED",
                        message=f"定着済み学術用語「{term}」が推敲によって削除・改変されました。",
                    )
                )

        orig_ids = set(RE_TECH_IDENTIFIERS.findall(original))
        prop_ids = set(RE_TECH_IDENTIFIERS.findall(proposed))
        dropped_ids = orig_ids - prop_ids
        if dropped_ids:
            violations.append(
                GateViolation(
                    code="TECH_IDENTIFIER_DROPPED",
                    message=f"固有名詞・技術識別子が削除されました: {sorted(dropped_ids)}",
                )
            )

        return violations

    @staticmethod
    def _check_modality_preservation(original: str, proposed: str) -> list[GateViolation]:
        violations: list[GateViolation] = []
        def has_hedge(text: str) -> bool:
            return any(marker in text for marker in HEDGING_MARKERS) or RE_APPROX_HEDGE.search(text) is not None

        had_hedge = has_hedge(original)
        still_has_hedge = has_hedge(proposed)
        became_assertive = any(proposed.strip().endswith(end) for end in ASSERTIVE_ENDINGS)

        if had_hedge and not still_has_hedge and became_assertive:
            violations.append(
                GateViolation(
                    code="MODALITY_ESCALATED_TO_ASSERTION",
                    message="原文の推量・限定表現（空・雨の区別）が断定表現へ書き換えられました。",
                )
            )
        return violations
