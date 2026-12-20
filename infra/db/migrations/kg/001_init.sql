-- kg 스키마: 온톨로지 기반 지식 그래프 (5편)
--
-- 그래프 DB를 따로 띄우지 않고 Postgres 테이블 두 개(entity, edge)로 그래프를 담는다.
-- 대신 "아무 관계나 넣을 수 있는 표"가 되지 않도록 온톨로지(kg/ontology.yaml)를 class·property 표로 올리고,
-- 엣지를 넣을 때마다 트리거가 도메인·레인지·함수성·역함수성·순환 금지를 검사한다.
-- 최소 개수(min)처럼 넣는 순서에 따라 잠깐 어길 수 있는 규칙은 검증 뷰(v_violations)로 따로 본다.
-- 질의는 재귀 CTE로 한다: 상위 클래스·하위 속성·이행 관계·경로 찾기.

-- ---------------------------------------------------------------- 온톨로지
CREATE TABLE ontology (
  name      text NOT NULL,
  version   text NOT NULL,
  sha       text NOT NULL,
  loaded_at timestamp NOT NULL DEFAULT localtimestamp
);

CREATE TABLE class (
  name   text PRIMARY KEY,
  parent text REFERENCES class,
  label  text NOT NULL,
  prefix text UNIQUE,
  attrs  jsonb NOT NULL DEFAULT '{}'          -- {"name": {"type": "string", "required": true}, ...}
);

CREATE TABLE property (
  name               text PRIMARY KEY,
  parent             text REFERENCES property,
  label              text NOT NULL,
  domain             text[] NOT NULL,
  range              text[] NOT NULL,
  functional         boolean NOT NULL DEFAULT false,
  inverse_functional boolean NOT NULL DEFAULT false,
  acyclic            boolean NOT NULL DEFAULT false,
  transitive         boolean NOT NULL DEFAULT false,
  symmetrical        boolean NOT NULL DEFAULT false,
  min_card           int NOT NULL DEFAULT 0,
  inverse            text,
  edge_attrs         jsonb NOT NULL DEFAULT '{}'
);

-- ---------------------------------------------------------------- 그래프
CREATE TABLE entity (
  id         text PRIMARY KEY,                   -- person:jaehwi, doc:POL-SEC, clause:POL-SEC/12
  class      text NOT NULL REFERENCES class,
  label      text NOT NULL,
  attrs      jsonb NOT NULL DEFAULT '{}',
  run_id     text,                               -- 마지막으로 바꾼 ETL 실행
  updated_at timestamp NOT NULL DEFAULT localtimestamp
);
CREATE INDEX entity_class ON entity (class);

-- 같은 대상을 부르는 여러 이름. 엔티티 해소(이름 → id)와 질문 속 이름 찾기에 쓴다.
CREATE TABLE alias (
  entity_id text NOT NULL REFERENCES entity ON DELETE CASCADE,
  alias     text NOT NULL,
  norm      text NOT NULL,                       -- 공백·기호를 지우고 소문자로 (etl/resolve.py의 norm)
  source    text NOT NULL DEFAULT 'etl',
  PRIMARY KEY (entity_id, norm)
);
CREATE INDEX alias_norm ON alias (norm);

CREATE TABLE edge (
  id         bigserial PRIMARY KEY,
  src        text NOT NULL REFERENCES entity ON DELETE CASCADE,
  prop       text NOT NULL REFERENCES property,
  dst        text NOT NULL REFERENCES entity ON DELETE CASCADE,
  attrs      jsonb NOT NULL DEFAULT '{}',        -- 관계에 붙는 값 (결재 순서·결정 등)
  confidence real NOT NULL DEFAULT 1.0,
  extractor  text NOT NULL,                      -- rule:meeting, llm:kanana, groupware ...
  run_id     text,
  updated_at timestamp NOT NULL DEFAULT localtimestamp,
  UNIQUE (src, prop, dst)
);
CREATE INDEX edge_src ON edge (src, prop);
CREATE INDEX edge_dst ON edge (dst, prop);

