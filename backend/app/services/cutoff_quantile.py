"""당첨 가능성 예측 (D1 확장): 커트라인을 '한 숫자'가 아니라 '범위(분위수)'로 예측하는 딥러닝 모델.

예전 커트라인 회귀(cutoff_model.py)는 평균 오차가 13점 안팎이라, "예상 커트라인 53점" 하나로는 불확실함이 드러나지 않는다.
이 모델은 같은 특징·같은 학습/검증 분할로 커트라인의 10·25·50·75·90% 분위수를 함께 예측하고,
그 분포로 "내 가점이 커트라인 이상일 확률"을 계산한다.

  후보   베이스라인  지역+평형 직전 3년 평균 ± 학습 데이터 잔차의 분위수
         ML         그래디언트 부스팅 분위수 회귀 (분위수마다 모델 1개)
         DL         PyTorch MLP 분위수 회귀 (지역 임베딩 + 은닉층 2개, 출력 5개, 핀볼 손실)
                    분위수가 서로 꼬이지 않게(10% ≤ 25% ≤ … ≤ 90%) 첫 출력 + 양수 간격의 누적합으로 만든다.
  평가   핀볼 손실(분위수 회귀의 표준 손실, 낮을수록 좋다), 중앙값 MAE, 80% 범위(10~90%) 적중률과 평균 폭,
         당첨 확률의 Brier 점수 (내 가점 20~70점일 때 '커트라인 이하인가'를 확률로 맞힌 정도)
  학습   python -m scripts.train_cutoff_quantile   (검증 2025~ 채점 → 핀볼 손실이 가장 낮은 후보를 전체 데이터로 다시 학습해 저장)
  저장   models/cutoff_quantile.joblib  ·  models/cutoff_quantile_metrics.json
"""

from __future__ import annotations

import copy
import json
from datetime import date
from pathlib import Path

import numpy as np
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services import cutoff_model as cm
from app.services.cutoff_mlp import TORCH_AVAILABLE, TorchMLPRegressor

if TORCH_AVAILABLE:
    import torch
    from torch import nn

QUANTILES = (0.1, 0.25, 0.5, 0.75, 0.9)
MODEL_PATH = cm.MODELS_DIR / "cutoff_quantile.joblib"
METRICS_PATH = cm.MODELS_DIR / "cutoff_quantile_metrics.json"
SCORE_GRID = range(20, 71, 5)   # 확률 평가에 쓰는 가점들
MAX_SCORE = 84

NAMES = {"baseline": "베이스라인 (직전 3년 평균 ± 잔차 분위수)", "boosting": "그래디언트 부스팅 분위수 회귀 (ML)",
         "mlp": "PyTorch MLP 분위수 회귀 · 5개 평균 (딥러닝)",
         "hybrid": "하이브리드: 부스팅(ML) + MLP 5개(딥러닝) 분위수 평균"}


# ── 딥러닝 모델 ────────────────────────────────────────────────────────

if TORCH_AVAILABLE:

    class QuantileNet(nn.Module):
        """지역 임베딩 + 숫자 특징 → 은닉층 → 분위수 K개 (단조 증가)."""

        def __init__(self, n_regions: int, emb_dim: int, n_inputs: int, hidden: tuple[int, ...], dropout: float, k: int):
            super().__init__()
            self.region_emb = nn.Embedding(n_regions + 1, emb_dim)
            layers, width = [], emb_dim + n_inputs
            for h in hidden:
                layers += [nn.Linear(width, h), nn.ReLU(), nn.Dropout(dropout)]
                width = h
            self.body = nn.Sequential(*layers)
            self.head = nn.Linear(width, k)

        def forward(self, region, numeric):
            raw = self.head(self.body(torch.cat([self.region_emb(region), numeric], dim=1)))
            # 첫 분위수 + 양수 간격 누적 → 분위수가 꼬이지 않는다
            return torch.cat([raw[:, :1], raw[:, :1] + torch.cumsum(nn.functional.softplus(raw[:, 1:]), dim=1)], dim=1)


