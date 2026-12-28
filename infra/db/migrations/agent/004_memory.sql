-- 5편: Agent Memory. 대화(짧은 기억)와 대화가 끝나도 남는 기억(긴 기억)을 저장한다.
-- 벡터 타입은 public 스키마의 pgvector 확장에 있다 (docs 스키마와 같은 방식).

-- 대화 하나. summary는 오래된 턴을 줄인 글이고, summarized_upto까지의 턴이 들어 있다.
CREATE TABLE conversations (
  id              text NOT NULL,
  user_id         text NOT NULL,
  summary         text NOT NULL DEFAULT '',
  summarized_upto bigint NOT NULL DEFAULT 0,
  created_at      timestamp NOT NULL DEFAULT localtimestamp,
  updated_at      timestamp NOT NULL DEFAULT localtimestamp,
  PRIMARY KEY (user_id, id)                     -- 같은 대화 id라도 사용자가 다르면 다른 대화다
);

-- 질문 하나와 답 하나. 요약한 뒤에도 원문은 지우지 않는다.
CREATE TABLE turns (
  id              bigserial PRIMARY KEY,
  user_id         text NOT NULL,
  conversation_id text NOT NULL,
  question        text NOT NULL,
  answer          text NOT NULL,
  actions         jsonb NOT NULL DEFAULT '[]',  -- 실행한 도구와 결과 한 줄씩
  created_at      timestamp NOT NULL DEFAULT localtimestamp,
  FOREIGN KEY (user_id, conversation_id) REFERENCES conversations (user_id, id) ON DELETE CASCADE
);
CREATE INDEX turns_conversation ON turns (user_id, conversation_id, id);

-- 긴 기억 하나. 내용이 바뀌면 고쳐 쓰지 않고 새 행을 만든 뒤 앞 행을 superseded로 남긴다.
CREATE TABLE memories (
  id            bigserial PRIMARY KEY,
  user_id       text NOT NULL,
  kind          text NOT NULL CHECK (kind IN ('semantic', 'episodic', 'procedural')),
  content       text NOT NULL,
  status        text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'superseded')),
  superseded_by bigint REFERENCES memories ON DELETE SET NULL,
  source_turn   bigint REFERENCES turns ON DELETE SET NULL,  -- 어느 대화에서 나온 기억인지
  embedding     public.vector(1024),
  embed_model   text,
  expires_at    timestamp,                      -- 지나면 찾지 않는다 (비어 있으면 계속)
  used_count    int NOT NULL DEFAULT 0,
  last_used_at  timestamp,
  created_at    timestamp NOT NULL DEFAULT localtimestamp
);
CREATE INDEX memories_user ON memories (user_id, status);
