"""사내 문서 원본(corpus_src/*.md)을 실제 형식(PDF·docx·xlsx·스캔 PDF·md)으로 만든다.

원본 md의 맨 앞(frontmatter)에 적은 id·종류·팀·날짜·판·형식은 결과 파일에 넣지 않고 corpus/manifest.yaml에 모은다.
5(1)에서 파일만 보고 메타데이터를 뽑아 본 뒤, 이 정답과 비교하는 데 쓴다.

    python corpus/build.py                # 전체
    python corpus/build.py --only pdf     # 형식 하나만

필요한 것: python-docx, openpyxl, markdown, Pillow, playwright(+ Chrome 또는 Chromium).
PDF는 HTML을 브라우저로 인쇄해 만든다(텍스트층 있음). 스캔본은 같은 HTML을 이미지로 찍은 뒤
기울이고 노이즈를 넣어 이미지만 있는 PDF로 만든다(텍스트층 없음 → OCR이 필요한 문서).
"""

from __future__ import annotations

import argparse
import asyncio
import io
import os
import random
import re
from pathlib import Path

import markdown
import yaml

ROOT = Path(__file__).resolve().parent
SRC = ROOT.parent / "corpus_src"
OUT = ROOT
CHROME = os.getenv("CORPUS_CHROME") or None  # 없으면 playwright 기본 chromium, 있으면 그 실행 파일


def read_src(p: Path) -> tuple[dict, str]:
    text = p.read_text(encoding="utf-8")
    _, fm, body = text.split("---", 2)
    meta = yaml.safe_load(fm)
    for k in ("version", "date"):            # YAML이 3.2를 실수로, 날짜를 date로 읽는다 → 글자로 고정
        if k in meta:
            meta[k] = str(meta[k])
    return meta, body.strip() + "\n"


# ---------------------------------------------------------------- md
def build_md(meta: dict, body: str, dst: Path) -> Path:
    out = dst.with_suffix(".md")
    out.write_text(body, encoding="utf-8")
    return out


# ---------------------------------------------------------------- docx
def _md_table(lines: list[str]) -> list[list[str]]:
    rows = [[c.strip() for c in l.strip().strip("|").split("|")] for l in lines]
    return [r for r in rows if not all(re.fullmatch(r":?-{3,}:?", c) for c in r)]


def _blocks(body: str):
    """md 본문을 (종류, 내용) 블록으로 나눈다: h1~h3, p, li, ol, quote, table."""
    lines = body.splitlines()
    i = 0
    while i < len(lines):
        l = lines[i]
        if not l.strip():
            i += 1
            continue
        if l.startswith("|"):
            tbl = []
            while i < len(lines) and lines[i].startswith("|"):
                tbl.append(lines[i]); i += 1
            yield "table", _md_table(tbl)
            continue
        m = re.match(r"^(#{1,3}) (.*)", l)
        if m:
            yield f"h{len(m.group(1))}", m.group(2)
        elif l.startswith("> "):
            yield "quote", l[2:]
        elif re.match(r"^- ", l):
            yield "li", l[2:]
        elif re.match(r"^\d+\. ", l):
            yield "ol", re.sub(r"^\d+\. ", "", l)
        else:
            yield "p", l
        i += 1


def build_docx(meta: dict, body: str, dst: Path) -> Path:
    from docx import Document
    from docx.oxml.ns import qn
    from docx.shared import Pt

    doc = Document()
    st = doc.styles["Normal"]
    st.font.name = "맑은 고딕"
    st.font.size = Pt(10.5)
    st.element.rPr.rFonts.set(qn("w:eastAsia"), "맑은 고딕")
    for kind, val in _blocks(body):
        if kind == "h1":
            doc.add_heading(val, level=0)
        elif kind in ("h2", "h3"):
            doc.add_heading(val, level=int(kind[1]) - 1)
        elif kind == "li":
            doc.add_paragraph(val, style="List Bullet")
        elif kind == "ol":
            doc.add_paragraph(val, style="List Number")
        elif kind == "quote":
            doc.add_paragraph().add_run(val).italic = True
        elif kind == "table":
            t = doc.add_table(rows=len(val), cols=len(val[0]))
            t.style = "Table Grid"
            for r, row in enumerate(val):
                for c, cell in enumerate(row):
                    t.cell(r, c).text = cell
                    if r == 0:
                        for run in t.cell(r, c).paragraphs[0].runs:
                            run.bold = True
        else:
            doc.add_paragraph(val)
    core = doc.core_properties          # 파일 속성에는 작성자만 남긴다 (실제 문서처럼 메타데이터가 불완전하게)
    core.author = meta.get("owner", "")
    core.title = ""
    out = dst.with_suffix(".docx")
    doc.save(out)
    return out


# ---------------------------------------------------------------- xlsx
def build_xlsx(meta: dict, body: str, dst: Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = "비교표"
    r = 1
    for kind, val in _blocks(body):
        if kind == "h1":               # 제목은 표 너비만큼 셀을 병합한다 (병합 셀: 값은 왼쪽 위 칸에만 있다)
            ws.cell(r, 1, val).font = Font(bold=True, size=14)
            ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=6)
            ws.cell(r, 1).alignment = Alignment(horizontal="center")
            r += 2
        elif kind == "table":
            for i, row in enumerate(val):
                for c, cell in enumerate(row, start=1):
                    v = cell.replace(",", "")
                    x = ws.cell(r, c, int(v) if v.isdigit() else cell)
                    if isinstance(x.value, int):
                        x.number_format = "#,##0"
                    if i == 0:
                        x.font = Font(bold=True)
                        x.fill = PatternFill("solid", fgColor="DDE7F5")
                        x.alignment = Alignment(horizontal="center")
                r += 1
            r += 1
        else:
            ws.cell(r, 1, val)
            r += 1
    for col in "ABCDEF":
        ws.column_dimensions[col].width = 16
    out = dst.with_suffix(".xlsx")
    wb.save(out)
    return out


