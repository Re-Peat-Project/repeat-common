"""CHIRPS v2.0 daily from UCSB CHC's COGs against the IRI Data Library cut of the same tile-month (fetch_open_balance's two
CHIRPS sources). IRI passed the Earth Engine parity test (open_balance_parity_*.md), so CHC is fit as its fallback when the
two agree pixel for pixel.

    python scripts/check_chirps_chc_iri.py [--tiles +100_-05/2019-03 +105_-05/2025-07 ...]

Reads the cached IRI tile-months in $REPEAT_DATA/raw/chirps_v2_daily_iri/ and the same days from CHC. Pass rule, fixed before
the run: same days, same sea mask, every pixel within 0.01 mm. Writes repeat-common/docs/reports/chirps_chc_iri.md.
"""
from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from repeat_common import fetch_open_balance as O  # noqa: E402

DEFAULT = ["+100_-05/2019-03", "+100_-05/2025-07", "+105_-05/2018-02"]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--tiles", nargs="+", default=DEFAULT, help="<lon0>_<lat0>/<YYYY-MM> of cached IRI tile-months")
    a = ap.parse_args()
    rows = []
    for t in a.tiles:
        tile, ym = t.split("/")
        lon0, lat0 = (int(v) for v in tile.split("_"))
        month = date.fromisoformat(ym + "-01")
        z = np.load(O.data_dir() / "raw" / "chirps_v2_daily_iri" / tile / f"chirps_{ym}.npz")
        di, vi = [date.fromisoformat(d) for d in z["days"]], z["v"]
        nxt = date(month.year + month.month // 12, month.month % 12 + 1, 1)
        dc, vc = O._chirps_chc(lon0, lat0, month, nxt)
        vc = vc.copy()
        vc[vc < 0] = np.nan
        same_days = di == dc
        mask = bool((np.isnan(vi) == np.isnan(vc)).all()) if same_days else False
        diff = float(np.nanmax(np.abs(vi - vc))) if same_days else float("nan")
        ok = same_days and mask and diff <= 0.01
        rows.append((t, len(di), len(dc), mask, round(diff, 4), round(float(np.nanmean(vi)), 3), round(float(np.nanmean(vc)), 3), ok))
        print(rows[-1], flush=True)
    head = "| tile/month | days IRI | days CHC | sea mask equal | max pixel diff (mm) | mean IRI | mean CHC | pass |"
    lines = ["# CHIRPS v2.0 daily: UCSB CHC COGs against the IRI Data Library", "",
             f"Run {date.today()}. Pass rule: same days, same sea mask, every pixel within 0.01 mm.", "", head, "|" + "---|" * 8]
    lines += ["| " + " | ".join(str(v) for v in r) + " |" for r in rows]
    verdict = all(r[-1] for r in rows)
    lines += ["", f"**Result: {'pass' if verdict else 'FAIL'}.**", ""]
    rep = Path(__file__).resolve().parents[1] / "docs" / "reports" / "chirps_chc_iri.md"
    rep.write_text("\n".join(lines), encoding="utf-8")
    print(f"{'pass' if verdict else 'FAIL'}; wrote {rep}")
    sys.exit(0 if verdict else 1)


if __name__ == "__main__":
    main()
