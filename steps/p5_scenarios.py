r"""5편 (5) 실습: 사내 문서 MCP 서버를 붙인 업무 비서에게 실제 모델로 물어보고 기록을 남긴다.

    $env:PYTHONIOENCODING="utf-8"
    .\.venv\Scripts\python.exe steps\p5_scenarios.py --list
    .\.venv\Scripts\python.exe steps\p5_scenarios.py a1_log_before a1_log
    .\.venv\Scripts\python.exe steps\p5_scenarios.py --all

먼저 띄워 둘 것: PostgreSQL·Qdrant(docker), Ollama, 그룹웨어(8100), 비서(8200), 그룹웨어 MCP(8301), 사내 문서 MCP(8302)
    .\.venv\Scripts\python.exe -m chat_ui.mcp_servers.docs
결과: blog/logs/p5_ask_<id>_<시각>.json (이벤트 전부 + 요약), 끝에 표 한 장(p5_ask_summary_<시각>.md).
4편의 steps/p4_scenarios.py와 같은 방식이다(비서 API에 질문을 보내고 이벤트를 받아 적는다).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from common import config  # noqa: E402
from steps import p4_scenarios as p4  # noqa: E402

SCENARIOS = Path(__file__).with_suffix(".yaml")


def load() -> list[dict]:
    return yaml.safe_load(SCENARIOS.read_text(encoding="utf-8"))["scenarios"]


def citations_of(v: dict) -> dict:
    ev = next((e for e in reversed(v["events"]) if e.get("type") == "state" and e.get("node") == "citations"), None)
    st = (ev or {}).get("state") or {}
    return {"cited": st.get("답에 적힌 근거", []), "unknown": st.get("도구 결과에 없는 번호", [])}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("ids", nargs="*")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    scs = load()
    if a.list:
        for s in scs:
            print(f"{s['id']:<14} stage {s['stage']:<3} {s['question']}")
        return
    pick = [s for s in scs if a.all or s["id"] in a.ids]
    if not pick:
        sys.exit("돌릴 시나리오를 고르세요 (--list로 목록)")
    p4.check_servers()
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    rows = []
    for sc in pick:
        print(f"\n▶ {sc['id']} (stage {sc['stage']}) {sc['question']}")
        v = p4.run(sc)
        sm = p4.summarize(v)
        cites = citations_of(v)
        answer = sm["answer"] or ""
        for x in sm["llm"]:
            print(f"   LLM#{x['n']} 입력 {x['prompt_tokens']} → 출력 {x['output_tokens']}토큰 · {x['ms']}ms")
        for c in sm["calls"]:
            print(f"   ↩ {c['name']} {json.dumps(c['args'], ensure_ascii=False)[:110]}")
        print(f"   답: {answer[:400]}")
        print(f"   근거 번호: {cites['cited'] or '없음'}" + (f"  · 도구 결과에 없는 번호: {cites['unknown']}" if cites["unknown"] else ""))
        has = {w: (w in answer) for w in sc.get("expect") or []}
        if has:
            print("   들어 있어야 하는 말: " + ", ".join(f"{w} {'있음' if ok else '없음'}" for w, ok in has.items()))
        out = config.LOG_DIR / f"p5_ask_{sc['id']}_{datetime.now():%Y%m%d_%H%M%S}.json"
        out.write_text(json.dumps({"scenario": sc, "summary": sm, "citations": cites, "expect": has, "job": v},
                                  ensure_ascii=False, indent=2), encoding="utf-8")
        rows.append({"id": sc["id"], "stage": sc["stage"], "q": sc["question"], "tools": sm["tools"],
                     "calls": [c["name"] for c in sm["calls"]], "llm_calls": len(sm["llm"]),
                     "prompt_tokens": sm["llm"][0]["prompt_tokens"] if sm["llm"] else None, "seconds": sm["seconds"],
                     "cited": cites["cited"], "unknown": cites["unknown"], "expect": has, "answer": answer, "log": out.name})
    stamp = time.strftime("%Y%m%d_%H%M%S")
    L = ["# 5편 비서 시나리오", "", "| id | 상태 | 부른 도구 | 근거 번호 | 없는 번호 | 들어 있어야 하는 말 | 초 |", "| --- | --- | --- | --- | --- | --- | --- |"]
    for r in rows:
        exp = ", ".join(f"{w}{'✔' if ok else '✘'}" for w, ok in r["expect"].items()) or "-"
        L.append(f"| {r['id']} | {r['stage']} | {' → '.join(r['calls']) or '(도구 없음)'} | {', '.join(r['cited']) or '-'} | "
                 f"{', '.join(r['unknown']) or '-'} | {exp} | {r['seconds']} |")
    L.append("")
    for r in rows:
        L += [f"## {r['id']} — {r['q']}", "", r["answer"], ""]
    text = "\n".join(L) + "\n"
    (config.LOG_DIR / f"p5_ask_summary_{stamp}.md").write_text(text, encoding="utf-8")
    (config.LOG_DIR / f"p5_ask_summary_{stamp}.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\n" + text.split("\n## ")[0])
    print(f"남김: p5_ask_summary_{stamp}.md")


if __name__ == "__main__":
    main()
