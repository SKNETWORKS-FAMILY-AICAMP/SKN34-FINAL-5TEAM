"""커트라인 회귀 모델: 공고(주택형)의 '해당지역 최저 당첨가점'을 예측한다.

probability_estimator.py가 예전에는 "같은 지역 최근 3년 커트라인 평균"만 기준으로 썼다.
이 모듈은 그 평균(과거 기록)에 공고 자체의 특징(면적·분양가·세대수·규제지역 여부 …)을 더해
공고마다 다른 예상 커트라인을 낸다.

데이터 누수 방지
  경쟁률·신청 건수는 접수가 끝나야 알 수 있으므로 특징으로 쓰지 않는다.
  과거 기록 특징(hist_*)은 그 공고 연도 '이전' 3년치만 쓴다. (예: 2025년 공고 → 2022~2024년 기록)

학습:  cd backend && python -m scripts.train_cutoff_model
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import date
from pathlib import Path

import joblib
import numpy as np
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingRegressor, RandomForestRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import Ridge
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.cutoff_mlp import TORCH_AVAILABLE, TorchMLPRegressor

MODELS_DIR = Path(__file__).resolve().parents[2] / "models"
MODEL_PATH = MODELS_DIR / "cutoff_reg.joblib"
METRICS_PATH = MODELS_DIR / "cutoff_reg_metrics.json"
MLP_HISTORY_PATH = MODELS_DIR / "cutoff_mlp_history.json"  # 딥러닝 후보의 에폭별 학습/검증 오차 (학습 곡선)
MLP_NAME = "PyTorch MLP (딥러닝)"

HISTORY_YEARS = 3  # 과거 기록은 직전 3년 (지금 규칙 기반 방식과 같은 기간)
TEST_FROM_YEAR = 2025  # 이 연도부터는 검증용 (학습에 쓰지 않고 채점에만 쓴다)

# 모델에 넣는 특징 순서. 학습과 예측이 같은 순서를 써야 한다.
FEATURES = [
    "region",  # 지역 (범주형, 숫자 코드로 바꿔 넣는다)
    "exclusive_area_sqm",  # 전용면적
    "sale_price",  # 분양가
    "price_per_exclusive_sqm",  # 전용 ㎡당 분양가
    "general_supply_count",  # 일반공급 세대수 (공고에 나오는 값이라 접수 전에 안다)
    "unit_count",  # 공급 세대수
    "is_private",  # 민영 여부
    "is_speculative_area",  # 투기과열지구
    "is_adjusted_area",  # 조정대상지역
    "is_price_capped",  # 분양가상한제
    "is_public_housing_district",  # 공공택지
    "hist_region",  # 같은 지역 직전 3년 커트라인 평균
    "hist_region_area",  # 같은 지역+평형 구간 직전 3년 평균 (= 예전 규칙 기반 방식의 기준값)
    "hist_sigungu",  # 같은 시군구 직전 3년 평균
    "hist_n_region_area",  # 위 평균을 낸 표본 수 (평균을 얼마나 믿을 수 있나)
    "year",  # 공고 연도
]
_REGION_COL = 0

# 학습 데이터: 당첨가점 결과(해당지역) + 같은 주택형의 공고 특징.
# 주택형마다 공고 행 1개만 쓰도록 먼저 묶은 뒤 조인한다 (views.py의 cutoff_stats와 같은 방식).
_TRAINING_SQL = """
WITH units AS (
    SELECT DISTINCT ON (external_id, unit_type)
           external_id, unit_type, sigungu, area_band, is_private, sale_price, price_per_exclusive_sqm,
           general_supply_count, unit_count, is_speculative_area, is_adjusted_area, is_price_capped,
           is_public_housing_district
    FROM listing_features
    WHERE source = 'applyhome'
    ORDER BY external_id, unit_type, id
)
SELECT h.year, h.region_code, u.sigungu,
       coalesce(u.area_band, CASE WHEN h.exclusive_area_sqm IS NULL THEN NULL
                                  WHEN h.exclusive_area_sqm <= 60 THEN '60㎡ 이하'
                                  WHEN h.exclusive_area_sqm <= 85 THEN '60~85㎡'
                                  ELSE '85㎡ 초과' END) AS area_band,
       h.exclusive_area_sqm, u.sale_price, u.price_per_exclusive_sqm, u.general_supply_count, u.unit_count,
       u.is_private, u.is_speculative_area, u.is_adjusted_area, u.is_price_capped, u.is_public_housing_district,
       h.cutoff_score
