r"""5편 (5) 실습: 문서가 바뀌었을 때 무엇이 따라 바뀌는지 본다 (증분 적재, 근거 단위로 걷어 내기).

    $env:PYTHONIOENCODING="utf-8"
    .\.venv\Scripts\python.exe steps\p5_ops.py

corpus 폴더는 건드리지 않는다. 임시 폴더에 사본을 만들어
    ① 그대로 다시 적재          → 바뀐 파일 0 (같은 내용이면 폴더가 달라도 다시 읽지 않는다)
    ② 문서 하나를 고치고 하나를 지운 뒤 적재  → 그 문서의 조각·임베딩·그래프 근거만 바뀐다
    ③ 원래 폴더로 다시 적재      → 처음 상태로 돌아온다
단계마다 문서·조각·임베딩·그래프 엣지가 어떻게 달라졌는지 비교해 보여 준다.

고치는 문서: llm_server/05_search_api.md (색인 시각 "새벽 2시로" → "새벽 3시로")
지우는 문서: purchase/PUR-1105_laptop_quotes.xlsx (노트북 견적 비교표. 이 문서에만 나오는 공급사가 있다)

결과: blog/logs/p5_ops_<시각>.json · .md
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

EDIT = ("llm_server/05_search_api.md", "새벽 2시로", "새벽 3시로")
DELETE = "purchase/PUR-1105_laptop_quotes.xlsx"


def state(store, kg) -> dict:
    docs = {r["doc_id"]: r["sha256"][:8] for r in store.conn.execute("SELECT doc_id, sha256 FROM documents").fetchall()}
    chunks = {r["chunk_id"]: r["text_sha"][:8] for r in store.conn.execute("SELECT chunk_id, text_sha FROM chunks").fetchall()}
    emb = store.conn.execute("SELECT count(*) n FROM embeddings").fetchone()["n"]
    return {"docs": docs, "chunks": chunks, "embeddings": emb, "edges": kg.triples(),
            "entities": {r["id"] for r in kg.all("SELECT id FROM entity")},
            "evidence": kg.one("SELECT count(*) n FROM evidence")["n"]}


def diff(a: dict, b: dict) -> dict:
    ch_a, ch_b = a["chunks"], b["chunks"]
    return {"docs_removed": sorted(set(a["docs"]) - set(b["docs"])), "docs_added": sorted(set(b["docs"]) - set(a["docs"])),
            "docs_changed": sorted(d for d in a["docs"] if d in b["docs"] and a["docs"][d] != b["docs"][d]),
            "chunks_removed": sorted(set(ch_a) - set(ch_b)), "chunks_added": sorted(set(ch_b) - set(ch_a)),
            "chunks_changed": sorted(c for c in ch_a if c in ch_b and ch_a[c] != ch_b[c]),
            "embeddings": b["embeddings"] - a["embeddings"],
            "edges_removed": sorted(" ".join(t) for t in a["edges"] - b["edges"]),
            "edges_added": sorted(" ".join(t) for t in b["edges"] - a["edges"]),
            "entities_removed": sorted(a["entities"] - b["entities"]), "entities_added": sorted(b["entities"] - a["entities"]),
            "evidence": b["evidence"] - a["evidence"]}


def line(name: str, rep, d: dict) -> str:
    f = rep.files
    return (f"| {name} | 새 {f['new']} · 바뀜 {f['changed']} · 지움 {f['deleted']} · 그대로 {f['unchanged']} | "
            f"{len(d['docs_removed'])} / {len(d['docs_changed'])} | "
            f"-{len(d['chunks_removed'])} +{len(d['chunks_added'])} ~{len(d['chunks_changed'])} | {rep.docs.get('new_embeddings', 0)} | "
            f"-{len(d['edges_removed'])} +{len(d['edges_added'])} | {round(sum(rep.timings.values()), 1)} |")


def summary(o: dict) -> str:
    L = ["# 5편 증분 적재: 문서 하나를 고치고 하나를 지우면", "",
         f"- 고친 문서: {EDIT[0]} (\"{EDIT[1]}\" → \"{EDIT[2]}\")", f"- 지운 문서: {DELETE}", "",
         "| 단계 | 파일 | 문서 지움 / 바뀜 | 조각 (-지움 +새로 ~바뀜) | 새 임베딩 | 그래프 엣지 | 시간(초) |", "| --- | --- | --- | --- | --- | --- | --- |"]
    L += o["lines"]
    d = o["steps"]["② 고치고 지움"]
    L += ["", "## ②에서 달라진 것", "", f"- 바뀐 조각: {', '.join(d['chunks_changed']) or '없음'}",
          f"- 사라진 조각: {', '.join(d['chunks_removed'][:12])}{' …' if len(d['chunks_removed']) > 12 else ''}",
          f"- 사라진 엔티티: {', '.join(d['entities_removed']) or '없음'}", "- 사라진 엣지:"]
    L += [f"  - {e}" for e in d["edges_removed"]]
    L += ["- 새로 생긴 엣지:"] + ([f"  - {e}" for e in d["edges_added"]] or ["  - 없음"])
    if o.get("kept"):
        L += ["", "## 지운 문서에도 나오지만 남은 것 (다른 문서에 근거가 있어서)", ""] + [f"- {k}" for k in o["kept"]]
    L += ["", f"## ③ 뒤에 처음과 같은가: {'같다' if o['restored'] else '다르다 — ' + json.dumps(o['restore_diff'], ensure_ascii=False)[:300]}"]
    return "\n".join(L) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--embedder", default="ollama")
    ap.add_argument("--qdrant", default=os.getenv("QDRANT_URL", "http://127.0.0.1:6333"))
    a = ap.parse_args()
    import logging
    for n in ("httpx", "httpcore"):
        logging.getLogger(n).setLevel(logging.WARNING)
    from etl.load_pg import DocsStore
    from etl.pipeline import Config, run
    from kg.store import KG
    from steps.p5_etl import ensure_qdrant, groupware_data, pick_ocr, say
    store, kg = DocsStore(), KG()
    strategies = tuple(r["strategy"] for r in store.conn.execute("SELECT DISTINCT strategy FROM chunks ORDER BY 1").fetchall())
    if not strategies:
        sys.exit("적재된 문서가 없습니다. 먼저 steps\\p5_etl.py를 돌리세요.")
    qdrant = a.qdrant if a.qdrant and ensure_qdrant(a.qdrant) else None
    gw, _ = groupware_data()
    ocr_name = pick_ocr("auto")          # 스캔본은 안 바뀌므로 실제로는 다시 읽지 않는다

    def load(root: Path):
        return run(Config(root=root, register=ROOT / "corpus" / "manifest.yaml", strategies=strategies, embedder=a.embedder,
                          ocr=ocr_name, qdrant=qdrant, groupware=gw, reset=False, label="p5_ops"))

    tmp = Path(tempfile.mkdtemp(prefix="p5_ops_"))
    copy = tmp / "corpus"
    shutil.copytree(ROOT / "corpus", copy, ignore=shutil.ignore_patterns("build.py", "README.md", "__pycache__"))
    out = {"steps": {}, "lines": []}
    try:
        s0 = state(store, kg)
        say("① 사본 폴더를 그대로 적재")
        r1 = load(copy)
        s1 = state(store, kg)
        out["steps"]["① 그대로"] = diff(s0, s1)
        out["lines"].append(line("① 사본 그대로", r1, out["steps"]["① 그대로"]))

        p = copy / EDIT[0]
        text = p.read_text(encoding="utf-8")
        assert EDIT[1] in text, f"{EDIT[0]}에 '{EDIT[1]}'이 없습니다"
        p.write_text(text.replace(EDIT[1], EDIT[2]), encoding="utf-8")
        (copy / DELETE).unlink()
        say("② 문서 하나를 고치고 하나를 지운 뒤 적재")
        r2 = load(copy)
        s2 = state(store, kg)
        out["steps"]["② 고치고 지움"] = diff(s1, s2)
        out["lines"].append(line("② 고치고 지움", r2, out["steps"]["② 고치고 지움"]))
        # 지운 문서에도 나오던 엔티티 중 남은 것 (다른 근거가 있어서)
        gone_doc = out["steps"]["② 고치고 지움"]["docs_removed"]
        out["kept"] = []
        for did in gone_doc:
            before = {t for t in s1["edges"] if any(did in x for x in t)}
            vendors = sorted(e for e in s1["entities"] if e.startswith("vendor:") and e in s2["entities"])
            removed_v = [e for e in out["steps"]["② 고치고 지움"]["entities_removed"] if e.startswith("vendor:")]
            out["kept"].append(f"{did}: 공급사 {len(vendors)}곳은 남고 {', '.join(removed_v) or '없음'}만 사라짐 (그 문서의 엣지 {len(before)}개 제거)")

        say("③ 원래 폴더로 다시 적재 (되돌리기)")
        r3 = load(ROOT / "corpus")
        s3 = state(store, kg)
        out["steps"]["③ 되돌림"] = diff(s2, s3)
        out["lines"].append(line("③ 원래 폴더로", r3, out["steps"]["③ 되돌림"]))
        back = diff(s0, s3)
        out["restored"] = not any(back[k] for k in ("docs_removed", "docs_added", "docs_changed", "chunks_removed", "chunks_added",
                                                     "chunks_changed", "edges_removed", "edges_added"))
        out["restore_diff"] = {k: v for k, v in back.items() if v}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    logs = ROOT / "blog" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / f"p5_ops_{stamp}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    text = summary(out)
    (logs / f"p5_ops_{stamp}.md").write_text(text, encoding="utf-8")
    say("남김:", f"p5_ops_{stamp}.json", f"p5_ops_{stamp}.md")
    print(text)


if __name__ == "__main__":
    main()
