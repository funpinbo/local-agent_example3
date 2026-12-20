-- 원천 API의 마지막 응답. 그룹웨어가 꺼져 있을 때 지난번 것으로 그래프를 이어 가고, 경고를 남긴다.
CREATE TABLE source_snapshot (
  name       text PRIMARY KEY,                 -- groupware
  data       jsonb NOT NULL,
  fetched_at timestamp NOT NULL DEFAULT localtimestamp,
  run_id     text
);
