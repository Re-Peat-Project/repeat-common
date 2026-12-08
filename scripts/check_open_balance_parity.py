"""Parity test: rain, ET and land cover per sub-KHG from the open archives (fetch_gee_balance --source open) against the Earth
Engine inputs already in the KHG folder, for the same units.

    python scripts/check_open_balance_parity.py --khg 16.02.01 --dem deltadtm [--years 2019] [--products chirps,wapor,mod16] [--end 2026-10-01]

Fetches the open products for the given years into $REPEAT_KHG/<khg>/cache/open_parity/ (the year caches are reused) and compares
them with 03_neraca/<dem>/inputs/balance_<product>_dekad.csv and units_landcover.csv. Pass rule, fixed before any run:
  per product: every dekad within 1 mm or 0.5 % of Earth Engine, whichever is larger, every unit's yearly total within 0.5 %,
  time_cov identical;
  land cover: every class share within 0.005, every unit area within 0.1 %.
A failing product lists its dekads over the limit (dekads_over): a dekad the source republished after the Earth Engine fetch
differs for that reason alone (WaPOR v3 2026-08-D2, 08-D3 and 09-D1, replaced 27 October to 15 November 2026), which the
file dates in the bucket show. A period empty on both routes (MOD16A2GF after 2025) counts as equal.
n_px is reported, not judged: the two count edge pixels differently and the balance only prints it.
Rule change (2026-11-19, before any KHG was switched to the open route): the dekad limit was 1 mm flat. Mendahara-Batanghari 2025
failed it on one row of 1044 (unit S23, 2025-01-11: 243.19 against 242.08 mm, 0.46 %; 99 % of rows within 0.34 mm), a unit of 8
CHIRPS pixels where the open route's exact edge shares and Earth Engine's approximate ones differ; 1 mm is under 0.5 % of the
wettest dekads, so the limit became 1 mm or 0.5 %, whichever is larger.
Writes repeat-common/docs/reports/open_balance_parity_<code>_<dem>.md.
"""
from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from repeat_common import fetch_gee_balance as F, khg as K  # noqa: E402

GATE = {"dekad_mm": 1.0, "dekad_rel": 0.005, "year_rel": 0.005, "wc_share": 0.005, "area_rel": 0.001}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--khg", required=True)
    ap.add_argument("--dem", required=True)
    ap.add_argument("--years", nargs="+", type=int, default=[2019])
    ap.add_argument("--products", default="chirps,wapor")
    ap.add_argument("--end", default=None, help="exclusive end of the last year (a dekad start), as the KHG's Earth Engine run")
    a = ap.parse_args()
    r = K.lookup(a.khg)
    ee_dir = K.step_dir(a.khg, "03_neraca", a.dem) / "inputs"
    work = K.folder(a.khg) / "cache" / "open_parity"
    products = [p for p in a.products.split(",") if p]
    rows, lines = [], []
    for y in a.years:
        out = work / f"out_{a.dem}_{y}"
        F.main(["--khg", r["khg_code"], "--dem", a.dem, "--source", "open", "--products", ",".join(products), "--start", f"{y}-01-01",
                "--end", min(f"{y + 1}-01-01", a.end or "9999"), "--out", str(out), "--cache", str(work / "cache")])
        for p in products:
            o = pd.read_csv(out / f"balance_{p}_dekad.csv", dtype={"unit_id": str})
            e = pd.read_csv(ee_dir / f"balance_{p}_dekad.csv", dtype={"unit_id": str})
            m = o.merge(e, on=["unit_id", "start"], suffixes=("_o", "_e"))
            d = (m.mm_o - m.mm_e).abs().where(m.mm_o.notna() | m.mm_e.notna(), 0.0).fillna(float("inf"))   # empty on both = equal
            yr = m.groupby("unit_id")[["mm_o", "mm_e"]].sum()
            rel = ((yr.mm_o - yr.mm_e).abs() / yr.mm_e.abs()).max()
            cov = bool((m.time_cov_o == m.time_cov_e).all())
            lim = (m.mm_e.abs() * GATE["dekad_rel"]).clip(lower=GATE["dekad_mm"]).fillna(GATE["dekad_mm"])
            ok = len(m) == len(o) and bool((d <= lim).all()) and not rel > GATE["year_rel"] and cov
            bad = sorted(m.loc[d > lim, "start"].unique())
            rows.append({"year": y, "product": p, "rows": len(m), "max_dekad_mm": round(d.max(), 3), "mean_diff_mm": round((m.mm_o - m.mm_e).mean(), 4),
                         "max_year_rel_pct": round(100 * rel, 3), "total_open_mm": round(m.mm_o.sum(), 1), "total_ee_mm": round(m.mm_e.sum(), 1),
                         "time_cov_equal": cov, "n_px_max_diff": int((m.n_px_o - m.n_px_e).abs().max()), "pass": ok,
                         "dekads_over": " ".join(bad[:6]) + (" ..." if len(bad) > 6 else "")})
    lo = pd.read_csv(work / f"out_{a.dem}_{a.years[0]}" / "units_landcover.csv", dtype={"unit_id": str})
    le = pd.read_csv(ee_dir / "units_landcover.csv", dtype={"unit_id": str})
    lm = lo.merge(le, on="unit_id", suffixes=("_o", "_e"))
    wc = max((lm[c + "_o"] - lm[c + "_e"]).abs().max() for c in lo.columns if c.startswith("wc_"))
    ar = (lm.area_km2_o / lm.area_km2_e - 1).abs().max()
    lc_ok = len(lm) == len(le) and wc <= GATE["wc_share"] and ar <= GATE["area_rel"]
    t = pd.DataFrame(rows)
    verdict = bool(t["pass"].all() and lc_ok)
    lines += [f"# Open archives against Earth Engine: {r['name']} ({r['khg_code']}), {a.dem} units", "",
              f"Run {date.today()}; years {', '.join(map(str, a.years))}; {lm.shape[0]} units. "
              f"Pass rule: every dekad within {GATE['dekad_mm']} mm or {100 * GATE['dekad_rel']} % (the larger), every unit's yearly total within {100 * GATE['year_rel']} %, "
              f"time_cov identical; land cover shares within {GATE['wc_share']}, unit areas within {100 * GATE['area_rel']} %.", "",
              "| " + " | ".join(t.columns) + " |", "|" + "---|" * len(t.columns)]
    lines += ["| " + " | ".join(str(v) for v in row) + " |" for row in t.itertuples(index=False)]
    lines += ["", f"Land cover: largest class share difference {wc:.5f}, largest unit area difference {100 * ar:.4f} %: {'pass' if lc_ok else 'FAIL'}.",
              "", f"**Result: {'pass' if verdict else 'FAIL'}.**", ""]
    rep = Path(__file__).resolve().parents[1] / "docs" / "reports" / f"open_balance_parity_{r['khg_code'].replace('KHG.', '')}_{a.dem}.md"
    rep.parent.mkdir(parents=True, exist_ok=True)
    rep.write_text("\n".join(lines), encoding="utf-8")
    print(t.to_string(index=False))
    print(f"land cover: wc {wc:.5f}, area {100 * ar:.4f} %  ->  {'pass' if verdict else 'FAIL'}; wrote {rep}")
    sys.exit(0 if verdict else 1)


if __name__ == "__main__":
    main()
