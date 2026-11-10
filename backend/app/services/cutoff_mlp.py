"""커트라인 회귀용 딥러닝 모델: PyTorch MLP (다층 퍼셉트론).

cutoff_model.py가 비교하는 후보(Ridge·랜덤포레스트·그래디언트 부스팅)에 딥러닝 후보로 추가된다.
같은 특징(FEATURES), 같은 학습/검증 분할(2020~2024 학습 / 2025~ 검증), 같은 지표(MAE 등)로 비교하므로
"딥러닝이 기존 ML보다 나은가"를 공정하게 판단할 수 있다.

구조
  지역(범주형)  → 임베딩(지역마다 학습되는 작은 벡터)
  숫자 특징     → 빈 값은 학습 데이터 중앙값으로 채우고 '비어 있었음' 표시(0/1)를 따로 붙인 뒤 표준화
  [임베딩 | 숫자 | 빈값표시] → Linear → ReLU → Dropout → Linear → ReLU → Dropout → Linear(1)

학습
  손실: L1(평균 절대 오차). 그래디언트 부스팅과 같은 목표(MAE)를 줄인다.
  조기 종료: 학습 데이터 중 '가장 최근 연도'를 검증용으로 떼어 두고, 그 오차가 patience 동안 안 줄면 멈춘 뒤
            가장 좋았던 가중치로 되돌린다. 최근 연도로 고르는 이유는 실제 예측도 '과거로 배워 미래를 맞히는' 상황이기 때문.
  재현성: 시드를 고정하고 CPU 스레드 1개로 학습한다.

scikit-learn 모델처럼 fit / predict 를 제공하므로 cutoff_model.train_and_evaluate, permutation_importance,
joblib 저장을 그대로 쓴다. torch가 설치되어 있지 않으면 cutoff_model이 이 후보를 건너뛴다.
"""

from __future__ import annotations

import copy

import numpy as np
from sklearn.base import BaseEstimator, RegressorMixin

try:
    import torch
    from torch import nn

    TORCH_AVAILABLE = True
except ImportError:  # torch 없이도 앱과 기존 ML 모델은 동작한다
    torch = None
    nn = None
    TORCH_AVAILABLE = False


if TORCH_AVAILABLE:

    class CutoffMLP(nn.Module):
        """지역 임베딩 + 숫자 특징 → 은닉층 → 커트라인 1개. (joblib 저장을 위해 모듈 최상단에 둔다)"""

        def __init__(self, n_regions: int, emb_dim: int, n_inputs: int, hidden: tuple[int, ...], dropout: float):
            super().__init__()
            # 0번은 '처음 보는 지역/빈 값' 자리
            self.region_emb = nn.Embedding(n_regions + 1, emb_dim)
            layers, width = [], emb_dim + n_inputs
            for h in hidden:
                layers += [nn.Linear(width, h), nn.ReLU(), nn.Dropout(dropout)]
                width = h
            layers.append(nn.Linear(width, 1))
            self.body = nn.Sequential(*layers)

        def forward(self, region, numeric):
            return self.body(torch.cat([self.region_emb(region), numeric], dim=1)).squeeze(1)


