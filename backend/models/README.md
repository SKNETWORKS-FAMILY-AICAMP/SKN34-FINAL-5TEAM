# 학습한 ML/DL 모델 (4주차 산출물)

청약 플랫폼 All in Home에서 쓰는 학습 모델 3종의 **모델 파일 · 학습 코드 · 불러오기/추론 코드**입니다.
자세한 설명은 산출물 문서 「[데이터 전처리] 학습한 ML·DL 모델」, 성능 비교는 「머신러닝·딥러닝 학습결과서」에 있습니다.

## 모델 3종

| 모델 | 역할 | 최종 구조 | 파일 |
|---|---|---|---|
| ① 당첨 가능성 | 공고 커트라인 범위(분위수 5개) 예측 → 내 가점의 당첨 가능성 % | PyTorch MLP 5개 + HistGradientBoosting 분위수 회귀 하이브리드 (50:50) | `cutoff_quantile.joblib` (대체: `cutoff_reg.joblib` 점추정) |
| ② 공고문 문장 분류 | 공고문 문장 → 요건 11종 (무주택 · 거주 · 소득 · 자산 · 특별공급 · 선정 · 전매 · 금액 · 일정 · 서류 · 기타) | TF-IDF(글자 2~4그램) + 로지스틱 회귀, 확신도 0.55 미만은 키워드 규칙 보완 | `notice_clf.joblib` |
| ③ 질문 의도 분류 | 챗봇 질문 → 의도 6종 (공고 내용 · 용어 · 계산 · 시장 리포트 · 내 리포트 · 무관) | klue/roberta-base 파인튜닝 (대체: TF-IDF + 로지스틱 회귀) | `intent_roberta/` (Git 제외, 약 420MB) · `intent_clf.joblib` |

학습 지표와 학습 곡선: `cutoff_quantile_metrics.json`, `cutoff_reg_metrics.json`, `cutoff_mlp_history.json`, `cutoff_mlp_tuning.json`, `intent_roberta_history.json`, `../eval/*_result.json`

## 입출력

| 모델 | 입력 | 출력 |
|---|---|---|
| ① 당첨 가능성 | 공고 특징 16개 (지역 · 전용면적 · 분양가 · ㎡당 가격 · 세대수 · 규제 여부 · 직전 3년 커트라인 평균 등, `cutoff_model.FEATURES`) | 커트라인 분위수 `[q10, q25, q50, q75, q90]` (0~84점) → `win_probability(가점, q)` |
| ② 공고문 분류 | 문장 목록 `list[str]` | 문장별 `(요건 라벨, 확신도)` |
| ③ 질문 의도 | 질문 1문장 (개인정보를 가린 뒤, 최대 64토큰) | `{"intent": "term", "confidence": 0.98, "model": "roberta"}` |

## 불러오기 · 추론

```bash
cd backend
pip install -r requirements.txt
python -m scripts.demo_models      # DB 없이 3개 모델을 불러와 예시 입력으로 추론
```

```python
import joblib
from app.services import cutoff_model as cm, cutoff_quantile as cq, notice_classifier, intent_classifier

bundle = joblib.load("models/cutoff_quantile.joblib")          # {model, regions, quantiles, name, ...}
q = bundle["model"].predict_quantiles(cm.to_matrix([features], bundle["regions"]))[0]
cq.win_probability(55, q)                                       # 가점 55점의 당첨 가능성

notice_classifier.classify(["총 자산가액 합산기준 34,500만원 이하 …"])   # [("asset", 0.9…)]
intent_classifier.classify_intent_detail("행복주택 자격이 뭐야?")         # RoBERTa가 없으면 TF-IDF로 자동 전환
```

모델은 처음 쓸 때 한 번 불러 메모리에 둡니다. 라이브러리 버전은 `requirements.txt`에 고정했습니다 (scikit-learn 1.5.2 · PyTorch 2.5.1 · Transformers 4.46.3). 버전이 다르면 joblib 파일이 열리지 않을 수 있습니다.

## 전처리 의존성

| 모델 | 추론 때 함께 있어야 하는 것 | 위치 |
|---|---|---|
| ① | 지역 코드 목록, 결측값 중앙값 · 표준화 값, 특징 순서 | joblib 안 `regions` · 모델 객체, `cutoff_model.to_matrix` |
| ② | PDF 텍스트 정리 · 문장 나누기 규칙, 규칙 보완 키워드 | `notice_sentences.py`, `notice_chunker.py` (학습 · 추론 공통) |
| ③ | 개인정보 가리기, 토크나이저 · 라벨 순서 | `pii.py`, `intent_roberta/` 의 tokenizer 파일 · `intent_meta.json` |

## 다시 학습 · 평가

| 모델 | 학습 | 평가 |
|---|---|---|
| ① | `python -m scripts.train_cutoff_quantile` (점추정: `train_cutoff_model`, MLP 탐색: `tune_cutoff_mlp`) | 학습 때 2025년 이후 공고로 시험해 `*_metrics.json`에 기록 |
| ② | `python -m scripts.eval_notice --retrain` | `eval/notice_test_set.json` (192문장) → `eval/notice_eval_result.json` |
| ③ | `python -m scripts.train_intent` · `python -m scripts.train_intent_roberta` | `python -m scripts.eval_intent` (`eval/intent_test_set.json`, 120문장) |

- ①과 ②의 학습은 수집한 공고 · 당첨가점 · 공고문 원문이 들어 있는 PostgreSQL DB가 필요합니다. ③은 `intent_data.py`의 문장만으로 학습합니다.
- 공고문 분류의 학습 보완 라벨(`eval/notice_train_labeled.json`)과 시험 라벨(`eval/notice_test_set.json`)은 LLM(Claude)이 붙인 라벨입니다.
- 서비스 API와 화면에 연결하는 코드(공고 상세 「당첨 가능성」, 공고문 요건 요약, 챗봇)는 이후 웹 애플리케이션 산출물 단계에서 함께 올립니다.
