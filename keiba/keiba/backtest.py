"""3連複◎1頭軸の購入ルールを、同じレース集合で比較する。

ルールは結果を見る前に固定したもの（README参照）。学習期間とテスト期間は日付で分ける。

    python -m keiba.backtest --test-from 20260101
"""
from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from .features import DATA, FUND_FEATURES, add_features, design, load_races
from .model import combos_with, fit_models, trio_and_top3

OUT = Path(__file__).resolve().parent.parent / "reports"
USER_DATES = {"20261123", "20261128", "20261129", "20261130", "20261205"}


@dataclass
class Bet:
    race_id: str
    date: str
    rule: str
    axis: int
    partners: list[int]
    combos: list[tuple]
    axis_top3: bool
    partners_hit: bool          # ◎以外の上位2頭が両方相手に入っていたか
    hit: bool
    stake: int
    payout: int
    n_runners: int
    extra: dict = field(default_factory=dict)


def load_trio_odds() -> dict[str, dict[tuple, float]]:
    out = {}
    for p in sorted((DATA / "trio_odds").glob("*.jsonl")):
        for line in p.open():
            r = json.loads(line)
            out[r["race_id"]] = {tuple(map(int, k.split("-"))): v for k, v in r["odds"].items()}
    return out


def settle(rule, race, g, axis, partners, combos, extra=None) -> Bet:
    top = g.loc[g["place"].fillna(99) <= 3, "num"].astype(int).tolist()
    axis_top3 = axis in top
    others = [x for x in top if x != axis]
    partners_hit = axis_top3 and all(o in partners for o in others)
    pay = 0
    hit = False
    for combo, yen, _ in race["trio_pay"]:
        key = tuple(sorted(int(x) for x in combo.split("-")))
        if key in combos:
            hit = True
            pay += int(yen or 0)
    return Bet(race["race_id"], race["date"], rule, axis, partners, combos, axis_top3, partners_hit, hit,
               100 * len(combos), pay, int(race["n_runners"]), extra or {})


# ---------------- rules ----------------

def rule_B0(race, g, ctx):
    """1番人気を軸、2〜6番人気へ流す（10点）。最も単純な基準。"""
    gg = g.sort_values("pop")
    axis = int(gg["num"].iloc[0])
    partners = gg["num"].iloc[1:6].astype(int).tolist()
    return settle("B0_1番人気軸", race, g, axis, partners, combos_with(axis, partners))


def rule_B1(race, g, ctx):
    """現行ルールの近似：オッズを使わないモデルの1位を◎、次点から16頭なら7頭・15頭以下なら5頭。"""
    gg = g.sort_values("s_fund", ascending=False)
    axis = int(gg["num"].iloc[0])
    k = 7 if race["n_runners"] >= 16 else 5
    partners = gg["num"].iloc[1:1 + k].astype(int).tolist()
    return settle("B1_現行近似", race, g, axis, partners, combos_with(axis, partners))


def _v1_select(race, g, ctx):
    nums = g["num"].astype(int).to_numpy()
    pos = {n: i for i, n in enumerate(nums)}
    T, p3 = ctx["T"], ctx["p3"]
    p3m = ctx["p3_mkt"]
    cand = g[g["pop"] <= 4]
    if cand.empty:
        return None, "人気上位なし"
    ci = [pos[int(n)] for n in cand["num"]]
    a = max(ci, key=lambda i: p3[i])
    row = g.iloc[a]
    if p3[a] < 0.55:
        return None, "◎の3着内確率<55%"
    if p3[a] - p3m[a] < 0.05:
        return None, "市場との差<5pt"
    if row["n_same"] < 2:
        return None, "同条件の過去走<2"
    if (row["days_since"] if row["days_since"] == row["days_since"] else 0) > 180:
        return None, "半年以上の休み明け"
    front = (g["c4_pct_avg5"].fillna(1) < 0.25).sum()
    if row["c4_pct_avg5"] == row["c4_pct_avg5"] and row["c4_pct_avg5"] > 0.67 and front <= 1:
        return None, "後方脚質×スロー想定"
    order = [i for i in np.argsort(-p3) if i != a]
    chosen = []
    cov = 0.0
    for i in order:
        chosen.append(i)
        if len(chosen) >= 2:
            cov = sum(T[a, j, k] for x, j in enumerate(chosen) for k in chosen[x + 1:]) / p3[a]
            if cov >= 0.5 or len(chosen) >= 6:
                break
    return (a, chosen, cov), None


def rule_V1a(race, g, ctx):
    sel, why = _v1_select(race, g, ctx)
    if sel is None:
        ctx["skip"].append(("V1a", why))
        return None
    a, chosen, cov = sel
    nums = g["num"].astype(int).to_numpy()
    axis = int(nums[a]); partners = [int(nums[i]) for i in chosen]
    return settle("V1a_新ルール(オッズ選別なし)", race, g, axis, partners, combos_with(axis, partners),
                  {"p3": float(ctx["p3"][a]), "p3_mkt": float(ctx["p3_mkt"][a]), "cov": cov})