# ---------------------------------------------------------------- html (pdf·scan 공통)
CSS = """
@page { size: A4; margin: 22mm 18mm 20mm 18mm; }
body { font-family: 'Malgun Gothic','Noto Sans CJK KR','Noto Sans KR',sans-serif; font-size: 10.5pt; line-height: 1.65; color: #111; }
h1 { font-size: 17pt; text-align: center; margin: 0 0 14pt; }
h2 { font-size: 12.5pt; margin: 16pt 0 6pt; border-bottom: 1px solid #999; padding-bottom: 2pt; }
h3 { font-size: 11pt; margin: 10pt 0 4pt; }
table { border-collapse: collapse; width: 100%; margin: 6pt 0 10pt; font-size: 9.5pt; }
th, td { border: 1px solid #555; padding: 3pt 6pt; text-align: left; }
th { background: #eee; }
blockquote { margin: 6pt 0; padding: 4pt 8pt; border-left: 3px solid #999; color: #333; }
"""


def to_html(body: str, *, scan: bool = False) -> str:
    html = markdown.markdown(body, extensions=["tables"])
    extra = ""
    if scan:   # 스캔본: 손글씨 느낌 서명, 도장
        html = re.sub(r"\(서명\)", '<span style="font-family:cursive;font-size:14pt;color:#223">✍</span>', html)
        extra = ("<div style='position:absolute;right:30mm;bottom:40mm;width:28mm;height:28mm;border:3px solid #b22;"
                 "border-radius:50%;color:#b22;font-size:10pt;display:flex;align-items:center;justify-content:center;"
                 "transform:rotate(-12deg);opacity:.75'>접수</div>")
    return f"<html><head><meta charset='utf-8'><style>{CSS}</style></head><body style='position:relative'>{html}{extra}</body></html>"


async def _render(jobs: list[tuple[str, Path, dict, str]]):
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        b = await p.chromium.launch(**({"executable_path": CHROME} if CHROME else {}), args=["--no-sandbox"])
        page = await b.new_page()
        for kind, dst, meta, body in jobs:
            if kind == "pdf":
                await page.set_content(to_html(body))
                head = (f"<div style='font-size:7.5pt;width:100%;padding:0 18mm;color:#666;display:flex;justify-content:space-between'>"
                        f"<span>주식회사 놀러가자 · {meta['title']}</span><span>문서번호 {meta['id']} · 제{meta.get('version', '1.0')}판</span></div>")
                foot = ("<div style='font-size:7.5pt;width:100%;text-align:center;color:#666'>"
                        "- <span class='pageNumber'></span> / <span class='totalPages'></span> - · 사내 한정</div>")
                await page.pdf(path=str(dst.with_suffix(".pdf")), format="A4", display_header_footer=True,
                               header_template=head, footer_template=foot, print_background=True,
                               margin={"top": "22mm", "bottom": "20mm", "left": "18mm", "right": "18mm"})
            else:   # scan → 페이지 이미지
                await page.set_viewport_size({"width": 794, "height": 1123})       # A4 @ 96dpi
                await page.set_content(to_html(body, scan=True))
                png = await page.screenshot(full_page=False, scale="device")
                _scan_pdf(png, dst.with_suffix(".pdf"), seed=meta["id"])
        await b.close()


def _scan_pdf(png: bytes, out: Path, seed: str) -> None:
    """화면 캡처를 스캔한 종이처럼: 회색조, 약간 기울임, 번짐, 점 노이즈. 텍스트층 없는 PDF로 저장."""
    from PIL import Image, ImageFilter
    rnd = random.Random(seed)
    im = Image.open(io.BytesIO(png)).convert("L")
    im = im.resize((im.width * 2, im.height * 2), Image.BICUBIC)          # 약 190dpi
    im = im.rotate(rnd.uniform(-1.2, 1.2), resample=Image.BICUBIC, expand=False, fillcolor=245)
    im = im.filter(ImageFilter.GaussianBlur(0.6))
    px = im.load()
    for _ in range(im.width * im.height // 400):
        x, y = rnd.randrange(im.width), rnd.randrange(im.height)
        px[x, y] = rnd.choice((40, 90, 200))
    im = im.point(lambda v: min(255, int(v * 0.96 + 8)))                  # 종이 바탕 톤
    im.save(out, "PDF", resolution=190)


BUILDERS = {"md": build_md, "docx": build_docx, "xlsx": build_xlsx}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=["md", "docx", "xlsx", "pdf", "scan"])
    a = ap.parse_args()
    manifest, render = [], []
    for src in sorted(SRC.rglob("*.md")):
        meta, body = read_src(src)
        rel = src.relative_to(SRC)
        dst = OUT / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        fmt = meta["format"]
        ext = {"scan": ".pdf"}.get(fmt, "." + fmt)
        manifest.append({**meta, "file": str(rel.with_suffix(ext)).replace("\\", "/"), "source_md": str(rel).replace("\\", "/")})
        if a.only and a.only != fmt:
            continue
        if fmt in BUILDERS:
            BUILDERS[fmt](meta, body, dst)
        else:
            render.append((fmt, dst, meta, body))
    if render:
        asyncio.run(_render(render))
    for m in manifest:
        m["date"] = str(m["date"])
    (OUT / "manifest.yaml").write_text(yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False), encoding="utf-8")
    print(f"{len(manifest)}개 문서, manifest.yaml 저장")


if __name__ == "__main__":
    main()
