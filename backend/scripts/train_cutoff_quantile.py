"""커트라인 '범위' 모델(분위수 회귀)을 학습하고 backend/models/cutoff_quantile.joblib 에 저장한다.

후보: 베이스라인 · 그래디언트 부스팅 분위수 회귀(ML) · PyTorch MLP 분위수 회귀 5개 평균(DL) · 둘을 섞은 하이브리드.
2020~2024년으로 학습하고 2025년 이후 공고로 채점해 pinball loss가 가장 낮은 모델을 전체 데이터로 다시 학습해 저장한다.
결과: backend/models/cutoff_quantile_metrics.json  (CPU 약 15~25분)

실행: cd backend && python -m scripts.train_cutoff_quantile [--force hybrid|mlp|boosting|baseline]
"""

import argparse
import json

from app.db.session import SessionLocal
from app.services.cutoff_quantile import train_and_evaluate


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", choices=["hybrid", "mlp", "boosting", "baseline"])
    args = parser.parse_args()
    with SessionLocal() as db:
        report = train_and_evaluate(db, force=args.force)
    report.pop("history", None)
    print(json.dumps(report, ensure_ascii=False, indent=2))
