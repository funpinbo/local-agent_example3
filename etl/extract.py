"""E(xtract): 파일을 찾아 형식을 알아내고, 형식마다 다른 파서로 같은 모양(Block 목록)을 만든다.

형식은 확장자가 아니라 파일 앞부분(매직 바이트)으로 판단한다. PDF는 글자층이 거의 없으면 스캔본(scan)으로 보고 OCR로 넘긴다.
PDF에서는 쪽마다 반복되는 머리글·바닥글을 지우고(지운 줄은 removed에 남기고, 거기 적힌 문서 번호·판은 props로),
쪽을 넘어가며 이어지는 표를 하나로 합친다.
"""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
from collections import Counter
from pathlib import Path

from etl.model import Block, Parsed, SourceFile

IGNORE = {"README.md", "manifest.yaml", "build.py"}
TEXT_LAYER_MIN = 30          # 쪽당 글자가 이보다 적으면 스캔본으로 본다


# ---------------------------------------------------------------- 찾기
def sniff(path: Path) -> str:
    head = path.read_bytes()[:4096]
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"PK"):
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
        if any(n.startswith("word/") for n in names):
            return "docx"
        if any(n.startswith("xl/") for n in names):
            return "xlsx"
        return "zip"
    try:
        head.decode("utf-8")
        return "md"
    except UnicodeDecodeError:
        return "unknown"


def discover(root: Path) -> list[SourceFile]:
    out = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.name in IGNORE or p.suffix in (".py", ".yaml") or "__pycache__" in p.parts:
            continue
        fmt = sniff(p)
        if fmt in ("zip", "unknown"):
            continue
        data = p.read_bytes()
        pages = 0
        if fmt == "pdf":
            import pymupdf
            with pymupdf.open(p) as d:
                pages = len(d)
                chars = sum(len(pg.get_text().strip()) for pg in d)
            if chars < TEXT_LAYER_MIN * pages:
                fmt = "scan"
        out.append(SourceFile(path=p.relative_to(root).as_posix(), sha256=hashlib.sha256(data).hexdigest(),
                              size=len(data), mtime=p.stat().st_mtime, format=fmt, pages=pages))
    return out


# ---------------------------------------------------------------- md
def parse_md(text: str) -> list[Block]:
    blocks, lines, i = [], text.splitlines(), 0
    para: list[str] = []

    def flush():
        if para:
            blocks.append(Block("para", " ".join(s.strip() for s in para)))
            para.clear()

    while i < len(lines):
        l = lines[i]
        if not l.strip():
            flush()
            i += 1
            continue
        if l.lstrip().startswith("|"):
            flush()
            rows = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                if not all(re.fullmatch(r":?-{3,}:?", c) for c in cells):
                    rows.append(cells)
                i += 1
            blocks.append(Block("table", rows=rows))
            continue
        m = re.match(r"^(#{1,6})\s+(.*)", l)
        if m:
            flush()
            blocks.append(Block("heading", m.group(2).strip(), level=len(m.group(1)) - 1))
        elif re.match(r"^\s*([-*]|\d+\.)\s+", l):
            flush()
            blocks.append(Block("list", re.sub(r"^\s*([-*]|\d+\.)\s+", "", l).strip()))
        elif l.startswith(">"):
            flush()
            blocks.append(Block("para", l.lstrip("> ").strip()))
        else:
            para.append(l)
        i += 1
    flush()
    return blocks


# ---------------------------------------------------------------- docx
def parse_docx(path: Path) -> tuple[list[Block], dict]:
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(path)
    blocks = []
    for el in doc.element.body.iterchildren():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "p":
            p = Paragraph(el, doc)
            text = p.text.strip()
            if not text:
                continue
            style = (p.style.name if p.style is not None else "") or ""
            if style == "Title":
                blocks.append(Block("heading", text, level=0))
            elif style.startswith("Heading"):
                blocks.append(Block("heading", text, level=int(re.sub(r"\D", "", style) or 1)))
            elif style.startswith("List"):
                blocks.append(Block("list", text))
            else:
                blocks.append(Block("para", text))
        elif tag == "tbl":
            t = Table(el, doc)
            rows = []
            for r in t.rows:
                cells, prev = [], None
                for c in r.cells:                       # 병합된 칸은 같은 셀 객체가 반복된다 → 한 번만
                    if c._tc is prev:
                        continue
                    prev = c._tc
                    cells.append(c.text.strip())
                rows.append(cells)
            blocks.append(Block("table", rows=rows))
    cp = doc.core_properties
    props = {k: str(v) for k, v in {"author": cp.author, "title": cp.title, "created": cp.created,
                                    "modified": cp.modified, "last_modified_by": cp.last_modified_by}.items() if v}
    return blocks, props


