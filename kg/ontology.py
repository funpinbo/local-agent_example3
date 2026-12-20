"""온톨로지 읽기·검사·내보내기.

    from kg.ontology import load
    onto = load()                      # kg/ontology.yaml
    onto.is_a("IncidentReport", "Document")    # True
    onto.check_edge("doc:INC-1008", "IncidentReport", "reportsOn", "Incident")   # 어기면 ValueError

파이썬 쪽 검사는 DB에 넣기 전에 걸러 내는 용도이고, DB에도 같은 규칙이 트리거로 있다(infra/db/migrations/kg).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

import yaml

PATH = Path(__file__).with_name("ontology.yaml")


@dataclass
class Klass:
    name: str
    parent: str | None
    label: str
    prefix: str | None
    attrs: dict


@dataclass
class Prop:
    name: str
    label: str
    domain: list[str]
    range: list[str]
    parent: str | None = None
    functional: bool = False
    inverse_functional: bool = False
    acyclic: bool = False
    transitive: bool = False
    symmetric: bool = False
    min: int = 0
    inverse: str | None = None
    edge_attrs: dict = field(default_factory=dict)


class Ontology:
    def __init__(self, raw: dict, sha: str):
        self.raw, self.sha = raw, sha
        self.name, self.version = raw["name"], str(raw["version"])
        self.ns, self.data_ns = raw["namespace"], raw["data_namespace"]
        self.classes: dict[str, Klass] = {
            n: Klass(n, c.get("parent"), c.get("label", n), c.get("prefix"), c.get("attrs") or {})
            for n, c in raw["classes"].items()}
        self.props: dict[str, Prop] = {n: Prop(name=n, **p) for n, p in raw["properties"].items()}
        self._validate()

    # ------------------------------------------------------------ 구조 검사 (파일을 고쳤을 때 바로 알 수 있게)
    def _validate(self) -> None:
        errs = []
        for c in self.classes.values():
            if c.parent and c.parent not in self.classes:
                errs.append(f"클래스 {c.name}: 상위 클래스 {c.parent}가 없음")
            for a, spec in c.attrs.items():
                if spec.get("type") not in self.raw["datatypes"]:
                    errs.append(f"클래스 {c.name}.{a}: 모르는 자료형 {spec.get('type')}")
        prefixes = [c.prefix for c in self.classes.values() if c.prefix]
        if len(prefixes) != len(set(prefixes)):
            errs.append(f"접두사가 겹침: {prefixes}")
        for p in self.props.values():
            for c in p.domain + p.range:
                if c not in self.classes:
                    errs.append(f"속성 {p.name}: 클래스 {c}가 없음")
            if p.parent and p.parent not in self.props:
                errs.append(f"속성 {p.name}: 상위 속성 {p.parent}가 없음")
        # 순환하는 상속은 금지
        for c in self.classes:
            seen, cur = set(), c
            while cur:
                if cur in seen:
                    errs.append(f"클래스 상속이 순환함: {c}")
                    break
                seen.add(cur)
                cur = self.classes[cur].parent
        if errs:
            raise ValueError("온톨로지 오류:\n  " + "\n  ".join(errs))

    # ------------------------------------------------------------ 클래스 계층
    def ancestors(self, cls: str) -> list[str]:
        out, cur = [], cls
        while cur:
            out.append(cur)
            cur = self.classes[cur].parent
        return out

    def is_a(self, cls: str, ancestor: str) -> bool:
        return cls in self.classes and ancestor in self.ancestors(cls)

    def descendants(self, cls: str) -> list[str]:
        return [c for c in self.classes if self.is_a(c, cls)]

    def attrs_of(self, cls: str) -> dict:
        """상위 클래스의 속성까지 합친 데이터 속성 정의."""
        out = {}
        for c in reversed(self.ancestors(cls)):
            out.update(self.classes[c].attrs)
        return out

    @cached_property
    def prefix_class(self) -> dict[str, str]:
        return {c.prefix: c.name for c in self.classes.values() if c.prefix}

    def prop_descendants(self, prop: str) -> list[str]:
        out = [prop]
        for p in self.props.values():
            if p.parent == prop:
                out += self.prop_descendants(p.name)
        return out

    # ------------------------------------------------------------ 검사
    def check_entity(self, ent_id: str, cls: str, attrs: dict) -> None:
        if cls not in self.classes:
            raise ValueError(f"{ent_id}: 모르는 클래스 {cls}")
        prefix = ent_id.split(":", 1)[0]
        want = next((c for c in self.ancestors(cls) if self.classes[c].prefix), None)
        if want and self.classes[want].prefix != prefix:
            raise ValueError(f"{ent_id}: {cls}의 id 접두사는 {self.classes[want].prefix}:")
        for a, spec in self.attrs_of(cls).items():
            v = attrs.get(a)
            if v is None:
                if spec.get("required"):
                    raise ValueError(f"{ent_id}: 필수 속성 {a}가 없음")
                continue
            if spec.get("enum") and v not in spec["enum"]:
                raise ValueError(f"{ent_id}.{a}={v!r}: 허용 값 {spec['enum']}")
            if spec["type"] == "int" and not isinstance(v, int):
                raise ValueError(f"{ent_id}.{a}={v!r}: 정수여야 함")
        unknown = set(attrs) - set(self.attrs_of(cls))
        if unknown:
            raise ValueError(f"{ent_id}: 온톨로지에 없는 속성 {sorted(unknown)}")

    def check_edge(self, src: str, src_cls: str, prop: str, dst_cls: str) -> None:
        if prop not in self.props:
            raise ValueError(f"모르는 관계 {prop}")
        p = self.props[prop]
        if not any(self.is_a(src_cls, d) for d in p.domain):
            raise ValueError(f"{src} {prop}: 주어 {src_cls}는 도메인 {p.domain}이 아님")
        if not any(self.is_a(dst_cls, r) for r in p.range):
            raise ValueError(f"{src} {prop}: 목적어 {dst_cls}는 레인지 {p.range}가 아님")

    def class_of_id(self, ent_id: str) -> str | None:
        return self.prefix_class.get(ent_id.split(":", 1)[0])

    # ------------------------------------------------------------ LLM 추출기용 스키마
    def relation_schema(self, props: list[str] | None = None) -> dict:
        names = props or list(self.props)
        return {
            "type": "object",
            "properties": {"triples": {"type": "array", "items": {
                "type": "object",
                "properties": {"subject": {"type": "string"}, "relation": {"type": "string", "enum": names},
                               "object": {"type": "string"}, "evidence": {"type": "string"}},
                "required": ["subject", "relation", "object", "evidence"]}}},
            "required": ["triples"]}

    def describe(self, props: list[str] | None = None) -> str:
        """프롬프트에 넣는 짧은 설명: 관계 이름, 뜻, 도메인 → 레인지."""
        lines = []
        for n in props or self.props:
            p = self.props[n]
            lines.append(f"- {n} ({p.label}): {'|'.join(p.domain)} → {'|'.join(p.range)}")
        return "\n".join(lines)


def load(path: Path | str = PATH) -> Ontology:
    data = Path(path).read_bytes()
    return Ontology(yaml.safe_load(data), hashlib.sha256(data).hexdigest()[:12])


def to_json(onto: Ontology) -> str:
    return json.dumps(onto.raw, ensure_ascii=False, indent=1)
