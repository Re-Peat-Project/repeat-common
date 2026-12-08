"""Daily rain at rain-gauge stations: the gauge (GHCN-Daily) and four gridded products at the gauge's cell.

    python -m repeat_common.fetch_rain_points --stations stations.csv [--start 2016-01-01 --end 2025-12-31] [DATA_DIR]

stations.csv: id (GHCN-Daily id), lat, lon, name. Output: <DATA_DIR>/rain_points/<source>.csv, long format
(station, date, mm), one file per source, written once per source and reused if present (delete it to refetch):
  gauge     GHCN-Daily PRCP (NOAA NCEI, https://www.ncei.noaa.gov/data/global-historical-climatology-network-daily/access/),
            tenths of mm -> mm; days with a quality flag (Q attribute) dropped. The station's own day definition.
  pardig    PARDIG-NRT 2016-2025 (Google DeepMind, CC BY 4.0; gs://pardig_1, read over HTTPS from the time-series Zarr store),
            0.1 degree cell; rate (m/h) at each 15-min frame x 0.25 h, summed to UTC days (a day needs all 96 frames).
  era5      ERA5 daily precipitation sum, 0.25 degree, from the Open-Meteo archive API (models=era5, UTC days).
  chirps2   CHIRPS v2.0 daily COGs (data.chc.ucsb.edu), 0.05 degree cell.
  chirps3   CHIRPS v3.0 daily, 'sat' version (data.chc.ucsb.edu), 0.05 degree cell.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

GHCN = "https://www.ncei.noaa.gov/data/global-historical-climatology-network-daily/access/{id}.csv"
PARDIG = "https://storage.googleapis.com/pardig_1/NRT/zarr_rechunked_as_timeseries/2016_to_2025/predictions.zarr"
OPEN_METEO = ("https://archive-api.open-meteo.com/v1/archive?latitude={lat}&longitude={lon}&start_date={s}&end_date={e}"
              "&daily=precipitation_sum&models=era5&timezone=GMT")
CHIRPS = {
    "chirps2": "https://data.chc.ucsb.edu/products/CHIRPS/v2.0/global_daily/cogs/p05/{d:%Y}/chirps-v2.0.{d:%Y.%m.%d}.cog",
    "chirps3": "https://data.chc.ucsb.edu/products/CHIRPS/v3.0/daily/final/sat/{d:%Y}/chirps-v3.0.sat.{d:%Y.%m.%d}.tif",
}


def _get(url, tries=5, timeout=120):
    for k in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            if k == tries - 1:
                raise
            print(f"  retry {k + 1}: {str(e)[:100]}", flush=True)
            time.sleep(10 * (k + 1))


def gauge(st: pd.DataFrame, start, end) -> pd.DataFrame:
    out = []
    for r in st.itertuples():
        d = pd.read_csv(io.BytesIO(_get(GHCN.format(id=r.id))), usecols=["DATE", "PRCP", "PRCP_ATTRIBUTES"], low_memory=False)
        d = d.dropna(subset=["PRCP"])
        q = d.PRCP_ATTRIBUTES.fillna(",,,").str.split(",").str[1].fillna("")
        n0 = len(d)
        d = d[q.str.strip() == ""]
        d = d[(d.DATE >= str(start.date())) & (d.DATE <= str(end.date()))]
        out.append(pd.DataFrame({"station": r.id, "date": d.DATE, "mm": d.PRCP / 10.0}))
        print(f"  gauge {r.id} {r.name}: {len(d)} days in period ({n0 - len(q[q.str.strip() == ''])} flagged dropped overall)", flush=True)
    return pd.concat(out)


def pardig(st: pd.DataFrame, start, end) -> pd.DataFrame:
    import xarray as xr
    ds = xr.open_zarr(PARDIG, chunks=None, consolidated=True, zarr_format=3)
    t = pd.DatetimeIndex(ds["time"].values)
    lat, lon = ds["latitude"].values, ds["longitude"].values
    out = []
    for r in st.itertuples():
        i, j = int(np.abs(lat - r.lat).argmin()), int(np.abs(lon - r.lon % 360).argmin())
        a = ds["precipitation"][:, i, j].values.astype("float64") * 1000.0 * 0.25
        s = pd.Series(a, index=t)
        g = s.groupby(s.index.floor("D"))
        day = g.sum(min_count=1).where(g.count() == 96)
        day = day[(day.index >= start) & (day.index <= end)]
        out.append(pd.DataFrame({"station": r.id, "date": day.index.strftime("%Y-%m-%d"), "mm": day.values}))
        print(f"  pardig {r.id}: cell {lat[i]:.1f},{lon[j]:.1f}, {int(day.notna().sum())} days", flush=True)
    return pd.concat(out)


def era5(st: pd.DataFrame, start, end) -> pd.DataFrame:
    out = []
    for r in st.itertuples():
        j = json.loads(_get(OPEN_METEO.format(lat=r.lat, lon=r.lon, s=start.date(), e=end.date())))
        out.append(pd.DataFrame({"station": r.id, "date": j["daily"]["time"], "mm": j["daily"]["precipitation_sum"]}))
        print(f"  era5 {r.id}: cell {j['latitude']},{j['longitude']}", flush=True)
        time.sleep(2)
    return pd.concat(out)


def chirps(st: pd.DataFrame, start, end, key: str, cache: Path, workers: int = 8) -> pd.DataFrame:
    import rasterio
    os.environ.setdefault("GDAL_HTTP_MAX_RETRY", "5")
    os.environ.setdefault("GDAL_HTTP_RETRY_DELAY", "5")
    os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
    xy = list(zip(st.lon, st.lat))

    def one(d):
        for k in range(4):
            try:
                with rasterio.open("/vsicurl/" + CHIRPS[key].format(d=d)) as s:
                    v = np.array([x[0] for x in s.sample(xy)], dtype="float64")
                v[v < 0] = np.nan
                return v
            except Exception as e:  # noqa: BLE001
                if k == 3:
                    print(f"  {key} {d.date()} FAILED: {str(e)[:120]}", flush=True)
                    return np.full(len(xy), np.nan)
                time.sleep(10 * (k + 1))

    cache.mkdir(parents=True, exist_ok=True)
    frames = []
    for y in range(start.year, end.year + 1):
        f = cache / f"{key}_{y}.npz"
        days = pd.date_range(max(start, pd.Timestamp(y, 1, 1)), min(end, pd.Timestamp(y, 12, 31)))
        if f.exists() and list(np.load(f)["ids"]) == list(st.id):
            v = np.load(f)["v"]
        else:
            t0 = time.time()
            with ThreadPoolExecutor(workers) as ex:
                v = np.array(list(ex.map(one, days)))
            np.savez_compressed(f, v=v, ids=np.array(st.id))
            print(f"  {key} {y}: {len(days)} days in {time.time() - t0:.0f}s, {np.isnan(v).all(axis=1).sum()} days missing", flush=True)
        frames.append(pd.DataFrame(v, index=days.strftime("%Y-%m-%d"), columns=st.id))
    w = pd.concat(frames)
    w.index.name = "date"
    return w.reset_index().melt(id_vars="date", var_name="station", value_name="mm")[["station", "date", "mm"]]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stations", required=True)
    ap.add_argument("--start", default="2016-01-01")
    ap.add_argument("--end", default="2025-12-31")
    ap.add_argument("--sources", nargs="+", default=["gauge", "pardig", "era5", "chirps2", "chirps3"])
    ap.add_argument("data_dir", nargs="?", default=os.environ.get("REPEAT_DATA", "_data"))
    a = ap.parse_args()
    st = pd.read_csv(a.stations, dtype={"id": str})
    start, end = pd.Timestamp(a.start), pd.Timestamp(a.end)
    out = Path(a.data_dir) / "rain_points"
    out.mkdir(parents=True, exist_ok=True)
    st.to_csv(out / "stations.csv", index=False)
    for src in a.sources:
        f = out / f"{src}.csv"
        if f.exists():
            print(f"{src}: have {f}", flush=True)
            continue
        print(f"{src}: fetching for {len(st)} stations, {start.date()}..{end.date()}", flush=True)
        if src == "gauge":
            d = gauge(st, start, end)
        elif src == "pardig":
            d = pardig(st, start, end)
        elif src == "era5":
            d = era5(st, start, end)
        else:
            d = chirps(st, start, end, src, out / "cache")
        d.to_csv(f, index=False, float_format="%.2f")
        print(f"{src}: {len(d)} rows -> {f}", flush=True)


if __name__ == "__main__":
    main()
