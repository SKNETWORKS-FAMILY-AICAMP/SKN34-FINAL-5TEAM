"""D2 질문 의도 분류 — klue/roberta-base 파인튜닝 (딥러닝).

챗 그래프의 supervisor가 질문을 6종류로 나눌 때 쓴다. TF-IDF + 로지스틱 회귀(intent_classifier.py)는
비교 기준이자, 이 모델이 없거나(학습 전·torch 없음) 불러오지 못할 때의 대체 모델로 남는다.

  학습   python -m scripts.train_intent_roberta          (기본: klue/roberta-base, CPU 약 15~30분)
  평가   python -m scripts.eval_intent --model both       (시험지 120문장으로 TF-IDF와 비교)
  저장   backend/models/intent_roberta/                   (약 440MB, Git에는 올리지 않는다)

데이터 나누기
  학습 문장은 intent_augment.py로 늘린 1,080개. 원문 하나와 그 변형은 같은 묶음이라, 검증용(종류별 원문의 약 15%)은
  묶음째로 떼어 둔다. 검증 점수(macro-F1)로 가장 좋은 에폭을 고르고(조기 종료), 시험지는 모델을 고르는 데 쓰지 않는다.
"""

import json
import math
import os
import random
import threading
import time
from datetime import datetime
from pathlib import Path

from app.services.intent_augment import build_augmented

LABELS = ["listing", "term", "api", "market_report", "my_report", "other"]
BASE_MODEL = "klue/roberta-base"
MODELS_DIR = Path(__file__).resolve().parents[2] / "models"
MODEL_DIR = MODELS_DIR / "intent_roberta"
HISTORY_PATH = MODELS_DIR / "intent_roberta_history.json"  # 에폭별 손실·검증 점수 (작아서 Git에 올린다)

DEFAULTS = {"max_len": 64, "batch_size": 16, "lr": 3e-5, "epochs": 6, "warmup_ratio": 0.1, "weight_decay": 0.01,
            "patience": 2, "val_ratio": 0.15, "seed": 42}


def deps_available() -> bool:
    try:
        import torch  # noqa: F401
        import transformers  # noqa: F401
    except ImportError:
        return False
    return True


META_NAME = "intent_meta.json"


def model_ready(model_dir: Path | None = None, meta_name: str = META_NAME) -> bool:
    d = model_dir or MODEL_DIR
    return (d / "config.json").exists() and (d / meta_name).exists()


# ---------------------------------------------------------------------------
# 학습
# ---------------------------------------------------------------------------

def split_by_group(rows: list[dict], val_ratio: float, seed: int, labels: list[str] | None = None) -> tuple[list[dict], list[dict]]:
    """종류마다 원문 묶음의 val_ratio만큼을 검증용으로 뗀다 (변형이 학습·검증에 나뉘어 들어가지 않게)."""
    rng = random.Random(seed)
    val_groups: set = set()
    for label in labels or LABELS:
        groups = sorted({r["group"] for r in rows if r["label"] == label})
        rng.shuffle(groups)
        val_groups.update(groups[: max(1, round(len(groups) * val_ratio))])
    train = [r for r in rows if r["group"] not in val_groups]
    val = [r for r in rows if r["group"] in val_groups]
    return train, val


def macro_f1(golds: list[int], preds: list[int], n: int) -> float:
    f1s = []
    for c in range(n):
        tp = sum(1 for g, p in zip(golds, preds) if g == c and p == c)
        fp = sum(1 for g, p in zip(golds, preds) if g != c and p == c)
        fn = sum(1 for g, p in zip(golds, preds) if g == c and p != c)
        prec = tp / (tp + fp) if tp + fp else 0.0
        rec = tp / (tp + fn) if tp + fn else 0.0
        f1s.append(2 * prec * rec / (prec + rec) if prec + rec else 0.0)
    return sum(f1s) / n


