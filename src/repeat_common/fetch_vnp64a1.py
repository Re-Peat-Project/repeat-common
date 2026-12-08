"""Fetch Indonesia's VNP64A1 v2 burned-area season on the native sinusoidal grid.

    python -m repeat_common.fetch_vnp64a1 --year 2026 --through-month 9 --project ee-danylaksono

Writes a resumable, windowed GeoTIFF to burned/vnp64a1/<year>/ with two bands:
the month of first mapped burn (0 if none) and the number of observed months.
Coverage is checked against Earth Engine before any output is written.
"""
from __future__ import annotations

import argparse
from datetime import date
import json
import os
from pathlib import Path
import time

from shapely.geometry import box

from repeat_common import gee

COLLECTION = "NASA/VIIRS/002/VNP64A1"
BBOX = (94.5, -11.5, 141.8, 6.5)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--year", type=int, required=True)
    parser.add_argument("--through-month", type=int, required=True, choices=range(1, 13))
    parser.add_argument("--project")
    parser.add_argument("--out", type=Path, default=Path(os.environ.get("REPEAT_DATA", "_data")) / "burned" / "vnp64a1")
    args = parser.parse_args(argv)
    year, last = args.year, args.through_month
    start = date(year, 1, 1)
    end = date(year + last // 12, last % 12 + 1, 1)
    dest = args.out / str(year) / f"vnp64a1_{year}_01-{last:02}.tif"
    sidecar = dest.with_suffix(".json")
    temp = dest.with_suffix(".building.tif")
    pending = dest.with_suffix(".building.json")
    if dest.exists() and sidecar.exists() and json.loads(sidecar.read_text(encoding="utf-8")).get("observed_months") == "QA land and valid data":
        print(f"Complete cached season: {dest}")
        return

    ee = gee.init(args.project)
    collection = ee.ImageCollection(COLLECTION).filterDate(str(start), str(end))
    available = collection.aggregate_array("system:time_start").map(
        lambda timestamp: ee.Date(timestamp).format("YYYY-MM")).getInfo()
    expected = [f"{year}-{month:02}" for month in range(1, last + 1)]
    if sorted(available) != expected:
        parser.exit(1, f"Requested complete months {expected}, but catalogue returned {available}\n")

    projection = collection.first().select("Burn_Date").projection().getInfo()
    month_starts = [(date(year, m, 1) - start).days + 1 for m in range(1, last + 1)]
    end_doy = (end - start).days
    burn_day = collection.select("Burn_Date").map(lambda image: image.updateMask(image.gt(0).And(image.lte(end_doy)))).min().unmask(0)
    first_month = ee.Image.constant(0)
    for doy in month_starts:
        first_month = first_month.add(burn_day.gte(doy))
    observed = collection.select("QA").map(lambda image: image.bitwiseAnd(3).eq(3).unmask(0)).sum()
    series = first_month.rename("burn_month").addBands(observed.rename("observed_months")).uint8()
    if not (temp.exists() and pending.exists()):
        gee.to_geotiff(series, box(*BBOX), temp, crs=projection["crs"], transform=projection["transform"], dtype="uint8",
                       source=COLLECTION, max_bytes=12 * 1024 * 1024)
        pending.write_text(json.dumps({"collection": COLLECTION, "doi": "10.5067/VIIRS/VNP64A1.002", "licence": "NASA public domain",
                                   "fetched": date.today().isoformat(), "months": expected, "bounds": BBOX, "native_grid": projection,
                                   "observed_months": "QA land and valid data"}, indent=2), encoding="utf-8")
    for attempt in range(6):
        try:
            temp.replace(dest)
            break
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(2)
    pending.replace(sidecar)
    print(dest)


if __name__ == "__main__":
    main()
