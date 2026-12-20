"""ETL 한 번 실행: 찾기 → 읽기 → 정리 → 메타데이터 → 청킹 → 그래프 추출 → 임베딩 → 적재(Postgres·Qdrant·그래프) → 품질 검사.

    from etl.pipeline import Config, run
    report = run(Config(root=Path("corpus"), groupware=fetch_groupware(), embedder="ollama", ocr="tesseract",
                        qdrant="http://127.0.0.1:6333"))

증분: 파일마다 sha256을 etl.file_state에 남긴다. 다음 실행에서
  - 새 파일·바뀐 파일만 다시 읽고(OCR 포함) 조각·임베딩·그래프 사실을 바꾼다
  - 안 바뀐 파일은 저장해 둔 파서 결과(documents.parsed)를 다시 쓴다 (문서끼리 잇는 규칙에 필요)
  - 사라진 파일은 문서·조각·벡터를 지우고, 그 문서가 근거였던 그래프 사실을 걷어 낸다
  - 문서끼리·문서와 그룹웨어를 잇는 사실(rule:cross)과 그룹웨어 사실은 매번 다시 계산한다 (싸고, 다른 파일이 바뀌면 달라진다)
같은 입력으로 두 번 돌리면 두 번째는 아무것도 바꾸지 않는다(멱등) — tests/test_p5_etl.py가 확인한다.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from etl import chunk as chunking
from etl import embed as embedding
from etl import ocr as ocr_mod
from etl.clean import clean
from etl.extract import discover, parse
from etl.kg_extract import Context, Extraction, extract_cross, extract_doc, extract_groupware
from etl.metadata import from_content, load_register, with_register
from etl.model import DocMeta, Parsed
from etl.resolve import Resolver, norm

ROOT = Path(__file__).resolve().parents[1]


@dataclass
class Config:
    root: Path = ROOT / "corpus"
    register: Path | None = ROOT / "corpus" / "manifest.yaml"      # 문서 대장. None이면 파일만으로
    strategies: tuple[str, ...] = ("structure", "fixed")
    embedder: str = "fake"                     # fake | ollama
    ocr: str | None = "tesseract"              # tesseract | paddle | vlm | None
    qdrant: str | None = None                  # http://127.0.0.1:6333 | :memory: | 폴더 | None
    groupware: dict | None = None              # sources.fetch_groupware()의 결과 (None이면 그룹웨어 없이)
    dsn: str | None = None
    docs_schema: str = "docs"
    etl_schema: str = "etl"
    kg_schema: str = "kg"
    llm: object | None = None                  # etl/llm_extract.py의 LLMExtractor (없으면 규칙만)
    llm_all: bool = False                      # 안 바뀐 문서에도 LLM 추출을 돌린다 (steps/p5_graph.py: 규칙만 적재한 뒤 LLM만 얹기)
    reset: bool = False                        # 스키마를 지우고 처음부터
    label: str = ""


@dataclass
class Report:
    run_id: str
    files: dict = field(default_factory=dict)
    timings: dict = field(default_factory=dict)
    docs: dict = field(default_factory=dict)
    kg: dict = field(default_factory=dict)
    qdrant: dict = field(default_factory=dict)
    rejected: list = field(default_factory=list)
    dq: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    meta_eval: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


def build_resolver(groupware: dict | None, metas: list[DocMeta]) -> tuple[Resolver, dict, list[str]]:
    r = Resolver()
    people: dict[str, tuple[str, str]] = {}
    # OCR 교정 사전. 그래프 규칙이 글자 그대로 찾는 낱말(자산번호 → kg_extract._form)도 넣어야 한다:
    # Tesseract가 "자산번호"를 "차산번호"로 읽으면 장비를 못 찾는다
    lexicon = ["로컬 LLM", "게이트웨이", "경영지원팀", "보안팀", "구매팀", "자산번호"]
    for u in (groupware or {}).get("users", []):
        pid = f"person:{u['id']}"
        r.add_person(pid, u["name"], u["title"], u["id"])
        people[pid] = (u["name"], u["team"])
        r.add(f"team:{u['team']}", u["team"])
        lexicon += [u["name"], u["team"]]
    for t in ("보안팀", "구매팀", "경영지원팀"):
        r.add(f"team:{t}", t)
    for m in metas:
        r.add(f"doc:{m.doc_id}", m.doc_id, m.title)
    return r, people, sorted(set(lexicon))


def _chunk_for(quote: str, chunks: list) -> str | None:
    """근거 글이 들어 있는 조각 (structure 방식에서). 그래프 사실 → 조각 → 원본 파일로 거슬러 갈 수 있게."""
    q = norm(quote)[:24]
    if not q:
        return None
    for c in chunks:
        if q in norm(c.body):
            return c.chunk_id
    return None


def run(cfg: Config) -> Report:
    from etl.dq import checks
    from etl.load_pg import DSN, DocsStore
    from kg.store import KG, KGError

    run_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    rep = Report(run_id)
    t0 = time.perf_counter()

    def lap(name):
        nonlocal t0
        now = time.perf_counter()
        rep.timings[name] = round(rep.timings.get(name, 0) + now - t0, 3)
        t0 = now

    dsn = cfg.dsn or DSN
    store = DocsStore(dsn, cfg.docs_schema, cfg.etl_schema)
    kg = KG(dsn, cfg.kg_schema)
    if cfg.reset:
        store.migrate(reset=True)
        kg.migrate(reset=True)
    else:
        store.migrate()
        kg.migrate()
    emb = embedding.get(cfg.embedder)
    params = {k: (str(v) if isinstance(v, Path) else v) for k, v in asdict(cfg).items()
              if k not in ("groupware", "llm", "dsn")}
    params["embedder_name"], params["llm"] = emb.name, getattr(cfg.llm, "name", None)
    store.start_run(run_id, params)
    try:
        # ---------------------------------------------------- 찾기
        files = discover(cfg.root)
        states = store.file_states()
        seen = {f.path for f in files}
        new = [f for f in files if f.path not in states or states[f.path]["status"] == "deleted"]
        changed = [f for f in files if f.path in states and states[f.path]["status"] != "deleted"
                   and (states[f.path]["sha256"] != f.sha256 or states[f.path]["status"] == "failed")]
        same = [f for f in files if f not in new and f not in changed]
        gone = [p for p, s in states.items() if p not in seen and s["status"] != "deleted"]
        rep.files = {"found": len(files), "new": len(new), "changed": len(changed), "unchanged": len(same),
                     "deleted": len(gone), "failed": 0, "by_format": {}}
        for f in files:
            rep.files["by_format"][f.format] = rep.files["by_format"].get(f.format, 0) + 1
        store.event(run_id, "discover", f"파일 {len(files)}개: 새 {len(new)}, 바뀜 {len(changed)}, 같음 {len(same)}, 지움 {len(gone)}")
        lap("discover")

        # ---------------------------------------------------- 읽기·정리 (새·바뀐 파일만)
        register = load_register(cfg.register) if cfg.register else {}
        engine = ocr_mod.get(cfg.ocr) if cfg.ocr else None
        if engine is not None and hasattr(engine, "available") and not engine.available():
            rep.warnings.append(f"OCR 엔진 {cfg.ocr}을 찾지 못함 → 스캔본은 글 없이 적재")
            engine = None
        gw = cfg.groupware
        if gw is not None:
            store.save_snapshot("groupware", gw, run_id)
        elif (snap := store.load_snapshot("groupware")):
            gw = snap[0]                       # 그룹웨어가 꺼져 있으면 지난번 응답으로 (그래프의 사람·결재가 사라지지 않게)
            rep.warnings.append(f"그룹웨어에 붙지 못해 {snap[1]}에 받은 응답을 씀")
            store.event(run_id, "discover", "그룹웨어 대신 지난 응답 사용", level="warn", data={"fetched_at": snap[1]})
        pre_res, _, lexicon = build_resolver(gw, [])
        parsed: dict[str, Parsed] = {}
        todo = new + changed
        for f in todo:
            try:
                parsed[f.path] = clean(parse(cfg.root, f, engine), lexicon)
            except Exception as e:                       # 한 파일이 깨져도 나머지는 적재한다
                rep.files["failed"] += 1
                store.set_file_state(f.path, f.sha256, None, "failed", run_id, error=f"{type(e).__name__}: {e}")
                store.event(run_id, "extract", f"읽기 실패: {e}", path=f.path, level="error")
        lap("extract")
        for f in same:
            got = store.parsed_of(f.path)
            if got:
                parsed[f.path] = got[0]
        lap("reuse")

        # ---------------------------------------------------- 메타데이터
        people_tmp = {pid: v for pid, v in build_resolver(gw, [])[1].items()}
        metas: dict[str, DocMeta] = {}
        content_metas = {}
        for path, p in parsed.items():
            cm = from_content(p, people_tmp, pre_res)
            content_metas[path] = DocMeta(**{**asdict(cm), "provenance": dict(cm.provenance)})
            metas[path] = with_register(cm, register.get(path))
            if not metas[path].title:
                metas[path].title, metas[path].provenance["title"] = Path(path).stem, "path"
        if register:
            from etl.metadata import evaluate_meta
            paths = list(content_metas)
            rep.meta_eval = evaluate_meta([content_metas[p] for p in paths], register, paths)
        lap("meta")

        # ---------------------------------------------------- 청킹 (새·바뀐 파일만 적재)
        chunks: dict[str, list] = {}
        todo_paths = {f.path for f in todo}
        for path, p in parsed.items():
            cs = []
            for s in cfg.strategies:
                if s == "semantic" and path not in todo_paths:
                    continue                    # 안 바뀐 문서의 의미 청킹은 문장마다 임베딩이 필요해서 다시 하지 않는다
                cs += chunking.make(p, metas[path], s, embed=emb)
            chunks[path] = cs
        lap("chunk")

        # ---------------------------------------------------- 그래프 추출 (모든 문서에서 다시: 문서끼리 잇는 규칙 때문에)
        resolver, people, _ = build_resolver(gw, list(metas.values()))
        ctx = Context(resolver, {m.doc_id for m in metas.values()}, people, {m.doc_id: m.title for m in metas.values()})
        doc_x = {path: extract_doc(p, metas[path], ctx) for path, p in parsed.items()}
        gw_x = extract_groupware(gw["users"], gw["events"], gw["approvals"]) if gw else {}
        cross_x = extract_cross([(parsed[p], metas[p], doc_x[p]) for p in parsed], gw_x)
        llm_x: dict[str, Extraction] = {}
        if cfg.llm is not None:
            from etl.llm_extract import catalog_from
            cfg.llm.catalog = catalog_from(list(doc_x.values()) + list(gw_x.values()))
            for path in (list(parsed) if cfg.llm_all else [f.path for f in todo if f.path in parsed]):
                try:
                    llm_x[path] = cfg.llm.extract(parsed[path], metas[path], ctx, doc_x[path])
                except Exception as e:
                    store.event(run_id, "kg", f"LLM 추출 실패: {e}", path=path, level="warn")
        lap("kg_extract")

        # ---------------------------------------------------- 적재: 지워진 파일
        for path in gone:
            doc_id = store.delete_document(path)
            if doc_id:
                kg.retract_source(doc_id)
            store.set_file_state(path, states[path]["sha256"], doc_id, "deleted", run_id)
            store.event(run_id, "load_pg", "파일이 사라져 문서·조각·그래프 근거를 지움", path=path, data={"doc_id": doc_id})
        gone_ids = [states[p]["doc_id"] for p in gone if states[p]["doc_id"]]

        # ---------------------------------------------------- 적재: Postgres 문서·조각
        loaded = [f for f in todo if f.path in parsed]
        for f in loaded:
            store.upsert_document(parsed[f.path], metas[f.path], chunks[f.path], run_id)
        lap("load_pg")

        # ---------------------------------------------------- 임베딩 (없는 것만)
        n_emb = 0
        for s in cfg.strategies:
            missing = store.missing_embeddings(emb.name, s)
            for i in range(0, len(missing), 64):
                part = missing[i:i + 64]
                vecs = emb([m["text"] for m in part])
                store.put_embeddings(emb.name, [(m["text_sha"], v) for m, v in zip(part, vecs)])
                n_emb += len(part)
        rep.docs["new_embeddings"] = n_emb
        lap("embed")

        # ---------------------------------------------------- 적재: 그래프
        changed_ids = [metas[f.path].doc_id for f in loaded]
        for did in changed_ids:
            kg.retract_source(did, "rule%")
            kg.retract_source(did, "llm%")
        kg.retract_extractor("rule:cross")
        for src in gw_x:
            kg.retract_source(src)

        batches: list[tuple[str, Extraction, list]] = []
        for src, x in gw_x.items():
            batches.append((src, x, []))
        for f in loaded:
            batches.append((metas[f.path].doc_id, doc_x[f.path], chunks[f.path]))
            if f.path in llm_x:
                batches.append((metas[f.path].doc_id, llm_x[f.path], chunks[f.path]))
        loaded_paths = {f.path for f in loaded}
        for path, x in llm_x.items():                     # llm_all: 안 바뀐 문서의 LLM 추출도 갈아 끼운다
            if path not in loaded_paths:
                kg.retract_source(metas[path].doc_id, "llm%")
                batches.append((metas[path].doc_id, x, chunks[path]))
        by_doc = {metas[p].doc_id: chunks[p] for p in parsed}
        for doc_id, x in cross_x.items():
            for e in x.edges:
                e["extractor"] = "rule:cross"
            batches.append((doc_id, x, by_doc.get(doc_id, [])))

        existing = {r["id"] for r in kg.all("SELECT id FROM entity")}
        for src, x, cs in batches:                        # 엔티티 먼저 (엣지가 다른 원천의 엔티티를 가리킬 수 있다)
            for eid, e in x.entities.items():
                try:
                    kg.upsert_entity(eid, e["class"], e["label"], e["attrs"], source=src,
                                     extractor="rule" if not src.startswith("gw:") else "groupware",
                                     run_id=run_id, quote=e["quote"], aliases=e["aliases"],
                                     chunk_id=_chunk_for(e["quote"] or "", cs) if cs else None)
                    existing.add(eid)
                except (KGError, ValueError) as err:
                    rep.rejected.append({"source": src, "entity": eid, "error": str(err)})
        for src, x, cs in batches:
            for e in x.edges:
                if e["src"] not in existing or e["dst"] not in existing:
                    missing_end = e["src"] if e["src"] not in existing else e["dst"]
                    rep.rejected.append({"source": src, "edge": f"{e['src']} {e['prop']} {e['dst']}",
                                         "error": f"엔티티 없음: {missing_end}"})
                    continue
                try:
                    kg.upsert_edge(e["src"], e["prop"], e["dst"], e["attrs"], source=src, extractor=e["extractor"],
                                   run_id=run_id, quote=e["quote"],
                                   confidence=e.get("confidence", 1.0),
                                   chunk_id=_chunk_for(e["quote"], cs) if cs else None)
                except KGError as err:
                    rep.rejected.append({"source": src, "edge": f"{e['src']} {e['prop']} {e['dst']}", "error": str(err)})
        for r in rep.rejected:
            store.event(run_id, "kg", "그래프가 거부함", path=r["source"], level="warn", data=r)
        lap("load_kg")

        # ---------------------------------------------------- 새 판이 생긴 문서는 폐지로
        old = {r["dst"][4:] for r in kg.all("SELECT dst FROM edge WHERE prop='supersedes'")}
        all_ids = [m.doc_id for m in metas.values()]
        for m in metas.values():
            want = "폐지" if m.doc_id in old else "유효"
            if m.status != want:
                m.status = want
        store.set_status([i for i in all_ids if i in old], "폐지")
        store.set_status([i for i in all_ids if i not in old], "유효")
        for did in all_ids:
            ent = kg.entity(f"doc:{did}")
            want = "폐지" if did in old else "유효"
            if ent and ent["attrs"].get("status") != want:
                kg.conn.execute("UPDATE entity SET attrs = attrs || jsonb_build_object('status', %s::text) WHERE id=%s",
                                (want, f"doc:{did}"))
        lap("status")

        # ---------------------------------------------------- Qdrant
        if cfg.qdrant:
            from etl.load_qdrant import QdrantSink
            q = QdrantSink.connect(cfg.qdrant)
            try:
                for s in cfg.strategies:
                    ids = changed_ids + gone_ids
                    q.delete_docs(s, ids)
                    total = store.conn.execute("SELECT count(*) n FROM chunks WHERE strategy=%s", (s,)).fetchone()["n"]
                    # Qdrant가 비었거나 개수가 어긋나면(처음 붙였을 때, 다른 곳에서 지웠을 때) 전부 다시 넣는다
                    resync = q.count(s) != total - sum(len([c for c in chunks.get(f.path, []) if c.strategy == s])
                                                       for f in loaded)
                    rows = store.chunks(s, None if resync else changed_ids)
                    vecs = store.embeddings_for(emb.name, [r["text_sha"] for r in rows])
                    n = q.upsert(s, rows, vecs)
                    q.set_status(s, [i for i in all_ids if i in old], "폐지")
                    q.set_status(s, [i for i in all_ids if i not in old], "유효")
                    rep.qdrant[s] = {"upserted": n, "count": q.count(s), "resync": resync}
            finally:
                if cfg.qdrant != ":memory:":
                    q.c.close()                           # 로컬 폴더 모드는 한 프로세스만 열 수 있다
                else:
                    cfg._qdrant_sink = q
        lap("load_qdrant")

        # ---------------------------------------------------- 파일 상태
        for f in loaded:
            store.set_file_state(f.path, f.sha256, metas[f.path].doc_id, "ok", run_id)
        for f in same:
            if f.path in metas:
                store.set_file_state(f.path, f.sha256, metas[f.path].doc_id, "ok", run_id)

        # ---------------------------------------------------- 품질 검사
        rep.docs.update(store.stats())
        rep.kg = {k: v for k, v in kg.stats().items()}
        rep.dq = checks(store, kg, cfg, rep, parsed, emb.name)
        for p in parsed.values():
            for w in p.warnings:
                rep.warnings.append(f"{p.file.path}: {w}")
        lap("dq")
        status = "ok" if rep.files["failed"] == 0 and all(c["ok"] or c.get("level") == "warn" for c in rep.dq) else "partial"
        store.end_run(run_id, status, rep.to_dict())
        return rep
    except Exception as e:
        store.end_run(run_id, "failed", rep.to_dict(), error=f"{type(e).__name__}: {e}")
        raise
    finally:
        store.close()
        kg.close()
