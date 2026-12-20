"""T(ransform) 3: 청킹. 세 가지 방식을 같은 블록 목록으로 만들어 비교한다(5(1)).

fixed       글자 수로 자른다 (size, overlap). 구조를 모른다: 표가 반으로 잘리고 조 제목과 본문이 떨어진다.
structure   제목(장·조·소제목)을 경계로 자른다. 표는 통째로, 너무 크면 행 단위로 나누고 머리글 행을 다시 붙인다.
            각 조각 앞에 제목 경로를 붙인다: "[정보보안 규정 > 제3장 로그 관리 > 제12조 (로그 보관 기간)]"
semantic    문장 임베딩이 갑자기 달라지는 곳(인접 문장 유사도가 하위 percentile)에서 자른다. 임베더가 필요하다.

조각 id는 <문서>:<방식>:<순번>이고, sha로 내용이 바뀌었는지 본다(증분 적재).
"""

from __future__ import annotations

import hashlib
import re

from etl.model import Block, Chunk, DocMeta, Parsed

MAX_CHARS = 900
MIN_CHARS = 120


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def _mk(meta: DocMeta, strategy: str, seq: int, body: str, path: list[str], pages: set[int], kind: str) -> Chunk:
    ctx = " > ".join([meta.title, *[p for p in path if p != meta.title]])
    head = f"[{ctx}]\n" if ctx else ""
    text = head + body
    return Chunk(chunk_id=f"{meta.doc_id}:{strategy}:{seq:03d}", doc_id=meta.doc_id, strategy=strategy, seq=seq,
                 text=text, body=body, heading_path=path, pages=sorted(p for p in pages if p), kind=kind,
                 sha=_sha(text))


def _table_text(rows: list[list[str]]) -> str:
    return "\n".join("| " + " | ".join(r) + " |" for r in rows)


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?다요음])\s+(?=\S)", text)
    return [p.strip() for p in parts if p.strip()]


# ---------------------------------------------------------------- fixed
def fixed(p: Parsed, meta: DocMeta, size: int = 500, overlap: int = 100) -> list[Chunk]:
    text = "\n".join(b.as_text() for b in p.blocks if b.kind != "heading" or b.level > 0)
    out, i, seq = [], 0, 0
    while i < len(text):
        piece = text[i: i + size]
        out.append(Chunk(chunk_id=f"{meta.doc_id}:fixed:{seq:03d}", doc_id=meta.doc_id, strategy="fixed", seq=seq,
                         text=piece, body=piece, heading_path=[], pages=[], kind="text", sha=_sha(piece)))
        seq += 1
        if i + size >= len(text):
            break
        i += size - overlap
    return out


# ---------------------------------------------------------------- structure
def structure(p: Parsed, meta: DocMeta, max_chars: int = MAX_CHARS, min_chars: int = MIN_CHARS) -> list[Chunk]:
    sections: list[tuple[list[str], list[Block]]] = []
    for b in p.blocks:
        if b.kind == "heading":
            if b.level > 0:
                sections.append((b.path[1:] + [b.text] if b.path else [b.text], []))
            continue
        if not sections:
            sections.append(([], []))
        sections[-1][1].append(b)

    # 본문이 없는 제목(장 제목)은 다음 절과 합쳐지도록 버리고, 너무 짧은 절은 같은 상위 제목의 다음 절과 합친다
    sections = [s for s in sections if s[1]]
    merged: list[tuple[list[str], list[Block]]] = []
    for path, blocks in sections:
        size = sum(len(b.as_text()) for b in blocks)
        if (merged and size < min_chars and merged[-1][0][:-1] == path[:-1]
                and sum(len(b.as_text()) for b in merged[-1][1]) + size <= max_chars
                and not any(b.kind == "table" for b in blocks + merged[-1][1])):
            prev_path, prev_blocks = merged[-1]
            label = prev_path[:-1] + [f"{prev_path[-1]} · {path[-1]}"] if path and prev_path else (prev_path or path)
            merged[-1] = (label, prev_blocks + blocks)
        else:
            merged.append((path, list(blocks)))

    out: list[Chunk] = []
    for path, blocks in merged:
        buf, pages = [], set()

        def emit():
            if buf:
                out.append(_mk(meta, "structure", len(out), "\n".join(buf), path, pages.copy(), "text"))
                buf.clear()
                pages.clear()

        for b in blocks:
            if b.kind == "table":
                emit()
                head, rows = b.rows[0], b.rows[1:]
                part: list[list[str]] = []
                for r in rows or [head]:
                    if part and len(_table_text([head, *part, r])) > max_chars:
                        out.append(_mk(meta, "structure", len(out), _table_text([head, *part]), path, {b.page}, "table"))
                        part = []
                    part.append(r)
                body = _table_text([head, *part]) if rows else _table_text([head])
                out.append(_mk(meta, "structure", len(out), body, path, {b.page}, "table"))
                continue
            t = ("- " if b.kind == "list" and not re.match(r"^(\d+\.|[①-⑳])", b.text) else "") + b.text
            if sum(len(x) for x in buf) + len(t) > max_chars:
                emit()
                if len(t) > max_chars:                       # 아주 긴 문단은 문장 단위로
                    cur = ""
                    for s in _sentences(t):
                        if len(cur) + len(s) > max_chars and cur:
                            buf.append(cur)
                            pages.add(b.page)
                            emit()
                            cur = ""
                        cur = (cur + " " + s).strip()
                    t = cur
            buf.append(t)
            pages.add(b.page)
        emit()
    return out


# ---------------------------------------------------------------- semantic
def semantic(p: Parsed, meta: DocMeta, embed, percentile: float = 0.2, max_chars: int = MAX_CHARS) -> list[Chunk]:
    """embed(list[str]) → list[list[float]] (정규화된 벡터). 문장 사이 유사도가 하위 percentile인 곳에서 끊는다.
    표는 문장으로 쪼개지 않고 한 덩어리로 둔다."""
    units: list[tuple[str, str, list[str], int]] = []          # (kind, text, path, page)
    for b in p.blocks:
        if b.kind == "heading":
            continue
        if b.kind == "table":
            units.append(("table", _table_text(b.rows), b.path, b.page))
        else:
            units += [("text", s, b.path, b.page) for s in _sentences(b.text)]
    if not units:
        return []
    vecs = embed([u[1] for u in units])
    sims = [sum(a * b for a, b in zip(vecs[i], vecs[i + 1])) for i in range(len(vecs) - 1)]
    cut = sorted(sims)[int(len(sims) * percentile)] if sims else 1.0
    out: list[Chunk] = []
    buf: list[tuple[str, str, list[str], int]] = []

    def emit():
        if buf:
            kind = "table" if all(u[0] == "table" for u in buf) else "text"
            out.append(_mk(meta, "semantic", len(out), "\n".join(u[1] for u in buf), buf[0][2], {u[3] for u in buf}, kind))
            buf.clear()

    for i, u in enumerate(units):
        if buf and (sum(len(x[1]) for x in buf) + len(u[1]) > max_chars or (i > 0 and sims[i - 1] <= cut)):
            emit()
        buf.append(u)
    emit()
    return out


def make(p: Parsed, meta: DocMeta, strategy: str, embed=None) -> list[Chunk]:
    if strategy == "fixed":
        return fixed(p, meta)
    if strategy == "structure":
        return structure(p, meta)
    if strategy == "semantic":
        if embed is None:
            raise ValueError("semantic 청킹은 임베더가 필요하다")
        return semantic(p, meta, embed)
    raise ValueError(f"모르는 청킹 방식 {strategy}")