# ---------------------------------------------------------------- xlsx
def parse_xlsx(path: Path) -> tuple[list[Block], dict]:
    from openpyxl import load_workbook

    wb = load_workbook(path, data_only=True)
    blocks, warnings = [], []
    for ws in wb.worksheets:
        merged = {}
        for rng in ws.merged_cells.ranges:             # 병합 범위는 왼쪽 위 값만 있다 → 기억해 두고 한 번만 쓴다
            merged[(rng.min_row, rng.min_col)] = (rng.max_row, rng.max_col)
        grid = []
        for row in ws.iter_rows():
            vals = []
            for c in row:
                v = c.value
                if v is None:
                    vals.append("")
                elif isinstance(v, (int, float)) and c.number_format and "#,##0" in c.number_format:
                    vals.append(f"{int(v):,}")           # 숫자 서식을 살려 사람이 보는 글자로
                else:
                    vals.append(str(v).strip())
            grid.append(vals)
        if len(wb.worksheets) > 1:
            blocks.append(Block("heading", ws.title, level=1))
        i = 0
        while i < len(grid):
            cells = [v for v in grid[i] if v]
            if len(cells) >= 3:                          # 칸이 3개 이상 찬 줄부터 표로 본다
                rows = []
                width = max(j for j, v in enumerate(grid[i]) if v) + 1
                while i < len(grid) and sum(1 for v in grid[i][:width] if v) >= 2:
                    rows.append(grid[i][:width])
                    i += 1
                blocks.append(Block("table", rows=rows))
                continue
            if cells:
                kind = "heading" if not blocks and len(cells) == 1 else "para"
                blocks.append(Block(kind, " ".join(cells), level=0))
            i += 1
        if any(isinstance(c.value, str) and c.value.startswith("=") for row in ws.iter_rows() for c in row):
            warnings.append(f"{ws.title}: 계산되지 않은 수식이 있음 (data_only로 읽으면 빈칸)")
    return blocks, {"sheets": [ws.title for ws in wb.worksheets], "warnings": warnings}


