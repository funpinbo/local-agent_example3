"""골든 질문 세트 검증: 정답 구절이 실제 문서에 있는지, 한 조각에 담길 만큼 가까이 있는지 확인한다.

    python -m rag.golden_check            # 원본(corpus_src) 기준
    python -m rag.golden_check --built    # 만든 파일(PDF·docx·xlsx)에서 뽑은 글자 기준 (스캔본은 건너뜀)

구절 비교는 공백·쉼표·표 구분자(|)를 지운 뒤 한다. 구절들이 WINDOW 글자 안에 함께 있어야 통과한다.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WINDOW = 400


def norm(s: str) -> str:
    return re.sub(r"[\s,|]", "", s)


def source_texts() -> dict[str, str]:
    out = {}
    for p in (ROOT / "corpus_src").rglob("*.md"):
        _, fm, body = p.read_text(encoding="utf-8").split("---", 2)
        out[yaml.safe_load(fm)["id"]] = body
    return out


def built_texts() -> dict[str, str]:
    """만든 파일에서 글자를 뽑는다 (5(1) 파서의 아주 단순한 버전). 스캔본은 텍스트층이 없어 빈 글자."""
    manifest = yaml.safe_load((ROOT / "corpus" / "manifest.yaml").read_text(encoding="utf-8"))
    out = {}
    for m in manifest:
        f = ROOT / "corpus" / m["file"]
        if f.suffix == ".md":
            out[m["id"]] = f.read_text(encoding="utf-8")
        elif f.suffix == ".pdf":
            out[m["id"]] = subprocess.run(["pdftotext", str(f), "-"], capture_output=True, text=True).stdout
        elif f.suffix == ".docx":
            import docx
            d = docx.Document(f)
            parts = [p.text for p in d.paragraphs] + ["|".join(c.text for c in r.cells) for t in d.tables for r in t.rows]
            out[m["id"]] = "\n".join(parts)
        elif f.suffix == ".xlsx":
            import openpyxl
            ws = openpyxl.load_workbook(f).active
            out[m["id"]] = "\n".join("|".join("" if v is None else str(v) for v in r) for r in ws.iter_rows(values_only=True))
    return out


def near(text: str, phrases: list[str], window: int = WINDOW) -> bool:
    t = norm(text)
    ps = [norm(p) for p in phrases]
    starts = [[m.start() for m in re.finditer(re.escape(p), t)] for p in ps]
    if any(not s for s in starts):
        return False
    for a in starts[0]:                  # 첫 구절 위치마다, 나머지가 window 안에 있는지
        if all(any(abs(b - a) <= window for b in s) for s in starts[1:]):
            return True
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--built", action="store_true")
    a = ap.parse_args()
    texts = built_texts() if a.built else source_texts()
    golden = yaml.safe_load((ROOT / "rag" / "golden.yaml").read_text(encoding="utf-8"))
    bad = 0
    for q in golden:
        for i, item in enumerate(q["gold"]):
            res = [(alt["doc"], near(texts.get(alt["doc"], ""), alt["all"])) for alt in item["any"]]
            if not any(ok for _, ok in res):
                if a.built and all(d.startswith("SCN") for d, _ in res):
                    print(f"  {q['id']} 근거 {i + 1}: 스캔본만 정답 → OCR 없이는 찾을 수 없음 (예상대로)")
                    continue
                bad += 1
                print(f"✗ {q['id']} 근거 {i + 1}: {res}")
    n = len(golden)
    types = {}
    for q in golden:
        types[q["type"]] = types.get(q["type"], 0) + 1
    print(f"질문 {n}개 {types} · 실패 {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
