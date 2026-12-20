"""T(ransform) 1: 정리. 파서마다 다르게 남은 흔적을 같은 모양으로 맞춘다.

- 유니코드 NFC, 공백 정리
- "① … ② … ③ …"가 한 문단으로 붙은 것(md를 HTML로 바꾸며 줄이 합쳐짐)을 항 단위로 나눈다
- OCR 결과는 사전(사람·팀·서비스 이름)으로 고친다: "시플랫폼팀" → "AI플랫폼팀", "이 재 휘" → "이재휘"
- 블록마다 위쪽 제목 경로(path)를 붙인다: [정보보안 규정, 제3장 로그 관리, 제12조 (로그 보관 기간)]
"""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

from etl.model import Block, Parsed

CIRCLED = re.compile(r"\s*(?=[①-⑳])")


def nfc(s: str) -> str:
    s = unicodedata.normalize("NFC", s)
    s = s.replace(" ", " ").replace("​", "")
    return re.sub(r"[ \t]+", " ", s).strip()


def split_circled(b: Block) -> list[Block]:
    if b.kind not in ("para", "list") or len(re.findall(r"[①-⑳]", b.text)) < 2:
        return [b]
    parts = [p.strip() for p in CIRCLED.split(b.text) if p.strip()]
    return [Block("list", p, page=b.page) for p in parts]


def ocr_fix(text: str, lexicon: list[str], min_ratio: float = 0.7) -> tuple[str, list[tuple[str, str]]]:
    """OCR 글을 사전 낱말로 고친다. 사전 낱말과 길이가 비슷하고 3글자 이상 연속으로 겹치는 토막만 바꾼다.
    고친 목록을 같이 돌려준다(로그에 남겨 사람이 확인할 수 있게)."""
    fixes = []
    lex = sorted({w for w in lexicon if len(w) >= 3}, key=len, reverse=True)

    def closest(tok: str) -> tuple[str | None, float]:
        best, score = None, 0.0
        for w in lex:
            if abs(len(w) - len(tok)) > 2:
                continue
            sm = SequenceMatcher(None, tok, w)
            if sm.find_longest_match(0, len(tok), 0, len(w)).size < 3:
                continue
            if (r := sm.ratio()) > score:
                best, score = w, r
        return best, score

    def squash(m: re.Match) -> str:              # "이 재 휘", "시 플 랫 폼팀"처럼 띄어 읽힌 토막을 붙여 본다
        toks = m.group(0).split(" ")
        out, i = [], 0
        while i < len(toks):
            hit = None
            for j in range(len(toks), i + 1, -1):       # 긴 토막부터: 이어 붙인 것이 사전 낱말과 같거나 아주 비슷하면
                joined = "".join(toks[i:j])
                if joined in lex:
                    hit = (j, joined)
                    break
                best, score = closest(joined)
                if best and score >= min_ratio:
                    fixes.append((" ".join(toks[i:j]), best))
                    hit = (j, best)
                    break
            if hit:
                out.append(hit[1])
                i = hit[0]
            else:
                out.append(toks[i])
                i += 1
        return " ".join(out)

    text = re.sub(r"(?<![가-힣0-9A-Za-z])(?:[가-힣]{1,2} ){1,6}[가-힣]+", squash, text)
    out = []
    for tok in re.split(r"(\s+|[(),:/])", text):
        if len(tok) < 3 or tok.isspace() or tok in lex:
            out.append(tok)
            continue
        best, score = closest(tok)
        if best and score >= min_ratio:
            fixes.append((tok, best))
            out.append(best)
        else:
            out.append(tok)
    return "".join(out), fixes


def clean(parsed: Parsed, lexicon: list[str] | None = None) -> Parsed:
    blocks: list[Block] = []
    fixes: list[tuple[str, str]] = []
    for b in parsed.blocks:
        b.text = nfc(b.text)
        b.rows = [[nfc(c) for c in r] for r in b.rows]
        if parsed.ocr and lexicon:
            b.text, f1 = ocr_fix(b.text, lexicon)
            fixes += f1
            new_rows = []
            for r in b.rows:
                cells = []
                for c in r:
                    c2, f2 = ocr_fix(c, lexicon)
                    fixes += f2
                    cells.append(c2)
                new_rows.append(cells)
            b.rows = new_rows
        if b.kind == "table":
            b.rows = [r for r in b.rows if any(c for c in r)]
            if not b.rows:
                continue
        elif not b.text:
            continue
        blocks.extend(split_circled(b))
    # 제목 경로
    stack: list[tuple[int, str]] = []
    for b in blocks:
        if b.kind == "heading":
            while stack and stack[-1][0] >= b.level:
                stack.pop()
            b.path = [t for _, t in stack]
            stack.append((b.level, b.text))
        else:
            b.path = [t for _, t in stack]
    parsed.blocks = blocks
    if fixes:
        parsed.warnings.append("OCR 고침: " + ", ".join(f"{a}→{b}" for a, b in fixes))
    return parsed


def kv(parsed: Parsed) -> dict[str, str]:
    """"항목 | 내용" 두 칸짜리 표들을 사전으로. 장애 보고서 개요, 회의록 머리, 신청서 칸을 읽는 데 쓴다."""
    out = {}
    for b in parsed.blocks:
        if b.kind != "table" or not b.rows or len(b.rows[0]) != 2:
            continue
        for k, v in b.rows:
            k = re.sub(r"\s+", " ", k).strip()
            if k and k not in ("항목",) and k not in out:
                out[k] = v
    return out
