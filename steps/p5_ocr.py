r"""5편 (2) 실습: 스캔본 3개를 OCR 엔진마다 읽어 보고, 틀린 글자가 그래프에 어떤 차이를 만드는지 본다.

    $env:PYTHONIOENCODING="utf-8"
    .\.venv\Scripts\python.exe steps\p5_ocr.py                                  # 이 PC에서 도는 엔진을 모두
    .\.venv\Scripts\python.exe steps\p5_ocr.py --engines tesseract,paddle
    .\.venv\Scripts\python.exe steps\p5_ocr.py --vlm qwen2.5vl:7b               # Ollama 비전 모델도 (ollama pull 먼저)

엔진
    tesseract-raw   Tesseract에 스캔 이미지를 그대로 (전처리 없음, 기본 설정)
    tesseract       전처리(잡음 제거·흑백·표 테두리 지우기) + 줄 단위 읽기  ← ETL이 쓰는 설정
    paddle          PaddleOCR (GPU가 있으면 GPU)
    vlm:<모델>      비전 모델에게 "보이는 글을 마크다운으로 옮겨 적어"라고 시킨다

재는 것 (스캔본마다, 정답은 corpus_src의 원본 md)
    글자 오류율   공백을 뺀 편집 거리 / 원본 길이
    칸 정확도     원본 표의 값 칸 중, 한 글자도 안 틀리고 읽은 칸의 비율
    사전 교정 뒤  그룹웨어의 사람·팀 이름 사전으로 고친 다음 같은 두 값
그리고 엔진마다 문서 39개를 임시 스키마에 통째로 적재해서 (규칙 추출만)
    정답 그래프와 비교한 재현율, 스캔본에서 놓친 관계, 품질 검사 경고를 본다. 끝나면 임시 스키마는 지운다.

결과: blog/logs/p5_ocr_<시각>.json · .md
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SCANS = ["SCN-1020_security_pledge", "SCN-1024_security_exception", "SCN-1104_equipment_out"]


def source_of(name: str) -> tuple[str, list[tuple[str, str]]]:
    """원본 md에서 (비교용 본문, [(항목, 값)])."""
    src = (ROOT / "corpus_src" / "scans" / f"{name}.md").read_text(encoding="utf-8")
    src = re.sub(r"^---\n.*?\n---\n", "", src, flags=re.S)
    cells = []
    for line in src.splitlines():
        m = re.match(r"^\|\s*(.+?)\s*\|\s*(.+?)\s*\|$", line)
        if m and not set(m.group(1)) <= set("- ") and m.group(1) != "항목":
            cells.append((m.group(1), m.group(2)))
    body = re.sub(r"[|#]|---", "", src).replace("(서명)", "")
    return body, cells


def squash(s: str) -> str:
    return re.sub(r"\s+", "", s)


def cell_accuracy(cells: list[tuple[str, str]], text: str) -> tuple[float, list[str]]:
    """값 칸을 한 글자도 안 틀리고 읽었는가(공백은 무시). 틀린 칸의 항목 이름도 돌려준다."""
    t = squash(text)
    wrong = [k for k, v in cells if squash(v) not in t]
    return (round(1 - len(wrong) / len(cells), 3) if cells else 0.0), wrong


def available_engines(want: list[str] | None, vlm: str | None) -> list[str]:
    from steps.p5_etl import pick_ocr, say
    names = want or ["tesseract-raw", "tesseract", "paddle"]
    out = []
    for n in names:
        probe = "tesseract" if n == "tesseract-raw" else n
        if pick_ocr(probe) is None:
            say(f"엔진 {n}: 이 PC에서 돌지 않아 건너뜀")
            continue
        out.append(n)
    if vlm:
        out.append(f"vlm:{vlm}")
    return out


def read_scans(engine_name: str, lexicon: list[str]) -> list[dict]:
    from etl import ocr
    from etl.clean import clean
    from etl.extract import discover, parse
    files = {f.path: f for f in discover(ROOT / "corpus")}
    eng = ocr.get(engine_name)
    rows = []
    for name in SCANS:
        f = files[f"scans/{name}.pdf"]
        body, cells = source_of(name)
        t0 = time.perf_counter()
        raw = parse(ROOT / "corpus", f, eng)
        sec = round(time.perf_counter() - t0, 2)
        raw_text = raw.text()
        fixed = clean(copy.deepcopy(raw), lexicon)          # 같은 OCR 결과에 사전 교정만 더한다
        fixed_text = fixed.text()
        acc_raw, wrong_raw = cell_accuracy(cells, raw_text)
        acc_fix, wrong_fix = cell_accuracy(cells, fixed_text)
        rows.append({"engine": engine_name, "doc": name.split("_")[0], "seconds": sec,
                     "confidence": (raw.ocr or {}).get("confidence"),
                     "cer": round(ocr.cer(body, raw_text), 3), "cell_acc": acc_raw, "wrong_cells": wrong_raw,
                     "cer_fixed": round(ocr.cer(body, fixed_text), 3), "cell_acc_fixed": acc_fix, "wrong_cells_fixed": wrong_fix,
                     "fixes": [w[len("OCR 고침: "):] for w in fixed.warnings if w.startswith("OCR 고침")],
                     "text": raw_text, "text_fixed": fixed_text})
    return rows


def graph_effect(engine_name: str, gw: dict, embedder: str) -> dict:
    """이 엔진으로 문서 39개를 임시 스키마에 적재하고(규칙만) 정답 그래프와 비교한다."""
    from etl.load_pg import DocsStore
    from etl.pipeline import Config, run
    from kg.evaluate import compare
    from kg.gold import load_gold
    from kg.store import KG
    tag = uuid.uuid4().hex[:8]
    cfg = Config(groupware=gw, embedder=embedder, ocr=engine_name, strategies=("structure",), qdrant=None,
                 docs_schema=f"docs_ocr_{tag}", etl_schema=f"etl_ocr_{tag}", kg_schema=f"kg_ocr_{tag}", label="p5_ocr")
    try:
        rep = run(cfg)
        kg = KG(schema=cfg.kg_schema)
        cmp_ = compare(load_gold(), kg.triples())
        scan_ids = {s.split("_")[0] for s in SCANS}
        missed = [t for t in cmp_["false_negative"] if any(i in " ".join(map(str, t)) for i in scan_ids)
                  or "김민재" in " ".join(map(str, t)) or "NG-EQ" in " ".join(map(str, t))]
        return {"content_recall": cmp_["by_origin"]["content"]["recall"], "recall": cmp_["recall"], "precision": cmp_["precision"],
                "missed_from_scans": [list(t) for t in missed],
                "dq_warnings": [f"{c['name']}: {c['detail']}" for c in rep.dq if not c["ok"]],
                "ocr_seconds": rep.timings.get("extract")}
    finally:
        try:
            DocsStore(docs_schema=cfg.docs_schema, etl_schema=cfg.etl_schema).drop()
            KG(schema=cfg.kg_schema).drop()
        except Exception:  # noqa: BLE001
            pass


def summary(o: dict) -> str:
    L = ["# 5편 OCR 비교", "", f"- 엔진: {', '.join(o['engines'])}", "",
         "## 스캔본마다", "", "| 엔진 | 문서 | 시간(초) | 글자 오류율 | 칸 정확도 | 교정 뒤 오류율 | 교정 뒤 칸 정확도 | 사전이 고친 것 |",
         "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for r in o["scans"]:
        L.append(f"| {r['engine']} | {r['doc']} | {r['seconds']} | {r['cer']} | {r['cell_acc']} | {r['cer_fixed']} | "
                 f"{r['cell_acc_fixed']} | {'; '.join(r['fixes'])[:80] or '-'} |")
    L += ["", "## 교정 뒤에도 틀린 칸", ""]
    for r in o["scans"]:
        L.append(f"- {r['engine']} {r['doc']}: {', '.join(r['wrong_cells_fixed']) or '없음'}")
    if o.get("graph"):
        L += ["", "## 그래프에 미친 차이 (문서 39개를 엔진마다 통째로 적재, 규칙 추출만)", "",
              "| 엔진 | 문서 내용 재현율 | 스캔본에서 놓친 관계 | 품질 검사 경고 |", "| --- | --- | --- | --- |"]
        for e, g in o["graph"].items():
            miss = "; ".join(" ".join(map(str, t)) for t in g["missed_from_scans"]) or "없음"
            L.append(f"| {e} | {g['content_recall']} | {miss} | {'; '.join(g['dq_warnings']) or '없음'} |")
    return "\n".join(L) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--engines", help="쉼표로: tesseract-raw,tesseract,paddle (기본: 도는 것 모두)")
    ap.add_argument("--vlm", help="Ollama 비전 모델 이름 (예: qwen2.5vl:7b)")
    ap.add_argument("--embedder", default="ollama", help="그래프 비교용 적재의 임베더: ollama | fake")
    ap.add_argument("--no-graph", action="store_true", help="스캔본 읽기만 비교하고 통째 적재는 하지 않는다")
    a = ap.parse_args()
    import logging
    for n in ("httpx", "httpcore"):
        logging.getLogger(n).setLevel(logging.WARNING)
    from steps.p5_etl import ensure_embed_model, ensure_packages, groupware_data, say
    ensure_packages()
    from etl.pipeline import build_resolver
    gw, _ = groupware_data()
    lexicon = build_resolver(gw, [])[2]
    engines = available_engines(a.engines.split(",") if a.engines else None, a.vlm)
    if not engines:
        sys.exit("돌릴 수 있는 OCR 엔진이 없습니다 (docs/setup.md의 5편 준비)")
    if a.embedder == "ollama" and not a.no_graph:
        import os
        ensure_embed_model(os.getenv("EMBED_MODEL", "bge-m3"))
    out = {"engines": engines, "scans": [], "graph": {}}
    for e in engines:
        say(f"스캔본 읽기: {e}")
        try:
            out["scans"] += read_scans(e, lexicon)
        except Exception as err:  # noqa: BLE001
            say(f"  {e} 실패: {type(err).__name__}: {str(err)[:200]}")
            out.setdefault("failed", {})[e] = f"{type(err).__name__}: {err}"
            continue
        if not a.no_graph:
            say(f"통째 적재 후 그래프 비교: {e}")
            try:
                out["graph"][e] = graph_effect(e, gw, a.embedder)
            except Exception as err:  # noqa: BLE001
                say(f"  {e} 적재 실패: {type(err).__name__}: {str(err)[:200]}")
                out.setdefault("failed", {})[e + " (적재)"] = f"{type(err).__name__}: {err}"
    stamp = time.strftime("%Y%m%d_%H%M%S")
    logs = ROOT / "blog" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / f"p5_ocr_{stamp}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    text = summary(out)
    (logs / f"p5_ocr_{stamp}.md").write_text(text, encoding="utf-8")
    say("남김:", f"p5_ocr_{stamp}.json", f"p5_ocr_{stamp}.md")
    print(text)


if __name__ == "__main__":
    main()
