"""정답 그래프(kg/gold.yaml) 읽기. 온톨로지 검사를 통과해야 한다(정답이 온톨로지를 어기면 둘 중 하나가 틀린 것).

    from kg.gold import load_gold
    g = load_gold()
    g.entities["doc:POL-SEC"]          # ("Policy", "정보보안 규정", {...})
    g.triples                          # {(src, prop, dst), ...}
    g.implicit                         # 글에 직접 적혀 있지 않은 관계
    g.into(kg)                         # Postgres kg 스키마에 넣기 (테스트·질의 확인용)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from kg.ontology import Ontology, load

ROOT = Path(__file__).resolve().parents[1]
GOLD = Path(__file__).with_name("gold.yaml")
MANIFEST = ROOT / "corpus" / "manifest.yaml"
PEOPLE = {"이재휘": "person:jaehwi", "박지영": "person:jiyoung", "이서준": "person:seojun", "최하은": "person:haeun",
          "한동호": "person:dongho", "윤소라": "person:sora", "오태양": "person:taeyang"}


@dataclass
class Gold:
    entities: dict[str, tuple[str, str, dict]] = field(default_factory=dict)
    triples: set[tuple[str, str, str]] = field(default_factory=set)
    implicit: set[tuple[str, str, str]] = field(default_factory=set)
    attrs: dict[tuple[str, str, str], dict] = field(default_factory=dict)
    source: dict[tuple[str, str, str], set[str]] = field(default_factory=dict)

    def add(self, s, p, o, src, *, implicit=False, attrs=None):
        t = (s, p, o)
        self.triples.add(t)
        if implicit:
            self.implicit.add(t)
        if attrs:
            self.attrs[t] = attrs
        self.source.setdefault(t, set()).add(src)

    @property
    def explicit(self) -> set:
        return self.triples - self.implicit

    def into(self, kg) -> None:
        for eid, (cls, label, attrs) in self.entities.items():
            kg.upsert_entity(eid, cls, label, attrs, source="gold", extractor="gold")
        for t in sorted(self.triples):
            for src in sorted(self.source[t]):
                kg.upsert_edge(*t, self.attrs.get(t), source=src, extractor="gold")


def _val(v: str):
    v = v.strip()
    return int(v) if re.fullmatch(r"-?\d+", v) else v


def load_gold(path: Path = GOLD, manifest: Path = MANIFEST, onto: Ontology | None = None) -> Gold:
    onto = onto or load()
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    g = Gold()
    for eid, spec in raw["entities"].items():
        cls, label, *rest = spec
        g.entities[eid] = (cls, label, rest[0] if rest else {})

    # 문서: manifest가 정답 메타데이터
    docs = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    for d in docs:
        did = f"doc:{d['id']}"
        attrs = {"doc_id": d["id"], "title": d["title"], "date": str(d["date"]), "format": d["format"],
                 "status": "폐지" if d.get("status") == "폐지" else "유효"}
        if d.get("version"):
            attrs["version"] = str(d["version"])
        g.entities[did] = (raw["doc_class"][d["type"]], d["title"], attrs)
        owner = PEOPLE.get(d["owner"]) or f"team:{d['owner']}"
        g.add(did, "authoredBy", owner, d["id"])
        g.add(did, "ownedBy", f"team:{d['team']}", d["id"])

    for pol, n in raw["clauses"].items():
        for i in range(1, n + 1):
            cid = f"clause:{pol}/{i}"
            g.entities[cid] = ("Clause", f"{pol} 제{i}조", {"number": i})
            g.add(f"doc:{pol}", "hasClause", cid, pol)

    for mdoc, meeting in raw["minutes"].items():
        g.add(f"doc:{mdoc}", "records", meeting, mdoc)
    for mdoc, n in raw["decisions"].items():
        for i in range(1, n + 1):
            did = f"decision:{mdoc}#{i}"
            g.entities[did] = ("Decision", f"{mdoc} 결정 {i}", {"text": f"{mdoc} 결정 {i}"})
            g.add(did, "decidedIn", raw["minutes"][mdoc], mdoc)
    for doc, n in raw["actions"].items():
        for i in range(1, n + 1):
            aid = f"action:{doc}#{i}"
            g.entities[aid] = ("ActionItem", f"{doc} 할 일 {i}", {"text": f"{doc} 할 일 {i}"})

    for src, lines in raw["edges"].items():
        for line in lines:
            implicit = line.startswith("~ ")
            body, _, attr_s = line.removeprefix("~ ").partition("|")
            s, p, o = body.split()
            attrs = {k.strip(): _val(v) for k, v in (kv.split("=") for kv in attr_s.split(","))} if attr_s.strip() else None
            g.add(s, p, o, src, implicit=implicit, attrs=attrs)

    # 온톨로지 검사
    errs = []
    for eid, (cls, label, attrs) in g.entities.items():
        try:
            onto.check_entity(eid, cls, attrs)
        except ValueError as e:
            errs.append(str(e))
    for s, p, o in g.triples:
        if s not in g.entities or o not in g.entities:
            errs.append(f"엔티티 목록에 없음: {s if s not in g.entities else o} ({s} {p} {o})")
            continue
        try:
            onto.check_edge(s, g.entities[s][0], p, g.entities[o][0])
        except ValueError as e:
            errs.append(str(e))
    if errs:
        raise ValueError("정답 그래프 오류:\n  " + "\n  ".join(sorted(set(errs))))
    return g


if __name__ == "__main__":
    g = load_gold()
    from collections import Counter
    print(f"엔티티 {len(g.entities)} · 엣지 {len(g.triples)} (글에 없는 관계 {len(g.implicit)})")
    print(Counter(p for _, p, _ in g.triples).most_common())
