---
id: OPS-03v2
title: 메모리 부족(OOM) 대응 (2판)
type: 운영문서
team: AI플랫폼팀
owner: 이재휘
date: 2026-11-12
version: 2.0
format: md
supersedes: OPS-03
---
# 메모리 부족(OOM) 대응 (2판)

> 2판에서 바뀐 점: 11월 vLLM 새 버전 적용 뒤의 서버별 설정값을 표로 정리하고, 2호기 설정을 바꿨다.

## 증상
요청이 몰릴 때 CUDA out of memory 오류로 요청이 실패하거나 서버가 내려간다. 새 버전에서는 기동할 때 KV 캐시 자리를 미리 잡지 못하면 서버가 아예 뜨지 않는다.

## 주요 원인
- gpu-memory-utilization을 너무 높게 잡아 운영체제와 다른 프로세스 자리가 없음
- max-model-len이 커서 KV 캐시가 차지하는 메모리가 큼
- 동시 요청 수(max-num-seqs)가 많아 한꺼번에 잡히는 KV 캐시가 큼

## 서버별 설정 (2026-11-12 기준)

| 서버 | gpu-memory-utilization | max-model-len | max-num-seqs |
| --- | --- | --- | --- |
| 1호기 | 0.85 | 8192 | 32 |
| 2호기 | 0.90 | 16384 | 16 |

2호기는 max-model-len을 16384로 줄이면서 KV 캐시 자리가 남아, gpu-memory-utilization을 0.85에서 0.90으로 올렸다.

## 대응
처음 띄울 때는 gpu-memory-utilization 0.85에서 시작해 부하 테스트를 보며 올린다. 긴 문서 요약이 필요 없는 모델은 max-model-len을 줄인다. 동시 요청 수는 부하 테스트 결과를 보고 정한다.