-- 근거: 엔티티나 엣지가 어느 문서·조각의 어떤 글에서 나왔나. 근거가 다 사라지면 엣지도 지운다(증분 적재).
CREATE TABLE evidence (
  id        bigserial PRIMARY KEY,
  edge_id   bigint REFERENCES edge ON DELETE CASCADE,
  entity_id text REFERENCES entity ON DELETE CASCADE,
  source    text NOT NULL,                       -- 문서 id(POL-SEC) 또는 gw:users 같은 원천
  chunk_id  text,
  quote     text,
  extractor text NOT NULL,
  run_id    text,
  CHECK ((edge_id IS NULL) <> (entity_id IS NULL))
);
CREATE INDEX evidence_source ON evidence (source);
CREATE INDEX evidence_edge ON evidence (edge_id);
CREATE INDEX evidence_entity ON evidence (entity_id);

-- ---------------------------------------------------------------- 계층 함수 (재귀 CTE)
CREATE FUNCTION class_ancestors(c text) RETURNS TABLE (name text, depth int) LANGUAGE sql STABLE AS $$
  WITH RECURSIVE up(name, depth) AS (
    SELECT c, 0
    UNION ALL
    SELECT k.parent, up.depth + 1 FROM up JOIN class k ON k.name = up.name WHERE k.parent IS NOT NULL
  ) SELECT name, depth FROM up
$$;

CREATE FUNCTION is_a(c text, ancestor text) RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT EXISTS (SELECT 1 FROM class_ancestors(c) WHERE name = ancestor)
$$;

CREATE FUNCTION prop_descendants(p text) RETURNS TABLE (name text) LANGUAGE sql STABLE AS $$
  WITH RECURSIVE down(name) AS (
    SELECT p
    UNION ALL
    SELECT q.name FROM property q JOIN down ON q.parent = down.name
  ) SELECT name FROM down
$$;

-- ---------------------------------------------------------------- 넣을 때 검사
CREATE FUNCTION check_entity() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  spec record;
BEGIN
  FOR spec IN
    SELECT a.key AS attr, a.value AS s
      FROM class_ancestors(NEW.class) anc JOIN class k ON k.name = anc.name, jsonb_each(k.attrs) a
  LOOP
    IF (spec.s->>'required')::boolean AND NOT NEW.attrs ? spec.attr THEN
      RAISE EXCEPTION '[kg] %: 필수 속성 %가 없음 (클래스 %)', NEW.id, spec.attr, NEW.class;
    END IF;
    IF NEW.attrs ? spec.attr AND spec.s ? 'enum'
       AND NOT (spec.s->'enum') @> jsonb_build_array(NEW.attrs->spec.attr) THEN
      RAISE EXCEPTION '[kg] %.% = %: 허용 값은 %', NEW.id, spec.attr, NEW.attrs->spec.attr, spec.s->'enum';
    END IF;
    IF NEW.attrs ? spec.attr AND spec.s->>'type' = 'int' AND jsonb_typeof(NEW.attrs->spec.attr) <> 'number' THEN
      RAISE EXCEPTION '[kg] %.% = %: 정수여야 함', NEW.id, spec.attr, NEW.attrs->spec.attr;
    END IF;
  END LOOP;
  NEW.updated_at := localtimestamp;
  RETURN NEW;
END $$;

CREATE TRIGGER entity_check BEFORE INSERT OR UPDATE ON entity
  FOR EACH ROW EXECUTE FUNCTION check_entity();

CREATE FUNCTION check_edge() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  p property%ROWTYPE;
  sc text;
  dc text;
