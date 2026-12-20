# 모델 서빙 — KANANA 1.5 8B를 직접 양자화해 Ollama로

## 원본

- `kakaocorp/kanana-1.5-8b-instruct-2505` (Hugging Face, 로그인 없이 받음). 라이선스 apache-2.0, `LlamaForCausalLM`, Dense.
- safetensors 4개, 합계 약 16GB(BF16). 16GB GPU에는 가중치조차 다 안 들어가서 양자화가 필요하다.

## 변환과 양자화 (llama.cpp)

변환용 가상환경은 프로젝트 `.venv`와 따로 둔다(torch CPU, transformers).

```powershell
python llama.cpp\convert_hf_to_gguf.py models\kanana-8b-hf --outtype bf16 --outfile models\kanana-1.5-8b-bf16.gguf
llama-quantize.exe models\kanana-1.5-8b-bf16.gguf models\kanana-1.5-8b-Q8_0.gguf Q8_0
llama-quantize.exe models\kanana-1.5-8b-bf16.gguf models\kanana-1.5-8b-Q4_K_M.gguf Q4_K_M
```

| 파일 | 크기 | 가중치 하나당 비트 |
|---|---|---|
| bf16 GGUF | 16.07GB | 16.00 |
| Q8_0 | 8.54GB | 8.50 |
| Q4_K_M | 4.92GB | 4.89 |

Q8_0이 8비트가 아니라 8.5비트인 것은 32개씩 묶은 블록마다 16비트 scale이 붙기 때문이다.

## Ollama 등록

```powershell
ollama create kanana-1.5-8b-q8 -f serving\Modelfile.q8
ollama create kanana-1.5-8b-q4 -f serving\Modelfile.q4
```

Modelfile의 TEMPLATE은 원본 chat template(`{# version=v3-llama3.1 #}`, functionary v3 방식)을 Ollama Go 템플릿으로 옮긴 것이다. stop 토큰 `<|eot_id|>`, `<|eom_id|>`, `<|start_header_id|>`, `num_ctx 16384`, `temperature 0.2`. Q8_0을 16k로 올리면 `ollama ps`에 10GB, 100% GPU.

## 도구 호출 형식

- 도구가 있으면 시스템 블록에 `Use the function '이름' to '설명'` + 함수 JSON이 들어간다.
- 모델은 `<function=이름>{"인자": "값"}</function>`을 쓰고 `<|eom_id|>`에서 멈춘다. 도구 결과는 `ipython` 역할로 돌려준다.
- "Only call one function at a time" — 한 번에 하나만 부르도록 학습된 형식.
- **Ollama는 이 형식을 `tool_calls`로 바꾸지 못한다**(`tools/check_ollama.py`: 0/15). 호출이 본문 글자로 남는다. 그래서 우리 코드가 해석한다(`common/kanana_tools.py`). vLLM이라면 `--tool-call-parser functionary_v3_llama_31`이 하던 일이다.

## 4편: 템플릿을 직접 렌더링

4편 업무 비서는 Ollama의 Go 템플릿을 쓰지 않는다. 원본 chat template(`serving/kanana_chat_template.jinja`, tokenizer_config.json에서 복사)을 직접 렌더링해 `/api/generate`의 raw 모드로 보낸다. 모델이 실제로 본 글자와 쓴 글자를 그대로 남기기 위해서다. 자세한 것은 [tool-calling.md](tool-calling.md).

- Ollama는 raw 모드에서도 BOS를 스스로 붙인다 → 템플릿의 `bos_token`은 비워서 렌더링한다.
- 같은 대화를 Go 템플릿(`/api/chat`)으로 보내면 원본보다 짧게 나온다(도구 11개 기준 약 13% 적음). 옮기면서 생긴 차이다.
