"""질문 분류 (REQ-07, REQ-08, D2). 챗 그래프의 입구(supervisor)에서 쓴다.

출력 (6종)
  listing        열어 둔 공고문에 적힌 내용을 묻는다 → 공고문 검색
  term           제도·용어의 일반적인 뜻을 묻는다 → 용어 설명
  api            나의 조건으로 계산·판단해야 한다 → 자격·가점·대출은 추천/대출 API로 안내
  market_report  지역·기간의 청약 시장 흐름 분석 → 시장 분석 리포트 (분석 에이전트, 5주차)
  my_report      내 조건 전체를 준비 리포트로 정리 → 내 준비 리포트 (작성 에이전트, 5주차)
  other          청약과 무관하다 → 정중히 거절

모델
  RoBERTa  klue/roberta-base 파인튜닝 (intent_roberta.py, 딥러닝 D2). 학습해 둔 모델이 있으면 기본으로 쓴다
  TF-IDF   글자 TF-IDF + 로지스틱 회귀. 비교 기준이자, RoBERTa가 없거나 불러오지 못할 때의 대체 모델
  어느 쪽을 쓸지는 .env의 INTENT_MODEL (auto | roberta | tfidf, 기본 auto)로 정한다.

가점·계약금·한도는 여기서 계산하지 않는다.
학습 문장은 intent_data.py(손으로 쓴 원문) + intent_augment.py(변형), 평가는 scripts/eval_intent.py (시험지: eval/intent_test_set.json).
"""

import logging
from pathlib import Path

import joblib
import sklearn
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import StratifiedGroupKFold, cross_val_score
from sklearn.pipeline import Pipeline

from app.core.config import settings
from app.services import intent_roberta
from app.services.intent_augment import build_augmented

logger = logging.getLogger("app.intent")

INTENT_TERM = "term"
INTENT_LISTING = "listing"
INTENT_API = "api"
INTENT_MARKET_REPORT = "market_report"
INTENT_MY_REPORT = "my_report"
INTENT_OTHER = "other"
LABELS = intent_roberta.LABELS

MODEL_PATH = Path(__file__).resolve().parents[2] / "models" / "intent_clf.joblib"


def _build_pipeline() -> Pipeline:
    return Pipeline(
        [
            # 글자 단위(1~4개 묶음)로 쪼갠다. "접수 기간이"와 "접수 기간은"처럼 조사가 달라도 겹쳐 잡힌다
            ("tfidf", TfidfVectorizer(analyzer="char_wb", ngram_range=(1, 4), sublinear_tf=True)),
            ("clf", LogisticRegression(max_iter=2000, class_weight="balanced", C=10)),
        ]
    )


def train_and_save(path: Path | None = None) -> dict:
    """TF-IDF 모델을 늘린 학습 문장 전체(RoBERTa와 같은 데이터)로 학습해 저장한다.

    정확도는 원문 묶음 단위 5겹 교차검증 값이다 (같은 원문의 변형이 학습·검증에 나뉘지 않게).
    시험지(eval/intent_test_set.json)는 여기서 쓰지 않는다. scripts/eval_intent.py가 따로 채점한다.
    """
    path = path or MODEL_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = build_augmented()
    texts = [r["text"] for r in rows]
    labels = [r["label"] for r in rows]
    groups = [r["group"] for r in rows]
    cv = StratifiedGroupKFold(n_splits=5, shuffle=True, random_state=7)
    scores = cross_val_score(_build_pipeline(), texts, labels, groups=groups, cv=cv, scoring="accuracy")
    pipe = _build_pipeline().fit(texts, labels)
    accuracy = float(scores.mean())
    joblib.dump({"pipeline": pipe, "accuracy": accuracy, "n_samples": len(rows), "labels": LABELS,
                 "sklearn": sklearn.__version__}, path)
    return {"cv_accuracy": round(accuracy, 3), "cv_std": round(float(scores.std()), 3), "n_samples": len(rows), "path": str(path)}


def _load_tfidf() -> Pipeline:
    """저장된 모델을 불러온다. 예전(4종) 모델이거나, 다른 scikit-learn 버전으로 저장했거나, 파일이 없으면 다시 학습한다.

    scikit-learn은 버전이 다르면 저장한 모델을 제대로 읽지 못한다 (예: 1.9에서 저장 → 1.5에서 predict_proba 오류).
    학습은 몇 초면 끝나므로, 맞지 않으면 그 자리에서 다시 만든다.
    """
    if MODEL_PATH.exists():
        try:
            payload = joblib.load(MODEL_PATH)
            if payload.get("labels") == LABELS and payload.get("sklearn") == sklearn.__version__:
                return payload["pipeline"]
            logger.info("TF-IDF 질문 분류 모델을 이 환경(scikit-learn %s)에 맞게 다시 학습합니다.", sklearn.__version__)
        except Exception:
            logger.warning("TF-IDF 질문 분류 모델을 읽지 못해 다시 학습합니다.", exc_info=True)
    train_and_save()
    return joblib.load(MODEL_PATH)["pipeline"]


_pipeline: Pipeline | None = None
_roberta_failed = False


def _tfidf(text: str) -> tuple[str, float]:
    global _pipeline
    if _pipeline is None:
        _pipeline = _load_tfidf()
    probs = _pipeline.predict_proba([text])[0]
    best = int(probs.argmax())
    return str(_pipeline.classes_[best]), round(float(probs[best]), 4)


def active_model() -> str:
    """지금 쓰는 모델 이름: roberta | tfidf."""
    mode = (settings.intent_model or "auto").lower()
    if mode == "tfidf" or _roberta_failed:
        return "tfidf"
    if intent_roberta.deps_available() and intent_roberta.model_ready():
        return "roberta"
    if mode == "roberta":
        logger.warning("INTENT_MODEL=roberta 이지만 학습된 모델이 없어 TF-IDF를 씁니다. python -m scripts.train_intent_roberta 로 학습하세요.")
    return "tfidf"


def classify_intent_detail(question: str) -> dict:
    """{"intent", "confidence", "model"}. RoBERTa가 실패하면 그 뒤로는 TF-IDF로 바꿔 답한다 (서비스는 멈추지 않는다)."""
    global _roberta_failed
    text = (question or "").strip()
    if not text:
        return {"intent": INTENT_TERM, "confidence": 0.0, "model": "none"}
    if active_model() == "roberta":
        try:
            label, prob = intent_roberta.predict([text])[0]
            return {"intent": label, "confidence": prob, "model": "roberta"}
        except Exception:  # 모델 파일이 깨졌거나 메모리 부족 등
            logger.exception("RoBERTa 질문 분류 실패 — TF-IDF로 바꿉니다.")
            _roberta_failed = True
    label, prob = _tfidf(text)
    return {"intent": label, "confidence": prob, "model": "tfidf"}


def classify_intent(question: str) -> str:
    return classify_intent_detail(question)["intent"]
