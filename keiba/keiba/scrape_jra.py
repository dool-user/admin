"""JRA公式サイト（www.jra.go.jp）の「過去のレース結果」から、レース結果・単複オッズ・3連複オッズを取得する。

- robots.txt は全許可（Disallow 空）。それでも負荷をかけないよう、1リクエストごとに間隔を空ける。
- 取得済みレースはスキップするので、途中で止めても再実行で続きから取れる。
- 出力: data/races/YYYYMM.jsonl（1行1レース）、data/trio_odds/YYYYMM.jsonl（3連複オッズ）

使い方:
    python -m keiba.scrape_jra --from 202401 --to 202612
    python -m keiba.scrape_jra --from 202511 --to 202612 --trio-from 202507
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE = "https://www.jra.go.jp/JRADB/"
UA = "Mozilla/5.0 (personal research; low-rate)"
DATA = Path(__file__).resolve().parent.parent / "data"

VENUES = {"01": "札幌", "02": "函館", "03": "福島", "04": "新潟", "05": "東京",
          "06": "中山", "07": "中京", "08": "京都", "09": "阪神", "10": "小倉"}


class Fetcher:
    def __init__(self, interval: float = 1.0):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = UA
        self.interval = interval
        self.last = 0.0
        self.count = 0

    def get(self, page: str, cname: str) -> str:
        for attempt in range(5):
            wait = self.interval - (time.time() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.time()
            try:
                r = self.s.post(BASE + page, data={"cname": cname}, timeout=30)
                self.count += 1
                if r.status_code == 200 and len(r.content) > 5000:
                    return r.content.decode("cp932", errors="replace")
                err = f"HTTP {r.status_code} len={len(r.content)}"
            except requests.RequestException as e:  # noqa: PERF203
                err = repr(e)
            backoff = 5 * (2 ** attempt)
            print(f"  retry {attempt + 1} {cname}: {err}; sleep {backoff}s", file=sys.stderr)
            time.sleep(backoff)
        raise RuntimeError(f"failed: {cname}")


# ---------- index / month / day ----------

def month_cnames(f: Fetcher) -> dict[str, str]:
    html = f.get("accessS.html", "pw01skl00999999/B3")
    params = dict(re.findall(r'objParam\["(\d{4})"\]="([0-9A-F]{2})"', html))
    m = re.search(r'var yearMonth = "(\d{6})"', html)
    current = m.group(1) if m else "999999"
    out = {}
    for yymm, ck in params.items():
        ym = "20" + yymm if int(yymm[:2]) < 80 else "19" + yymm
        prefix = "pw01skl00" if ym >= current else "pw01skl10"
        out[ym] = f"{prefix}{ym}/{ck}"
    return out


def day_cnames(f: Fetcher, month_cname: str) -> list[str]:
    html = f.get("accessS.html", month_cname)
    return sorted(set(re.findall(r"pw01srl\d+/[0-9A-F]{2}", html)))


def race_cnames(f: Fetcher, day_cname: str) -> list[str]:
    html = f.get("accessS.html", day_cname)
    return sorted(set(re.findall(r"pw01sde\d+/[0-9A-F]{2}", html)))


def race_id_from(cname: str) -> str:
    # pw01sde10 VV YYYY KK DD RR YYYYMMDD /CK  -> VVYYYYKKDDRR
    d = re.match(r"pw01sde10(\d{12})(\d{8})/", cname)
    return d.group(1)


# ---------- parsers ----------

def _txt(el) -> str:
    return el.get_text(" ", strip=True) if el is not None else ""


def _num(s: str):
    s = s.replace(",", "").strip()
    try:
        return float(s) if "." in s else int(s)
    except ValueError:
        return None


def parse_result(html: str, cname: str) -> dict:
    soup = BeautifulSoup(html, "lxml")
    rid = race_id_from(cname)
    date = re.match(r"pw01sde10\d{12}(\d{8})/", cname).group(1)
    rec: dict = {
        "race_id": rid, "date": date, "venue_code": rid[0:2], "venue": VENUES.get(rid[0:2], rid[0:2]),
        "kai": int(rid[6:8]), "nichi": int(rid[8:10]), "race_no": int(rid[10:12]),
    }
    rec["race_name"] = _txt(soup.select_one(".race_name"))
    for key, sel in [("category", ".type .category"), ("class", ".type .class"),
                     ("rule", ".type .rule"), ("weight_rule", ".type .weight")]:
        rec[key] = _txt(soup.select_one(sel))
    course = _txt(soup.select_one(".type .course"))
    m = re.search(r"([\d,]+)\s*メートル", course)
    rec["distance"] = int(m.group(1).replace(",", "")) if m else None
    det = re.search(r"（(.*?)）", course)
    det = det.group(1) if det else ""
    rec["course_detail"] = det
    rec["surface"] = "障害" if "障害" in course or "障害" in rec["category"] else ("芝" if det.startswith("芝") else ("ダート" if "ダート" in det else det))
    baba = soup.select_one(".cell.baba")
    rec["weather"] = _txt(baba.select_one(".weather .txt")) if baba else ""
    rec["going_turf"] = _txt(baba.select_one(".turf .txt")) if baba else ""
    rec["going_dirt"] = _txt(baba.select_one(".durt .txt, .dirt .txt")) if baba else ""
    rec["is_shinba"] = "新馬" in rec["class"] or "新馬" in rec["race_name"]

    runners = []
    for tr in soup.select("table.basic tbody tr"):
        num = tr.select_one("td.num")
        horse = tr.select_one("td.horse")
        if num is None or horse is None:
            continue
        a = horse.select_one("a")
        mh = re.search(r"pw01dud\d\d(\d{10})/", a.get("href", "") + a.get("onclick", "")) if a else None
        hid = mh.group(1) if mh else None
        jk = tr.select_one("td.jockey a")
        tn = tr.select_one("td.trainer a")
        hw = _txt(tr.select_one("td.h_weight"))
        mhw = re.match(r"(\d+)\s*\(([-+]?\d+|0)\)", hw.replace(" ", ""))
        place_txt = _txt(tr.select_one("td.place"))
        runners.append({
            "place": _num(place_txt) if place_txt.isdigit() else None,
            "place_raw": place_txt,
            "waku": _num(re.sub(r"\D", "", (tr.select_one("td.waku img") or {}).get("alt", "") if tr.select_one("td.waku img") else "") or "0"),
            "num": _num(_txt(num)),
            "horse_id": hid,
            "horse": a.get_text(strip=True) if a else _txt(horse),
            "sex_age": _txt(tr.select_one("td.age")),
            "kinryo": _num(_txt(tr.select_one("td.weight"))),
            "jockey_id": (re.search(r"pw04kmk(\d+)/", jk.get("onclick", "")) or [None, None])[1] if jk else None,
            "jockey": _txt(tr.select_one("td.jockey")),
            "time": _txt(tr.select_one("td.time")),
            "margin": _txt(tr.select_one("td.margin")),
            "corners": [_num(li.get_text(strip=True)) for li in tr.select("td.corner li")],
            "f3": _num(_txt(tr.select_one("td.f_time"))),
            "h_weight": int(mhw.group(1)) if mhw else None,
            "h_weight_diff": int(mhw.group(2)) if mhw else None,
            "trainer_id": (re.search(r"pw05cmk(\d+)/", tn.get("onclick", "")) or [None, None])[1] if tn else None,
            "trainer": _txt(tr.select_one("td.trainer")),
            "pop": _num(_txt(tr.select_one("td.pop"))),
        })
    rec["runners"] = runners
    rec["n_runners"] = len(runners)

    pay = {}
    for li in soup.select("ul.refund_unit_list > li, div.refund_area li"):
        dt = li.select_one("dt")
        if dt is None:
            continue
        lines = []
        for ln in li.select("div.line"):
            lines.append([_txt(ln.select_one(".num")), _num(_txt(ln.select_one(".yen")).replace("円", "")),
                          _num(_txt(ln.select_one(".pop")).replace("番人気", ""))])
        pay[dt.get_text(strip=True)] = lines
    rec["payouts"] = pay

    m = re.search(r"pw151ou\d+Z/[0-9A-F]{2}", html)
    rec["odds_cname"] = m.group(0) if m and rid in m.group(0) else None
    m2 = re.search(r"pw151ou1" + rid + r"\d{8}Z/[0-9A-F]{2}", html)
    if m2:
        rec["odds_cname"] = m2.group(0)
    return rec


def parse_win_odds(html: str) -> tuple[dict, dict, str | None]:
    soup = BeautifulSoup(html, "lxml")
    win, place = {}, {}
    for tr in soup.select("tr"):
        num = tr.select_one("td.num")
        tan = tr.select_one("td.odds_tan")
        if num is None or tan is None:
            continue
        n = _num(_txt(num))
        win[n] = _num(_txt(tan))
        fk = tr.select_one("td.odds_fuku")
        if fk is not None:
            place[n] = [_num(_txt(fk.select_one(".min"))), _num(_txt(fk.select_one(".max")))]
    m = re.search(r"pw157ou\d+Z99/[0-9A-F]{2}", html)
    return win, place, (m.group(0) if m else None)


def parse_trio_odds(html: str) -> dict:
    soup = BeautifulSoup(html, "lxml")
    out = {}
    for tb in soup.select("table.fuku3"):
        cap = _txt(tb.select_one("caption"))
        m = re.match(r"(\d+)-(\d+)", cap)
        if not m:
            continue
        a, b = int(m.group(1)), int(m.group(2))
        for tr in tb.select("tr"):
            th, td = tr.select_one("th"), tr.select_one("td")
            v = _num(_txt(td)) if td is not None else None
            if th is None or v is None:
                continue
            c = int(_txt(th))
            out["-".join(map(str, sorted((a, b, c))))] = v
    return out


# ---------- driver ----------

def load_done(path: Path) -> set[str]:
    if not path.exists():
        return set()
    done = set()
    with path.open() as fh:
        for line in fh:
            try:
                done.add(json.loads(line)["race_id"])
            except (json.JSONDecodeError, KeyError):
                pass
    return done


def scrape_month(f: Fetcher, ym: str, cname: str, want_trio: bool) -> int:
    races_p = DATA / "races" / f"{ym}.jsonl"
    trio_p = DATA / "trio_odds" / f"{ym}.jsonl"
    races_p.parent.mkdir(parents=True, exist_ok=True)
    trio_p.parent.mkdir(parents=True, exist_ok=True)
    done = load_done(races_p)
    trio_done = load_done(trio_p)
    n = 0
    for dc in day_cnames(f, cname):
        rcs = race_cnames(f, dc)
        for rc in rcs:
            rid = race_id_from(rc)
            if rid in done and (not want_trio or rid in trio_done):
                continue
            if rid in done:
                rec = None
            else:
                html = f.get("accessS.html", rc)
                try:
                    rec = parse_result(html, rc)
                except Exception as e:  # noqa: BLE001
                    fp = DATA / "failed" / f"{rid}.html"
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_text(html)
                    print(f"  !! parse failed {rid}: {e!r}", file=sys.stderr)
                    continue
                if rec["surface"] == "障害":
                    done.add(rid)
                    continue
                if rec["odds_cname"] and not rec["is_shinba"]:
                    win, place, trio_c = parse_win_odds(f.get("accessO.html", rec["odds_cname"]))
                    rec["odds_win"], rec["odds_place"], rec["trio_cname"] = win, place, trio_c
                with races_p.open("a") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                done.add(rid)
                n += 1
            if want_trio and rid not in trio_done:
                trio_c = rec.get("trio_cname") if rec else _lookup_trio_cname(races_p, rid)
                if trio_c:
                    odds = parse_trio_odds(f.get("accessO.html", trio_c))
                    with trio_p.open("a") as fh:
                        fh.write(json.dumps({"race_id": rid, "odds": odds}) + "\n")
                    trio_done.add(rid)
        print(f"{ym} day {dc[16:24] if len(dc) > 24 else dc}: total new {n}, requests {f.count}", flush=True)
    return n


def _lookup_trio_cname(path: Path, rid: str):
    with path.open() as fh:
        for line in fh:
            r = json.loads(line)
            if r["race_id"] == rid:
                return r.get("trio_cname")
    return None


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="frm", required=True, help="YYYYMM")
    ap.add_argument("--to", dest="to", required=True, help="YYYYMM")
    ap.add_argument("--trio-from", default="999999", help="この月以降は3連複オッズも取得 (YYYYMM)")
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--newest-first", action="store_true")
    a = ap.parse_args(argv)
    f = Fetcher(a.interval)
    months = month_cnames(f)
    targets = sorted((ym for ym in months if a.frm <= ym <= a.to), reverse=a.newest_first)
    for ym in targets:
        try:
            scrape_month(f, ym, months[ym], want_trio=ym >= a.trio_from)
        except RuntimeError as e:
            print(f"!! {ym}: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