def train(base_model: str = BASE_MODEL, output_dir: Path | None = None, rows: list[dict] | None = None,
          history_path: Path | None = None, log=print, labels: list[str] | None = None, meta_name: str = META_NAME,
          split=None, **overrides) -> dict:
    """파인튜닝하고 검증 점수가 가장 좋았던 에폭의 가중치를 output_dir에 저장한다.

    labels·meta_name·split 을 바꾸면 다른 분류 문제(예: 공고문 문장 분류, notice_classifier.py)에도 그대로 쓴다.
    split(rows, val_ratio, seed) -> (학습, 검증). 없으면 묶음(group) 단위로 나눈다.
    """
    LABELS = labels or globals()["LABELS"]
    import torch
    from torch.utils.data import DataLoader
    from transformers import AutoModelForSequenceClassification, AutoTokenizer, get_linear_schedule_with_warmup

    hp = {**DEFAULTS, **overrides}
    out = Path(output_dir or MODEL_DIR)
    hist_path = Path(history_path or HISTORY_PATH)
    random.seed(hp["seed"])
    torch.manual_seed(hp["seed"])
    torch.set_num_threads(max(1, os.cpu_count() or 1))

    rows = rows if rows is not None else build_augmented(seed=hp["seed"])
    train_rows, val_rows = (split or (lambda r, v, sd: split_by_group(r, v, sd, LABELS)))(rows, hp["val_ratio"], hp["seed"])
    label2id = {l: i for i, l in enumerate(LABELS)}
    log(f"학습 {len(train_rows)}문장 · 검증 {len(val_rows)}문장 (원문 묶음 단위로 분리) · 기반 모델 {base_model}")

    tokenizer = AutoTokenizer.from_pretrained(base_model)
    model = AutoModelForSequenceClassification.from_pretrained(
        base_model, num_labels=len(LABELS), id2label=dict(enumerate(LABELS)), label2id=label2id,
        ignore_mismatched_sizes=True)

    def collate(batch):
        enc = tokenizer([r["text"] for r in batch], padding=True, truncation=True, max_length=hp["max_len"],
                        return_tensors="pt", return_token_type_ids=False)
        enc["labels"] = torch.tensor([label2id[r["label"]] for r in batch])
        return enc

    g = torch.Generator().manual_seed(hp["seed"])
    train_dl = DataLoader(train_rows, batch_size=hp["batch_size"], shuffle=True, collate_fn=collate, generator=g)
    val_dl = DataLoader(val_rows, batch_size=64, shuffle=False, collate_fn=collate)

    no_decay = ("bias", "LayerNorm.weight", "layer_norm")
    params = [
        {"params": [p for n, p in model.named_parameters() if not any(k in n for k in no_decay)], "weight_decay": hp["weight_decay"]},
        {"params": [p for n, p in model.named_parameters() if any(k in n for k in no_decay)], "weight_decay": 0.0},
    ]
    optim = torch.optim.AdamW(params, lr=hp["lr"])
    total = len(train_dl) * hp["epochs"]
    sched = get_linear_schedule_with_warmup(optim, math.ceil(total * hp["warmup_ratio"]), total)

    history, best, best_epoch, stale = [], -1.0, 0, 0
    started = time.time()
    for epoch in range(1, hp["epochs"] + 1):
        model.train()
        loss_sum, n = 0.0, 0
        for batch in train_dl:
            optim.zero_grad()
            loss = model(**batch).loss
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optim.step()
            sched.step()
            loss_sum += loss.item() * len(batch["labels"])
            n += len(batch["labels"])

        model.eval()
        golds, preds, val_loss, vn = [], [], 0.0, 0
        with torch.no_grad():
            for batch in val_dl:
                outp = model(**batch)
                val_loss += outp.loss.item() * len(batch["labels"])
                vn += len(batch["labels"])
                preds += outp.logits.argmax(-1).tolist()
                golds += batch["labels"].tolist()
        acc = sum(g_ == p for g_, p in zip(golds, preds)) / len(golds)
        f1 = macro_f1(golds, preds, len(LABELS))
        row = {"epoch": epoch, "train_loss": round(loss_sum / n, 4), "val_loss": round(val_loss / vn, 4),
               "val_accuracy": round(acc, 4), "val_macro_f1": round(f1, 4), "elapsed_sec": round(time.time() - started)}
        history.append(row)
        log(f"에폭 {epoch}: 학습 손실 {row['train_loss']} · 검증 손실 {row['val_loss']} · 검증 정확도 {acc:.3f} · macro-F1 {f1:.3f} ({row['elapsed_sec']}초)")
        if f1 > best:
            best, best_epoch, stale = f1, epoch, 0
            out.mkdir(parents=True, exist_ok=True)
            model.save_pretrained(out)
            tokenizer.save_pretrained(out)
        else:
            stale += 1
            if stale >= hp["patience"]:
                log(f"검증 macro-F1이 {hp['patience']}에폭 동안 좋아지지 않아 멈춥니다 (가장 좋은 에폭 {best_epoch}).")
                break

    meta = {"labels": LABELS, "base_model": base_model, "best_epoch": best_epoch, "best_val_macro_f1": round(best, 4),
            "n_train": len(train_rows), "n_val": len(val_rows), "hyperparams": hp,
            "trained_at": datetime.now().isoformat(timespec="seconds"), "train_seconds": round(time.time() - started)}
    (out / meta_name).write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    hist_path.parent.mkdir(parents=True, exist_ok=True)
    hist_path.write_text(json.dumps({"meta": meta, "history": history}, ensure_ascii=False, indent=2), encoding="utf-8")
    _loaded.pop(out, None)  # 새로 학습했으면 다음 예측 때 다시 불러온다
    return {"meta": meta, "history": history}


# ---------------------------------------------------------------------------
# 예측 (서버)
# ---------------------------------------------------------------------------

_loaded: dict = {}   # 모델 폴더 → (토크나이저, 모델, meta). 질문 분류와 공고문 분류 모델을 함께 올려 둔다
_lock = threading.Lock()


def _load(model_dir: Path, meta_name: str = META_NAME):
    with _lock:
        if model_dir not in _loaded:
            import torch
            from transformers import AutoModelForSequenceClassification, AutoTokenizer

            tok = AutoTokenizer.from_pretrained(model_dir)
            model = AutoModelForSequenceClassification.from_pretrained(model_dir)
            model.eval()
            meta = json.loads((model_dir / meta_name).read_text(encoding="utf-8"))
            torch.set_num_threads(max(1, min(4, os.cpu_count() or 1)))
            _loaded[model_dir] = (tok, model, meta)
        return _loaded[model_dir]


def predict(texts: list[str], model_dir: Path | None = None, meta_name: str = META_NAME, batch_size: int = 32) -> list[tuple[str, float]]:
    """[(라벨, 확률)]. 확률은 softmax 최댓값이다. 문장이 많으면 batch_size씩 나눠 계산한다."""
    import torch

    tok, model, meta = _load(Path(model_dir or MODEL_DIR), meta_name)
    labels, out = meta["labels"], []
    for start in range(0, len(texts), batch_size):
        enc = tok(texts[start:start + batch_size], padding=True, truncation=True, max_length=meta["hyperparams"]["max_len"],
                  return_tensors="pt", return_token_type_ids=False)
        with torch.no_grad():
            probs = torch.softmax(model(**enc).logits, dim=-1)
        out += [(labels[int(i)], round(float(p), 4)) for p, i in zip(*probs.max(dim=-1))]
    return out