def rule_V1b(race, g, ctx):
    odds = ctx["trio_odds"]
    if odds is None:
        return None
    sel, why = _v1_select(race, g, ctx)
    if sel is None:
        ctx["skip"].append(("V1b", why))
        return None
    a, chosen, cov = sel
    nums = g["num"].astype(int).to_numpy()
    pos = {int(n): i for i, n in enumerate(nums)}
    axis = int(nums[a]); partners = [int(nums[i]) for i in chosen]
    T = ctx["T"]
    combos = []
    for c in combos_with(axis, partners):
        o = odds.get(c)
        if o is None:
            continue
        p = T[pos[c[0]], pos[c[1]], pos[c[2]]]
        if p * o >= 1.2:
            combos.append(c)
    while combos and min(odds[c] for c in combos) < len(combos):  # トリガミ防止
        combos.remove(min(combos, key=lambda c: odds[c]))
    if len(combos) < 3:
        ctx["skip"].append(("V1b", "期待値条件を満たす買い目<3点"))
        return None
    return settle("V1b_新ルール(オッズ選別あり)", race, g, axis, partners, combos, {"cov": cov})


RULES = [rule_B0, rule_B1, rule_V1a, rule_V1b]


# ---------------- metrics ----------------

def summarize(bets: list[Bet], n_boot: int = 2000, seed: int = 0) -> dict:
    if not bets:
        return {"レース数": 0}
    df = pd.DataFrame([b.__dict__ for b in bets]).sort_values(["date", "race_id"])
    stake, pay = df["stake"].sum(), df["payout"].sum()
    rng = np.random.default_rng(seed)
    s, p = df["stake"].to_numpy(), df["payout"].to_numpy()
    idx = rng.integers(0, len(df), (n_boot, len(df)))
    rois = p[idx].sum(1) / s[idx].sum(1)
    pnl = (df["payout"] - df["stake"]).cumsum()
    streak = mx = 0
    for h in df["hit"]:
        streak = 0 if h else streak + 1
        mx = max(mx, streak)
    a3 = df["axis_top3"]
    return {
        "レース数": len(df),
        "購入額": int(stake), "払戻": int(pay), "収支": int(pay - stake),
        "回収率": round(pay / stake * 100, 1),
        "回収率95%CI": f"{np.percentile(rois, 2.5) * 100:.0f}〜{np.percentile(rois, 97.5) * 100:.0f}",
        "◎3着内率": f"{a3.mean() * 100:.1f}% ({a3.sum()}/{len(df)})",
        "◎来た時に相手2頭も拾えた率": f"{df.loc[a3, 'partners_hit'].mean() * 100:.1f}% ({df.loc[a3, 'partners_hit'].sum()}/{a3.sum()})" if a3.any() else "-",
        "的中率": f"{df['hit'].mean() * 100:.1f}% ({df['hit'].sum()})",
        "トリガミ件数": int(((df["hit"]) & (df["payout"] < df["stake"])).sum()),
        "平均点数": round(df["stake"].mean() / 100, 1),
        "的中時平均配当": int(df.loc[df["hit"], "payout"].mean()) if df["hit"].any() else 0,
        "的中時配当中央値": int(df.loc[df["hit"], "payout"].median()) if df["hit"].any() else 0,
        "最大連敗": mx,
        "最大ドローダウン": int((pnl.cummax().clip(lower=0) - pnl).max()),
    }


def calibration(X: pd.DataFrame, col: str, bins=(0, .1, .2, .3, .4, .5, .6, .7, .8, 1.0)) -> pd.DataFrame:
    c = pd.cut(X[col], bins)
    return X.groupby(c, observed=True).agg(予測=(col, "mean"), 実際=("top3", "mean"), 頭数=("top3", "size")).round(3)


# ---------------- driver ----------------

