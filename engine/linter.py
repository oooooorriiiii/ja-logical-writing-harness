from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable

import yaml
from sudachipy import Dictionary, SplitMode


@dataclass(frozen=True)
class LintFinding:
    rule_id: str
    tier: int
    line: int
    span: str
    reason: str
    suggestion: str | None = None


# 圧縮造語を作りやすい接頭辞・接尾辞（IME変換で自然に出にくい結合核）
COMPRESS_PREFIXES = frozenset({"非", "無", "未", "単一", "単", "難", "生", "大", "残", "内製", "外部"})
COMPRESS_SUFFIXES = frozenset({"側", "強制", "破綻", "較正", "上限", "公開", "継承", "基準", "探索", "処理", "対照"})

# マスキング用パターン（文字数を維持したまま \x00 へ置換して境界を保つ）
# インラインコード・URL を先に処理し、コード内の `$` を数式と誤認しないようにする
RE_MASK_PATTERNS = (
    re.compile(r"`[^`]+`"),
    re.compile(r"https?://\S+"),
    re.compile(r"(?<!\\)\$\$[^$\n]+?(?<!\\)\$\$"),
    re.compile(r"(?<!\\)\$[^$\n]+?(?<!\\)\$"),
    re.compile(r"\\\(.+?\\\)"),
    re.compile(r"\\\[.+?\\\]"),
    re.compile(
        r"\\(?:label|ref|eqref|autoref|cref|Cref|pageref|cite[a-z]*|bibliography|bibliographystyle"
        r"|includegraphics|input|include|usepackage|documentclass|vspace|hspace|setlength)"
        r"\*?(?:\[[^\]]*\])*\{[^}]*\}"
    ),
    re.compile(r"\[@[A-Za-z0-9_.,;:\s-]+\]"),
    re.compile(r"@(?:fig|tbl|eq|sec):[A-Za-z0-9_:-]+"),
)
# 本文を含む LaTeX マクロは外枠だけをマスクし、内側の日本語は検査対象に残す
RE_LATEX_TEXT_WRAPPER = re.compile(
    r"\\(?:section|subsection|subsubsection|paragraph|caption|textbf|textit|emph|title|subtitle)"
    r"\*?(?:\[[^\]]*\])?\{"
)

# 複数行の非文章ブロック（LaTeX 数式・コード環境）
_NON_PROSE_ENVS = r"(?:equation|align|gather|multline|lstlisting|verbatim|tikzpicture)\*?"
RE_BLOCK_ENV_START = re.compile(rf"^\\begin\{{{_NON_PROSE_ENVS}\}}")
RE_BLOCK_ENV_END = re.compile(rf"\\end\{{{_NON_PROSE_ENVS}\}}")

# 決定論的正規表現ルール
RE_KANJI_ONLY = re.compile(r"^[一-龥々]+$")
RE_ASCII_TOKEN = re.compile(r"^[A-Za-z0-9_.\-/]+$")  # 略語・識別子（RBAC, yaml 等）は造語判定から除外
RE_SYMBOL_COMPRESSION = re.compile(
    r"(?:[\d.,]+\s*(?:[→⇒➔]|->|=>)+\s*[\d.,]+(?:\s*(?:増加|減少|改善|悪化|上昇|低下))?)"
)
RE_BAD_FIG_INTRO = re.compile(
    r"は\s*(?:図|表)\s*(?:[0-9０-９A-Za-z.-]+|~?\\(?:auto|c|C)?ref\{[^}]+\}|@(?:fig|tbl):[A-Za-z0-9_:-]+)\s*に示す"
)
RE_PARENS = re.compile(r"[（(]([^）)\x00]{1,120})[）)]")
RE_ABBREV_ONLY = re.compile(r"^[A-Z0-9][A-Z0-9a-z\-/.\s]{1,15}$")  # 例: (RBAC), (AWS EKS)
RE_AI_TICS = re.compile(
    r"(?:厳密に|明確な|主駆動力|誠実に|一貫して|第一に|第二に|第三に|第四に|！|!)"
)
RE_META_EXCUSE = re.compile(
    r"(?:専門論文を読んでいない方でも|なぜ[^。]{1,25}を選んだのかというと|わかりやすく言うと)"
)
RE_CONSECUTIVE_NO = re.compile(r"(?:[^。、\n\s（）()の\x00]{1,20}の){3,}")
RE_PREDICATE_COLON = re.compile(r"(?:[一-龥々]+[ぁ-ん]?)?(?:する|した|なる|ある|ます|示す|述べる|挙げる|確認する)\s*[:：]\s*$")
RE_AI_BOLD_BULLET = re.compile(r"^\s*[-*]\s+\*\*[^*]{1,40}\*\*\s*[:：]")
MAX_SENTENCE_CHARS = 120


