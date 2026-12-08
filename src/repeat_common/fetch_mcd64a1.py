"""MODIS MCD64A1 v6.1 monthly burned area (500 m) for Indonesia from Microsoft Planetary Computer: no login, no compute quota.

  python -m repeat_common.fetch_mcd64a1 --year 2026 [--months 1-9] [--out $REPEAT_DATA/burned/mcd64a1]

Searches the Planetary Computer STAC API (collection ``modis-64A1-061``) for the MODIS sinusoidal tiles over Indonesia and downloads
the ``Burn_Date`` band of each month as a Cloud-Optimised GeoTIFF: ``<out>/<year>/<YYYY-MM>/<tile>.tif`` (day of year burned 1-366;
0 not burned; -1 unmapped; -2 water). Each asset URL is signed anonymously through the Planetary Computer SAS sign endpoint. Resumable: files
already on disk are skipped. A ``source.json`` records the collection, the items and their processing dates.

Product: Giglio, L., Justice, C., Boschetti, L., Roy, D. (2021). MODIS/Terra+Aqua Burned Area Monthly L3 Global 500m SIN Grid V061.
NASA EOSDIS Land Processes DAAC. doi:10.5067/MODIS/MCD64A1.061. Public domain (NASA).
"""
from __future__ import annotations

import argparse
import json
import os
import time
import urllib.parse
import urllib.request
from pathlib import Path

STAC = "https://planetarycomputer.microsoft.com/api/stac/v1/search"
SIGN = "https://planetarycomputer.microsoft.com/api/sas/v1/sign?href="
COLLECTION = "modis-64A1-061"
BBOX = [94.5, -11.5, 141.5, 6.5]       # Indonesia


def _post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)


def items(year: int, m0: int, m1: int) -> list[dict]:
    out, body = [], {"collections": [COLLECTION], "bbox": BBOX, "limit": 200,
                     "datetime": f"{year}-{m0:02d}-01T00:00:00Z/{year}-{m1:02d}-28T23:59:59Z"}
    url = STAC
    while url:
        d = _post(url, body)
        out += d["features"]
        nxt = [l for l in d.get("links", []) if l.get("rel") == "next"]
        url, body = (nxt[0]["href"], nxt[0].get("body", body)) if nxt else (None, None)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--year", type=int, required=True)
    ap.add_argument("--months", default="1-12", help="e.g. 1-9")
    ap.add_argument("--out", default=os.path.join(os.environ.get("REPEAT_DATA", "_data"), "burned", "mcd64a1"))
    a = ap.parse_args(argv)
    m0, m1 = (int(x) for x in a.months.split("-"))
    its = items(a.year, m0, m1)
    out = Path(a.out) / str(a.year)
    rec = []
    for it in sorted(its, key=lambda f: f["id"]):
        month = it["properties"]["start_datetime"][:7] if "start_datetime" in it["properties"] else it["properties"]["datetime"][:7]
        tile = it["id"].split(".")[2]
        f = out / month / f"{tile}.tif"
        rec.append({"id": it["id"], "month": month, "tile": tile})
        if f.exists():
            continue
        f.parent.mkdir(parents=True, exist_ok=True)
        for k in range(4):
            try:
                # signed per file: the collection token endpoint can hand out an expired token
                href = json.load(urllib.request.urlopen(SIGN + urllib.parse.quote(it["assets"]["Burn_Date"]["href"], safe=""), timeout=60))["href"]
                tmp = f.with_suffix(".part")
                urllib.request.urlretrieve(href, tmp)
                tmp.replace(f)
                break
            except Exception:  # noqa: BLE001
                if k == 3:
                    raise
                time.sleep(10 * (k + 1))
        print(month, tile, f"{f.stat().st_size / 1e6:.1f} MB", flush=True)
    months = sorted({r["month"] for r in rec})
    (out / "source.json").write_text(json.dumps({"collection": COLLECTION, "stac": STAC, "bbox": BBOX, "year": a.year, "months": months,
                                                 "n_items": len(rec), "items": rec, "fetched": time.strftime("%Y-%m-%d"),
                                                 "doi": "10.5067/MODIS/MCD64A1.061"}, indent=1), encoding="utf-8")
    print(f"{len(rec)} tile-months, months {months[0] if months else '-'} to {months[-1] if months else '-'} -> {out}")


if __name__ == "__main__":
    main()