FROM historical_results h
JOIN units u USING (external_id, unit_type)
WHERE h.result_type = '당첨가점' AND h.cutoff_score IS NOT NULL AND h.category_label = '해당지역'
  AND h.year IS NOT NULL
"""

# 예측할 공고 1건의 특징 (listing_features 행)
_LISTING_SQL = """
SELECT region_code, sigungu, area_band, exclusive_area_sqm, sale_price, price_per_exclusive_sqm,
       general_supply_count, unit_count, is_private, is_speculative_area, is_adjusted_area,
       is_price_capped, is_public_housing_district, house_type, recruit_date
FROM listing_features WHERE id = :id
"""

# 예측 시 과거 기록 특징: cutoff_stats에서 직전 3년 해당지역 커트라인을 표본 수로 가중 평균
_HIST_SQL = """
SELECT sum(avg_cutoff * sample_count) / nullif(sum(sample_count), 0) AS avg, sum(sample_count) AS n
FROM cutoff_stats
WHERE reside_label = '해당지역' AND year BETWEEN :start AND :end AND region_code = :region_code {extra}
"""


def _num(value) -> float:
    """DB 값(None, Decimal, bool)을 모델이 읽는 float로. 없는 값은 NaN (모델이 '모름'으로 처리)."""
    if value is None:
        return np.nan
    return float(value)


# ---------------------------------------------------------------------------
# 학습 데이터 만들기
# ---------------------------------------------------------------------------

def load_training_rows(db: Session) -> list[dict]:
    return [dict(row._mapping) for row in db.execute(text(_TRAINING_SQL))]


def add_history_features(rows: list[dict]) -> None:
    """행마다 '그 공고 연도 이전 3년' 커트라인 평균을 붙인다 (rows를 직접 바꾼다).

    예: 2025년 공고 → 2022~2024년 같은 지역 행들의 평균.
    자기 자신이나 같은 해 결과는 쓰지 않으므로, 실제로 예측할 때와 똑같은 정보만 쓴다.
    """
    # (묶는 기준, 연도)별 커트라인 합계와 개수를 먼저 모아 둔다
    sums: dict[tuple, list[float]] = defaultdict(lambda: [0.0, 0])
    for r in rows:
        score = float(r["cutoff_score"])
        for key in (
            ("region", r["region_code"]),
            ("region_area", r["region_code"], r["area_band"]),
            ("sigungu", r["region_code"], r["sigungu"]),
        ):
            s = sums[(key, r["year"])]
            s[0] += score
            s[1] += 1

    def window(key, year) -> tuple[float, int]:
        total, n = 0.0, 0
        for y in range(year - HISTORY_YEARS, year):  # year는 빼고 직전 3년만
            s = sums.get((key, y))
            if s:
                total += s[0]
                n += s[1]
        return (total / n if n else np.nan), n

    for r in rows:
        y = r["year"]
        r["hist_region"], _ = window(("region", r["region_code"]), y)
        r["hist_region_area"], r["hist_n_region_area"] = window(("region_area", r["region_code"], r["area_band"]), y)
        r["hist_sigungu"] = window(("sigungu", r["region_code"], r["sigungu"]), y)[0] if r["sigungu"] else np.nan


def to_matrix(rows: list[dict], regions: list[str]) -> np.ndarray:
    """dict 행들을 FEATURES 순서의 숫자 배열로 바꾼다. 지역은 regions 목록의 위치 번호로."""
    index = {code: i for i, code in enumerate(regions)}
    out = np.full((len(rows), len(FEATURES)), np.nan)
    for i, r in enumerate(rows):
        for j, name in enumerate(FEATURES):
            if name == "region":
                out[i, j] = index.get(r.get("region_code"), np.nan)  # 처음 보는 지역은 '모름'
            else:
                out[i, j] = _num(r.get(name))
    return out


# ---------------------------------------------------------------------------
# 비교할 후보 모델 (ML 3종 + 딥러닝 1종)
# ---------------------------------------------------------------------------

def _numeric_cols() -> list[int]:
    return [j for j in range(len(FEATURES)) if j != _REGION_COL]


def build_candidates(n_regions: int) -> dict:
    # 1) 선형회귀(Ridge): 가장 단순한 모델. 빈 값은 중앙값으로 채우고, 크기를 맞추고, 지역은 원-핫으로
    ridge = Pipeline([
        ("prep", ColumnTransformer([
            ("region", Pipeline([
                ("fill", SimpleImputer(strategy="constant", fill_value=-1)),
                ("onehot", OneHotEncoder(handle_unknown="ignore")),
            ]), [_REGION_COL]),
            ("num", Pipeline([
                ("fill", SimpleImputer(strategy="median")),
                ("scale", StandardScaler()),
            ]), _numeric_cols()),
        ])),
        ("model", Ridge(alpha=1.0)),
    ])
    # 2) 랜덤포레스트: 나무 여러 그루의 평균. 빈 값은 -1로 채워 '없음'을 따로 구분하게 한다
    forest = Pipeline([
        ("fill", SimpleImputer(strategy="constant", fill_value=-1)),
        ("model", RandomForestRegressor(n_estimators=300, min_samples_leaf=5, n_jobs=-1, random_state=42)),
    ])
    # 3) 그래디언트 부스팅: 앞 나무가 틀린 만큼을 다음 나무가 고쳐 나간다. 빈 값과 지역(범주형)을 직접 처리한다
    boosting = HistGradientBoostingRegressor(
        loss="absolute_error",  # MAE(평균 절대 오차)를 줄이도록 학습
        categorical_features=[_REGION_COL],
        max_iter=500,
        learning_rate=0.05,
        min_samples_leaf=20,
        random_state=42,
    )
    candidates = {"Ridge 선형회귀": ridge, "랜덤포레스트": forest, "그래디언트 부스팅": boosting}
    # 4) 딥러닝(PyTorch MLP): 지역 임베딩 + 은닉층 2개. torch가 없으면 이 후보만 건너뛴다 (cutoff_mlp.py)
    if TORCH_AVAILABLE:
        candidates[MLP_NAME] = TorchMLPRegressor(region_col=_REGION_COL, year_col=FEATURES.index("year"))
    return candidates


# ---------------------------------------------------------------------------
# 평가
# ---------------------------------------------------------------------------

def band(score: float, cutoff: float) -> str:
    """probability_estimator와 같은 상/중/하 규칙."""
    if score >= cutoff * 1.1:
        return "상"
    if score >= cutoff * 0.9:
        return "중"
    return "하"


def band_agreement(actual: np.ndarray, predicted: np.ndarray, scores=range(20, 71)) -> float:
    """가상의 사용자 점수(20~70점)마다, 실제 커트라인으로 낸 상/중/하와 예측으로 낸 상/중/하가 같은 비율."""
    same = total = 0
    for a, p in zip(actual, predicted):
        for s in scores:
            same += band(s, a) == band(s, p)
            total += 1
    return same / total


def metrics(actual: np.ndarray, predicted: np.ndarray) -> dict:
    return {
        "MAE": round(float(mean_absolute_error(actual, predicted)), 2),
        "RMSE": round(float(np.sqrt(mean_squared_error(actual, predicted))), 2),
        "R2": round(float(r2_score(actual, predicted)), 3),
        "band_agreement": round(band_agreement(actual, predicted), 4),
    }


def train_and_evaluate(db: Session, save: bool = True) -> dict:
    """후보 모델을 학습·검증하고, 가장 오차가 작은 모델을 전체 데이터로 다시 학습해 저장한다."""
    rows = load_training_rows(db)
    add_history_features(rows)

    train = [r for r in rows if r["year"] < TEST_FROM_YEAR]
    test = [r for r in rows if r["year"] >= TEST_FROM_YEAR]
    regions = sorted({r["region_code"] for r in train if r["region_code"]})
    x_train, x_test = to_matrix(train, regions), to_matrix(test, regions)
    y_train = np.array([float(r["cutoff_score"]) for r in train])
    y_test = np.array([float(r["cutoff_score"]) for r in test])

    # 베이스라인 = 예전 규칙 기반 방식: 지역+평형 직전 3년 평균, 없으면 지역 직전 3년 평균
    baseline = np.array([
        r["hist_region_area"] if not np.isnan(r["hist_region_area"]) else r["hist_region"] for r in test
    ])
    has_base = ~np.isnan(baseline)  # 베이스라인은 과거 기록이 없으면 "데이터 부족"이라 값을 못 낸다

    results = {
        "베이스라인 (직전 3년 평균)": {
            **metrics(y_test[has_base], baseline[has_base]),
            "coverage": round(float(has_base.mean()), 4),
        }
    }
    fitted = {}
    for name, model in build_candidates(len(regions)).items():
        model.fit(x_train, y_train)
        pred = model.predict(x_test)
        fitted[name] = model
        # 공정하게 베이스라인이 값을 낸 같은 공고들로 비교한다
        results[name] = {**metrics(y_test[has_base], pred[has_base]), "coverage": 1.0}
        results[name]["MAE_all_test"] = round(float(mean_absolute_error(y_test, pred)), 2)
        if hasattr(model, "history_"):  # 딥러닝 후보: 몇 에폭에서 멈췄는지 함께 남긴다
            results[name]["best_epoch"] = model.best_epoch_
            results[name]["epochs_run"] = len(model.history_)
            results[name]["early_stop_val_MAE"] = model.best_val_mae_

    best = min(fitted, key=lambda n: results[n]["MAE"])

    # 그래디언트 부스팅 특징 중요도 대신, 모델 종류와 관계없이 쓸 수 있는 '순열 중요도'
    from sklearn.inspection import permutation_importance
    imp = permutation_importance(
        fitted[best], x_test[has_base], y_test[has_base],
        scoring="neg_mean_absolute_error", n_repeats=5, random_state=42,
    )
    importance = sorted(
        ({"feature": FEATURES[j], "mae_increase": round(float(imp.importances_mean[j]), 3)} for j in range(len(FEATURES))),
        key=lambda d: -d["mae_increase"],
    )

    # 연도별 오차 (검증 기간 안에서)
    by_year = {}
    for y in sorted({r["year"] for r in test}):
        mask = np.array([r["year"] == y for r in test]) & has_base
        by_year[str(y)] = {
            "n": int(mask.sum()),
            "baseline_MAE": round(float(mean_absolute_error(y_test[mask], baseline[mask])), 2),
            "model_MAE": round(float(mean_absolute_error(y_test[mask], fitted[best].predict(x_test[mask]))), 2),
        }

    report = {
        "trained_at": date.today().isoformat(),
        "n_rows": len(rows),
        "n_train": len(train),
        "n_test": len(test),
        "n_test_compared": int(has_base.sum()),
        "train_years": f"{min(r['year'] for r in train)}~{TEST_FROM_YEAR - 1}",
        "test_years": f"{TEST_FROM_YEAR}~{max(r['year'] for r in test)}",
        "target_mean": round(float(np.mean([float(r["cutoff_score"]) for r in rows])), 2),
        "target_std": round(float(np.std([float(r["cutoff_score"]) for r in rows])), 2),
        "results": results,
        "best_model": best,
        "importance": importance,
        "by_year": by_year,
        "features": FEATURES,
    }

    if save:
        # 운영용은 검증 기간까지 포함한 전체 데이터로 다시 학습한다 (가장 최근 경향을 반영)
        all_regions = sorted({r["region_code"] for r in rows if r["region_code"]})
        final = build_candidates(len(all_regions))[best]
        final.fit(to_matrix(rows, all_regions), np.array([float(r["cutoff_score"]) for r in rows]))
        MODELS_DIR.mkdir(parents=True, exist_ok=True)
        joblib.dump({"model": final, "regions": all_regions, "name": best, "features": FEATURES}, MODEL_PATH)
        METRICS_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        if MLP_NAME in fitted:
            mlp = fitted[MLP_NAME]
            MLP_HISTORY_PATH.write_text(json.dumps({
                "설명": "검증 기간(2025~) 비교 때 학습한 MLP의 에폭별 오차. val은 학습 데이터 안의 가장 최근 연도(조기 종료용)",
                "params": {k: (list(v) if isinstance(v, tuple) else v) for k, v in mlp.get_params().items()},
                "n_train_rows": mlp.n_train_rows_,
                "n_val_rows": mlp.n_val_rows_,
                "best_epoch": mlp.best_epoch_,
                "history": mlp.history_,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


# ---------------------------------------------------------------------------
# 예측 (probability_estimator.py에서 사용)
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)
_bundle: dict | None = None


def _load_bundle() -> dict | None:
    """저장된 모델을 한 번만 읽는다. 파일이 없거나 읽을 수 없으면 None (→ 예전 평균 방식으로 대체).

    scikit-learn 버전이 저장할 때와 다르면 읽지 못한다 (Docker 1.5.2 기준으로 저장).
    """
    global _bundle
    if _bundle is None and MODEL_PATH.exists():
        try:
            _bundle = joblib.load(MODEL_PATH)
        except Exception as exc:
            logger.warning("커트라인 모델을 읽지 못해 평균 방식으로 대체: %s", exc)
            _bundle = {}
    return _bundle or None


def _history(db: Session, region_code: str, year: int, extra: str = "", **params) -> tuple[float, float]:
    row = db.execute(
        text(_HIST_SQL.format(extra=extra)),
        {"start": year - HISTORY_YEARS, "end": year - 1, "region_code": region_code, **params},
    ).one()
    return _num(row.avg), _num(row.n)


def predict_cutoff(db: Session, listing_id: int) -> float | None:
    """공고 1건의 예상 커트라인. 모델이 없거나 APT 분양이 아니면 None."""
    bundle = _load_bundle()
    if bundle is None:
        return None
    row = db.execute(text(_LISTING_SQL), {"id": listing_id}).mappings().first()
    # 학습 데이터가 청약홈 APT 가점 결과뿐이라 임대·오피스텔 등에는 쓰지 않는다
    if row is None or row["house_type"] != "APT" or not row["region_code"]:
        return None

    features = dict(row)
    year = row["recruit_date"].year if row["recruit_date"] else date.today().year
    features["year"] = year
    features["hist_region"], _ = _history(db, row["region_code"], year)
    features["hist_region_area"], features["hist_n_region_area"] = _history(
        db, row["region_code"], year, "AND area_band = :area_band", area_band=row["area_band"]
    )
    features["hist_sigungu"] = (
        _history(db, row["region_code"], year, "AND sigungu = :sigungu", sigungu=row["sigungu"])[0]
        if row["sigungu"] else np.nan
    )
    x = to_matrix([features], bundle["regions"])
    return float(bundle["model"].predict(x)[0])
