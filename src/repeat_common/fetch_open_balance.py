"""Rain, evapotranspiration and land cover per sub-KHG from the open archives, without Earth Engine.

    python -m repeat_common.fetch_gee_balance --khg 16.02.01 --dem deltadtm --source open --products chirps,wapor,mod16 \
        --start 2018-01-01 --end 2026-10-01

Called through `fetch_gee_balance --source open`, which writes the same files (balance_<product>_<step>.csv/.json,
units_landcover.csv) as the Earth Engine route; this module only replaces where the pixels come from. Sources:

  chirps    CHIRPS v2.0 daily, 0.05 degree, per 5 degree tile and month, kept in $REPEAT_DATA/raw/chirps_v2_daily_iri/ and
            shared by all KHG in the tile. Two sources, tried in the order of --chirps-sources (default iri,chc; a source
            that fails is skipped for the rest of the run): `iri`, the IRI/LDEO Data Library (Columbia University), which cuts
            the tile-month on the server in one request; `chc`, UCSB CHC's daily COGs
            (data.chc.ucsb.edu/products/CHIRPS/v2.0/global_daily/cogs/p05), one window read per day, at most two at a time
            (CHC resets connections under many parallel range reads). Both give the same pixels (scripts/check_chirps_chc_iri.py).
            No login.
  wapor     FAO WaPOR v3 L1-AETI-D, dekadal, 300 m (public bucket storage.googleapis.com/fao-gismgr-wapor-3-data). No login.
  mod16     MOD16A2GF v061 (gap-filled), 8-day, 500 m sinusoidal; mod16nrt: MOD16A2 v061. Granules found with NASA CMR and
            downloaded from LP DAAC with an Earthdata login (EARTHDATA_USERNAME, EARTHDATA_PASSWORD in the workspace .env);
            kept in $REPEAT_DATA/raw/modis/<product>.061/ because one tile serves many KHG.
  landcover ESA WorldCover v200 (2021), 10 m, from the AWS open bucket esa-worldcover. No login.

Method, as on Earth Engine: per period the sum over the source images that overlap it of (image value x scale x weight),
weight = overlap days / image days for a total (CHIRPS, MOD16) and overlap days for a rate (WaPOR); a pixel is summed over the
images where it is valid and is valid when any image is. The unit mean is weighted by the exact share of each pixel inside the
unit, on the product's own grid (degrees for CHIRPS and WaPOR, the MODIS sinusoidal grid for MOD16); n_px counts the valid pixels
the unit touches. Land cover counts the 10 m pixels whose centre lies in the unit. Remote files are read by window (HTTP range
requests, CHIRPS by a server-side cut); the window of a KHG (unit bounds snapped out to 0.1 degree) is cached per product and year in --cache as raw values,
so the DEM variants of one KHG read each file once.
"""
from __future__ import annotations

import math
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from .fetch_gee_balance import PRODUCTS, WC_CLASSES, periods, weights

CHIRPS = "https://iridl.ldeo.columbia.edu/SOURCES/.UCSB/.CHIRPS/.v2p0/.daily-improved/.global/.0p05/.prcp"
CHIRPS_CHC = "https://data.chc.ucsb.edu/products/CHIRPS/v2.0/global_daily/cogs/p05/{d:%Y}/chirps-v2.0.{d:%Y.%m.%d}.cog"
CHIRPS_SOURCE_NAMES = ("iri", "chc")
CHIRPS_SOURCES = ["iri", "chc"]               # tried in this order per tile-month; set by fetch_gee_balance --chirps-sources
_DOWN: set = set()                            # sources that failed earlier in this run, skipped while another is left
WAPOR = "https://storage.googleapis.com/fao-gismgr-wapor-3-data/DATA/WAPOR-3/MAPSET/L1-AETI-D/WAPOR-3.L1-AETI-D.{y}-{m:02d}-D{k}.tif"
WORLDCOVER = "https://esa-worldcover.s3.eu-central-1.amazonaws.com/v200/2021/map/ESA_WorldCover_10m_2021_v200_{tile}_Map.tif"
CMR = "https://cmr.earthdata.nasa.gov/search/granules.json"
MODIS = {"mod16": "MOD16A2GF", "mod16nrt": "MOD16A2"}
SINU = "+proj=sinu +lon_0=0 +x_0=0 +y_0=0 +R=6371007.181 +units=m +no_defs"
MODIS_TILE, MODIS_N = 1111950.5196666666, 2400            # tile size (m) and pixels per tile side of the 500 m grid
MODIS_X0, MODIS_Y0 = -20015109.354, 10007554.677
SOURCES = {"chirps": CHIRPS + " or " + CHIRPS_CHC.split("{d")[0], "wapor": WAPOR.split("WAPOR-3.L1")[0], "mod16": "LP DAAC MOD16A2GF.061 via CMR",
           "mod16nrt": "LP DAAC MOD16A2.061 via CMR", "landcover": WORLDCOVER.split("ESA_World")[0]}
