"""커트라인 딥러닝(MLP) 하이퍼파라미터 비교.

검증 기간(2025~) 데이터는 쓰지 않는다. 학습 기간(2020~2024) 안에서 가장 최근 연도(2024)를 검증용으로 떼어
조기 종료 시점의 검증 MAE로만 설정을 고른다. 고른 설정은 cutoff_mlp.TorchMLPRegressor 기본값에 반영한다.
(검증 기간 점수를 보고 설정을 고르면 그 점수가 실제보다 좋게 나오는 '누수'가 생긴다)

실행: cd backend && python -m scripts.tune_cutoff_mlp
결과: backend/models/cutoff_mlp_tuning.json
"""

import itertools
import json
from datetime import date

import numpy as np

from app.db.session import SessionLocal
from app.services import cutoff_model as cm
from app.services.cutoff_mlp import TorchMLPRegressor

GRID = {
    "lr": [1e-3, 3e-4],
    "weight_decay": [1e-4, 1e-2],
    "dropout": [0.1, 0.3],
    "hidden": [(128, 64), (64, 32)],
}


def main() -> None:
    with SessionLocal() as db:
        rows = cm.load_training_rows(db)
    cm.add_history_features(rows)
    train = [r for r in rows if r["year"] < cm.TEST_FROM_YEAR]
    regions = sorted({r["region_code"] for r in train if r["region_code"]})
    x = cm.to_matrix(train, regions)
    y = np.array([float(r["cutoff_score"]) for r in train])
    year_col = cm.FEATURES.index("year")

    trials = []
    for lr, wd, dropout, hidden in itertools.product(*GRID.values()):
        model = TorchMLPRegressor(
            region_col=cm._REGION_COL, year_col=year_col, lr=lr, weight_decay=wd, dropout=dropout, hidden=hidden
        ).fit(x, y)
        trial = {
            "lr": lr, "weight_decay": wd, "dropout": dropout, "hidden": list(hidden),
            "val_MAE": model.best_val_mae_, "best_epoch": model.best_epoch_, "epochs_run": len(model.history_),
        }
        trials.append(trial)
        print(trial)

    trials.sort(key=lambda t: t["val_MAE"])
    report = {
        "tuned_at": date.today().isoformat(),
        "설명": "학습 기간 안 가장 최근 연도를 검증용으로 쓴 조기 종료 MAE. 2025~ 검증 기간은 사용하지 않음",
        "n_train_rows": len(train),
        "trials": trials,
    }
    cm.MODELS_DIR.mkdir(parents=True, exist_ok=True)
    path = cm.MODELS_DIR / "cutoff_mlp_tuning.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("저장:", path)


if __name__ == "__main__":
    main()
