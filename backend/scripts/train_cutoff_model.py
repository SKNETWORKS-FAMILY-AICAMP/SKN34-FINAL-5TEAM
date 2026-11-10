"""커트라인 회귀 모델을 학습하고 backend/models/cutoff_reg.joblib 에 저장한다.

후보 모델 4종(Ridge·랜덤포레스트·그래디언트 부스팅·PyTorch MLP)과 베이스라인(직전 3년 평균)을 2025년 이후 공고로 채점해 비교하고,
결과는 backend/models/cutoff_reg_metrics.json, MLP 학습 곡선은 cutoff_mlp_history.json 에 남긴다.
torch가 설치되어 있지 않으면 MLP 후보만 빠지고 나머지는 그대로 비교한다.

실행: cd backend && python -m scripts.train_cutoff_model
"""

import json

from app.db.session import SessionLocal
from app.services.cutoff_model import train_and_evaluate


if __name__ == "__main__":
    with SessionLocal() as db:
        report = train_and_evaluate(db)
    print(json.dumps(report, ensure_ascii=False, indent=2))
