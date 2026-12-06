"""取得したレース結果から、1頭1行の出走表と「その時点で分かっていた情報だけ」の特徴量を作る。

リーク防止: 過去走・騎手・調教師の成績は、そのレースの日付より前のレースだけで集計する
（同じ日の別レースも使わない）。
"""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd

DATA = Path(__file__).resolve().parent.parent / "data"
MAX_PREV = 9
BASE_TOP3 = 0.21  # 全体の3着内率のおおよその事前値（縮小推定用）
SHRINK_K = 60


def _sec(t: str):
    if not t:
        return np.nan
    try:
        if ":" in t:
            m, s = t.split(":")
            return int(m) * 60 + float(s)
        return float(t)
    except ValueError:
        return np.nan


def load_races(data_dir: Path = DATA) -> tuple[pd.DataFrame, pd.DataFrame]:
    races, rows = [], []
    for p in sorted((data_dir / "races").glob("*.jsonl")):
        seen = set()
        for line in p.open():
            r = json.loads(line)
            if r["race_id"] in seen:
                continue
            seen.add(r["race_id"])
            trio_pay = r.get("payouts", {}).get("3連複", [])
            races.append({
                "race_id": r["race_id"], "date": r["date"], "venue": r["venue"], "race_no": r["race_no"],
                "race_name": r["race_name"], "class": r["class"], "surface": r["surface"],
                "distance": r["distance"], "n_runners": r["n_runners"], "is_shinba": r["is_shinba"],
                "going": r.get("going_turf") or r.get("going_dirt"),
                "trio_pay": trio_pay,  # [[combo, yen, pop], ...]（同着で複数ありうる）
                "has_odds": bool(r.get("odds_win")),
            })
            win_t = None
            times = {x["num"]: _sec(x["time"]) for x in r["runners"]}
            fin = [t for x, t in zip(r["runners"], times.values()) if x["place"] == 1]
            win_t = fin[0] if fin else np.nan
            f3s = [x["f3"] for x in r["runners"] if x["f3"] is not None and x["place"] is not None]
            odds_w = {int(k): v for k, v in (r.get("odds_win") or {}).items()}
            odds_p = {int(k): v for k, v in (r.get("odds_place") or {}).items()}
            n = r["n_runners"]
            for x in r["runners"]:
                c = [c for c in x["corners"] if c is not None]
                t = times.get(x["num"])
                rows.append({
                    "race_id": r["race_id"], "date": r["date"], "surface": r["surface"], "distance": r["distance"],
                    "n_runners": n, "num": x["num"], "waku": x["waku"], "horse_id": x["horse_id"] or x["horse"],
                    "horse": x["horse"], "jockey": x["jockey_id"] or x["jockey"], "jockey_name": x["jockey"],
                    "trainer": x["trainer_id"] or x["trainer"], "kinryo": x["kinryo"],
                    "place": x["place"], "finished": x["place"] is not None,
                    "tdiff": (t - win_t) if x["place"] is not None else np.nan,
                    "c4": c[-1] if c else np.nan, "c_first": c[0] if c else np.nan,
                    "f3": x["f3"], "f3_rank": (sorted(f3s).index(x["f3"]) + 1) if x["f3"] in f3s else np.nan,
                    "pop": x["pop"], "odds": odds_w.get(x["num"]), "place_odds_min": (odds_p.get(x["num"]) or [None])[0],
                    "h_weight_diff": x["h_weight_diff"], "sex_age": x["sex_age"],
                })
    R = pd.DataFrame(races).sort_values(["date", "race_id"]).reset_index(drop=True)
    X = pd.DataFrame(rows)
    X["top3"] = (X["place"].fillna(99) <= 3).astype(int)
    X["win"] = (X["place"].fillna(99) == 1).astype(int)
    return R, X


