"""질문 분류 모델을 시험지(eval/intent_test_set.json, 6종 120문장)로 채점하고 TF-IDF와 RoBERTa를 비교한다.

시험지는 학습 문장과 겹치지 않게 따로 썼고 모델·설정을 고르는 데 쓰지 않는다
(TF-IDF는 원문 묶음 교차검증, RoBERTa는 묶음 단위 검증 세트로 고른다).

실행: cd backend && python -m scripts.eval_intent [--model tfidf|roberta|both] [--retrain]
  --retrain  TF-IDF를 학습 문장으로 다시 학습·저장한 뒤 채점한다
결과: eval/intent_eval_result.json (TF-IDF), eval/intent_roberta_eval_result.json, eval/intent_compare_result.json
"""

import argparse
import json
import time
from collections import Counter, defaultdict
from pathlib import Path

from app.services import intent_classifier, intent_roberta
from app.services.intent_roberta import LABELS

EVAL_DIR = Path(__file__).resolve().parents[1] / "eval"
TEST_SET = EVAL_DIR / "intent_test_set.json"
RESULT = {"tfidf": EVAL_DIR / "intent_eval_result.json", "roberta": EVAL_DIR / "intent_roberta_eval_result.json"}
COMPARE = EVAL_DIR / "intent_compare_result.json"
NAMES = {"tfidf": "TF-IDF + 로지스틱 회귀 (ML 기준)", "roberta": "klue/roberta-base 파인튜닝 (DL)"}


def _predictor(model: str):
    if model == "tfidf":
        return lambda q: intent_classifier._tfidf(q)[0]
    return lambda q: intent_roberta.predict([q])[0][0]


def evaluate(model: str = "tfidf") -> dict:
    items = json.loads(TEST_SET.read_text(encoding="utf-8"))["items"]
    predict = _predictor(model)
    predict(items[0]["q"])  # 모델 불러오기 시간은 응답 시간에서 뺀다
    started = time.perf_counter()
    rows = [(it["q"], it["label"], predict(it["q"])) for it in items]
    ms = (time.perf_counter() - started) / len(rows) * 1000
    correct = sum(label == pred for _, label, pred in rows)
    confusion = defaultdict(Counter)
    for _, label, pred in rows:
        confusion[label][pred] += 1
    per_class, f1s = {}, []
    for label in LABELS:
        tp = confusion[label][label]
        support = sum(confusion[label].values())
        predicted = sum(confusion[g][label] for g in LABELS)
        prec = tp / predicted if predicted else 0.0
        rec = tp / support if support else 0.0
        f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
        f1s.append(f1)
        per_class[label] = {"맞힘": tp, "전체": support, "정밀도(%)": round(prec * 100, 1), "재현율(%)": round(rec * 100, 1), "F1(%)": round(f1 * 100, 1)}
    return {
        "모델": NAMES[model],
        "시험 문장 수": len(rows),
        "정확도(%)": round(correct / len(rows) * 100, 1),
        "macro-F1(%)": round(sum(f1s) / len(f1s) * 100, 1),
        "문장당 응답 시간(ms)": round(ms, 1),
        "종류별": per_class,
        "혼동표(행=정답, 열=예측)": {label: {pred: confusion[label][pred] for pred in LABELS} for label in LABELS},
        "틀린 문장": [{"문장": q, "정답": label, "예측": pred} for q, label, pred in rows if label != pred],
    }


def _print(result: dict):
    print(f"\n[{result['모델']}] 정확도 {result['정확도(%)']}% · macro-F1 {result['macro-F1(%)']}% · 문장당 {result['문장당 응답 시간(ms)']}ms ({result['시험 문장 수']}문장)")
    for label, v in result["종류별"].items():
        print(f"  {label:14s} {v['맞힘']}/{v['전체']}  F1 {v['F1(%)']}%")
    for w in result["틀린 문장"]:
        print(f"  [{w['정답']} → {w['예측']}] {w['문장']}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--model", choices=["tfidf", "roberta", "both"], default="both")
    parser.add_argument("--retrain", action="store_true")
    args = parser.parse_args(argv)
    if args.retrain:
        print("TF-IDF 학습:", intent_classifier.train_and_save())
    models = ["tfidf", "roberta"] if args.model == "both" else [args.model]
    if "roberta" in models and not (intent_roberta.deps_available() and intent_roberta.model_ready()):
        print("RoBERTa 모델이 아직 없어 건너뜁니다. python -m scripts.train_intent_roberta 로 먼저 학습하세요.")
        models = [m for m in models if m != "roberta"]
    results = {}
    for m in models:
        results[m] = evaluate(m)
        RESULT[m].write_text(json.dumps(results[m], ensure_ascii=False, indent=2), encoding="utf-8")
        _print(results[m])
    if len(results) == 2:
        compare = {m: {k: results[m][k] for k in ("모델", "정확도(%)", "macro-F1(%)", "문장당 응답 시간(ms)")} for m in results}
        compare["종류별 F1(%)"] = {label: {m: results[m]["종류별"][label]["F1(%)"] for m in results} for label in LABELS}
        COMPARE.write_text(json.dumps(compare, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n비교 저장: {COMPARE}")
    return results


if __name__ == "__main__":
    main()
