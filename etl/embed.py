"""임베딩. bge-m3(Ollama, 1024차원)가 기본이고, 테스트와 클라우드 작업 공간에서는 같은 차원의 가짜 임베더를 쓴다.

    emb = get("ollama")          # OLLAMA_BASE_URL, EMBED_MODEL=bge-m3
    vecs = emb(["문장 하나", "문장 둘"])     # 길이 1로 정규화된 벡터 목록

가짜 임베더는 글자 2-gram과 낱말을 해시해 1024칸에 뿌린 것이다. 뜻은 모르고 겹치는 글자만 보지만,
같은 글이면 같은 벡터가 나와서(결정적) 적재·검색·증분 로직을 모델 없이 시험할 수 있다.
"""

from __future__ import annotations

import hashlib
import math
import os
import re

DIM = 1024


def _unit(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


class FakeEmbedder:
    name = "fake-hash-1024"
    dim = DIM

    def __call__(self, texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            v = [0.0] * DIM
            words = re.findall(r"[0-9A-Za-z가-힣]+", t.lower())
            feats = words + [w[i:i + 2] for w in words for i in range(len(w) - 1) if re.search(r"[가-힣]", w)]
            for f in feats:
                h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "little")
                v[h % DIM] += 1.0 if (h >> 63) == 0 else -1.0
            out.append(_unit(v))
        return out


class OllamaEmbedder:
    dim = DIM

    def __init__(self, model: str | None = None, base_url: str | None = None, batch: int = 16):
        from common import config
        self.model = model or os.getenv("EMBED_MODEL", "bge-m3")
        self.base = base_url or config.OLLAMA_BASE_URL
        self.batch = batch
        self.name = f"ollama:{self.model}"
        self._client = None
        self.calls, self.seconds = 0, 0.0          # 호출 수와 걸린 시간 (steps/p5_search.py가 본다)

    def _http(self):
        # 연결 하나를 계속 쓴다. 요청마다 httpx.post로 새로 맺었더니 이 PC에서 질문 하나를 임베딩하는 데 2초 넘게 걸렸다
        if self._client is None:
            import httpx
            self._client = httpx.Client(timeout=300)
        return self._client

    def __call__(self, texts: list[str]) -> list[list[float]]:
        import time
        out = []
        t0 = time.perf_counter()
        for i in range(0, len(texts), self.batch):
            self.calls += 1
            r = self._http().post(f"{self.base}/api/embed", json={"model": self.model, "input": texts[i:i + self.batch]})
            r.raise_for_status()
            vecs = r.json()["embeddings"]
            if vecs and len(vecs[0]) != DIM:
                raise ValueError(f"{self.model}의 차원이 {len(vecs[0])}입니다 (스키마는 {DIM})")
            out += [_unit(v) for v in vecs]
        self.seconds += time.perf_counter() - t0
        return out


def get(name: str):
    if name == "fake":
        return FakeEmbedder()
    if name == "ollama":
        return OllamaEmbedder()
    raise ValueError(f"모르는 임베더 {name}")


def text_key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