def add_features(X: pd.DataFrame) -> pd.DataFrame:
    X = X.sort_values(["date", "race_id", "num"]).reset_index(drop=True)
    n1 = (X["n_runners"] - 1).clip(lower=1)
    X["rank_pct"] = (X["place"] - 1) / n1
    X["c4_pct"] = (X["c4"] - 1) / n1
    X["cf_pct"] = (X["c_first"] - 1) / n1
    nf = X.groupby("race_id")["f3_rank"].transform("max").clip(lower=2)
    X["f3_pct"] = (X["f3_rank"] - 1) / (nf - 1)
    X["tdiff_c"] = X["tdiff"].clip(upper=4.0)

    feats = defaultdict(list)
    hist: dict[str, list[dict]] = defaultdict(list)
    jk = defaultdict(lambda: [0, 0])
    tr = defaultdict(lambda: [0, 0])
    pending_j, pending_t, pending_h = [], [], []
    cur_date = None
    for row in X.itertuples(index=False):
        if row.date != cur_date:
            # 前日までの騎手・調教師成績を反映（同日のレースは使わない）
            for k, v in pending_j:
                jk[k][0] += v; jk[k][1] += 1
            for k, v in pending_t:
                tr[k][0] += v; tr[k][1] += 1
            pending_j, pending_t = [], []
            # 前日までの過去走を確定
            for rr in pending_h:
                rr["committed"] = True
            pending_h = []
            cur_date = row.date
        prev = [p for p in hist[row.horse_id] if p["committed"]][-MAX_PREV:]
        same = [p for p in prev if p["surface"] == row.surface and abs(p["distance"] - row.distance) <= 200]
        last3 = prev[-3:]
        last5 = prev[-5:]

        def m(lst, key):
            v = [p[key] for p in lst if p[key] == p[key]]
            return float(np.mean(v)) if v else np.nan

        feats["n_prev"].append(len(prev))
        feats["n_same"].append(len(same))
        feats["last_tdiff"].append(prev[-1]["tdiff_c"] if prev else np.nan)
        feats["avg_tdiff3"].append(m(last3, "tdiff_c"))
        feats["best_tdiff_same"].append(min([p["tdiff_c"] for p in same if p["tdiff_c"] == p["tdiff_c"]], default=np.nan))
        feats["avg_rank_pct3"].append(m(last3, "rank_pct"))
        feats["top3_rate_prev"].append(float(np.mean([p["top3"] for p in prev])) if prev else np.nan)
        feats["c4_pct_avg5"].append(m(last5, "c4_pct"))
        c4v = [p["c4_pct"] for p in last5 if p["c4_pct"] == p["c4_pct"]]
        feats["c4_pct_std5"].append(float(np.std(c4v)) if len(c4v) >= 2 else np.nan)
        feats["cf_pct_avg5"].append(m(last5, "cf_pct"))
        feats["f3_pct_avg3"].append(m(last3, "f3_pct"))
        if prev:
            d0 = pd.Timestamp(prev[-1]["date"]); d1 = pd.Timestamp(row.date)
            feats["days_since"].append((d1 - d0).days)
        else:
            feats["days_since"].append(np.nan)
        jt = jk[row.jockey]; tt = tr[row.trainer]
        feats["jockey_top3"].append((jt[0] + SHRINK_K * BASE_TOP3) / (jt[1] + SHRINK_K))
        feats["trainer_top3"].append((tt[0] + SHRINK_K * BASE_TOP3) / (tt[1] + SHRINK_K))
        feats["jockey_n"].append(jt[1])

        rec_h = {
            "date": row.date, "surface": row.surface, "distance": row.distance, "tdiff_c": row.tdiff_c,
            "rank_pct": row.rank_pct, "c4_pct": row.c4_pct, "cf_pct": row.cf_pct, "f3_pct": row.f3_pct,
            "top3": row.top3, "committed": False,
        }
        hist[row.horse_id].append(rec_h)
        pending_h.append(rec_h)
        pending_j.append((row.jockey, row.top3))
        pending_t.append((row.trainer, row.top3))
    for k, v in feats.items():
        X[k] = v

    # 市場（最終オッズ）由来の勝率：1/オッズをレース内で正規化
    inv = 1.0 / X["odds"].where(X["odds"] > 0)
    X["p_mkt_win"] = inv / inv.groupby(X["race_id"]).transform("sum")
    X["log_p_mkt"] = np.log(X["p_mkt_win"].clip(lower=1e-4))
    return X


FUND_FEATURES = [
    "last_tdiff", "avg_tdiff3", "best_tdiff_same", "avg_rank_pct3", "top3_rate_prev",
    "c4_pct_avg5", "c4_pct_std5", "f3_pct_avg3", "jockey_top3", "trainer_top3",
    "log_days", "no_prev", "few_prev", "no_same", "long_layoff", "kinryo_c",
]


def design(X: pd.DataFrame) -> pd.DataFrame:
    """欠損を埋め、モデル用の列を作る。"""
    D = pd.DataFrame(index=X.index)
    fill = {
        "last_tdiff": 2.0, "avg_tdiff3": 2.0, "best_tdiff_same": 2.0, "avg_rank_pct3": 0.6,
        "top3_rate_prev": 0.15, "c4_pct_avg5": 0.5, "c4_pct_std5": 0.25, "f3_pct_avg3": 0.5,
    }
    for k, v in fill.items():
        D[k] = X[k].fillna(v)
    D["jockey_top3"] = X["jockey_top3"]
    D["trainer_top3"] = X["trainer_top3"]
    D["log_days"] = np.log1p(X["days_since"].fillna(60))
    D["no_prev"] = (X["n_prev"] == 0).astype(float)
    D["few_prev"] = (X["n_prev"].between(1, 2)).astype(float)
    D["no_same"] = (X["n_same"] == 0).astype(float)
    D["long_layoff"] = (X["days_since"].fillna(0) > 180).astype(float)
    D["kinryo_c"] = X["kinryo"].fillna(55) - X.groupby("race_id")["kinryo"].transform("mean").fillna(55)
    return D
