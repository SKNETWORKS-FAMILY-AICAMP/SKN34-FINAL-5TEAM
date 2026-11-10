"""공고문 문장 분류 채점 (규칙 · TF-IDF · RoBERTa).

실행:  docker compose exec backend python -m scripts.eval_notice --retrain     (TF-IDF를 DB 공고문으로 다시 학습한 뒤 채점)
       docker compose exec backend python -m scripts.eval_notice --model all  (지금 모델로 채점만)

시험지: eval/notice_test_set.json (학습에 쓰지 않은 공고문 19건의 문장, LLM(Claude)이 붙인 라벨)
결과:   eval/notice_eval_result.json (모델별 정확도·macro-F1·종류별 F1·혼동표·틀린 문장)
"""

import argparse
import json
import time
from pathlib import Path

from app.services import notice_classifier as nc
from app.services.notice_sentences import LABEL_NAME, LABELS

OUT = Path(__file__).resolve().parents[1] / "eval" / "notice_eval_result.json"
NAMES = {"rules": "키워드 규칙 (기준)", "tfidf": "TF-IDF + 로지스틱 회귀 (ML)", "roberta": "klue/roberta-base 파인튜닝 (DL)"}


def evaluate(model: str, items: list[dict]) -> dict:
    texts, golds = [i["text"] for i in items], [i["label"] for i in items]
    nc.classify(texts[:2], model)   # 불러오기 시간은 빼고 잰다
    started = time.time()
    preds = [label for label, _ in nc.classify(texts, model)]
    ms = (time.time() - started) * 1000 / max(1, len(texts))
    per = {}
    for label in LABELS:
        tp = sum(g == label and p == label for g, p in zip(golds, preds))
        fp = sum(g != label and p == label for g, p in zip(golds, preds))
        fn = sum(g == label and p != label for g, p in zip(golds, preds))
        prec = tp / (tp + fp) if tp + fp else 0.0
        rec = tp / (tp + fn) if tp + fn else 0.0
        per[label] = {"이름": LABEL_NAME[label], "맞힘": tp, "전체": tp + fn, "정밀도(%)": round(100 * prec, 1), "재현율(%)": round(100 * rec, 1),
                      "F1(%)": round(100 * (2 * prec * rec / (prec + rec) if prec + rec else 0.0), 1)}
    present = [l for l in LABELS if per[l]["전체"]]
    return {
        "모델": NAMES[model], "시험 문장 수": len(items),
        "정확도(%)": round(100 * sum(g == p for g, p in zip(golds, preds)) / len(items), 1),
        "macro-F1(%)": round(sum(per[l]["F1(%)"] for l in present) / len(present), 1),
        "문장당 시간(ms)": round(ms, 2), "종류별": per,
        "혼동표(행=정답, 열=예측)": {g: {p: sum(1 for a, b in zip(golds, preds) if a == g and b == p) for p in LABELS} for g in LABELS},
        "틀린 문장": [{"문장": t[:120], "정답": g, "예측": p} for t, g, p in zip(texts, golds, preds) if g != p],
    }


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--model", choices=["rules", "tfidf", "roberta", "all"], default="all")
    p.add_argument("--retrain", action="store_true", help="TF-IDF를 DB 공고문으로 다시 학습한다")
    args = p.parse_args(argv)
    test = nc.load_test_set()
    if args.retrain:
        from app.db.session import SessionLocal
        with SessionLocal() as db:
            rows = nc.build_training(nc.load_documents(db), test)
        info = nc.train_tfidf(rows)
        print(f"TF-IDF 학습: {info['n_samples']}문장 → {info['path']}")
    models = ["rules", "tfidf", "roberta"] if args.model == "all" else [args.model]
    if "roberta" in models and not nc.roberta_ready():
        print("RoBERTa 모델이 없어 건너뜁니다 (python -m scripts.train_notice_roberta).")
        models.remove("roberta")
    if "tfidf" in models and nc._load_tfidf() is None:
        print("TF-IDF 모델이 없어 건너뜁니다 (--retrain).")
        models.remove("tfidf")
    results = {m: evaluate(m, test["items"]) for m in models}
    for m, r in results.items():
        print(f"\n[{r['모델']}] 정확도 {r['정확도(%)']}% · macro-F1 {r['macro-F1(%)']}% · 문장당 {r['문장당 시간(ms)']}ms ({r['시험 문장 수']}문장)")
        for label, v in r["종류별"].items():
            if v["전체"]:
                print(f"  {label:12} {v['맞힘']:>2}/{v['전체']:<2} F1 {v['F1(%)']}%")
    previous = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    previous.update(results)
    OUT.write_text(json.dumps(previous, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n저장: {OUT}")
    return results


if __name__ == "__main__":
    main()