def run(test_from: str, train_from: str, out_dir: Path = OUT):
    R, X = load_races()
    X = add_features(X)
    D = design(X)
    flat = ~X["race_id"].isin(R.loc[R["is_shinba"] | (R["surface"] == "障害"), "race_id"])
    train = (X["date"] >= train_from) & (X["date"] < test_from) & flat & X["odds"].notna()
    X, fund, comb = fit_models(X, D, FUND_FEATURES, train.to_numpy())

    # λ（2・3着の圧縮）は学習期間の最後3か月で3着内率のlog lossが良い方を選ぶ（テスト期間は見ない）
    val_from = (pd.Timestamp(test_from) - pd.DateOffset(months=3)).strftime("%Y%m%d")
    lam_cands = [(1.0, 1.0), (0.81, 0.65)]
    val_races = R[(R["date"] >= val_from) & (R["date"] < test_from) & ~R["is_shinba"] & R["has_odds"]]["race_id"]
    best, best_ll = lam_cands[0], 1e9
    for lam in lam_cands:
        ll = []
        for rid, g in X[X["race_id"].isin(val_races)].groupby("race_id"):
            if g["s_comb"].isna().any():
                continue
            _, p3 = trio_and_top3(g["s_comb"].to_numpy(float), *lam)
            p3 = np.clip(p3, 1e-6, 1 - 1e-6)
            y = g["top3"].to_numpy()
            ll.append(-(y * np.log(p3) + (1 - y) * np.log(1 - p3)).mean())
        if np.mean(ll) < best_ll:
            best, best_ll = lam, float(np.mean(ll))

    trio_odds = load_trio_odds()
    test_races = R[(R["date"] >= test_from) & ~R["is_shinba"] & (R["surface"] != "障害")
                   & R["n_runners"].between(8, 16) & R["has_odds"]]
    bets = {r.__name__: [] for r in RULES}
    skips = []
    p3_rows = []
    for _, race in test_races.iterrows():
        g = X[X["race_id"] == race["race_id"]].sort_values("num").reset_index(drop=True)
        if g["s_comb"].isna().any() or g["pop"].isna().any() or not race["trio_pay"]:
            continue
        T, p3 = trio_and_top3(g["s_comb"].to_numpy(float), *best)
        _, p3m = trio_and_top3(g["log_p_mkt"].to_numpy(float), *best)
        _, p3f = trio_and_top3(g["s_fund"].to_numpy(float), *best)
        for i in range(len(g)):
            p3_rows.append({"p3_comb": p3[i], "p3_mkt": p3m[i], "p3_fund": p3f[i], "top3": g["top3"].iloc[i]})
        ctx = {"T": T, "p3": p3, "p3_mkt": p3m, "skip": skips, "trio_odds": trio_odds.get(race["race_id"])}
        for rule in RULES:
            b = rule(race, g, ctx)
            if b is not None:
                bets[rule.__name__].append(b)

    out_dir.mkdir(parents=True, exist_ok=True)
    summ = {}
    for name, bl in bets.items():
        label = bl[0].rule if bl else name
        summ[label] = summarize(bl)
    # 同じレースでの比較：V1aが買ったレースに限定したB0・B1
    v1_ids = {b.race_id for b in bets["rule_V1a"]}
    same = {f"{bl[0].rule}｜V1aと同じレース": summarize([b for b in bl if b.race_id in v1_ids])
            for name, bl in bets.items() if bl and name in ("rule_B0", "rule_B1")}
    # V1bの対象（3連複オッズあり）に限定した比較
    trio_ids = {b.race_id for b in bets["rule_V1b"]}
    same_b = {f"{bl[0].rule}｜V1bと同じレース": summarize([b for b in bl if b.race_id in trio_ids])
              for name, bl in bets.items() if bl and name in ("rule_B0", "rule_B1", "rule_V1a")}
    user = {f"{bl[0].rule}｜ご提示の5日間": summarize([b for b in bl if b.date in USER_DATES])
            for name, bl in bets.items() if bl}
    P3 = pd.DataFrame(p3_rows)
    cal = {c: calibration(P3, c).reset_index().astype(str).to_dict("records") for c in ["p3_comb", "p3_mkt", "p3_fund"]}
    ll = {c: float(-(P3["top3"] * np.log(P3[c].clip(1e-6, 1)) + (1 - P3["top3"]) * np.log((1 - P3[c]).clip(1e-6, 1))).mean())
          for c in ["p3_comb", "p3_mkt", "p3_fund"]}
    sk = pd.DataFrame(skips, columns=["rule", "理由"]).value_counts().reset_index().astype(str).to_dict("records") if skips else []
    meta = {
        "races_total": int(len(R)), "date_range": [R["date"].min(), R["date"].max()],
        "train": [train_from, test_from], "test_from": test_from, "test_races_eligible": int(len(test_races)),
        "lambda": best, "trio_odds_races": len(trio_odds),
        "fund_coef": dict(zip(FUND_FEATURES, np.round(fund.beta, 3).tolist())),
        "comb_coef": dict(zip(["s_fund", "log_p_mkt"], np.round(comb.beta, 3).tolist())),
        "top3_logloss": ll,
    }
    res = {"meta": meta, "summary": summ, "same_races_v1a": same, "same_races_v1b": same_b,
           "user_dates": user, "calibration": cal, "skip_reasons": sk}
    (out_dir / "backtest.json").write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str))
    for name, bl in bets.items():
        if bl:
            pd.DataFrame([b.__dict__ for b in bl]).to_csv(out_dir / f"bets_{name}.csv", index=False)
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-from", default="20260101")
    ap.add_argument("--train-from", default="20240401")
    a = ap.parse_args()
    res = run(a.test_from, a.train_from)
    print(json.dumps({k: res[k] for k in ("meta", "summary")}, ensure_ascii=False, indent=1, default=str))


if __name__ == "__main__":
    main()
