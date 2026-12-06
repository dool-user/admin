"""レース内の多項ロジット（conditional logit）で各馬の「強さ」を推定し、
Plackett-Luce（Harville型）で3着内確率・3連複の組み合わせ確率を出す。

- fundamental: 過去走・騎手・調教師などのみ（オッズを使わない）
- combined   : fundamental のスコアと市場（単勝オッズ由来の勝率の対数）を2段目で混ぜる（Benter型）
"""
from __future__ import annotations

import itertools

import numpy as np
import pandas as pd
from scipy.optimize import minimize


class CondLogit:
    def __init__(self, l2: float = 1e-3):
        self.l2 = l2
        self.mu = self.sd = self.beta = None

    def _prep(self, F: np.ndarray, fit: bool):
        if fit:
            self.mu = F.mean(0)
            self.sd = F.std(0) + 1e-9
        return (F - self.mu) / self.sd

    def fit(self, F: np.ndarray, race_idx: np.ndarray, win: np.ndarray):
        Z = self._prep(F, True)
        starts = np.r_[0, np.flatnonzero(np.diff(race_idx)) + 1]

        def nll(b):
            s = Z @ b
            smax = np.maximum.reduceat(s, starts)
            rep = np.repeat(smax, np.diff(np.r_[starts, len(s)]))
            e = np.exp(s - rep)
            den = np.add.reduceat(e, starts)
            lse = np.log(den) + smax
            ll = (s * win).sum() - lse.sum()
            p = e / np.repeat(den, np.diff(np.r_[starts, len(s)]))
            g_win = Z.T @ win
            g_exp = Z.T @ p
            return -ll + self.l2 * b @ b, -(g_win - g_exp) + 2 * self.l2 * b

        res = minimize(nll, np.zeros(Z.shape[1]), jac=True, method="L-BFGS-B")
        self.beta = res.x
        return self

    def score(self, F: np.ndarray) -> np.ndarray:
        return self._prep(F, False) @ self.beta


def pl_tensor(strength: np.ndarray, lam2: float = 1.0, lam3: float = 1.0) -> np.ndarray:
    """P[a,b,c] = aが1着・bが2着・cが3着になる確率（Plackett-Luce / Harville）。
    lam2, lam3 < 1 で2・3着の強さを圧縮（Benterの補正）。"""
    s = strength - strength.max()
    w1, w2, w3 = np.exp(s), np.exp(lam2 * s), np.exp(lam3 * s)
    n = len(s)
    W1, W2, W3 = w1.sum(), w2.sum(), w3.sum()
    p1 = w1 / W1                                   # [a]
    den2 = W2 - w2[:, None]
    p2 = w2[None, :] / np.where(den2 > 1e-12, den2, np.inf)  # [a,b]
    np.fill_diagonal(p2, 0)
    den3 = W3 - w3[:, None, None] - w3[None, :, None]
    den3 = np.where(den3 > 1e-12, den3, np.inf)
    with np.errstate(divide="ignore", invalid="ignore"):
        p3 = w3[None, None, :] / den3              # [a,b,c]
    P = p1[:, None, None] * p2[:, :, None] * p3
    idx = np.arange(n)
    P[idx, idx, :] = 0
    P[idx, :, idx] = 0
    P[:, idx, idx] = 0
    return P


def trio_and_top3(strength: np.ndarray, lam2: float = 1.0, lam3: float = 1.0):
    P = pl_tensor(strength, lam2, lam3)
    top3 = P.sum((1, 2)) + P.sum((0, 2)) + P.sum((0, 1))
    T = P + P.transpose(0, 2, 1) + P.transpose(1, 0, 2) + P.transpose(1, 2, 0) + P.transpose(2, 0, 1) + P.transpose(2, 1, 0)
    return T, top3  # T[a,b,c]（順不同、対称）


def fit_models(X: pd.DataFrame, D: pd.DataFrame, fund_cols: list[str], train_mask: np.ndarray):
    tr = X[train_mask & X["finished"].notna()]
    ridx = pd.factorize(tr["race_id"])[0]
    fund = CondLogit().fit(D.loc[tr.index, fund_cols].to_numpy(float), ridx, tr["win"].to_numpy(float))
    X = X.copy()
    X["s_fund"] = fund.score(D[fund_cols].to_numpy(float))
    has = tr["log_p_mkt"].notna()
    tr2 = X.loc[tr.index[has.to_numpy()]]
    ridx2 = pd.factorize(tr2["race_id"])[0]
    comb = CondLogit(l2=1e-4).fit(tr2[["s_fund", "log_p_mkt"]].to_numpy(float), ridx2, tr2["win"].to_numpy(float))
    ok = X["log_p_mkt"].notna()
    X["s_comb"] = np.nan
    X.loc[ok, "s_comb"] = comb.score(X.loc[ok, ["s_fund", "log_p_mkt"]].to_numpy(float))
    return X, fund, comb


def race_probs(g: pd.DataFrame, col: str, lam2=1.0, lam3=1.0):
    T, top3 = trio_and_top3(g[col].to_numpy(float), lam2, lam3)
    return T, top3


def combos_with(axis: int, partners: list[int]):
    return [tuple(sorted((axis, a, b))) for a, b in itertools.combinations(partners, 2)]
