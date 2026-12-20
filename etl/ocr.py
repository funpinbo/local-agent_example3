"""스캔본 글자 읽기. 엔진은 png 바이트를 받아 단어 상자 목록을 돌려주는 함수(호출 가능한 객체)다.

    tesseract   Tesseract 5 + 한국어 학습 데이터 (apt: tesseract-ocr tesseract-ocr-kor, 윈도: UB-Mannheim 설치본)
    paddle      PaddleOCR (GPU가 있으면 paddlepaddle-gpu로 gpu:0, 없으면 CPU). 한국어 인식이 Tesseract보다 낫지만 무겁다
    vlm         Ollama 비전 모델(qwen2.5vl 등)에게 "보이는 글을 마크다운으로 옮겨 적어 줘" (KANANA를 내린 상태에서)

엔진마다 틀리는 글자가 다르다. etl/clean.py의 ocr_fix가 그룹웨어 사람·팀 이름 같은 사전으로 한 번 고치고,
tests/test_p5_etl.py가 원본 md와 비교해 글자 오류율(CER)을 잰다.
"""

from __future__ import annotations

import csv
import io
import os
import shutil
import subprocess
import tempfile


class Tesseract:
    name = "tesseract"

    def __init__(self, lang: str = "kor+eng", psm: int = 4, exe: str | None = None, preprocess: bool = True):
        self.lang, self.psm, self.preprocess = lang, psm, preprocess
        self.exe = exe or os.getenv("TESSERACT_EXE") or shutil.which("tesseract") or r"C:\Program Files\Tesseract-OCR\tesseract.exe"

    def available(self) -> bool:
        """실행 파일이 있고 한국어 학습 데이터(kor)가 깔려 있는지."""
        if not self.exe or (shutil.which(self.exe) is None and not os.path.exists(self.exe)):
            return False
        try:
            out = subprocess.run([self.exe, "--list-langs"], capture_output=True, timeout=20)
        except Exception:
            return False
        langs = (out.stdout + out.stderr).decode("utf-8", "replace").split()
        return all(l in langs for l in self.lang.split("+"))

    def __call__(self, png: bytes) -> list[dict]:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(clean_image(png) if self.preprocess else png)
            path = f.name
        try:
            out = subprocess.run([self.exe, path, "-", "-l", self.lang, "--psm", str(self.psm), "tsv"],
                                 capture_output=True, check=True, timeout=120).stdout.decode("utf-8")
        finally:
            os.unlink(path)
        words = []
        for r in csv.DictReader(io.StringIO(out), delimiter="\t", quoting=csv.QUOTE_NONE):
            text = (r.get("text") or "").strip()
            if r.get("level") != "5" or not text:
                continue
            x, y, w, h = (int(r[k]) for k in ("left", "top", "width", "height"))
            words.append({"text": text, "bbox": (x, y, x + w, y + h), "conf": float(r["conf"]),
                          "line": (int(r["block_num"]), int(r["par_num"]), int(r["line_num"]))})
        return words


def clean_image(png: bytes) -> bytes:
    """스캔 잡음 줄이기: 점 잡음은 중간값 필터로, 회색 바탕은 흑백으로, 표 테두리(가로·세로로 길게 검은 줄)는 지운다.
    테두리가 남으면 Tesseract가 '|'를 글자로 읽고 줄 나누기도 틀린다 (CER이 0.4 → 0.15 안팎으로 준다)."""
    import numpy as np
    from PIL import Image, ImageFilter
    im = Image.open(io.BytesIO(png)).convert("L").filter(ImageFilter.MedianFilter(3))
    a = np.where(np.array(im) < 170, 0, 255).astype("uint8")
    dark = a < 128
    a[dark.mean(axis=1) > 0.4, :] = 255
    a[:, dark.mean(axis=0) > 0.4] = 255
    out = io.BytesIO()
    Image.fromarray(a).save(out, "PNG")
    return out.getvalue()