GDAL_ENV = {"GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR", "GDAL_HTTP_MAX_RETRY": "6", "GDAL_HTTP_RETRY_DELAY": "5",
            "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif", "GDAL_HTTP_TIMEOUT": "120", "VSI_CACHE": "TRUE"}


def data_dir() -> Path:
    return Path(os.environ.get("REPEAT_DATA") or Path(__file__).resolve().parents[3] / "_data")


def load_env():
    """Read the workspace .env (EARTHDATA_USERNAME, EARTHDATA_PASSWORD) into the environment, without overriding."""
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parents[3] / ".env", override=False)


# ---------------- grids and windows ----------------
class Grid:
    """A window of a product grid: crs (EPSG:4326 or the MODIS sinusoidal), x0/y0 of the top-left corner, pixel size, shape."""

    def __init__(self, crs, x0, y0, res, h, w):
        self.crs, self.x0, self.y0, self.res, self.h, self.w = crs, x0, y0, res, h, w

    @classmethod
    def around(cls, units, crs, gx0, gy0, res, pad=0.1):
        """The pixels of the global grid (origin gx0, gy0, pixel res) covering the units' lon/lat bounds snapped out to `pad`
        degrees, so units sets of one KHG (DEM variants) share a window."""
        from pyproj import Transformer
        lo = units.to_crs(4326).total_bounds
        b = [math.floor(lo[0] / pad) * pad, math.floor(lo[1] / pad) * pad, math.ceil(lo[2] / pad) * pad, math.ceil(lo[3] / pad) * pad]
        if crs != "EPSG:4326":
            t = Transformer.from_crs(4326, crs, always_xy=True)
            xs, ys = np.meshgrid(np.linspace(b[0], b[2], 21), np.linspace(b[1], b[3], 21))
            x, y = t.transform(xs.ravel(), ys.ravel())
            b = [x.min(), y.min(), x.max(), y.max()]
        c0, c1 = math.floor((b[0] - gx0) / res), math.ceil((b[2] - gx0) / res)
        r0, r1 = math.floor((gy0 - b[3]) / res), math.ceil((gy0 - b[1]) / res)
        return cls(crs, gx0 + c0 * res, gy0 - r0 * res, res, r1 - r0, c1 - c0)

    def tag(self) -> str:
        return f"{self.x0:.6f}_{self.y0:.6f}_{self.h}x{self.w}"


def fractions(units, grid: Grid) -> dict:
    """{unit_id: (flat pixel indices, share of each pixel inside the unit)} on the grid, exact polygon-pixel intersections."""
    import shapely
    from rasterio.features import rasterize
    from rasterio.transform import from_origin
    tr = from_origin(grid.x0, grid.y0, grid.res, grid.res)
    g = units.to_crs(grid.crs)
    out = {}
    for uid, geom in zip(g["unit_id"].astype(str), g.geometry):
        touched = rasterize([(geom, 1)], out_shape=(grid.h, grid.w), transform=tr, all_touched=True, dtype="uint8")
        r, c = np.nonzero(touched)
        boxes = shapely.box(grid.x0 + c * grid.res, grid.y0 - (r + 1) * grid.res, grid.x0 + (c + 1) * grid.res, grid.y0 - r * grid.res)
        f = shapely.area(shapely.intersection(boxes, geom)) / grid.res ** 2
        keep = f > 0
        out[uid] = (r[keep] * grid.w + c[keep], f[keep])
    return out


