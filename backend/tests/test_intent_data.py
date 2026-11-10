import json
from pathlib import Path

from app.services import intent_classifier
from app.services.intent_augment import TARGET_PER_LABEL, build_augmented, normalize
from app.services.intent_data import API, LISTING, MARKET_REPORT, MY_REPORT, OTHER, TERM, TRAINING

LABELS = ("listing", "term", "api", "market_report", "my_report", "other")

TEST_SET = Path(__file__).resolve().parents[1] / "eval" / "intent_test_set.json"


def _questions(label: str) -> list[str]:
    items = json.loads(TEST_SET.read_text(encoding="utf-8"))["items"]
    return [it["q"] for it in items if it["label"] == label]


def test_test_set_never_leaks_into_training():
    """시험지의 문장을 학습에 쓰면 시험이 아니게 된다."""
    test = {it["q"] for it in json.loads(TEST_SET.read_text(encoding="utf-8"))["items"]}
    assert not (test & {q for q, _ in TRAINING})


def test_training_has_no_duplicates_and_balanced_classes():
    questions = [q for q, _ in TRAINING]
    assert len(questions) == len(set(questions))
    sizes = [len(LISTING), len(TERM), len(API), len(MARKET_REPORT), len(MY_REPORT), len(OTHER)]
    assert min(sizes) >= 40 and max(sizes) - min(sizes) <= 8  # 한 종류가 압도하지 않게


def test_test_set_has_equal_sized_classes():
    assert {len(_questions(label)) for label in LABELS} == {20}


def test_augmented_data_is_balanced_and_never_touches_the_test_set():
    rows = build_augmented()
    counts = {label: sum(r["label"] == label for r in rows) for label in LABELS}
    assert set(counts.values()) == {TARGET_PER_LABEL}
    test = {normalize(it["q"]) for it in json.loads(TEST_SET.read_text(encoding="utf-8"))["items"]}
    assert not test & {normalize(r["text"]) for r in rows}  # 띄어쓰기·문장부호만 다른 것도 막는다
    assert len({normalize(r["text"]) for r in rows}) == len(rows)
    originals = {q: label for q, label in TRAINING}
    for r in rows:  # 변형은 원문과 같은 라벨이다
        assert originals[TRAINING[r["group"]][0]] == r["label"]


def test_augmentation_is_reproducible():
    assert build_augmented(seed=42) == build_augmented(seed=42)


def _tfidf(q):
    return intent_classifier._tfidf(q)[0]


def test_tfidf_can_output_all_six_intents():
    outputs = {_tfidf(q) for q in ("접수 기간이 언제야", "중도금이 뭐야", "내 가점 계산해줘", "서울 청약 경쟁률 추이 분석해줘",
                                   "내 조건으로 준비 리포트 만들어줘", "파이썬 문법 알려줘")}
    assert outputs == set(LABELS)


def test_tfidf_accuracy_on_held_out_test_set_does_not_regress():
    """TF-IDF 기준 모델의 시험지 정확도가 크게 떨어지지 않았는지 확인한다 (6종 120문장, 현재 90.8%)."""
    items = json.loads(TEST_SET.read_text(encoding="utf-8"))["items"]
    correct = sum(_tfidf(it["q"]) == it["label"] for it in items)
    assert correct / len(items) >= 0.85


def test_tfidf_model_saved_by_another_sklearn_version_is_retrained(tmp_path, monkeypatch):
    """다른 scikit-learn 버전으로 저장한 파일은 읽지 않고 이 환경에서 다시 학습한다 (Docker 1.5.2 ↔ 로컬 1.9 문제)."""
    import joblib

    path = tmp_path / "intent_clf.joblib"
    monkeypatch.setattr(intent_classifier, "MODEL_PATH", path)
    joblib.dump({"pipeline": None, "labels": list(LABELS), "sklearn": "0.0.0"}, path)
    pipe = intent_classifier._load_tfidf()
    assert pipe is not None and joblib.load(path)["sklearn"] != "0.0.0"