def pinball(y: np.ndarray, q_pred: np.ndarray, quantiles=QUANTILES) -> float:
    """분위수 손실 평균. y: (n,), q_pred: (n, K)."""
    loss = 0.0
    for k, q in enumerate(quantiles):
        diff = y - q_pred[:, k]
        loss += np.mean(np.maximum(q * diff, (q - 1) * diff))
    return float(loss / len(quantiles))


class TorchQuantileMLP(TorchMLPRegressor):
    """TorchMLPRegressor와 같은 전처리(지역 임베딩·빈 값 표시·표준화)에 분위수 K개를 출력하는 MLP."""

    def __init__(self, region_col=0, year_col=None, hidden=(128, 64), emb_dim=8, dropout=0.1, lr=3e-4, weight_decay=1e-2,
                 batch_size=128, max_epochs=400, patience=30, random_state=42, quantiles=QUANTILES):
        super().__init__(region_col, year_col, hidden, emb_dim, dropout, lr, weight_decay, batch_size, max_epochs, patience, random_state)
        self.quantiles = quantiles

    def fit(self, x, y):
        if not TORCH_AVAILABLE:
            raise ImportError("분위수 MLP에는 torch가 필요합니다.")
        torch.manual_seed(self.random_state)
        np.random.seed(self.random_state)
        torch.set_num_threads(1)
        x, y = np.asarray(x, dtype=float), np.asarray(y, dtype=float)
        region, numeric = self._split(x)
        seen = region[~np.isnan(region)]
        self.n_regions_ = int(seen.max()) + 1 if seen.size else 0
        self.medians_ = np.nan_to_num(np.nanmedian(numeric, axis=0), nan=0.0)
        filled = np.where(np.isnan(numeric), self.medians_, numeric)
        self.means_, self.stds_ = filled.mean(axis=0), filled.std(axis=0)
        self.stds_[self.stds_ == 0] = 1.0
        self.missing_cols_ = np.where(np.isnan(numeric).any(axis=0))[0]
        self.y_mean_, self.y_std_ = float(y.mean()), float(y.std() or 1.0)

        if self.year_col is not None and np.unique(x[:, self.year_col]).size > 1:
            val_mask = x[:, self.year_col] == np.nanmax(x[:, self.year_col])
        else:
            val_mask = np.random.RandomState(self.random_state).rand(len(y)) < 0.15
        tr = ~val_mask
        r_all, n_all = self._tensors(x)
        y_all = torch.as_tensor((y - self.y_mean_) / self.y_std_, dtype=torch.float32)
        qs = torch.as_tensor(self.quantiles, dtype=torch.float32)

        self.net_args_ = (self.n_regions_, self.emb_dim, n_all.shape[1], tuple(self.hidden), self.dropout, len(self.quantiles))
        self.net_ = QuantileNet(*self.net_args_)
        opt = torch.optim.AdamW(self.net_.parameters(), lr=self.lr, weight_decay=self.weight_decay)

        def loss_fn(pred, target):
            diff = target.unsqueeze(1) - pred
            return torch.mean(torch.maximum(qs * diff, (qs - 1) * diff))

        tr_idx = np.where(tr)[0]
        best, best_state, best_epoch, waited = np.inf, None, 0, 0
        self.history_ = []
        for epoch in range(1, self.max_epochs + 1):
            self.net_.train()
            np.random.shuffle(tr_idx)
            total = 0.0
            for start in range(0, len(tr_idx), self.batch_size):
                b = torch.as_tensor(tr_idx[start:start + self.batch_size])
                opt.zero_grad()
                loss = loss_fn(self.net_(r_all[b], n_all[b]), y_all[b])
                loss.backward()
                opt.step()
                total += loss.item() * len(b)
            self.net_.eval()
            with torch.no_grad():
                pred_va = self.net_(r_all[val_mask], n_all[val_mask]).numpy() * self.y_std_ + self.y_mean_
            val = pinball(y[val_mask], pred_va, self.quantiles)
            self.history_.append({"epoch": epoch, "train_pinball": round(total / len(tr_idx) * self.y_std_, 3), "val_pinball": round(val, 3)})
            if val < best - 1e-4:
                best, best_epoch, waited, best_state = val, epoch, 0, copy.deepcopy(self.net_.state_dict())
            else:
                waited += 1
                if waited >= self.patience:
                    break
        self.net_.load_state_dict(best_state)
        self.net_.eval()
        self.best_epoch_, self.best_val_pinball_ = best_epoch, round(float(best), 3)
        self.n_train_rows_, self.n_val_rows_ = int(tr.sum()), int(val_mask.sum())
        return self

    # 저장할 때 가중치를 numpy 배열로 바꿔 둔다: 학습한 torch 버전과 Docker의 torch 버전이 달라도 불러올 수 있게.
    def __getstate__(self):
        state = self.__dict__.copy()
        if "net_" in state:
            state["net_weights_"] = {k: v.detach().cpu().numpy() for k, v in state.pop("net_").state_dict().items()}
        return state

    def __setstate__(self, state):
        weights = state.pop("net_weights_", None)
        self.__dict__.update(state)
        if weights is not None:
            self.net_ = QuantileNet(*self.net_args_)
            self.net_.load_state_dict({k: torch.as_tensor(v) for k, v in weights.items()})
            self.net_.eval()

    def predict_quantiles(self, x) -> np.ndarray:
        r, n = self._tensors(np.asarray(x, dtype=float))
        with torch.no_grad():
            return self.net_(r, n).numpy().astype(float) * self.y_std_ + self.y_mean_

    def predict(self, x):
        return self.predict_quantiles(x)[:, len(self.quantiles) // 2]


class QuantileMLPEnsemble:
    """시드만 다른 분위수 MLP 여러 개의 평균 (딥러닝 최종 모델).

    한 개만 쓰면 시드에 따라 pinball이 4.6~4.9로 흔들려서 5개를 평균한다 (docs/당첨_가능성_예측_결과서.md).
    검증은 무작위 15%: 마지막 해(2024)로 검증하면 그 해에만 맞춰 너무 일찍 멈췄다.
    """

    def __init__(self, n_models=5, region_col=0, hidden=(256, 128), dropout=0.3, lr=3e-4, patience=40, quantiles=QUANTILES):
        self.n_models, self.region_col, self.hidden, self.dropout = n_models, region_col, hidden, dropout
        self.lr, self.patience, self.quantiles = lr, patience, quantiles

    def fit(self, x, y):
        self.models_ = [TorchQuantileMLP(region_col=self.region_col, year_col=None, hidden=self.hidden, dropout=self.dropout,
                                         lr=self.lr, patience=self.patience, random_state=seed, quantiles=self.quantiles).fit(x, y)
                        for seed in range(self.n_models)]
        self.history_ = self.models_[0].history_
        self.best_epoch_ = [m.best_epoch_ for m in self.models_]
        return self

    def predict_quantiles(self, x) -> np.ndarray:
        q = np.mean([m.predict_quantiles(x) for m in self.models_], axis=0)
        return np.sort(q, axis=1)


class HybridQuantiles:
    """부스팅(ML)과 MLP 5개 평균(DL)의 분위수를 섞는다 (기본 50:50).

    두 모델이 틀리는 공고가 서로 달라서, 섞으면 둘 다보다 좋아졌다 (pinball 4.41 vs 부스팅 4.61 · MLP 4.54).
    """

    def __init__(self, w_mlp=0.5, region_col=0, quantiles=QUANTILES):
        self.w_mlp, self.region_col, self.quantiles = w_mlp, region_col, quantiles

    @classmethod
    def from_fitted(cls, boosting, mlp, w_mlp=0.5):
        model = cls(w_mlp=w_mlp)
        model.boosting_, model.mlp_ = boosting, mlp
        model.history_, model.best_epoch_ = mlp.history_, mlp.best_epoch_
        return model

    def fit(self, x, y):
        self.boosting_ = BoostingQuantiles(self.quantiles).fit(x, y)
        self.mlp_ = QuantileMLPEnsemble(region_col=self.region_col, quantiles=self.quantiles).fit(x, y)
        self.history_, self.best_epoch_ = self.mlp_.history_, self.mlp_.best_epoch_
        return self

    def predict_quantiles(self, x) -> np.ndarray:
        q = self.w_mlp * self.mlp_.predict_quantiles(x) + (1 - self.w_mlp) * self.boosting_.predict_quantiles(x)
        return np.sort(q, axis=1)


class BoostingQuantiles:
    """그래디언트 부스팅 분위수 회귀: 분위수마다 모델 하나 (ML 비교 후보)."""

    def __init__(self, quantiles=QUANTILES):
        self.quantiles = quantiles

    def fit(self, x, y):
        from sklearn.ensemble import HistGradientBoostingRegressor
        self.models_ = [HistGradientBoostingRegressor(loss="quantile", quantile=q, categorical_features=[cm._REGION_COL], max_iter=400,
                                                      learning_rate=0.05, min_samples_leaf=20, random_state=42).fit(x, y) for q in self.quantiles]
        return self

    def predict_quantiles(self, x) -> np.ndarray:
        return np.sort(np.column_stack([m.predict(x) for m in self.models_]), axis=1)   # 꼬인 분위수는 정렬로 바로잡는다


class BaselineQuantiles:
    """직전 3년 평균(지역+평형 → 지역) + 학습 데이터 잔차의 분위수."""

    def __init__(self, quantiles=QUANTILES):
        self.quantiles = quantiles

    @staticmethod
    def _center(x):
        a = x[:, cm.FEATURES.index("hist_region_area")]
        b = x[:, cm.FEATURES.index("hist_region")]
        return np.where(np.isnan(a), b, a)

    def fit(self, x, y):
        c = self._center(x)
        ok = ~np.isnan(c)
        self.global_ = float(np.median(y))
        self.offsets_ = np.quantile(y[ok] - c[ok], self.quantiles)
        return self

    def predict_quantiles(self, x) -> np.ndarray:
        c = self._center(x)
        c = np.where(np.isnan(c), self.global_, c)
        return c[:, None] + self.offsets_[None, :]


# ── 확률 ─────────────────────────────────────────────────────────────

def win_probability(score: float, q: np.ndarray, quantiles=QUANTILES) -> float:
    """P(커트라인 ≤ 내 가점). 분위수 사이는 직선으로 잇고, 양 끝 밖은 0점·84점까지 직선으로 늘린다."""
    xs = np.concatenate([[min(0.0, q[0] - 1)], q, [max(MAX_SCORE, q[-1] + 1)]])
    ps = np.concatenate([[0.0], np.asarray(quantiles), [1.0]])
    xs = np.maximum.accumulate(xs + np.arange(len(xs)) * 1e-6)   # 같은 값이 있어도 증가하게
    return float(np.clip(np.interp(score, xs, ps), 0.0, 1.0))


def evaluate(q_pred: np.ndarray, y: np.ndarray) -> dict:
    lo, hi, mid = q_pred[:, 0], q_pred[:, -1], q_pred[:, len(QUANTILES) // 2]
    brier = []
    for s in SCORE_GRID:
        p = np.array([win_probability(s, row) for row in q_pred])
        brier.append(np.mean((p - (y <= s)) ** 2))
    return {"pinball": round(pinball(y, q_pred), 3), "MAE_median": round(float(np.mean(np.abs(mid - y))), 2),
            "coverage_80": round(float(np.mean((y >= lo) & (y <= hi))), 3), "width_80": round(float(np.mean(hi - lo)), 1),
            "brier": round(float(np.mean(brier)), 4)}


def candidates(n_regions: int) -> dict:
    out = {"baseline": BaselineQuantiles(), "boosting": BoostingQuantiles()}
    if TORCH_AVAILABLE:
        out["mlp"] = QuantileMLPEnsemble(region_col=cm._REGION_COL)
        out["hybrid"] = HybridQuantiles(region_col=cm._REGION_COL)
    return out


def train_and_evaluate(db: Session, save: bool = True, force: str | None = None) -> dict:
    rows = cm.load_training_rows(db)
    cm.add_history_features(rows)
    train = [r for r in rows if r["year"] < cm.TEST_FROM_YEAR]
    test = [r for r in rows if r["year"] >= cm.TEST_FROM_YEAR]
    regions = sorted({r["region_code"] for r in train if r["region_code"]})
    x_tr, x_te = cm.to_matrix(train, regions), cm.to_matrix(test, regions)
    y_tr = np.array([float(r["cutoff_score"]) for r in train])
    y_te = np.array([float(r["cutoff_score"]) for r in test])
    results, fitted = {}, {}
    for key, model in candidates(len(regions)).items():
        if key == "hybrid":   # 이미 학습한 두 모델을 섞기만 한다 (다시 학습하지 않는다)
            model = HybridQuantiles.from_fitted(fitted["boosting"], fitted["mlp"])
        else:
            model.fit(x_tr, y_tr)
        fitted[key] = model
        results[key] = {"모델": NAMES[key], **evaluate(model.predict_quantiles(x_te), y_te)}
        if hasattr(model, "best_epoch_"):
            results[key].update({"best_epoch": model.best_epoch_, "epochs_run_first": len(model.history_)})
    best = force or min(results, key=lambda k: results[k]["pinball"])
    report = {"trained_at": date.today().isoformat(), "quantiles": list(QUANTILES), "n_train": len(train), "n_test": len(test),
              "train_years": f"{min(r['year'] for r in train)}~{cm.TEST_FROM_YEAR - 1}", "test_years": f"{cm.TEST_FROM_YEAR}~{max(r['year'] for r in test)}",
              "results": results, "chosen": best,
              "history": fitted["mlp"].history_ if "mlp" in fitted else None}
    if save:
        all_regions = sorted({r["region_code"] for r in rows if r["region_code"]})
        final = candidates(len(all_regions))[best].fit(cm.to_matrix(rows, all_regions), np.array([float(r["cutoff_score"]) for r in rows]))
        import joblib
        import sklearn
        joblib.dump({"model": final, "regions": all_regions, "name": best, "quantiles": list(QUANTILES), "sklearn": sklearn.__version__}, MODEL_PATH)
        METRICS_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    global _bundle
    _bundle = None
    return report


# ── 예측 (listing_insight.py) ─────────────────────────────────────────

_bundle: dict | None = None


def _load() -> dict | None:
    global _bundle
    if _bundle is None and MODEL_PATH.exists():
        import joblib
        try:
            _bundle = joblib.load(MODEL_PATH)
        except Exception:   # torch가 없거나 버전이 맞지 않으면 범위 예측 없이 동작한다
            _bundle = {}
    return _bundle or None


def model_name() -> str | None:
    b = _load()
    return b["name"] if b else None


def predict_range(db: Session, listing_id: int) -> list[float] | None:
    """공고 1건의 커트라인 분위수 [10, 25, 50, 75, 90%]. 모델이 없거나 APT 분양이 아니면 None."""
    bundle = _load()
    if bundle is None:
        return None
    row = db.execute(text(cm._LISTING_SQL), {"id": listing_id}).mappings().first()
    if row is None or row["house_type"] != "APT" or not row["region_code"]:
        return None
    features = dict(row)
    year = row["recruit_date"].year if row["recruit_date"] else date.today().year
    features["year"] = year
    features["hist_region"], _ = cm._history(db, row["region_code"], year)
    features["hist_region_area"], features["hist_n_region_area"] = cm._history(
        db, row["region_code"], year, "AND area_band = :area_band", area_band=row["area_band"])
    features["hist_sigungu"] = (cm._history(db, row["region_code"], year, "AND sigungu = :sigungu", sigungu=row["sigungu"])[0]
                                if row["sigungu"] else np.nan)
    q = bundle["model"].predict_quantiles(cm.to_matrix([features], bundle["regions"]))[0]
    return [round(float(v), 1) for v in np.clip(q, 0, MAX_SCORE)]
