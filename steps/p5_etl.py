"""5편 실습: 이 PC에서 실제 모델로 ETL을 돌리고, 글에 쓸 결과를 blog/logs에 남긴다. 한 줄이면 된다.

    $env:PYTHONIOENCODING="utf-8"
    .\\.venv\\Scripts\\python.exe steps\\p5_etl.py              # 준비 + 적재 + 평가 (처음이면 스키마를 새로 만든다)
    .\\.venv\\Scripts\\python.exe steps\\p5_etl.py --llm        # + KANANA 관계 추출 (규칙이 못 잇는 관계)
    .\\.venv\\Scripts\\python.exe steps\\p5_etl.py --no-reset   # 증분: 바뀐 파일만
    .\\.venv\\Scripts\\python.exe steps\\p5_etl.py --brief      # 화면에는 요약과 품질 검사까지만

준비(스스로 함): 빠진 패키지 설치(requirements.txt), Qdrant 컨테이너 기동, Ollama에 bge-m3 받기,
그룹웨어 서버가 꺼져 있으면 이 프로세스 안에서 잠깐 띄움(그룹웨어 API로만 읽는 경계는 같다).
OCR은 PaddleOCR → Tesseract 순으로 있는 것을 쓰고, 둘 다 없으면 스캔본 3개는 글 없이 적재하고 알려 준다.

남기는 것: blog/logs/p5_etl_<시각>.json (실행 보고서·메타데이터 정확도·그래프 평가·그래프 질문·검색 평가·LLM 프롬프트와 거절 이유)
           blog/logs/p5_etl_<시각>.md   (글에 옮길 요약 표)
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

NEED = {"pymupdf": "pymupdf", "qdrant_client": "qdrant-client", "rdflib": "rdflib", "pyshacl": "pyshacl",
        "numpy": "numpy", "openpyxl": "openpyxl", "docx": "python-docx", "psycopg": "psycopg[binary]"}


def say(*a):
    print("[p5]", *a, flush=True)


# ---------------------------------------------------------------- 준비
def ensure_packages() -> None:
    missing = [pkg for mod, pkg in NEED.items() if importlib.util.find_spec(mod) is None]
    if missing:
        say("패키지 설치:", missing)
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "-r", str(ROOT / "requirements.txt")])


def ensure_qdrant(url: str) -> bool:
    import httpx
    try:
        httpx.get(url + "/readyz", timeout=2)
        return True
    except Exception:
        pass
    say("Qdrant 기동: docker compose up -d qdrant")
    try:
        subprocess.run(["docker", "compose", "-f", str(ROOT / "infra" / "docker-compose.yml"), "up", "-d", "qdrant"],
                       check=True, capture_output=True, timeout=300)
    except Exception as e:
        say("Qdrant를 띄우지 못함 (Qdrant 비교는 건너뜀):", e)
        return False
    for _ in range(60):
        try:
            httpx.get(url + "/readyz", timeout=2)
            return True
        except Exception:
            time.sleep(1)
    return False


def ensure_embed_model(name: str) -> None:
    import httpx
    from common import config
    tags = httpx.get(f"{config.OLLAMA_BASE_URL}/api/tags", timeout=10).json().get("models", [])
    if any(m["name"].split(":")[0] == name.split(":")[0] for m in tags):
        return
    say(f"Ollama에 {name} 받는 중 (처음 한 번, 약 1.2GB)")
    with httpx.stream("POST", f"{config.OLLAMA_BASE_URL}/api/pull", json={"model": name}, timeout=None) as r:
        last = ""
        for line in r.iter_lines():
            st = json.loads(line).get("status", "")
            if st != last:
                say("  ", st)
                last = st


def pick_ocr(want: str):
    from etl import ocr
    order = [want] if want != "auto" else ["paddle", "tesseract"]
    for name in order:
        try:
            eng = ocr.get(name)
            if hasattr(eng, "available") and not eng.available():
                raise RuntimeError("실행 파일 없음")
            if not getattr(eng, "markdown", False):        # 빈 그림 한 장으로 실제로 도는지 확인
                import io
                from PIL import Image
                buf = io.BytesIO()
                Image.new("L", (200, 60), 255).save(buf, "PNG")
                eng(buf.getvalue())
            return name
        except Exception as e:
            say(f"OCR {name} 못 씀: {e}")
    return None


def groupware_data():
    """그룹웨어 API에서 읽는다. 서버가 꺼져 있으면 이 프로세스 안에 잠깐 띄운다(스키마는 4편의 groupware)."""
    import httpx
    from etl.sources import GROUPWARE_URL, fetch_groupware
    try:
        httpx.get(GROUPWARE_URL + "/api/users", timeout=2).raise_for_status()
        return fetch_groupware(GROUPWARE_URL), GROUPWARE_URL
    except Exception:
        pass
    import uvicorn
    from infra.groupware import db as gw_db
    from infra.groupware.app import create_app
    from infra.groupware.seed import seed
    try:
        gw_db.Store(max_size=1).all("SELECT 1 FROM users LIMIT 1")
    except Exception:
        say("그룹웨어 스키마가 비어 있어 샘플 데이터를 넣음 (infra/groupware/seed.py)")
        seed()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(notify_async=False), host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    url = f"http://127.0.0.1:{port}"
    say("그룹웨어 서버가 꺼져 있어 잠깐 띄움:", url)
    data = fetch_groupware(url)
    server.should_exit = True
    return data, url


# ---------------------------------------------------------------- 실행
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-reset", action="store_true", help="스키마를 지우지 않고 증분 적재")
    ap.add_argument("--llm", action="store_true", help="KANANA로 관계 추출(규칙이 못 잇는 관계)")
    ap.add_argument("--ocr", default="auto", help="auto | paddle | tesseract | vlm | none")
    ap.add_argument("--embedder", default="ollama", help="ollama(bge-m3) | fake")
    ap.add_argument("--strategies", default="structure,fixed,semantic")
    ap.add_argument("--qdrant", default=os.getenv("QDRANT_URL", "http://127.0.0.1:6333"))
    ap.add_argument("--no-register", action="store_true", help="문서 대장 없이 (파일만으로 메타데이터)")
    ap.add_argument("--brief", action="store_true", help="화면에는 실행 요약과 품질 검사까지만 (전체는 blog/logs의 md)")
    a = ap.parse_args()

    # PaddleOCR(paddlex)가 루트 로거를 INFO로 켜면 httpx가 요청마다 한 줄씩 찍어 화면을 덮는다
    import logging
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)

    ensure_packages()
    from etl import embed
    from etl.llm_extract import LLMExtractor
    from etl.pipeline import Config, run
    from kg.evaluate import ask, compare
    from kg.gold import load_gold

    if a.embedder == "ollama":
        ensure_embed_model(os.getenv("EMBED_MODEL", "bge-m3"))
    qdrant = a.qdrant if ensure_qdrant(a.qdrant) else None
    ocr_name = None if a.ocr == "none" else pick_ocr(a.ocr)
    gw, gw_url = groupware_data()
    llm = LLMExtractor() if a.llm else None
    cfg = Config(root=ROOT / "corpus", register=None if a.no_register else ROOT / "corpus" / "manifest.yaml",
                 strategies=tuple(a.strategies.split(",")), embedder=a.embedder, ocr=ocr_name, qdrant=qdrant,
                 groupware=gw, llm=llm, reset=not a.no_reset, label="p5_etl")
    say(f"적재 시작: OCR={ocr_name}, 임베딩={a.embedder}, Qdrant={qdrant}, LLM={'kanana' if llm else '없음'}")
    t = time.time()
    rep = run(cfg)
    say(f"적재 끝 {time.time() - t:.1f}초: 파일 {rep.files}, 조각 {rep.docs.get('chunks_by_strategy')}")

    from kg.store import KG
    kg = KG()
    gold = load_gold()
    graph = compare(gold, kg.triples())
    rule_only = compare(gold, {(r["src"], r["prop"], r["dst"]) for r in kg.all(
        "SELECT DISTINCT e.src, e.prop, e.dst FROM edge e JOIN evidence v ON v.edge_id=e.id"
        " WHERE v.extractor NOT LIKE 'llm%%'")})
    questions = ask(kg)

    from etl.load_pg import DocsStore
    from etl.load_qdrant import QdrantSink
    from rag.evaluate import evaluate
    from rag.search import Searcher
    emb = embed.get(a.embedder)
    search = {}
    for s in cfg.strategies:
        methods = ["bm25", "fts", "pgvector", "hybrid", "graph"] + (["qdrant"] if qdrant else [])
        sr = Searcher(DocsStore(), emb, s, qdrant=QdrantSink.connect(qdrant) if qdrant else None, kg=kg)
        t0 = time.time()
        search[s] = evaluate(sr, methods, 5)
        search[s]["_sec"] = round(time.time() - t0, 1)

    stamp = time.strftime("%Y%m%d_%H%M%S")
    logs = ROOT / "blog" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    out = {"run": rep.to_dict(), "graph": graph, "graph_rule_only": rule_only, "questions": questions, "search": search,
           "llm": {"prompts": llm.prompts, "rejected": llm.rejected} if llm else None,
           "env": {"ocr": ocr_name, "embedder": emb.name, "qdrant": qdrant, "groupware": gw_url}}
    jpath = logs / f"p5_etl_{stamp}.json"
    jpath.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    mpath = logs / f"p5_etl_{stamp}.md"
    mpath.write_text(summary(out), encoding="utf-8")
    say("남김:", jpath.name, mpath.name)
    text = summary(out)
    if a.brief:
        text = text.split("\n## 메타데이터")[0].rstrip() + f"\n\n(메타데이터·그래프·검색 평가는 blog/logs/{mpath.name})\n"
    print(text)


def summary(o: dict) -> str:
    r, g = o["run"], o["graph"]
    lines = [f"# 5편 ETL 실행 {r['run_id']}", "",
             f"- 환경: OCR {o['env']['ocr']}, 임베딩 {o['env']['embedder']}, Qdrant {o['env']['qdrant']}",
             f"- 파일: {r['files']}", f"- 단계별 시간(초): {r['timings']}", f"- 조각: {r['docs'].get('chunks_by_strategy')}",
             "", "## 품질 검사", "", "| 검사 | 결과 | 내용 |", "| --- | --- | --- |"]
    lines += [f"| {c['name']} | {'통과' if c['ok'] else c['level']} | {c['detail'][:120]} |" for c in r["dq"]]
    lines += ["", "## 메타데이터: 파일만으로 뽑은 값 (문서 대장과 비교)", "", "| 칸 | 맞음 | 틀림 | 못 뽑음 |", "| --- | --- | --- | --- |"]
    lines += [f"| {k} | {v['ok']} | {v['wrong']} | {v['missing']} |" for k, v in (r.get("meta_eval") or {}).items()]
    lines += ["", "## 그래프 (정답 그래프와 비교)", "",
              f"- 전체: 정밀도 {g['precision']}, 재현율 {g['recall']} (규칙만: 정밀도 {o['graph_rule_only']['precision']}, "
              f"재현율 {o['graph_rule_only']['recall']})", "", "| 출처 | 정답 | 찾음 | 재현율 |", "| --- | --- | --- | --- |"]
    lines += [f"| {k} | {v['gold']} | {v['tp']} | {v['recall']} |" for k, v in g["by_origin"].items()]
    lines += ["", "## 그래프 질문", "", "| id | 질문 | 결과 |", "| --- | --- | --- |"]
    lines += [f"| {q['id']} | {q['q']} | {'맞음' if q['ok'] else '틀림 ' + str(q['got'])[:60]} |" for q in o["questions"]]
    lines += ["", "## 검색 (recall@5 / hit@5 / MRR)", ""]
    for s, res in o["search"].items():
        lines += [f"### 청킹 {s} ({res.get('_sec')}초)", "", "| 방식 | recall | hit | mrr | 놓친 질문 |", "| --- | --- | --- | --- | --- |"]
        lines += [f"| {m} | {x['recall']} | {x['hit']} | {x['mrr']} | {', '.join(x['missed'][:10])} |"
                  for m, x in res.items() if not m.startswith("_")]
        lines.append("")
    if o["llm"]:
        from collections import Counter
        lines += ["## LLM 추출이 버린 것 (이유별)", ""] + \
                 [f"- {k}: {v}" for k, v in Counter(x["why"].split(" ")[0] for x in o["llm"]["rejected"]).most_common()]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    main()