def default_paddle_device() -> str:
    """paddlepaddle-gpu가 깔려 있고 GPU가 보이면 gpu:0, 아니면 cpu."""
    try:
        import paddle
        if paddle.device.is_compiled_with_cuda() and paddle.device.cuda.device_count() > 0:
            return "gpu:0"
    except Exception:
        pass
    return "cpu"


class Paddle:
    """PaddleOCR 3.x. 줄 단위 상자를 돌려준다 (단어가 아니라 줄이어도 parse_scan이 같은 방식으로 묶는다)."""
    name = "paddle"

    def __init__(self, lang: str = "korean", device: str | None = None):
        from paddleocr import PaddleOCR
        self.device = device or os.getenv("PADDLE_DEVICE") or default_paddle_device()
        self.ocr = PaddleOCR(lang=lang, use_doc_orientation_classify=False, use_doc_unwarping=False,
                             use_textline_orientation=False, device=self.device,
                             enable_mkldnn=False)   # paddlepaddle 3.3 CPU의 oneDNN 실행기가 PP-OCRv5에서 NotImplementedError를 낸다

    def __call__(self, png: bytes) -> list[dict]:
        import numpy as np
        from PIL import Image
        img = np.array(Image.open(io.BytesIO(png)).convert("RGB"))
        words = []
        for res in self.ocr.predict(img):
            for text, score, poly in zip(res["rec_texts"], res["rec_scores"], res["rec_polys"]):
                xs, ys = [p[0] for p in poly], [p[1] for p in poly]
                words.append({"text": text, "bbox": (min(xs), min(ys), max(xs), max(ys)), "conf": float(score) * 100})
        return words


class VLM:
    """Ollama 비전 모델. 상자 없이 마크다운을 돌려주므로 transcribe()를 쓰고, parse_scan 대신 parse_md로 읽는다."""
    name = "vlm"
    markdown = True

    def __init__(self, model: str | None = None, base_url: str | None = None):
        from common import config
        self.model = model or os.getenv("VLM_MODEL", "qwen2.5vl:7b")
        self.base = base_url or config.OLLAMA_BASE_URL

    def transcribe(self, png: bytes) -> str:
        import base64
        import httpx
        prompt = ("이 문서 이미지에 보이는 글을 빠짐없이 그대로 옮겨 적어. 표는 마크다운 표로, 제목은 #으로. "
                  "보이지 않는 내용을 짐작해서 채우지 말고, 설명은 붙이지 마.")
        r = httpx.post(f"{self.base}/api/generate", timeout=600, json={
            "model": self.model, "prompt": prompt, "images": [base64.b64encode(png).decode()],
            "stream": False, "options": {"temperature": 0, "num_predict": 2048}})
        r.raise_for_status()
        return r.json()["response"]

    def __call__(self, png: bytes) -> list[dict]:
        raise NotImplementedError("VLM은 transcribe()를 쓴다")


def get(name: str | None):
    if not name or name == "none":
        return None
    if name == "tesseract":
        return Tesseract()
    if name == "tesseract-raw":                 # 전처리 없이, 기본 설정(psm 6)으로 — 비교용 (steps/p5_ocr.py)
        eng = Tesseract(psm=6, preprocess=False)
        eng.name = "tesseract-raw"
        return eng
    if name == "paddle":
        return Paddle()
    if name == "vlm" or name.startswith("vlm:"):  # vlm:qwen2.5vl:7b 처럼 모델을 붙여 쓸 수 있다
        return VLM(name.split(":", 1)[1] if ":" in name else None)
    raise ValueError(f"모르는 OCR 엔진: {name}")


def cer(ref: str, hyp: str) -> float:
    """글자 오류율: 공백을 뺀 두 글의 편집 거리 / 정답 길이."""
    a, b = "".join(ref.split()), "".join(hyp.split())
    if not a:
        return 0.0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1] / len(a)
