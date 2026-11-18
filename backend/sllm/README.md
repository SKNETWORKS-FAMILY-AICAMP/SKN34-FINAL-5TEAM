# 청약 답변 sLLM (무료 Colab QLoRA)

운영 챗봇의 **답변 단계(answer_agent)** 를 맡는 작은 모델을 청약 공고 근거 답변에 맞게 학습한다.
EXAONE 3.5 7.8B(CPU)는 한 답에 평균 119.5초였다. 학습 결과와 서비스 연결 뒤 비교는 아래 "결과" 참고.

| 항목 | 내용 |
|---|---|
| 기본 모델 | Qwen/Qwen2.5-1.5B-Instruct (Apache-2.0) |
| 학습 방식 | QLoRA: 4비트(NF4) 기본 모델 + LoRA(r=16, α=32, q·k·v·o·gate·up·down), 답 부분만 손실 계산 |
| 비용 | 0원 (Google Colab 무료 T4 GPU) |
| 데이터 | `data/` train 1,374 · valid 304 · test 186 (공고문 단위로 나눔) |
| 실행 형식 | 병합 → GGUF q8_0 → Ollama (`cheongyak-sllm`) |

## 학습 데이터 설계 (`scripts/build_sllm_dataset.py`)

운영 챗과 **같은 프롬프트**(`llm_client.build_messages`)로 질문 + 번호 붙은 근거 3개를 만들고, 정답 답변은 공고문 원문에서 뽑은 값으로
템플릿을 채운다. LLM으로 답을 만들지 않아 **지어낸 답이 학습 데이터에 섞이지 않는다**.

| 유형 | 입력 | 정답 | 가르치는 것 |
|---|---|---|---|
| answer | 답이 든 조각이 포함된 근거 | `총자산 기준은 34,500만원 이하예요 [2].` | 근거 값을 그대로 쓰고 번호 인용 |
| hard_neg | 같은 질문, 답이 든 조각을 모두 뺀 근거 | `이 공고에서 확인되지 않았습니다.` | 비슷한 문단이 있어도 답이 없으면 거절 |
| off_topic | 청약과 무관한 질문 | 같은 거절 문장 | 무관한 질문에 지어내지 않기 |
| graph | 공고문 조각 + 지식 그래프 사실(`[공고 분류]`·`[제도 기준]`) | 사실 인용 + "공고문에서 최종 확인" | Neo4j 그래프 근거 활용 |

- **train**: 평가에 쓰지 않은 공고문 141건. 정답 값은 정규식으로 추출 (원문과 대조해 검수한 평가 세트 정답과 비교한 추출 일치율: 날짜·전화번호 100%, 총자산 86.4%, 자동차 85.7% → `data/extractor_check.json`)
- **valid**: `eval/rag_eval_set.json` (공고문 29건) — 검증 손실로 가장 좋은 체크포인트 선택
- **test**: `eval/rag_holdout_set.json` (공고문 19건) — 학습 전·후를 같은 시험지로 비교
- 평가 세트의 질문 문장은 학습 질문에 넣지 않았다 (다른 표현으로 학습 → 처음 보는 표현으로 시험)

## 실행 순서

1. PC에서 데이터 묶기: `backend/sllm/data/` 의 `train.jsonl`, `valid.jsonl`, `test.jsonl` 을 `sllm_dataset.zip` 으로 압축 (4주차 산출물 폴더에 이미 넣어 둠)
2. [Colab](https://colab.research.google.com) → 파일 → 노트북 업로드 → `train_sllm_colab.ipynb` → 런타임 유형 **T4 GPU** → 모두 실행
3. 노트북이 Google Drive `cheongyak-sllm/` 에 저장한 파일을 받아 둔다
   - `cheongyak-sllm-q8_0.gguf`, `Modelfile` → `backend/sllm/ollama/`
   - `sllm_eval_result.json`, `sllm_history.json`, `sllm_curve.png` → `backend/sllm/results/`
4. Ollama에 등록하고 운영 검색까지 포함해 채점
   ```bash
   docker compose --profile llm up -d ollama
   docker compose exec ollama ollama create cheongyak-sllm -f /sllm/Modelfile
   docker compose exec backend python -m scripts.eval_llm_answers --model cheongyak-sllm --set eval/rag_holdout_set.json --limit 20
   ```
5. 쓰기로 하면 `backend/.env` 에 `LLM_FAST_MODEL=cheongyak-sllm` (sLLM이 먼저 답하고, 거절하면 `LLM_MODEL`이 다시 답한다 → `app/services/answer_router.py`)

## 결과

| 같은 시험지 (test 186문항) | 학습 전 | 학습 후 |
|---|---|---|
| 정답률 | 26.3% | 43.9% |
| 근거 번호 정확 | 1.8% | 29.8% |
| 답 없는 질문 거절 | 63.2% | 73.7% |
| 무관한 질문 거절 | 84.2% | 100% |

| 서비스 환경 (PC CPU, 홀드아웃 40문항) | 정답률 | 평균 응답 시간 |
|---|---|---|
| EXAONE 3.5 7.8B만 | 65% | 119.5초 |
| 바로 추출 → sLLM → EXAONE | 65% | 75.5초 |

## 채점 지표 (노트북 9단계 · `sllm_eval_result.json`)

정답률 · 근거 번호 정확 · 잘못 거절 · 답 없는 질문 거절 · 무관한 질문 거절 · 그래프 사실 활용 · 평균 생성 시간 · 평균 답 길이.
정답 판정은 `scripts/eval_llm_answers.py` 와 같다 (띄어쓰기 무시, 4자리 이상 숫자는 숫자만 비교).

## 파일

- `make_notebook.py` → `train_sllm_colab.ipynb` (노트북 셀을 코드로 관리)
- `data/` 학습·검증·시험 데이터, `summary.json`, `extractor_check.json`
- `ollama/` GGUF · Modelfile 넣는 곳 (GGUF는 Git 제외, docker-compose가 Ollama 컨테이너 `/sllm` 에 연결)
- `results/` Colab 채점 결과 · 학습 곡선