BEGIN
  SELECT * INTO p FROM property WHERE name = NEW.prop;
  SELECT class INTO sc FROM entity WHERE id = NEW.src;
  SELECT class INTO dc FROM entity WHERE id = NEW.dst;
  IF NOT EXISTS (SELECT 1 FROM unnest(p.domain) d WHERE is_a(sc, d)) THEN
    RAISE EXCEPTION '[kg] % % %: 주어 클래스 %는 도메인 %에 속하지 않음', NEW.src, NEW.prop, NEW.dst, sc, p.domain;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM unnest(p.range) r WHERE is_a(dc, r)) THEN
    RAISE EXCEPTION '[kg] % % %: 목적어 클래스 %는 레인지 %에 속하지 않음', NEW.src, NEW.prop, NEW.dst, dc, p.range;
  END IF;
  IF NEW.src = NEW.dst THEN
    RAISE EXCEPTION '[kg] % %: 자기 자신을 가리킬 수 없음', NEW.src, NEW.prop;
  END IF;
  IF p.functional AND EXISTS (SELECT 1 FROM edge e WHERE e.src = NEW.src AND e.prop = NEW.prop AND e.dst <> NEW.dst
                                                    AND e.id IS DISTINCT FROM NEW.id) THEN
    RAISE EXCEPTION '[kg] % %: 값이 하나뿐인 관계(functional)인데 이미 다른 값이 있음', NEW.src, NEW.prop;
  END IF;
  IF p.inverse_functional AND EXISTS (SELECT 1 FROM edge e WHERE e.dst = NEW.dst AND e.prop = NEW.prop AND e.src <> NEW.src
                                                            AND e.id IS DISTINCT FROM NEW.id) THEN
    RAISE EXCEPTION '[kg] % %: 이미 다른 주어가 이 대상을 가리킴(inverse functional)', NEW.prop, NEW.dst;
  END IF;
  IF p.symmetrical AND EXISTS (SELECT 1 FROM edge e WHERE e.src = NEW.dst AND e.prop = NEW.prop AND e.dst = NEW.src) THEN
    RETURN NULL;                                 -- 반대 방향이 이미 있으면 같은 사실이다: 조용히 건너뛴다
  END IF;
  IF p.acyclic AND EXISTS (
      WITH RECURSIVE walk(node, path) AS (
        SELECT NEW.dst, ARRAY[NEW.dst]
        UNION ALL
        SELECT e.dst, walk.path || e.dst FROM walk JOIN edge e ON e.src = walk.node AND e.prop = NEW.prop
         WHERE NOT e.dst = ANY (walk.path) AND cardinality(walk.path) < 50
      ) SELECT 1 FROM walk WHERE node = NEW.src) THEN
    RAISE EXCEPTION '[kg] % % %: 순환이 생김(acyclic)', NEW.src, NEW.prop, NEW.dst;
  END IF;
  NEW.updated_at := localtimestamp;
  RETURN NEW;
END $$;

CREATE TRIGGER edge_check BEFORE INSERT OR UPDATE OF src, prop, dst ON edge
  FOR EACH ROW EXECUTE FUNCTION check_edge();

-- ---------------------------------------------------------------- 질의용 뷰
-- 역관계(supersededBy, clauseOf), 대칭 관계, 거꾸로 걷기(^관계)까지 펼친 엣지. 이웃 찾기와 경로 찾기는 이 뷰를 쓴다.
CREATE VIEW edge_all AS
  SELECT e.src, e.prop, e.dst, e.id AS edge_id, false AS inferred FROM edge e
  UNION ALL
  SELECT e.dst, p.inverse, e.src, e.id, true FROM edge e JOIN property p ON p.name = e.prop WHERE p.inverse IS NOT NULL
  UNION ALL
  SELECT e.dst, e.prop, e.src, e.id, true FROM edge e JOIN property p ON p.name = e.prop WHERE p.symmetrical
  UNION ALL   -- 역관계 이름이 없는 관계는 "^관계"로 거꾸로 걷는다 (doc:INC-1008 ← reportsOn 은 ^reportsOn)
  SELECT e.dst, '^' || e.prop, e.src, e.id, true FROM edge e JOIN property p ON p.name = e.prop
   WHERE p.inverse IS NULL AND NOT p.symmetrical;