# ---------------- readers: raw values of one image on the window, nan where invalid ----------------
def read_window(path: str, grid: Grid) -> np.ndarray:
    """The grid window of a raster file (local, /vsicurl/ or /vsigzip/), float, nan outside the file and on nodata."""
    import rasterio
    from rasterio.windows import Window
    with rasterio.Env(**GDAL_ENV), rasterio.open(path) as s:
        a = s.transform
        col0, row0 = round((grid.x0 - a.c) / a.a), round((grid.y0 - a.f) / a.e)
        out = np.full((grid.h, grid.w), np.nan, dtype="float32")
        c0, r0 = max(col0, 0), max(row0, 0)
        c1, r1 = min(col0 + grid.w, s.width), min(row0 + grid.h, s.height)
        if c1 > c0 and r1 > r0:
            v = s.read(1, window=Window(c0, r0, c1 - c0, r1 - r0)).astype("float32")
            if s.nodata is not None:
                v[v == s.nodata] = np.nan
            out[r0 - row0:r1 - row0, c0 - col0:c1 - col0] = v
    return out


def _place(v, ys, xs, grid: Grid, out: np.ndarray):
    """Put a [time, Y, X] array with pixel-centre coordinates into `out` [time, row, col] on the grid (pixels outside dropped)."""
    rows = np.round((grid.y0 - ys) / grid.res - 0.5).astype(int)
    cols = np.round((xs - grid.x0) / grid.res - 0.5).astype(int)
    ri, ci = (rows >= 0) & (rows < grid.h), (cols >= 0) & (cols < grid.w)
    out[:, rows[ri][:, None], cols[ci][None, :]] = v[:, ri][:, :, ci]