# ---------------------------------------------------------------- pdf (글자층 있음)
def _clean_line(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def parse_pdf(path: Path) -> tuple[list[Block], dict, list[str]]:
    import pymupdf

    doc = pymupdf.open(path)
    pages, sizes, removed, props = [], Counter(), [], {}
    for pno, page in enumerate(doc, start=1):
        h = page.rect.height
        tables = []
        try:
            for t in page.find_tables().tables:
                tables.append((t.bbox, [[_clean_line(c or "") for c in r] for r in t.extract()]))
        except Exception:                               # 표 찾기가 실패해도 글은 살린다
            tables = []
        items = []
        for b in page.get_text("dict")["blocks"]:
            if b.get("type") != 0:
                continue
            for ln in b["lines"]:
                text = _clean_line("".join(s["text"] for s in ln["spans"]))
                if not text:
                    continue
                x0, y0, x1, y1 = ln["bbox"]
                if y1 < 0.08 * h or y0 > 0.92 * h:      # 머리글·바닥글 띠
                    removed.append(text)
                    if m := re.search(r"문서번호\s*([A-Z]+-[0-9A-Za-z]+)", text):
                        props["doc_no"] = m.group(1)
                    if m := re.search(r"제\s*([\d.]+)\s*판", text):
                        props["version"] = m.group(1)
                    continue
                if any(tb[0] - 1 <= (x0 + x1) / 2 <= tb[2] + 1 and tb[1] - 1 <= (y0 + y1) / 2 <= tb[3] + 1
                       for tb, _ in tables):
                    continue                            # 표 안의 글은 표에서 가져온다
                size = round(max(s["size"] for s in ln["spans"]), 1)
                bold = all(s["flags"] & 16 or "Bold" in s["font"] for s in ln["spans"] if s["text"].strip())
                items.append({"kind": "line", "text": text, "size": size, "bold": bold,
                              "y0": y0, "y1": y1, "x1": x1})
                sizes[size] += len(text)
        items += [{"kind": "table", "rows": rows, "y0": bb[1]} for bb, rows in tables]
        items.sort(key=lambda it: it["y0"])
        pages.append(items)

    body = sizes.most_common(1)[0][0] if sizes else 10.0
    # 제목: 본문보다 큰 글자, 또는 본문 크기 이상이면서 줄 전체가 굵은 짧은 줄 (조 제목)
    head_sizes = sorted({it["size"] for items in pages for it in items
                         if it["kind"] == "line" and _is_heading(it, body)}, reverse=True)
    level_of = {s: i for i, s in enumerate(head_sizes)}
    right = max((it["x1"] for items in pages for it in items if it["kind"] == "line"), default=0)

    blocks: list[Block] = []
    para: list[str] = []
    prev = None
    for pno, items in enumerate(pages, start=1):
        for it in items:
            if it["kind"] == "table":
                _flush(blocks, para, pno)
                prev = None
                last = blocks[-1] if blocks else None
                if (last is not None and last.kind == "table" and last.page == pno - 1 and it["rows"]
                        and len(it["rows"][0]) == len(last.rows[0]) and _first_on_page(items, it)):
                    # 앞 쪽 끝에서 이어지는 표: 브라우저가 쪽마다 다시 찍은 머리글 줄은 빼고 붙인다
                    last.rows.extend(it["rows"][1:] if it["rows"][0] == last.rows[0] else it["rows"])
                    last.text = f"pages {last.page}-{pno}"
                else:
                    blocks.append(Block("table", rows=it["rows"], page=pno))
                continue
            if _is_heading(it, body):
                _flush(blocks, para, pno)
                blocks.append(Block("heading", it["text"], level=level_of[it["size"]], page=pno))
                prev = None
                continue
            # 앞 줄이 오른쪽 끝까지 찼고 바로 아래 줄이면 같은 문단이 줄바꿈된 것 (쪽이 바뀌어도 이어진다)
            close = prev is not None and (prev["page"] != pno or it["y0"] - prev["y1"] < (prev["y1"] - prev["y0"]) * 0.9)
            if para and prev is not None and prev["x1"] >= right * 0.9 and close and not _MARK.match(it["text"]):
                para[-1] = _join(para[-1], it["text"])
            else:
                para.append(it["text"])
            prev = {**it, "page": pno}
        # 쪽 끝: 문단은 다음 쪽에서 이어질 수 있으므로 비우지 않는다
    _flush(blocks, para, len(pages))
    return blocks, props, removed


def _is_heading(it: dict, body: float) -> bool:
    # 굵기 정보가 없는 PDF도 있어서(브라우저가 만든 Type3 글꼴) 글자 크기를 본다: 본문보다 0.4pt 이상 크고 짧은 줄
    if it["kind"] != "line":
        return False
    if it["size"] >= body + 1.0:
        return True
    return (it["size"] >= body + 0.4 or it["bold"]) and len(it["text"]) <= 40 and not it["text"].endswith(".")


def _first_on_page(items: list[dict], it: dict) -> bool:
    return items.index(it) == 0


_MARK = re.compile(r"^(•|\d+\.|[①-⑳])\s?")


def _flush(blocks: list[Block], para: list[str], pno: int) -> None:
    for p in para:
        kind = "list" if re.match(r"^(•|\d+\.)\s", p) else "para"
        blocks.append(Block(kind, re.sub(r"^•\s*", "", p), page=pno))
    para.clear()


def _join(a: str, b: str) -> str:
    """줄바꿈으로 끊긴 두 줄을 잇는다. 한글 낱말 가운데서 끊겼으면 붙이고, 아니면 띄운다.
    PDF에는 원래 띄어쓰기가 있었는지 남지 않아서 어림이다: 앞 줄 끝이 조사·어미로 끝나면 띄운다."""
    if re.search(r"[가-힣]$", a) and re.match(r"^[가-힣]", b):
        if re.search(r"(은|는|을|를|의|와|과|로|며|및|등)$", a):
            return a + " " + b
        return a + b
    return a + " " + b


# ---------------------------------------------------------------- scan (OCR)
def page_images(path: Path, dpi: int = 200) -> list[bytes]:
    import pymupdf
    with pymupdf.open(path) as d:
        return [pg.get_pixmap(dpi=dpi).tobytes("png") for pg in d]


def parse_scan(path: Path, engine) -> tuple[list[Block], dict]:
    """engine(png bytes) → [{"text", "bbox": (x0,y0,x1,y1), "conf"}] (단어 또는 줄). etl/ocr.py 참고."""
    blocks, confs = [], []
    for pno, png in enumerate(page_images(path), start=1):
        words = engine(png)
        confs += [w["conf"] for w in words if w.get("conf") is not None]
        for line in _lines(words):
            cells = _split_cells(line)
            if len(cells) == 2 and blocks and blocks[-1].kind == "table" and blocks[-1].page == pno:
                blocks[-1].rows.append(cells)
            elif len(cells) == 2:
                blocks.append(Block("table", rows=[cells], page=pno))
            else:
                blocks.append(Block("para", " ".join(cells), page=pno))
    if blocks and blocks[0].kind == "para":
        blocks[0].kind, blocks[0].level = "heading", 0
    conf = round(sum(confs) / len(confs), 1) if confs else None
    return blocks, {"engine": getattr(engine, "name", str(engine)), "confidence": conf}


def _lines(words: list[dict]) -> list[list[dict]]:
    """단어 상자를 줄로 묶는다. 엔진이 줄 번호를 주면(Tesseract) 그대로, 아니면 세로 가운데가 가까운 것끼리."""
    words = [w for w in words if re.search(r"[0-9A-Za-z가-힣]", w["text"])]     # '|', 'ㆍ' 같은 잡음 상자
    if words and all("line" in w for w in words):
        groups: dict = {}
        for w in words:
            groups.setdefault(w["line"], []).append(w)
        lines = sorted(groups.values(), key=lambda l: min(w["bbox"][1] for w in l))
        return [sorted(l, key=lambda w: w["bbox"][0]) for l in lines]
    words = sorted(words, key=lambda w: ((w["bbox"][1] + w["bbox"][3]) / 2, w["bbox"][0]))
    lines: list[list[dict]] = []
    for w in words:
        cy = (w["bbox"][1] + w["bbox"][3]) / 2
        hgt = w["bbox"][3] - w["bbox"][1]
        if lines:
            last = lines[-1]
            ly = sum((x["bbox"][1] + x["bbox"][3]) / 2 for x in last) / len(last)
            if abs(cy - ly) < max(hgt, 8) * 0.6:
                last.append(w)
                continue
        lines.append([w])
    return [sorted(l, key=lambda w: w["bbox"][0]) for l in lines]


def _split_cells(line: list[dict]) -> list[str]:
    """줄 안에서 글자 높이의 3배가 넘게 벌어진 곳에서 칸을 나눈다 (스캔된 표: "항목 ···· 내용")."""
    cells, cur = [], line[0]["text"]
    for a, b in zip(line, line[1:]):
        gap = b["bbox"][0] - a["bbox"][2]
        hgt = max(a["bbox"][3] - a["bbox"][1], b["bbox"][3] - b["bbox"][1], 8)
        if gap > hgt * 2.5:
            cells.append(cur)
            cur = b["text"]
        elif gap > hgt * 0.25:          # 낱말 사이
            cur += " " + b["text"]
        else:                           # 한국어 엔진이 한 낱말을 글자마다 끊어 준 경우 ("이 재 휘")
            cur += b["text"]
    cells.append(cur)
    return [c.strip() for c in cells if c.strip()]


# ---------------------------------------------------------------- 한 파일
def parse(root: Path, f: SourceFile, ocr_engine=None) -> Parsed:
    p = root / f.path
    if f.format == "md":
        return Parsed(f, parse_md(p.read_text(encoding="utf-8")))
    if f.format == "docx":
        blocks, props = parse_docx(p)
        return Parsed(f, blocks, props)
    if f.format == "xlsx":
        blocks, props = parse_xlsx(p)
        return Parsed(f, blocks, props, warnings=props.pop("warnings"))
    if f.format == "pdf":
        blocks, props, removed = parse_pdf(p)
        return Parsed(f, blocks, props, removed=removed)
    if f.format == "scan":
        if ocr_engine is None:
            return Parsed(f, [], warnings=["스캔본인데 OCR 엔진이 없어 글을 읽지 못함"])
        if getattr(ocr_engine, "markdown", False):      # VLM: 쪽마다 마크다운으로 옮겨 적은 것을 md처럼 읽는다
            md = "\n\n".join(ocr_engine.transcribe(png) for png in page_images(p))
            return Parsed(f, parse_md(md), ocr={"engine": ocr_engine.name, "confidence": None})
        blocks, info = parse_scan(p, ocr_engine)
        return Parsed(f, blocks, ocr=info)
    raise ValueError(f"모르는 형식 {f.format}: {f.path}")
