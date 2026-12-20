-- etl 스키마: 적재 실행 기록과 파일 상태 (증분 적재)
-- 파일마다 마지막으로 적재한 sha256을 기억해 두고, 다음 실행은 바뀐 파일·새 파일·지워진 파일만 다룬다.

CREATE TABLE runs (
  run_id     text PRIMARY KEY,
  started_at timestamp NOT NULL DEFAULT localtimestamp,
  ended_at   timestamp,
  status     text NOT NULL DEFAULT 'running',  -- running | ok | partial | failed
  params     jsonb NOT NULL DEFAULT '{}',      -- 원천 폴더, 청킹 방식, 임베더, OCR 엔진, 적재 대상
  stats      jsonb NOT NULL DEFAULT '{}',      -- 파일 수(새·바뀜·같음·지움·실패), 조각·임베딩·엔티티·엣지 수, 단계별 시간
  error      text
);

CREATE TABLE file_state (
  path       text PRIMARY KEY,
  sha256     text NOT NULL,
  doc_id     text,
  status     text NOT NULL,                    -- ok | failed | deleted
  error      text,
  run_id     text NOT NULL REFERENCES runs,
  updated_at timestamp NOT NULL DEFAULT localtimestamp
);

CREATE TABLE events (
  id      bigserial PRIMARY KEY,
  run_id  text NOT NULL REFERENCES runs ON DELETE CASCADE,
  step    text NOT NULL,                       -- discover | extract | clean | meta | chunk | embed | load_pg | load_qdrant | kg | dq
  path    text,
  level   text NOT NULL DEFAULT 'info',        -- info | warn | error
  message text NOT NULL,
  data    jsonb,
  at      timestamp NOT NULL DEFAULT localtimestamp
);
CREATE INDEX events_run ON events (run_id, id);