def _mask_non_prose(line: str) -> str:
    """数式・コード・引用・LaTeX 制御コマンドを同じ文字数の \\x00 へ置換する。"""
    masked = line
    for pat in RE_MASK_PATTERNS:
        masked = pat.sub(lambda m: "\x00" * len(m.group(0)), masked)
    return RE_LATEX_TEXT_WRAPPER.sub(lambda m: "\x00" * len(m.group(0)), masked)


class JapaneseAcademicLinter:
    def __init__(self, lexicon_path: Path | None = None) -> None:
        # core 辞書を使うことで「現代日本語の一般的なIME予測変換語彙」を基準にする
        self.tokenizer = Dictionary(dict="core").create()
        self.allowlist: set[str] = set()
        self.watchlist: dict[str, str] = {}

        if lexicon_path and lexicon_path.exists():
            data = yaml.safe_load(lexicon_path.read_text(encoding="utf-8")) or {}
            self.allowlist = set(data.get("academic_allowlist", []))
            self.watchlist = dict(data.get("coined_watchlist", {}))

    def lint_text(self, text: str) -> list[LintFinding]:
        findings: list[LintFinding] = []
        in_code_block = False
        in_math_block = False
        in_latex_env = False
        in_frontmatter = False

        for line_no, raw_line in enumerate(text.splitlines(), start=1):
            stripped = raw_line.strip()

            # 先頭の YAML フロントマター（Pandoc / Marp）
            if line_no == 1 and stripped == "---":
                in_frontmatter = True
                continue
            if in_frontmatter:
                if stripped in {"---", "..."}:
                    in_frontmatter = False
                continue

            # Markdown コードフェンス
            if stripped.startswith("```"):
                in_code_block = not in_code_block
                continue
            if in_code_block:
                continue

            # 複数行のディスプレイ数式 $$ ... $$
            if stripped == "$$":
                in_math_block = not in_math_block
                continue
            if in_math_block:
                continue

            # LaTeX の非文章環境（equation / align / lstlisting 等）。1行で閉じる環境は入らない
            if RE_BLOCK_ENV_START.match(stripped):
                in_latex_env = RE_BLOCK_ENV_END.search(stripped) is None
                continue
            if in_latex_env:
                if RE_BLOCK_ENV_END.search(stripped):
                    in_latex_env = False
                continue
            if not stripped or stripped.startswith("%"):
                continue

            masked_line = _mask_non_prose(raw_line)

            findings.extend(self._check_symbol_compression(line_no, masked_line))
            # 図表導入は \ref{fig:x} や @fig:x 自体を判定に使うため原文を見る
            findings.extend(self._check_figure_intro(line_no, raw_line))
            findings.extend(self._check_parentheses(line_no, masked_line))
            findings.extend(self._check_tics_and_meta(line_no, masked_line))
            findings.extend(self._check_coined_compounds(line_no, masked_line))
            findings.extend(self._check_surface_readability(line_no, raw_line, masked_line))

        return findings

    def _check_symbol_compression(self, line_no: int, line: str) -> list[LintFinding]:
        return [
            LintFinding(
                rule_id="T1_NO_SYMBOL_COMPRESSION",
                tier=1,
                line=line_no,
                span=m.group(0),
                reason="指標名・単位・助詞を省いた記号圧縮表現です。",
                suggestion="「[指標名]が[値A]から[値B]へ[変化量]増加した」の文形式に展開してください。",
            )
            for m in RE_SYMBOL_COMPRESSION.finditer(line)
        ]

    def _check_figure_intro(self, line_no: int, line: str) -> list[LintFinding]:
        return [
            LintFinding(
                rule_id="T3_OBJECT_SYNTAX_AND_FIG",
                tier=3,
                line=line_no,
                span=m.group(0),
                reason="「〜は図 X に示す」という不自然な主題化です。",
                suggestion="「図 X に、〜を示す。」を基本形にしてください。",
            )
            for m in RE_BAD_FIG_INTRO.finditer(line)
        ]

    def _check_parentheses(self, line_no: int, line: str) -> list[LintFinding]:
        results: list[LintFinding] = []
        for m in RE_PARENS.finditer(line):
            inner = m.group(1).strip()
            # 略語定義 (例: (RBAC), (NBI)) や文献年号 (例: (2025)) は許容
            if not inner or RE_ABBREV_ONLY.match(inner) or re.fullmatch(r"\d{4}[a-z]?", inner):
                continue
            results.append(
                LintFinding(
                    rule_id="T3_OBJECT_SYNTAX_AND_FIG",
                    tier=3,
                    line=line_no,
                    span=m.group(0),
                    reason="略語定義以外の補足が括弧で挿入され、視線の流れを分断しています。",
                    suggestion="補足は別文に分けるか、従属節として本文に組み込んでください。",
                )
            )
        return results

    def _check_tics_and_meta(self, line_no: int, line: str) -> list[LintFinding]:
        results: list[LintFinding] = []
        for m in RE_AI_TICS.finditer(line):
            results.append(
                LintFinding(
                    rule_id="T3_NO_AI_VERBAL_TICS",
                    tier=3,
                    line=line_no,
                    span=m.group(0),
                    reason="AI特有の空虚な強調語・機械的列挙・感嘆符です。",
                )
            )
        for m in RE_META_EXCUSE.finditer(line):
            results.append(
                LintFinding(
                    rule_id="T2_SCQA_AND_NO_META_EXCUSE",
                    tier=2,
                    line=line_no,
                    span=m.group(0),
                    reason="防御的・メタ的な言い訳表現です。SCQAに沿って本論へ直結させてください。",
                )
            )
        return results

    def _check_coined_compounds(self, line_no: int, line: str) -> list[LintFinding]:
        results: list[LintFinding] = []
        seen_spans: set[str] = set()

        # 1. 静的要注意語リストの照合（辞書登録済みの短い直訳造語・誤用語を捕捉）
        for term, replacement in self.watchlist.items():
            if term in line:
                seen_spans.add(term)
                results.append(
                    LintFinding(
                        rule_id="T3_IME_COINED_COMPOUND",
                        tier=3,
                        line=line_no,
                        span=term,
                        reason="学術文体で不自然な直訳語または誤用候補（watchlist一致）です。",
                        suggestion=replacement,
                    )
                )

        # 2. SudachiPy Mode C / Mode A 差分による未登録圧縮複合語の検出
        #    \x00（マスク済み非文章要素）で区切った日本語セグメント単位で解析し、
        #    数式やコマンドを挟んだ前後の語が1つの複合語へ結合されるのを防ぐ
        compounds = [
            group
            for segment in line.split("\x00")
            if segment.strip()
            for group in self._group_noun_compounds(self.tokenizer.tokenize(segment, SplitMode.C))
        ]
        for compound_tokens in compounds:
            surface = "".join(t.surface() for t in compound_tokens)
            if surface in self.allowlist or surface in seen_spans:
                continue

            # 英数字のみの略語・識別子（RBAC, SSOT, yaml 等）は IME 造語の対象外
            if RE_ASCII_TOKEN.match(surface):
                continue

            # 単一トークンかつ辞書登録済み（非OOV）なら一般語彙として通過
            if len(compound_tokens) == 1 and not compound_tokens[0].is_oov():
                continue

            # Mode A（短単位）での分割数を参照し、過度な圧縮結合を判定
            tokens_a = list(self.tokenizer.tokenize(surface, SplitMode.A))
            surfaces_a = [t.surface() for t in tokens_a]
            has_compress_affix = any(
                s in COMPRESS_PREFIXES or s in COMPRESS_SUFFIXES for s in surfaces_a
            )
            is_dense_kanji = RE_KANJI_ONLY.match(surface) is not None and len(surface) >= 4

            # 判定条件:
            # (a) Mode C で未登録（複数語に分断）かつ 漢字4文字以上（Mode Aで3要素以上）
            # (b) Mode C で未登録 かつ 圧縮核となる接頭辞・接尾辞を含む（例: 重み非継承、無保護較正、生コード）
            # (c) OOV（辞書未登録の単独語）
            if (
                any(t.is_oov() for t in compound_tokens)
                or (is_dense_kanji and len(tokens_a) >= 3)
                or (len(compound_tokens) >= 2 and has_compress_affix and len(surface) >= 3)
            ):
                seen_spans.add(surface)
                a_split = " / ".join(surfaces_a)
                c_split = " / ".join(t.surface() for t in compound_tokens)
                results.append(
                    LintFinding(
                        rule_id="T3_IME_COINED_COMPOUND",
                        tier=3,
                        line=line_no,
                        span=surface,
                        reason=(
                            f"core辞書に長単位(Mode C)で未登録の圧縮複合語候補です "
                            f"[Mode C: {c_split} | Mode A: {a_split}]。"
                        ),
                        suggestion="定着済み学術用語であれば allowlist へ追加し、造語であれば自然な表現へ開いてください。",
                    )
                )

        return results

    def _check_surface_readability(
        self,
        line_no: int,
        raw_line: str,
        masked_line: str,
    ) -> list[LintFinding]:
        results: list[LintFinding] = []
        stripped = raw_line.strip()

        # 見出し行・Markdown 表行・LaTeX 節見出しは長文・コロン判定から除外
        is_heading_or_table = stripped.startswith(("#", "|", "\\section", "\\subsection"))

        # 1. 「の」の3連続（句読点なし）
        for m in RE_CONSECUTIVE_NO.finditer(masked_line):
            results.append(
                LintFinding(
                    rule_id="T3_SURFACE_READABILITY",
                    tier=3,
                    line=line_no,
                    span=m.group(0),
                    reason="助詞「の」が句読点を挟まず3回以上連続しており、係り受けが不明瞭です。",
                    suggestion="「における」「による」への言い換え、または文節の分割を検討してください。",
                )
            )

        # 2. 述語直後の英語的コロン
        m_colon = RE_PREDICATE_COLON.search(stripped)
        if m_colon and not is_heading_or_table:
            results.append(
                LintFinding(
                    rule_id="T3_SURFACE_READABILITY",
                    tier=3,
                    line=line_no,
                    span=m_colon.group(0),
                    reason="述語直後に英語由来のコロンが付与されています。",
                    suggestion="句点「。」で文を完結させてください。",
                )
            )

        # 3. AI 定型の太字コロン箇条書き
        m_bullet = RE_AI_BOLD_BULLET.match(raw_line)
        if m_bullet:
            results.append(
                LintFinding(
                    rule_id="T3_SURFACE_READABILITY",
                    tier=3,
                    line=line_no,
                    span=m_bullet.group(0).strip(),
                    reason="AI 生成文特有の「太字＋コロン」箇条書き装飾です。",
                    suggestion="本文の散文、見出し構造、または装飾を抑えた箇条書きへ整理してください。",
                )
            )

        # 4. 1文の文字数超過（マスク済みの非文章要素と、本文マクロの閉じ波括弧を除いて計測）
        if not is_heading_or_table:
            prose_only = masked_line.replace("\x00", "").replace("}", "")
            for sent in prose_only.split("。"):
                sent_body = sent.strip()
                if len(sent_body) > MAX_SENTENCE_CHARS:
                    results.append(
                        LintFinding(
                            rule_id="T3_SURFACE_READABILITY",
                            tier=3,
                            line=line_no,
                            span=sent_body[:30] + "…",
                            reason=f"1文が {len(sent_body)} 文字あり、上限（{MAX_SENTENCE_CHARS} 文字）を超えています。",
                            suggestion="主語と述語の関係を整理し、2文へ分割してください。",
                        )
                    )

        return results

    @staticmethod
    def _group_noun_compounds(tokens: Iterable) -> list[list]:
        """連続する名詞・接頭辞・接尾辞を1つの複合語候補スパンへ結合する。"""
        groups: list[list] = []
        current: list = []

        for tok in tokens:
            pos = tok.part_of_speech()
            pos0, pos1 = pos[0], pos[1]
            # 固有名詞・数詞は原則除外し、普通名詞・サ変可能・接頭辞・接尾辞を対象にする
            is_compound_part = (
                (pos0 == "名詞" and pos1 in {"普通名詞", "普通名詞-一般", "普通名詞-サ変可能", "普通名詞-形状詞可能"})
                or pos0 in {"接頭辞", "接尾辞"}
                # 「単一」等は形状詞として解析されるため、圧縮核の接頭辞に限り複合語へ含める
                or (pos0 == "形状詞" and tok.surface() in COMPRESS_PREFIXES)
            )
            # 数詞や記号が混ざる場合は区切る
            if is_compound_part and pos1 != "数詞":
                current.append(tok)
            else:
                if current:
                    groups.append(current)
                    current = []

        if current:
            groups.append(current)
        return groups


if __name__ == "__main__":
    sample_text = """
専門論文を読んでいない方でも理解できるよう、なぜこの設定を選んだのかというと明確な理由がある。
未見データ（30試行の平均）で当てはまり不足が生じ、重み非継承の評価環境側強制で単一市破綻に至った。
誤差逆伝播法と帰納バイアスによる遅延 13→82 増加は図 2 に示す！
"""
    linter = JapaneseAcademicLinter(Path("spec/lexicon_allowlist.yaml"))
    findings = linter.lint_text(sample_text)
    print(json.dumps([asdict(f) for f in findings], ensure_ascii=False, indent=2))
