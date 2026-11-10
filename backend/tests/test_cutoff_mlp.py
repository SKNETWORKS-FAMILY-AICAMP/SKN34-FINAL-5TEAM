"""커트라인 딥러닝(PyTorch MLP) 후보 테스트. torch가 없는 환경에서는 건너뛴다."""

import io

import joblib
import numpy as np
import pytest

pytest.importorskip("torch")

from app.services import cutoff_model  # noqa: E402
from app.services.cutoff_mlp import TorchMLPRegressor  # noqa: E402


def _data(n=600, seed=0):
    """지역(0~2) + 숫자 2개 + 연도. 커트라인 = 지역별 기준 + 숫자1의 영향 + 잡음."""
    rng = np.random.RandomState(seed)
    region = rng.randint(0, 3, n).astype(float)
    a = rng.normal(0, 1, n)
    b = rng.normal(0, 1, n)
    year = rng.choice([2021, 2022, 2023, 2024], n).astype(float)
    y = 30 + region * 10 + 5 * a + rng.normal(0, 1, n)
    x = np.column_stack([region, a, b, year])
    return x, y


def test_fit_predict_beats_mean_baseline():
    x, y = _data()
    model = TorchMLPRegressor(region_col=0, year_col=3, max_epochs=200, patience=20).fit(x, y)
    pred = model.predict(x)
    assert pred.shape == (len(y),)
    mae_model = np.mean(np.abs(pred - y))
    mae_mean = np.mean(np.abs(y.mean() - y))
    assert mae_model < mae_mean * 0.5  # 평균만 찍는 것보다 확실히 낫다
    assert model.best_epoch_ >= 1
    assert len(model.history_) >= model.best_epoch_


def test_early_stopping_uses_latest_year_as_validation():
    x, y = _data()
    model = TorchMLPRegressor(region_col=0, year_col=3, max_epochs=5, patience=5).fit(x, y)
    assert model.n_val_rows_ == int((x[:, 3] == 2024).sum())
    assert model.n_train_rows_ + model.n_val_rows_ == len(y)


def test_handles_missing_values_and_unseen_region():
    x, y = _data()
    x[::7, 1] = np.nan  # 숫자 빈 값
    model = TorchMLPRegressor(region_col=0, year_col=3, max_epochs=20, patience=5).fit(x, y)
    new = np.array([[np.nan, np.nan, 0.0, 2025.0], [99.0, 0.5, 0.0, 2025.0]])  # 지역 빈 값, 처음 보는 지역
    pred = model.predict(new)
    assert np.all(np.isfinite(pred))


def test_same_seed_gives_same_predictions():
    x, y = _data()
    p1 = TorchMLPRegressor(region_col=0, year_col=3, max_epochs=10, patience=10).fit(x, y).predict(x[:5])
    p2 = TorchMLPRegressor(region_col=0, year_col=3, max_epochs=10, patience=10).fit(x, y).predict(x[:5])
    np.testing.assert_allclose(p1, p2, rtol=1e-5)


def test_joblib_round_trip():
    x, y = _data()
    model = TorchMLPRegressor(region_col=0, year_col=3, max_epochs=10, patience=10).fit(x, y)
    buf = io.BytesIO()
    joblib.dump({"model": model}, buf)
    buf.seek(0)
    loaded = joblib.load(buf)["model"]
    np.testing.assert_allclose(loaded.predict(x[:5]), model.predict(x[:5]), rtol=1e-6)


def test_mlp_is_a_candidate_when_torch_installed():
    candidates = cutoff_model.build_candidates(n_regions=3)
    assert cutoff_model.MLP_NAME in candidates
    assert len(candidates) == 4
