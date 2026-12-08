"""PARDIG rain (Google DeepMind, CC BY 4.0) as a KHG-mean daily series on local days.

    python -m repeat_common.fetch_pardig --khg <khg.gpkg> --start 2026-04-01 --end 2026-10-15 --out <pardig_daily.csv> [--tz 7]

PARDIG gives a precipitation rate (m/h) every 15 minutes on a 0.1 degree grid. A frame stands for its 15 minutes, so a day's rain is
sum(rate) x 0.25 h x 1000 (mm). The local day d (UTC+tz) holds the frames from d 00:00 local = d - tz h UTC up to, not including,
the next local midnight; a day needs all 96 frames.
Two routes, chosen by date:
  - up to 2025-12-31: the time-series Zarr store on Google Cloud Storage (public HTTPS, no login), the cells touching the KHG,
    weighted by the share of each cell inside the KHG;
  - from 2026-01-01: Earth Engine (projects/gcp-public-data-weathernext/assets/PARDIG_1_NRT; the GCS store holds 2026 as one
    global frame per 15 minutes, too heavy to read for a long window). Interactive requests, one per month, no batch task;
    reduceRegion mean, which weights cells by the share inside the KHG. Needs ee.Initialize (EE_PROJECT).
Output: date, P_pardig_mm, frames (number of 15-min frames found for the day).
With --dekad-out, also the dekad table read by repeat-neraca-model as `--rain pardig` (same columns as fetch_gee_balance:
unit_id, start, end, days, mm, n_px, time_cov; dekads start on the 1st, 11th and 21st; time_cov = share of days with all frames).
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path

import numpy as np
import pandas as pd

ZARR = "https://storage.googleapis.com/pardig_1/NRT/zarr_rechunked_as_timeseries/2016_to_2025/predictions.zarr"
EE_ID = "projects/gcp-public-data-weathernext/assets/PARDIG_1_NRT"
ZARR_END = pd.Timestamp("2025-12-31")
RES = 0.1


def _cell_weights(geom, lat, lon):
    """(i, j, weight) of the 0.1 degree cells touching the geometry (EPSG:4326); weight = share of the KHG area in the cell."""
    from shapely.geometry import box
    w, s, e, n = geom.bounds
    ii = np.flatnonzero((lat >= s - RES) & (lat <= n + RES))
    jj = np.flatnonzero((lon >= (w - RES) % 360) & (lon <= (e + RES) % 360))
    out = []
    for i in ii:
        for j in jj:
            lo = lon[j] if lon[j] <= 180 else lon[j] - 360
            a = geom.intersection(box(lo - RES / 2, lat[i] - RES / 2, lo + RES / 2, lat[i] + RES / 2)).area
            if a > 0:
                out.append((int(i), int(j), a))
    tot = sum(x[2] for x in out)
    return [(i, j, a / tot) for i, j, a in out]


def daily_zarr(geom, start, end, tz: int = 7) -> pd.DataFrame:
    import xarray as xr
    ds = xr.open_zarr(ZARR, chunks=None, consolidated=True, zarr_format=3)
    t = pd.DatetimeIndex(ds["time"].values)
    cw = _cell_weights(geom, ds["latitude"].values, ds["longitude"].values)
    sel = (t >= start - pd.Timedelta(hours=tz)) & (t < end + pd.Timedelta(days=1) - pd.Timedelta(hours=tz))
    k0, k1 = int(np.flatnonzero(sel)[0]), int(np.flatnonzero(sel)[-1]) + 1
    acc = np.zeros(k1 - k0)
    for i, j, w in cw:
        acc += w * ds["precipitation"][k0:k1, i, j].values.astype("float64")
    s = pd.Series(acc * 1000.0 * 0.25, index=t[k0:k1] + pd.Timedelta(hours=tz))
    g = s.groupby(s.index.floor("D"))
    return pd.DataFrame({"date": g.sum().index, "P_pardig_mm": g.sum().values, "frames": g.count().values})


def daily_ee(geom, start, end, tz: int = 7) -> pd.DataFrame:
    import ee
    if not getattr(ee.data, "is_initialized", lambda: False)():
        ee.Initialize(project=os.environ.get("EE_PROJECT", "ee-danylaksono"))
    g = ee.Geometry(geom.__geo_interface__)
    col = ee.ImageCollection(EE_ID).select("precipitation")
    rows = []
    for m0 in pd.date_range(start.to_period("M").start_time, end, freq="MS"):
        days = [d for d in pd.date_range(m0, m0 + pd.offsets.MonthEnd(0)) if start <= d <= end]
        if not days:
            continue

        def one(dstr):
            d0 = ee.Date(dstr).advance(-tz, "hour")
            c = col.filterDate(d0, d0.advance(1, "day"))
            v = c.sum().multiply(1000 * 0.25).reduceRegion(ee.Reducer.mean(), g, scale=11132, crs="EPSG:4326",
                                                           maxPixels=1e8).get("precipitation")
            return ee.Feature(None, {"date": dstr, "mm": v, "frames": c.size()})

        fc = ee.FeatureCollection([one(f"{d:%Y-%m-%d}") for d in days]).getInfo()
        for f in fc["features"]:
            p = f["properties"]
            rows.append({"date": pd.Timestamp(p["date"]), "P_pardig_mm": p.get("mm"), "frames": p["frames"]})
        print(f"  PARDIG EE {m0:%Y-%m}: {len(days)} days", flush=True)
    return pd.DataFrame(rows)


def khg_daily(geom, start, end, tz: int = 7) -> pd.DataFrame:
    start, end = pd.Timestamp(start), pd.Timestamp(end)
    parts = []
    if start <= ZARR_END:
        parts.append(daily_zarr(geom, start, min(end, ZARR_END), tz))
    if end > ZARR_END:
        parts.append(daily_ee(geom, max(start, ZARR_END + pd.Timedelta(days=1)), end, tz))
    d = pd.concat(parts, ignore_index=True)
    d = d[(d.date >= start) & (d.date <= end)].reset_index(drop=True)
    d.loc[d.frames < 96, "P_pardig_mm"] = np.nan
    return d


def to_dekads(d: pd.DataFrame, unit_id: str) -> pd.DataFrame:
    """Dekad totals of a daily table (date, P_pardig_mm); a dekad's mm is NaN unless every day is complete."""
    d = d.set_index(pd.DatetimeIndex(d["date"]))["P_pardig_mm"]
    rows = []
    for m0 in pd.date_range(d.index.min().to_period("M").start_time, d.index.max(), freq="MS"):
        me = m0 + pd.offsets.MonthEnd(0)
        for a_, b_ in ((m0, m0 + pd.Timedelta(days=10)), (m0 + pd.Timedelta(days=10), m0 + pd.Timedelta(days=20)),
                       (m0 + pd.Timedelta(days=20), me + pd.Timedelta(days=1))):
            days = pd.date_range(a_, b_ - pd.Timedelta(days=1))
            v = d.reindex(days)
            cov = float(v.notna().mean())
            rows.append({"unit_id": unit_id, "start": a_.date().isoformat(), "end": b_.date().isoformat(), "days": len(days),
                         "mm": float(v.sum()) if cov == 1.0 else float("nan"), "n_px": np.nan, "time_cov": cov})
    return pd.DataFrame(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--khg", required=True, help="KHG polygon file (any CRS)")
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--tz", type=int, default=7)
    ap.add_argument("--out", required=True)
    ap.add_argument("--dekad-out", default=None, help="also write the dekad table (balance_pardig_dekad.csv for repeat-neraca-model)")
    ap.add_argument("--unit-id", default="KHG", help="unit_id written in the dekad table (the KHG code, e.g. KHG.15.05-07-10.01)")
    a = ap.parse_args()
    import geopandas as gpd
    geom = gpd.read_file(a.khg).to_crs(4326).geometry.union_all()
    d = khg_daily(geom, a.start, a.end, a.tz)
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    d.to_csv(a.out, index=False, float_format="%.3f")
    print(f"{len(d)} days, {int(d.P_pardig_mm.isna().sum())} incomplete; mean {d.P_pardig_mm.mean():.2f} mm/day -> {a.out}")
    if a.dekad_out:
        k = to_dekads(d, a.unit_id)
        k.to_csv(a.dekad_out, index=False, float_format="%.3f")
        print(f"{len(k)} dekads ({int((k.time_cov < 1).sum())} incomplete) -> {a.dekad_out}")


if __name__ == "__main__":
    main()