def chirps_tile_month(lon0: int, lat0: int, month: date) -> tuple[list, np.ndarray]:
    """(days, array [day, 100, 100]) of CHIRPS daily rain on the 5 degree tile with lower-left corner (lon0, lat0), one month,
    from the sources in CHIRPS_SOURCES, in order; cached in $REPEAT_DATA/raw/chirps_v2_daily_iri/ once the month is complete
    (all its days), with the source that served it (key `src`)."""
    import tempfile
    import xarray as xr
    nxt = date(month.year + month.month // 12, month.month % 12 + 1, 1)
    f = data_dir() / "raw" / "chirps_v2_daily_iri" / f"{lon0:+04d}_{lat0:+03d}" / f"chirps_{month:%Y-%m}.npz"
    if f.is_file():
        z = np.load(f)
        return [date.fromisoformat(d) for d in z["days"]], z["v"]
    fmt = lambda d: f"({d.day}%20{d:%b}%20{d.year})"
    url = f"{CHIRPS}/X/{lon0}/{lon0 + 5}/RANGEEDGES/Y/{lat0}/{lat0 + 5}/RANGEEDGES/T/{fmt(month)}/{fmt(nxt - timedelta(days=1))}/RANGEEDGES/data.nc"
    tile = Grid("EPSG:4326", float(lon0), float(lat0 + 5), 0.05, 100, 100)

    def iri():
        with tempfile.TemporaryDirectory() as td:
            nc = _download(url, Path(td) / "c.nc", tries=2)
            if open(nc, "rb").read(4)[:3] not in (b"CDF", bytes([0x89]) + b"HD"):     # NetCDF classic or NetCDF-4 (HDF5)
                raise ValueError("IRI reply is not NetCDF")
            with xr.open_dataset(nc, decode_times=False) as ds:
                v = ds["prcp"].transpose("T", "Y", "X").values.astype("float32")
                t, ys, xs = ds["T"].values, ds["Y"].values, ds["X"].values
        o = np.full((len(t), 100, 100), np.nan, dtype="float32")
        _place(v, ys, xs, tile, o)
        return [date(1970, 1, 1) + timedelta(days=math.floor(float(x) - 2440587.5)) for x in t], o   # julian day at noon -> date

    read = {"iri": iri, "chc": lambda: _chirps_chc(lon0, lat0, month, nxt)}
    todo = [s for s in CHIRPS_SOURCES if s not in _DOWN] or list(CHIRPS_SOURCES)[-1:]
    for i, src in enumerate(todo):
        try:
            days, out = read[src]()
            break
        except Exception as e:                                                   # noqa: BLE001 - next source in CHIRPS_SOURCES
            if i == len(todo) - 1:
                raise
            if src not in _DOWN:
                print(f"  CHIRPS {lon0:+d}/{lat0:+d} {month:%Y-%m}: {src} failed ({str(e)[:80]}); {todo[i + 1]} for the rest of "
                      "this run", flush=True)
            _DOWN.add(src)
    out[out < 0] = np.nan                                                       # -9999 over the sea
    if len(days) == (nxt - month).days:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_name(f.stem + f".part{os.getpid()}.npz")
        np.savez_compressed(tmp, days=np.array([str(d) for d in days]), v=out, src=np.array(src))
        os.replace(tmp, f)
    return days, out


_CHC_SLOTS = None


def _chirps_chc(lon0: int, lat0: int, month: date, nxt: date) -> tuple[list, np.ndarray]:
    """The tile-month from UCSB CHC's daily COGs (global grid -180/50, 0.05 degree): one window read per day, at most two
    reads at a time across threads; a day CHC does not hold yet is left out."""
    import threading
    import rasterio
    from rasterio.errors import RasterioIOError
    from rasterio.windows import Window
    global _CHC_SLOTS
    _CHC_SLOTS = _CHC_SLOTS or threading.BoundedSemaphore(2)
    win = Window(round((lon0 + 180) / 0.05), round((50 - lat0 - 5) / 0.05), 100, 100)
    days, arrs, d = [], [], month
    while d < nxt:
        for attempt in range(6):
            try:
                env = {**GDAL_ENV, "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".cog"}
                with _CHC_SLOTS, rasterio.Env(**env), rasterio.open("/vsicurl/" + CHIRPS_CHC.format(d=d)) as r:
                    assert max(abs(r.transform.c + 180), abs(r.transform.f - 50), abs(r.transform.a - 0.05) * 7200) < 1e-4, r.transform   # pixel size is float32
                    arrs.append(r.read(1, window=win).astype("float32"))
                    days.append(d)
                break
            except RasterioIOError as e:
                if "403" in str(e):                                              # refused: never retried (the server blocks)
                    raise
                if "404" in str(e) or "does not exist" in str(e) or attempt == 5:
                    if attempt == 5:
                        raise
                    break                                                        # not published yet
                import time
                time.sleep(15 * (attempt + 1))
        d += timedelta(days=1)
    return days, (np.stack(arrs) if arrs else np.empty((0, 100, 100), "float32"))


def chirps_stack(y0: date, y1: date, grid: Grid, workers: int = 4) -> tuple[list, list, np.ndarray]:
    """(ids, starts, array [day, row, col]) of CHIRPS daily rain in [y0, y1) on the window, from the 5 degree tile-months
    (chirps_tile_month); nan where missing or over the sea. At most `workers` requests to IRI at a time."""
    lon = range(math.floor(grid.x0 / 5) * 5, math.ceil((grid.x0 + grid.w * grid.res) / 5) * 5, 5)
    lat = range(math.floor((grid.y0 - grid.h * grid.res) / 5) * 5, math.ceil(grid.y0 / 5) * 5, 5)
    months, m = [], date(y0.year, y0.month, 1)
    while m < y1:
        months.append(m)
        m = date(m.year + m.month // 12, m.month % 12 + 1, 1)
    jobs = [(x, y, mo) for mo in months for x in lon for y in lat]
    with ThreadPoolExecutor(workers) as pool:
        parts = list(pool.map(lambda j: chirps_tile_month(*j), jobs))
    days = sorted({d for ds, _ in parts for d in ds if y0 <= d < y1})
    k = {d: i for i, d in enumerate(days)}
    out = np.full((len(days), grid.h, grid.w), np.nan, dtype="float32")
    for (x, y, _), (ds, v) in zip(jobs, parts):
        sel = [i for i, d in enumerate(ds) if d in k]
        if not sel:
            continue
        tile = Grid("EPSG:4326", float(x), float(y + 5), 0.05, 100, 100)
        ys = tile.y0 - (np.arange(100) + 0.5) * 0.05
        xs = tile.x0 + (np.arange(100) + 0.5) * 0.05
        block = np.full((len(days), 100, 100), np.nan, dtype="float32")
        block[[k[ds[i]] for i in sel]] = v[sel]
        tmp = np.full_like(out, np.nan)
        _place(block, ys, xs, grid, tmp)
        out = np.where(np.isnan(tmp), out, tmp)
    return [str(d) for d in days], days, out


def _download(url: str, dest: Path, session=None, tries: int = 5):
    import requests
    if dest.is_file():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + f".part{os.getpid()}")
    for attempt in range(tries):
        try:
            with (session or requests).get(url, stream=True, timeout=300) as r:
                r.raise_for_status()
                with open(tmp, "wb") as f:
                    for chunk in r.iter_content(1 << 20):
                        f.write(chunk)
            os.replace(tmp, dest)
            return dest
        except Exception as e:                                    # noqa: BLE001 - retried, then raised
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code in (401, 403) or attempt == tries - 1:                # a refused login is not retried: Earthdata locks the account
                raise
            import time
            time.sleep(10 * (attempt + 1))


def wapor_images(y0: date, y1: date, grid: Grid) -> dict:
    out = {}
    d = date(y0.year, y0.month, 1)
    while d < y1:
        for k, day in ((1, 1), (2, 11), (3, 21)):
            s = date(d.year, d.month, day)
            if y0 <= s < y1:
                out[f"{d.year}-{d.month:02d}-D{k}"] = (s, "/vsicurl/" + WAPOR.format(y=d.year, m=d.month, k=k))
        d = date(d.year + d.month // 12, d.month % 12 + 1, 1)
    return out


def read_wapor(src, grid: Grid) -> np.ndarray:
    from rasterio.errors import RasterioIOError
    try:
        return read_window(src, grid)
    except RasterioIOError:                                       # a dekad not published (yet): no image
        return None


# ---------------- MODIS (Earthdata) ----------------
class _EDLSession:
    """requests session that keeps the Earthdata credentials across the LP DAAC -> urs.earthdata.nasa.gov redirect only."""

    def __new__(cls):
        import requests
        from urllib.parse import urlparse

        class S(requests.Session):
            def rebuild_auth(self, prepared, response):
                h0, h1 = urlparse(response.request.url).hostname, urlparse(prepared.url).hostname
                if "Authorization" in prepared.headers and h0 != h1 and "urs.earthdata.nasa.gov" not in (h0, h1):
                    del prepared.headers["Authorization"]
        load_env()
        user, pw = os.environ.get("EARTHDATA_USERNAME"), os.environ.get("EARTHDATA_PASSWORD")
        if not (user and pw):
            raise SystemExit("MOD16 from LP DAAC needs EARTHDATA_USERNAME and EARTHDATA_PASSWORD in the workspace .env")
        s = S()
        s.auth = (user, pw)
        r = s.get("https://urs.earthdata.nasa.gov/api/users/tokens", timeout=60)     # one login check before parallel downloads
        if r.status_code != 200:
            try:
                why = r.json().get("error_description", r.text[:200])
            except ValueError:
                why = r.text[:200]
            raise SystemExit(f"Earthdata login refused ({r.status_code}): {why.replace(user, '<user>')}")
        return s


def modis_granules(short: str, grid: Grid, t0: date, t1: date) -> list[dict]:
    """CMR granules of a MODIS product (v061) over the window's lon/lat box, image start in [t0, t1)."""
    import requests
    from pyproj import Transformer
    t = Transformer.from_crs(SINU, 4326, always_xy=True)
    xs = np.linspace(grid.x0, grid.x0 + grid.w * grid.res, 11)
    ys = np.linspace(grid.y0 - grid.h * grid.res, grid.y0, 11)
    lon, lat = t.transform(*[a.ravel() for a in np.meshgrid(xs, ys)])
    bb = f"{lon.min():.4f},{lat.min():.4f},{lon.max():.4f},{lat.max():.4f}"
    out, page = [], 1
    while True:
        r = requests.get(CMR, params={"short_name": short, "version": "061", "bounding_box": bb, "page_size": 2000, "page_num": page,
                                      "temporal": f"{t0}T00:00:00Z,{t1 - timedelta(days=1)}T23:59:59Z"}, timeout=120)
        r.raise_for_status()
        e = r.json()["feed"]["entry"]
        for g in e:
            m = re.search(r"\.A(\d{4})(\d{3})\.h(\d\d)v(\d\d)\.", g["title"])
            href = next((l["href"] for l in g["links"] if l["href"].startswith("https") and l["href"].endswith(".hdf")), None)
            if m and href:
                s = date(int(m[1]), 1, 1) + timedelta(days=int(m[2]) - 1)
                if t0 <= s < t1:
                    out.append({"start": s, "h": int(m[3]), "v": int(m[4]), "url": href, "file": href.rsplit("/", 1)[1]})
        if len(e) < 2000:
            return out
        page += 1


def read_modis(granules: list[dict], grid: Grid, short: str, session) -> np.ndarray:
    """ET of one composite on the window: the tiles mosaicked on the global sinusoidal grid; raw values, nan on fill."""
    from pyhdf.SD import SD, SDC
    out = np.full((grid.h, grid.w), np.nan, dtype="float32")
    gc0 = round((grid.x0 - MODIS_X0) / grid.res)
    gr0 = round((MODIS_Y0 - grid.y0) / grid.res)
    for g in granules:
        f = _download(g["url"], data_dir() / "raw" / "modis" / f"{short}.061" / g["file"], session)
        tc0, tr0 = g["h"] * MODIS_N - gc0, g["v"] * MODIS_N - gr0     # tile origin in window pixels
        c0, r0 = max(tc0, 0), max(tr0, 0)
        c1, r1 = min(tc0 + MODIS_N, grid.w), min(tr0 + MODIS_N, grid.h)
        if c1 <= c0 or r1 <= r0:
            continue
        sd = SD(str(f), SDC.READ)
        try:
            v = sd.select("ET_500m")[r0 - tr0:r1 - tr0, c0 - tc0:c1 - tc0].astype("float32")
        finally:
            sd.end()
        out[r0:r1, c0:c1] = v
    out[out > PRODUCTS["mod16"]["valid_max"]] = np.nan              # 32761-32767: fill codes (water, urban, barren...)
    return out


# ---------------- one product, one year ----------------
def product_grid(name: str, units) -> Grid:
    if name == "chirps":
        return Grid.around(units, "EPSG:4326", -180.0, 50.0, 0.05000000074505806)
    if name == "wapor":
        return Grid.around(units, "EPSG:4326", -180.0, 90.0, 0.0029296875)
    if name in MODIS:
        return Grid.around(units, SINU, MODIS_X0, MODIS_Y0, MODIS_TILE / MODIS_N)
    raise SystemExit(f"{name}: no open source (open sources: chirps, wapor, {', '.join(MODIS)})")


def raw_stack(name: str, year: int, y0: date, y1: date, grid: Grid, cache: Path, workers: int) -> tuple[dict, np.ndarray]:
    """({image id: start}, array [image, row, col] of raw values, nan where invalid) for the images starting in [y0 - 31 d, y1),
    cached per product, year, period and window."""
    f = cache / f"raw_{name}_{year}_{y0}_{y1}_{grid.tag()}.npz"
    if f.is_file():
        z = np.load(f, allow_pickle=False)
        return {i: date.fromisoformat(s) for i, s in zip(z["ids"], z["starts"])}, z["v"]
    a0 = y0 - timedelta(days=31)
    if name == "chirps":
        jobs = []
        ids, sts, v = chirps_stack(a0, y1, grid)
        keep = list(zip(ids, sts, v))
    elif name == "wapor":
        imgs = wapor_images(a0, y1, grid)
        jobs = [(i, s, lambda src=src: read_wapor(src, grid)) for i, (s, src) in imgs.items()]
    else:
        short, session = MODIS[name], _EDLSession()
        by = {}
        for g in modis_granules(short, grid, a0, y1):
            by.setdefault(g["start"], []).append(g)
        jobs = [(f"A{s:%Y%j}", s, lambda gs=gs: read_modis(gs, grid, short, session)) for s, gs in sorted(by.items())]
    if jobs:
        with ThreadPoolExecutor(workers) as pool:
            arrs = list(pool.map(lambda j: j[2](), jobs))
        keep = [(j[0], j[1], v) for j, v in zip(jobs, arrs) if v is not None]
    ids = np.array([k[0] for k in keep])
    starts = np.array([str(k[1]) for k in keep])
    v = np.stack([k[2] for k in keep]) if keep else np.zeros((0, grid.h, grid.w), "float32")
    cache.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f.stem + f".part{os.getpid()}.npz")
    np.savez_compressed(tmp, ids=ids, starts=starts, v=v)
    os.replace(tmp, f)
    return {i: date.fromisoformat(s) for i, s in zip(ids, starts)}, v


def fetch_year(units, name: str, year: int, start: date, end: date, step: str, cache: Path, workers: int = 16) -> pd.DataFrame:
    p = PRODUCTS[name]
    y0, y1 = max(start, date(year, 1, 1)), min(end, date(year + 1, 1, 1))
    grid = product_grid(name, units)
    starts, raw = raw_stack(name, year, y0, y1, grid, cache, workers)
    ids = list(starts)
    fr = fractions(units, grid)
    rows = []
    for a, b in periods(y0, y1, step):
        w, covered = weights(starts, a, b, p["length"], p["kind"])
        if w:
            k = [ids.index(i) for i in w]
            x = raw[k] * p["scale"] * np.array([w[i] for i in w], dtype="float32")[:, None, None]
            valid = ~np.all(np.isnan(x), axis=0)
            s = np.where(valid, np.nansum(x, axis=0), np.nan).ravel()
        else:
            s = np.full(grid.h * grid.w, np.nan)
        for uid, (idx, f) in fr.items():
            v = s[idx]
            ok = ~np.isnan(v)
            mm = float((v[ok] * f[ok]).sum() / f[ok].sum()) if ok.any() else None
            rows.append({"unit_id": uid, "start": a, "end": b, "days": (b - a).days, "mm": mm, "n_px": int(ok.sum()),
                         "time_cov": round(covered / (b - a).days, 4)})
    return pd.DataFrame(rows)


def fetch(units, name: str, start: date, end: date, step: str, cache: Path, workers: int = 16, key: str = "") -> pd.DataFrame:
    """All years of one product, each year cached as a CSV (same naming as the Earth Engine route, in the open cache)."""
    cache.mkdir(parents=True, exist_ok=True)
    frames = []
    for y in range(start.year, (end - timedelta(days=1)).year + 1):
        f = cache / f"{name}_{step}_{y}_{start}_{end}{'_' + key if key else ''}.csv"
        if not f.exists():
            print(f"{name} {y} (open)", flush=True)
            fetch_year(units, name, y, start, end, step, cache, workers).to_csv(f, index=False)
        frames.append(pd.read_csv(f, dtype={"unit_id": str}))
    return pd.concat(frames, ignore_index=True)


# ---------------- land cover ----------------
def landcover(units, workers: int = 8) -> pd.DataFrame:
    """WorldCover v200 class shares per unit (10 m pixel centres in the unit) and the unit's area on the 6371008.8 m sphere (as Earth Engine)."""
    from pyproj import Geod
    from rasterio.features import rasterize
    from rasterio.transform import from_origin
    res = 1 / 12000                                                # 8.333e-05 degree
    g = units.to_crs(4326)
    geod = Geod(a=6371008.8, b=6371008.8)                         # Earth Engine's sphere: same unit areas

    def one(item):
        uid, geom = item
        x0, y0, x1, y1 = geom.bounds
        grid = Grid.around(g[g["unit_id"].astype(str) == uid], "EPSG:4326", -180.0, 90.0, res, pad=res)
        counts = np.zeros(256, dtype="int64")
        mask = rasterize([(geom, 1)], out_shape=(grid.h, grid.w), transform=from_origin(grid.x0, grid.y0, res, res), dtype="uint8")
        v = np.zeros((grid.h, grid.w), dtype="float32")
        for la in range(math.floor(y0 / 3) * 3, math.ceil(y1 / 3) * 3, 3):
            for lo in range(math.floor(x0 / 3) * 3, math.ceil(x1 / 3) * 3, 3):
                tile = f"{'N' if la >= 0 else 'S'}{abs(la):02d}{'E' if lo >= 0 else 'W'}{abs(lo):03d}"
                try:
                    t = read_window("/vsicurl/" + WORLDCOVER.format(tile=tile), grid)
                except Exception:                                  # noqa: BLE001 - no tile (open sea)
                    continue
                v = np.where(np.isnan(t), v, t)
        counts += np.bincount(v[mask == 1].astype("int64"), minlength=256)
        n = sum(counts[c] for c in WC_CLASSES) or float("nan")
        area = abs(geod.geometry_area_perimeter(geom)[0]) / 1e6
        return {"unit_id": uid, "area_km2": area, **{f"wc_{c}": counts[c] / n for c in WC_CLASSES}}

    with ThreadPoolExecutor(workers) as pool:
        rows = list(pool.map(one, zip(g["unit_id"].astype(str), g.geometry)))
    return pd.DataFrame(rows)
