"""D2 질문 의도 분류 RoBERTa 파인튜닝.

실행 (Docker):  docker compose exec backend python -m scripts.train_intent_roberta
실행 (로컬):    cd backend && python -m scripts.train_intent_roberta

처음 실행하면 Hugging Face에서 klue/roberta-base(약 440MB)를 내려받는다. CPU로 15~30분 걸린다.
결과
  backend/models/intent_roberta/          학습한 모델 (Git에 올리지 않는다)
  backend/models/intent_roberta_history.json   에폭별 손실·검증 점수 (학습 곡선)
끝나면 이어서 시험지로 TF-IDF와 비교 채점한다 (--no-eval 로 끌 수 있다).
"""

import argparse

from app.services import intent_roberta


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--base", default=intent_roberta.BASE_MODEL, help="기반 모델 (기본 klue/roberta-base)")
    p.add_argument("--epochs", type=int, default=intent_roberta.DEFAULTS["epochs"])
    p.add_argument("--lr", type=float, default=intent_roberta.DEFAULTS["lr"])
    p.add_argument("--batch-size", type=int, default=intent_roberta.DEFAULTS["batch_size"])
    p.add_argument("--seed", type=int, default=intent_roberta.DEFAULTS["seed"])
    p.add_argument("--no-eval", action="store_true", help="학습 뒤 시험지 채점을 건너뛴다")
    args = p.parse_args()

    result = intent_roberta.train(args.base, epochs=args.epochs, lr=args.lr, batch_size=args.batch_size, seed=args.seed)
    meta = result["meta"]
    print(f"\n저장: {intent_roberta.MODEL_DIR}  (가장 좋은 에폭 {meta['best_epoch']}, 검증 macro-F1 {meta['best_val_macro_f1']}, {meta['train_seconds']}초)")
    if not args.no_eval:
        from scripts.eval_intent import main as eval_main

        eval_main(["--model", "both"])


if __name__ == "__main__":
    main()
