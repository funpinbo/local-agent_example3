"""품질 검사: 적재가 끝난 뒤 "넣었다"가 아니라 "제대로 들어갔다"를 확인한다.

검사마다 ok(통과), level(error: 고쳐야 함 / warn: 알고 넘어감), detail을 남긴다. 결과는 etl.runs.stats에 같이 저장된다.
"""

from __future__ import annotations


def checks(store, kg, cfg, rep, parsed: dict, model: str) -> list[dict]:
    out = []

    def add(name, ok, detail, level="error"):
        out.append({"name": name, "ok": bool(ok), "level": "ok" if ok else level, "detail": detail})

    docs = store.conn.execute("SELECT doc_id, path, format, title, date, owner, team, meta FROM documents").fetchall()
    add("파일 → 문서", len(docs) == rep.files["found"] - rep.files["failed"],
        f"찾은 파일 {rep.files['found']}, 실패 {rep.files['failed']}, 문서 {len(docs)}")

    for s in cfg.strategies:
        rows = store.conn.execute(
            "SELECT d.doc_id, d.format, count(c.chunk_id) n, max(length(c.text)) longest FROM documents d"
            " LEFT JOIN chunks c ON c.doc_id=d.doc_id AND c.strategy=%s GROUP BY 1,2", (s,)).fetchall()
        empty = [r["doc_id"] for r in rows if r["n"] == 0]
        add(f"조각 [{s}]: 문서마다 하나 이상", not empty, f"조각 없는 문서 {empty}" if empty else f"문서 {len(rows)}개",
            level="warn" if all(r["format"] == "scan" for r in rows if r["n"] == 0) else "error")
        too_long = [r["doc_id"] for r in rows if (r["longest"] or 0) > 1600]
        add(f"조각 [{s}]: 길이 1600자 이하", not too_long, f"너무 긴 조각이 있는 문서 {too_long}", level="warn")
        n_chunks = store.conn.execute("SELECT count(*) n FROM chunks WHERE strategy=%s", (s,)).fetchone()["n"]
        n_missing = len(store.missing_embeddings(model, s))
        add(f"임베딩 [{s}]: 빠짐 없음", n_missing == 0, f"조각 {n_chunks}개 중 임베딩 없음 {n_missing}")
        if cfg.qdrant and s in rep.qdrant:
            add(f"Qdrant [{s}]: Postgres와 개수 같음", rep.qdrant[s]["count"] == n_chunks,
                f"Postgres {n_chunks}, Qdrant {rep.qdrant[s]['count']}")

    no_meta = {f: [d["doc_id"] for d in docs if not d[f]] for f in ("date", "owner", "team")}
    add("메타데이터: 날짜·작성자·팀", not any(no_meta.values()),
        ", ".join(f"{k} 없음 {v}" for k, v in no_meta.items() if v) or "모두 채움", level="warn")
    from_reg = sum(1 for d in docs for v in (d["meta"].get("provenance") or {}).values() if v == "register")
    add("메타데이터: 문서 대장에서 채운 칸", True, f"{from_reg}칸")

    ocr = [(p.file.path, (p.ocr or {}).get("confidence")) for p in parsed.values() if p.file.format == "scan"]
    low = [f"{path}({c})" for path, c in ocr if c is None or c < 75]
    add("OCR 신뢰도 75 이상", not low, f"스캔본 {len(ocr)}개, 낮음 {low}" if ocr else "스캔본 없음", level="warn")

    v = kg.violations()
    by_rule: dict[str, list] = {}
    for x in v:
        by_rule.setdefault(x["rule"], []).append(x["detail"])
    add("그래프: 최소 개수(min)", not by_rule.get("min_card"), "; ".join(by_rule.get("min_card", [])[:8]) or "위반 없음",
        level="warn")
    add("그래프: 근거 없는 엣지", not by_rule.get("no_evidence"), f"{len(by_rule.get('no_evidence', []))}개")
    add("그래프: 떨어진 엔티티", not by_rule.get("isolated"), "; ".join(by_rule.get("isolated", [])[:8]) or "없음", level="warn")
    add("그래프: 거부된 쓰기", not rep.rejected, f"{len(rep.rejected)}건 (트리거·없는 엔티티)", level="warn")
    return out