-- 검증: 최소 개수를 못 채운 엔티티, 근거 없는 엣지, 아무와도 이어지지 않은 엔티티
CREATE VIEW v_violations AS
  SELECT 'min_card' AS rule, x.id AS subject, p.name AS prop,
         format('%s은(는) %s 관계가 %s개 이상이어야 하는데 %s개', x.id, p.name, p.min_card,
                (SELECT count(*) FROM edge e WHERE e.src = x.id AND e.prop IN (SELECT name FROM prop_descendants(p.name)))) AS detail
    FROM property p JOIN entity x ON EXISTS (SELECT 1 FROM unnest(p.domain) d WHERE is_a(x.class, d))
   WHERE p.min_card > 0
     AND (SELECT count(*) FROM edge e WHERE e.src = x.id AND e.prop IN (SELECT name FROM prop_descendants(p.name))) < p.min_card
  UNION ALL
  SELECT 'no_evidence', e.src, e.prop, format('%s %s %s 엣지에 근거가 없음', e.src, e.prop, e.dst)
    FROM edge e WHERE NOT EXISTS (SELECT 1 FROM evidence v WHERE v.edge_id = e.id)
  UNION ALL
  SELECT 'isolated', x.id, NULL, format('%s(%s)는 어떤 엣지와도 이어지지 않음', x.id, x.class)
    FROM entity x WHERE NOT EXISTS (SELECT 1 FROM edge e WHERE e.src = x.id OR e.dst = x.id);

-- ---------------------------------------------------------------- 그래프 질의 함수
-- 한 관계(와 하위 관계)를 따라 depth만큼 내려간다. 이행 관계(partOf)나 사슬(supersededBy, ledTo)에 쓴다.
CREATE FUNCTION follow(start text, p text, max_depth int DEFAULT 10)
RETURNS TABLE (id text, depth int, path text[]) LANGUAGE sql STABLE AS $$
  WITH RECURSIVE walk(id, depth, path) AS (
    SELECT start, 0, ARRAY[start]
    UNION ALL
    SELECT a.dst, w.depth + 1, w.path || a.dst
      FROM walk w JOIN edge_all a ON a.src = w.id AND a.prop IN (SELECT name FROM prop_descendants(p))
     WHERE w.depth < max_depth AND NOT a.dst = ANY (w.path)
  ) SELECT id, depth, path FROM walk WHERE depth > 0
$$;

-- 문서의 최신판: supersededBy를 끝까지 따라간다 (없으면 자기 자신)
CREATE FUNCTION latest_version(doc text) RETURNS text LANGUAGE sql STABLE AS $$
  SELECT coalesce((SELECT id FROM follow(doc, 'supersededBy', 20) ORDER BY depth DESC LIMIT 1), doc)
$$;

-- 방향을 가리지 않고 depth 안의 이웃과 거기까지의 관계 경로 (GraphRAG에서 질문 엔티티 주변 부분 그래프)
CREATE FUNCTION neighborhood(start text, max_depth int DEFAULT 2)
RETURNS TABLE (id text, depth int, path text[]) LANGUAGE sql STABLE AS $$
  WITH RECURSIVE walk(id, depth, path) AS (
    SELECT start, 0, ARRAY[start]
    UNION ALL
    SELECT n.other, w.depth + 1, w.path || n.prop || n.other
      FROM walk w
      JOIN LATERAL (
        SELECT a.dst AS other, a.prop FROM edge_all a WHERE a.src = w.id
      ) n ON true
     WHERE w.depth < max_depth AND NOT n.other = ANY (w.path)
  ) SELECT DISTINCT ON (id) id, depth, path FROM walk ORDER BY id, depth
$$;

-- 두 엔티티를 잇는 가장 짧은 경로들 (관계 이름 포함). 질문 "A와 B는 무슨 관계야?"에 쓴다.
CREATE FUNCTION paths(a text, b text, max_depth int DEFAULT 4)
RETURNS TABLE (depth int, path text[]) LANGUAGE sql STABLE AS $$
  WITH RECURSIVE walk(id, depth, path, nodes) AS (
    SELECT a, 0, ARRAY[a], ARRAY[a]
    UNION ALL
    SELECT e.dst, w.depth + 1, w.path || e.prop || e.dst, w.nodes || e.dst
      FROM walk w JOIN edge_all e ON e.src = w.id
     WHERE w.depth < max_depth AND w.id <> b AND NOT e.dst = ANY (w.nodes)
  ), hits AS (SELECT depth, path FROM walk WHERE id = b)
  SELECT depth, path FROM hits WHERE depth = (SELECT min(depth) FROM hits)
$$;
