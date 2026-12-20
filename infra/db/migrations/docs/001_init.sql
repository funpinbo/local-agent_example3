-- docs 스키마: 문서·조각·임베딩 (5편)
-- 벡터 타입과 연산자는 public 스키마의 pgvector 확장에 있다 (00_roles.sql의 CREATE EXTENSION vector).
-- 마이그레이션은 search_path를 이 스키마 하나로 잡고 돌기 때문에 public.vector처럼 이름을 붙여 쓴다.

CREATE TABLE documents (
  doc_id     text PRIMARY KEY,                 -- POL-SEC, OPS-03v2 (문서 대장 번호, 없으면 파일 경로)
  path       text NOT NULL UNIQUE,             -- 문서 폴더 기준 경로
  title      text NOT NULL,
  type       text,
  team       text,
  owner      text,
  date       date,
  version    text,
  status     text NOT NULL DEFAULT '유효',     -- 유효 | 폐지 (새 판이 생기면 그래프의 supersedes로 정한다)
  format     text NOT NULL,                    -- md | docx | xlsx | pdf | scan
  sha256     text NOT NULL,
  pages      int,
  meta       jsonb NOT NULL DEFAULT '{}',      -- 칸별 출처(provenance), 파일 속성, 지운 머리글, OCR 정보, 경고
  parsed     jsonb NOT NULL,                   -- 파서 결과(블록). 다음 실행에서 안 바뀐 파일은 다시 파싱하지 않고 이걸 쓴다
  run_id     text,
  updated_at timestamp NOT NULL DEFAULT localtimestamp
);

CREATE TABLE chunks (
  chunk_id     text PRIMARY KEY,               -- <doc_id>:<strategy>:<seq>
  doc_id       text NOT NULL REFERENCES documents ON DELETE CASCADE,
  strategy     text NOT NULL,                  -- fixed | structure | semantic
  seq          int  NOT NULL,
  text         text NOT NULL,                  -- 제목 경로를 앞에 붙인 글 (색인·임베딩 대상)
  body         text NOT NULL,
  heading_path text[] NOT NULL DEFAULT '{}',
  pages        int[] NOT NULL DEFAULT '{}',
  kind         text NOT NULL,                  -- text | table
  text_sha     text NOT NULL,                  -- 임베딩 캐시 키
  -- 한국어 사전이 없는 Postgres 전문 검색: 낱말 + 한글 2-gram을 미리 만들어 'simple' 구성으로 색인한다
  tokens       text NOT NULL DEFAULT '',
  tsv          tsvector GENERATED ALWAYS AS (to_tsvector('simple', tokens)) STORED
);
CREATE INDEX chunks_doc ON chunks (doc_id, strategy);
CREATE INDEX chunks_strategy ON chunks (strategy);
CREATE INDEX chunks_tsv ON chunks USING gin (tsv);

-- 같은 글이면 청킹 방식·실행이 달라도 임베딩을 다시 계산하지 않는다 (text_sha + 모델)
CREATE TABLE embeddings (
  text_sha   text NOT NULL,
  model      text NOT NULL,
  embedding  public.vector(1024) NOT NULL,
  created_at timestamp NOT NULL DEFAULT localtimestamp,
  PRIMARY KEY (text_sha, model)
);
CREATE INDEX embeddings_hnsw ON embeddings USING hnsw (embedding public.vector_cosine_ops);