class TorchMLPRegressor(BaseEstimator, RegressorMixin):
    """FEATURES 순서의 숫자 배열(지역 열은 지역 번호)을 받아 커트라인을 예측하는 MLP."""

    def __init__(
        self,
        region_col: int = 0,
        year_col: int | None = None,
        hidden: tuple[int, ...] = (128, 64),
        emb_dim: int = 8,
        dropout: float = 0.1,
        lr: float = 3e-4,
        weight_decay: float = 1e-2,
        batch_size: int = 128,
        max_epochs: int = 400,
        patience: int = 30,
        random_state: int = 42,
    ):
        self.region_col = region_col
        self.year_col = year_col
        self.hidden = hidden
        self.emb_dim = emb_dim
        self.dropout = dropout
        self.lr = lr
        self.weight_decay = weight_decay
        self.batch_size = batch_size
        self.max_epochs = max_epochs
        self.patience = patience
        self.random_state = random_state

    # ------------------------------------------------------------------
    # 전처리: 학습 때 계산한 값(중앙값·평균·표준편차)을 예측 때 그대로 쓴다
    # ------------------------------------------------------------------
    def _split(self, x: np.ndarray):
        x = np.asarray(x, dtype=float)
        num_cols = [j for j in range(x.shape[1]) if j != self.region_col]
        return x[:, self.region_col], x[:, num_cols]

    def _region_index(self, region: np.ndarray) -> np.ndarray:
        idx = np.where(np.isnan(region), -1, region).astype(int) + 1  # 빈 값 → 0
        idx[(idx < 0) | (idx > self.n_regions_)] = 0  # 학습 때 없던 지역 → 0
        return idx

    def _numeric(self, numeric: np.ndarray) -> np.ndarray:
        missing = np.isnan(numeric)
        filled = np.where(missing, self.medians_, numeric)
        scaled = (filled - self.means_) / self.stds_
        return np.hstack([scaled, missing[:, self.missing_cols_].astype(float)])

    def _tensors(self, x: np.ndarray):
        region, numeric = self._split(x)
        return (
            torch.as_tensor(self._region_index(region), dtype=torch.long),
            torch.as_tensor(self._numeric(numeric), dtype=torch.float32),
        )

    # ------------------------------------------------------------------
    def fit(self, x, y):
        if not TORCH_AVAILABLE:
            raise ImportError("PyTorch MLP 후보에는 torch가 필요합니다 (requirements.txt 참고).")
        torch.manual_seed(self.random_state)
        np.random.seed(self.random_state)
        torch.set_num_threads(1)

        x = np.asarray(x, dtype=float)
        y = np.asarray(y, dtype=float)
        region, numeric = self._split(x)

        regions_seen = region[~np.isnan(region)]
        self.n_regions_ = int(regions_seen.max()) + 1 if regions_seen.size else 0
        self.medians_ = np.nan_to_num(np.nanmedian(numeric, axis=0), nan=0.0)
        filled = np.where(np.isnan(numeric), self.medians_, numeric)
        self.means_ = filled.mean(axis=0)
        self.stds_ = filled.std(axis=0)
        self.stds_[self.stds_ == 0] = 1.0
        self.missing_cols_ = np.where(np.isnan(numeric).any(axis=0))[0]  # 빈 값이 있었던 열만 표시 열을 만든다
        self.y_mean_, self.y_std_ = float(y.mean()), float(y.std() or 1.0)

        # 조기 종료용 검증 데이터: 학습 데이터 안의 가장 최근 연도
        if self.year_col is not None and np.unique(x[:, self.year_col]).size > 1:
            val_mask = x[:, self.year_col] == np.nanmax(x[:, self.year_col])
        else:
            rng = np.random.RandomState(self.random_state)
            val_mask = rng.rand(len(y)) < 0.15
        tr, va = ~val_mask, val_mask

        r_all, n_all = self._tensors(x)
        y_all = torch.as_tensor((y - self.y_mean_) / self.y_std_, dtype=torch.float32)

        self.net_ = CutoffMLP(self.n_regions_, self.emb_dim, n_all.shape[1], tuple(self.hidden), self.dropout)
        optimizer = torch.optim.AdamW(self.net_.parameters(), lr=self.lr, weight_decay=self.weight_decay)
        loss_fn = nn.L1Loss()

        tr_idx = np.where(tr)[0]
        r_va, n_va, y_va = r_all[va], n_all[va], y[va]
        best_mae, best_state, best_epoch, waited = np.inf, None, 0, 0
        self.history_ = []
        for epoch in range(1, self.max_epochs + 1):
            self.net_.train()
            np.random.shuffle(tr_idx)
            total = 0.0
            for start in range(0, len(tr_idx), self.batch_size):
                b = torch.as_tensor(tr_idx[start:start + self.batch_size])
                optimizer.zero_grad()
                loss = loss_fn(self.net_(r_all[b], n_all[b]), y_all[b])
                loss.backward()
                optimizer.step()
                total += loss.item() * len(b)
            train_mae = total / len(tr_idx) * self.y_std_  # 표준화를 되돌려 '점수' 단위로 기록

            self.net_.eval()
            with torch.no_grad():
                pred_va = self.net_(r_va, n_va).numpy() * self.y_std_ + self.y_mean_
            val_mae = float(np.mean(np.abs(pred_va - y_va)))
            self.history_.append({"epoch": epoch, "train_MAE": round(train_mae, 3), "val_MAE": round(val_mae, 3)})

            if val_mae < best_mae - 1e-4:
                best_mae, best_epoch, waited = val_mae, epoch, 0
                best_state = copy.deepcopy(self.net_.state_dict())
            else:
                waited += 1
                if waited >= self.patience:
                    break

        self.net_.load_state_dict(best_state)
        self.net_.eval()
        self.best_epoch_ = best_epoch
        self.best_val_mae_ = round(float(best_mae), 3)
        self.n_train_rows_, self.n_val_rows_ = int(tr.sum()), int(va.sum())
        return self

    def predict(self, x):
        r, n = self._tensors(np.asarray(x, dtype=float))
        with torch.no_grad():
            return self.net_(r, n).numpy().astype(float) * self.y_std_ + self.y_mean_
