"""kg 스키마 읽기·쓰기 (Postgres).

    from kg.store import KG
    kg = KG(dsn, schema="kg")
    kg.migrate()                       # 마이그레이션 + 온톨로지 표 동기화
    kg.upsert_entity("person:jaehwi", "Person", "이재휘", {"name": "이재휘", "title": "선임"}, source="gw:users")
    kg.upsert_edge("person:jaehwi", "memberOf", "team:AI플랫폼팀", source="gw:users", extractor="groupware")
    kg.follow("doc:OPS-03", "supersededBy")
    kg.violations()

규칙 검사는 DB 트리거가 한다. 여기서는 연결, 근거(evidence) 관리, 증분 적재(문서 하나의 근거만 걷어 내기), 질의 함수를 감싼다.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from kg.ontology import Ontology, load

DSN = os.getenv("KG_DSN", os.getenv("ASSISTANT_DSN", "postgresql://assistant:assistant@127.0.0.1:15432/office"))
SCHEMA = os.getenv("KG_SCHEMA", "kg")
MIGRATIONS = Path(__file__).resolve().parents[1] / "infra" / "db" / "migrations" / "kg"


class KGError(RuntimeError):
    """트리거가 막은 쓰기 (도메인·레인지·함수성·순환)."""


class KG:
    def __init__(self, dsn: str = DSN, schema: str = SCHEMA, onto: Ontology | None = None):
        from infra.groupware.db import check_schema
        self.dsn, self.schema = dsn, check_schema(schema)
        self.onto = onto or load()
        self._conn: psycopg.Connection | None = None

    # ------------------------------------------------------------ 연결
    @property
    def conn(self) -> psycopg.Connection:
        if self._conn is None or self._conn.closed:
            self._conn = psycopg.connect(self.dsn, row_factory=dict_row, autocommit=True,
                                         options=f"-c search_path={self.schema},public")
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()

    @contextmanager
    def tx(self):
        with self.conn.transaction():
            yield self.conn

    def migrate(self, *, reset: bool = False) -> list[str]:
        from infra.groupware.db import migrate
        applied = migrate(self.dsn, self.schema, reset=reset, migrations=MIGRATIONS)
        self.sync_ontology()
        return applied

    def drop(self) -> None:
        from infra.groupware.db import drop_schema
        self.close()
        drop_schema(self.dsn, self.schema)

    # ------------------------------------------------------------ 온톨로지 → 표
    def sync_ontology(self) -> dict:
        """ontology.yaml을 class·property 표에 맞춘다. 이미 쓰는 클래스·관계를 지우려 하면 FK가 막는다."""
        o = self.onto
        order = sorted(o.classes.values(), key=lambda c: len(o.ancestors(c.name)))
        with self.tx() as c:
            for k in order:
                c.execute("INSERT INTO class(name,parent,label,prefix,attrs) VALUES(%s,%s,%s,%s,%s)"
                          " ON CONFLICT (name) DO UPDATE SET parent=EXCLUDED.parent, label=EXCLUDED.label,"
                          " prefix=EXCLUDED.prefix, attrs=EXCLUDED.attrs",
                          (k.name, k.parent, k.label, k.prefix, json.dumps(k.attrs, ensure_ascii=False)))
            props = sorted(o.props.values(), key=lambda p: p.parent is not None)
            for p in props:
                c.execute(
                    "INSERT INTO property(name,parent,label,domain,range,functional,inverse_functional,acyclic,"
                    "transitive,symmetrical,min_card,inverse,edge_attrs) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                    " ON CONFLICT (name) DO UPDATE SET parent=EXCLUDED.parent, label=EXCLUDED.label,"
                    " domain=EXCLUDED.domain, range=EXCLUDED.range, functional=EXCLUDED.functional,"
                    " inverse_functional=EXCLUDED.inverse_functional, acyclic=EXCLUDED.acyclic,"
                    " transitive=EXCLUDED.transitive, symmetrical=EXCLUDED.symmetrical, min_card=EXCLUDED.min_card,"
                    " inverse=EXCLUDED.inverse, edge_attrs=EXCLUDED.edge_attrs",
                    (p.name, p.parent, p.label, p.domain, p.range, p.functional, p.inverse_functional, p.acyclic,
                     p.transitive, p.symmetric, p.min, p.inverse, json.dumps(p.edge_attrs)))
            c.execute("DELETE FROM property WHERE name <> ALL(%s) AND name NOT IN (SELECT DISTINCT prop FROM edge)",
                      (list(o.props),))
            c.execute("DELETE FROM class WHERE name <> ALL(%s) AND name NOT IN (SELECT DISTINCT class FROM entity)",
                      (list(o.classes),))
            last = c.execute("SELECT sha FROM ontology ORDER BY loaded_at DESC LIMIT 1").fetchone()
            if not last or last["sha"] != o.sha:
                c.execute("INSERT INTO ontology(name,version,sha) VALUES(%s,%s,%s)", (o.name, o.version, o.sha))
        return {"classes": len(o.classes), "properties": len(o.props), "sha": o.sha}

    # ------------------------------------------------------------ 쓰기
    def upsert_entity(self, ent_id: str, cls: str, label: str, attrs: dict | None = None, *,
                      source: str, extractor: str = "manual", run_id: str | None = None,
                      chunk_id: str | None = None, quote: str | None = None, aliases: list[str] = ()) -> None:
        attrs = attrs or {}
        self.onto.check_entity(ent_id, cls, attrs)
        try:
            with self.tx() as c:
                old = c.execute("SELECT class, attrs FROM entity WHERE id=%s", (ent_id,)).fetchone()
                if old and old["class"] != cls:
                    # 더 구체적인 클래스로만 바꾼다 (Document → IncidentReport는 되고, 반대나 옆은 막는다)
                    if self.onto.is_a(cls, old["class"]):
                        pass
                    elif self.onto.is_a(old["class"], cls):
                        cls = old["class"]
                    else:
                        raise KGError(f"{ent_id}: 이미 {old['class']}인데 {cls}로 넣으려 함")
                merged = {**(old["attrs"] if old else {}), **attrs}
                c.execute("INSERT INTO entity(id,class,label,attrs,run_id) VALUES(%s,%s,%s,%s,%s)"
                          " ON CONFLICT (id) DO UPDATE SET class=EXCLUDED.class, label=EXCLUDED.label,"
                          " attrs=EXCLUDED.attrs, run_id=EXCLUDED.run_id",
                          (ent_id, cls, label, json.dumps(merged, ensure_ascii=False), run_id))
                if not c.execute("SELECT 1 FROM evidence WHERE entity_id=%s AND source=%s AND extractor=%s",
                                 (ent_id, source, extractor)).fetchone():
                    c.execute("INSERT INTO evidence(entity_id,source,chunk_id,quote,extractor,run_id)"
                              " VALUES(%s,%s,%s,%s,%s,%s)", (ent_id, source, chunk_id, quote, extractor, run_id))
                for a in {label, *aliases}:
                    self._alias(c, ent_id, a, extractor)
        except psycopg.errors.RaiseException as e:
            raise KGError(str(e).splitlines()[0]) from None

    def add_alias(self, ent_id: str, alias: str, source: str = "etl") -> None:
        with self.tx() as c:
            self._alias(c, ent_id, alias, source)

    @staticmethod
    def _alias(c, ent_id: str, alias: str, source: str) -> None:
        from etl.resolve import norm
        n = norm(alias)
        if n:
            c.execute("INSERT INTO alias(entity_id,alias,norm,source) VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                      (ent_id, alias, n, source))

    def upsert_edge(self, src: str, prop: str, dst: str, attrs: dict | None = None, *, source: str,
                    extractor: str, confidence: float = 1.0, run_id: str | None = None,
                    chunk_id: str | None = None, quote: str | None = None) -> int | None:
        """엣지를 넣거나(이미 있으면 attrs를 합치고) 근거를 붙인다. 대칭 관계의 반대 방향이면 그쪽에 근거를 붙인다."""
        try:
            with self.tx() as c:
                row = c.execute(
                    "INSERT INTO edge(src,prop,dst,attrs,confidence,extractor,run_id) VALUES(%s,%s,%s,%s,%s,%s,%s)"
                    " ON CONFLICT (src,prop,dst) DO UPDATE SET attrs = edge.attrs || EXCLUDED.attrs,"
                    " confidence = greatest(edge.confidence, EXCLUDED.confidence), run_id = EXCLUDED.run_id"
                    " RETURNING id", (src, prop, dst, json.dumps(attrs or {}, ensure_ascii=False), confidence,
                                      extractor, run_id)).fetchone()
                if row is None:      # 대칭 관계: 트리거가 건너뜀 → 반대 방향 엣지에 근거를 붙인다
                    row = c.execute("SELECT id FROM edge WHERE src=%s AND prop=%s AND dst=%s", (dst, prop, src)).fetchone()
                eid = row["id"]
                if not c.execute("SELECT 1 FROM evidence WHERE edge_id=%s AND source=%s AND extractor=%s"
                                 " AND chunk_id IS NOT DISTINCT FROM %s", (eid, source, extractor, chunk_id)).fetchone():
                    c.execute("INSERT INTO evidence(edge_id,source,chunk_id,quote,extractor,run_id) VALUES(%s,%s,%s,%s,%s,%s)",
                              (eid, source, chunk_id, quote, extractor, run_id))
                return eid
        except (psycopg.errors.RaiseException, psycopg.errors.ForeignKeyViolation) as e:
            raise KGError(str(e).splitlines()[0]) from None

    def retract_source(self, source: str, extractor: str | None = None) -> dict:
        """원천 하나(문서 id나 gw:users)에서 나온 근거를 걷어 내고, 근거가 하나도 안 남은 엣지·엔티티를 지운다.
        문서가 바뀌거나 지워졌을 때 증분 적재의 첫 단계다."""
        cond, args = ("source=%s", [source]) if extractor is None else ("source=%s AND extractor LIKE %s", [source, extractor])
        return self._retract(cond, args)

    def retract_extractor(self, extractor: str) -> dict:
        """추출기 하나(예: rule:cross, llm:%)가 넣은 근거를 모두 걷어 낸다. 문서끼리 잇는 사실은 매번 다시 계산한다."""
        return self._retract("extractor LIKE %s", [extractor])

    def _retract(self, cond: str, args: list) -> dict:
        with self.tx() as c:
            n_ev = c.execute(f"DELETE FROM evidence WHERE {cond}", args).rowcount
            n_edge = c.execute("DELETE FROM edge e WHERE NOT EXISTS (SELECT 1 FROM evidence v WHERE v.edge_id=e.id)").rowcount
            n_ent = c.execute("DELETE FROM entity x WHERE NOT EXISTS (SELECT 1 FROM evidence v WHERE v.entity_id=x.id)"
                              " AND NOT EXISTS (SELECT 1 FROM edge e WHERE e.src=x.id OR e.dst=x.id)").rowcount
        return {"evidence": n_ev, "edges": n_edge, "entities": n_ent}

    # ------------------------------------------------------------ 읽기
    def all(self, sql: str, args=None) -> list[dict]:
        return self.conn.execute(sql, args).fetchall()

    def one(self, sql: str, args=None) -> dict | None:
        return self.conn.execute(sql, args).fetchone()

    def entity(self, ent_id: str) -> dict | None:
        return self.one("SELECT * FROM entity WHERE id=%s", (ent_id,))

    def edges(self, src: str | None = None, prop: str | None = None, dst: str | None = None) -> list[dict]:
        w, a = [], []
        for col, v in (("src", src), ("prop", prop), ("dst", dst)):
            if v is not None:
                w.append(f"{col}=%s")
                a.append(v)
        return self.all("SELECT src,prop,dst,attrs,confidence,extractor FROM edge"
                        + (" WHERE " + " AND ".join(w) if w else "") + " ORDER BY src,prop,dst", a)

    def follow(self, start: str, prop: str, depth: int = 10) -> list[dict]:
        return self.all("SELECT id, depth, path FROM follow(%s,%s,%s) ORDER BY depth, id", (start, prop, depth))

    def latest_version(self, doc: str) -> str:
        return self.one("SELECT latest_version(%s) AS v", (doc,))["v"]

    def neighborhood(self, start: str, depth: int = 2) -> list[dict]:
        return self.all("SELECT n.id, n.depth, n.path, e.class, e.label FROM neighborhood(%s,%s) n"
                        " JOIN entity e ON e.id=n.id ORDER BY n.depth, n.id", (start, depth))

    def paths(self, a: str, b: str, depth: int = 4) -> list[list[str]]:
        return [r["path"] for r in self.all("SELECT path FROM paths(%s,%s,%s)", (a, b, depth))]

    def resolve(self, name: str, cls: str | None = None) -> list[dict]:
        """이름(별칭)으로 엔티티 찾기. cls를 주면 그 클래스(하위 포함)만."""
        from etl.resolve import norm
        rows = self.all("SELECT DISTINCT e.id, e.class, e.label FROM alias a JOIN entity e ON e.id=a.entity_id"
                        " WHERE a.norm=%s", (norm(name),))
        return [r for r in rows if cls is None or self.onto.is_a(r["class"], cls)]

    def violations(self) -> list[dict]:
        return self.all("SELECT rule, subject, prop, detail FROM v_violations ORDER BY rule, subject")

    def stats(self) -> dict:
        r = self.one("SELECT (SELECT count(*) FROM entity) AS entities, (SELECT count(*) FROM edge) AS edges,"
                     " (SELECT count(*) FROM evidence) AS evidence, (SELECT count(*) FROM alias) AS aliases")
        r["by_class"] = {x["class"]: x["n"] for x in self.all("SELECT class, count(*) n FROM entity GROUP BY 1 ORDER BY 1")}
        r["by_prop"] = {x["prop"]: x["n"] for x in self.all("SELECT prop, count(*) n FROM edge GROUP BY 1 ORDER BY 1")}
        return r

    def triples(self) -> set[tuple[str, str, str]]:
        return {(r["src"], r["prop"], r["dst"]) for r in self.all("SELECT src,prop,dst FROM edge")}
