"""D2 RoBERTa 질문 분류: 학습·저장·예측·대체 경로를 작은 시험용 모델로 확인한다.

실제 klue/roberta-base는 내려받지 않는다. 학습 문장으로 만든 작은 토크나이저와 2층짜리 RoBERTa로
train() → 저장 → predict() → intent_classifier 연결까지 같은 코드가 도는지만 본다 (성능은 보지 않는다).
"""

import json

import pytest

torch = pytest.importorskip("torch")
transformers = pytest.importorskip("transformers")
tokenizers = pytest.importorskip("tokenizers")

from app.core.config import settings  # noqa: E402
from app.services import intent_classifier, intent_roberta  # noqa: E402
from app.services.intent_augment import build_augmented, normalize  # noqa: E402


def _tiny_base(path, rows):
    from tokenizers import Tokenizer, models, pre_tokenizers, trainers
    from transformers import PreTrainedTokenizerFast, RobertaConfig, RobertaForSequenceClassification

    tok = Tokenizer(models.WordPiece(unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    tok.train_from_iterator([r["text"] for r in rows], trainers.WordPieceTrainer(
        vocab_size=400, special_tokens=["[PAD]", "[UNK]", "[CLS]", "[SEP]", "[MASK]"]))
    fast = PreTrainedTokenizerFast(tokenizer_object=tok, unk_token="[UNK]", pad_token="[PAD]", cls_token="[CLS]",
                                   sep_token="[SEP]", mask_token="[MASK]", model_input_names=["input_ids", "attention_mask"])
    fast.save_pretrained(path)
    cfg = RobertaConfig(vocab_size=len(fast), hidden_size=32, num_hidden_layers=2, num_attention_heads=2,
                        intermediate_size=64, max_position_embeddings=80, pad_token_id=fast.pad_token_id, type_vocab_size=1)
    RobertaForSequenceClassification(cfg).save_pretrained(path)
    return str(path)


@pytest.fixture(scope="module")
def trained(tmp_path_factory):
    root = tmp_path_factory.mktemp("roberta")
    rows = [r for r in build_augmented() if r["original"]]  # 원문 276문장만 써서 빨리 돈다
    base = _tiny_base(root / "base", rows)
    out = root / "out"
    result = intent_roberta.train(base, output_dir=out, rows=rows, history_path=root / "history.json",
                                  log=lambda *_: None, epochs=2, batch_size=32, lr=1e-3)
    return out, result, root


def test_train_saves_model_meta_and_history(trained):
    out, result, root = trained
    assert intent_roberta.model_ready(out)
    meta = json.loads((out / "intent_meta.json").read_text(encoding="utf-8"))
    assert meta["labels"] == intent_roberta.LABELS and 1 <= meta["best_epoch"] <= 2
    hist = json.loads((root / "history.json").read_text(encoding="utf-8"))["history"]
    assert [h["epoch"] for h in hist] == list(range(1, len(hist) + 1))
    assert {"train_loss", "val_loss", "val_accuracy", "val_macro_f1"} <= set(hist[0])


def test_predict_returns_known_labels_with_probabilities(trained):
    out, _, _ = trained
    preds = intent_roberta.predict(["접수 기간이 언제야", "점심 뭐 먹지"], model_dir=out)
    assert len(preds) == 2
    for label, prob in preds:
        assert label in intent_roberta.LABELS and 0.0 < prob <= 1.0


def test_classifier_uses_roberta_when_model_is_ready(trained, monkeypatch):
    out, _, _ = trained
    monkeypatch.setattr(intent_roberta, "MODEL_DIR", out)
    monkeypatch.setattr(settings, "intent_model", "auto")
    monkeypatch.setattr(intent_classifier, "_roberta_failed", False)
    detail = intent_classifier.classify_intent_detail("내 조건으로 청약 준비 리포트 만들어줘")
    assert detail["model"] == "roberta" and detail["intent"] in intent_roberta.LABELS


def test_classifier_falls_back_to_tfidf_when_roberta_breaks(trained, monkeypatch):
    out, _, _ = trained
    monkeypatch.setattr(intent_roberta, "MODEL_DIR", out)
    monkeypatch.setattr(settings, "intent_model", "auto")
    monkeypatch.setattr(intent_classifier, "_roberta_failed", False)

    def boom(*_a, **_k):
        raise RuntimeError("모델 파일 손상")

    monkeypatch.setattr(intent_roberta, "predict", boom)
    detail = intent_classifier.classify_intent_detail("중도금이 뭐야")
    assert detail["model"] == "tfidf" and detail["intent"] == "term"


def test_tfidf_setting_forces_baseline(trained, monkeypatch):
    out, _, _ = trained
    monkeypatch.setattr(intent_roberta, "MODEL_DIR", out)
    monkeypatch.setattr(settings, "intent_model", "tfidf")
    assert intent_classifier.active_model() == "tfidf"


def test_validation_split_keeps_each_source_sentence_on_one_side():
    rows = build_augmented()
    train, val = intent_roberta.split_by_group(rows, 0.15, 42)
    assert not ({r["group"] for r in train} & {r["group"] for r in val})
    assert {r["label"] for r in val} == set(intent_roberta.LABELS)  # 종류마다 검증 문장이 있다
    assert {normalize(r["text"]) for r in train}.isdisjoint({normalize(r["text"]) for r in val})


def test_macro_f1():
    assert intent_roberta.macro_f1([0, 1, 1], [0, 1, 1], 2) == 1.0
    assert intent_roberta.macro_f1([0, 0], [1, 1], 2) == 0.0
