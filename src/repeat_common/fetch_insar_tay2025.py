"""Fetch the ALOS-2 InSAR peat motion data of Tay et al. (2025) into _data/insar/tay2025/.

    python -m repeat_common.fetch_insar_tay2025 [DATA_DIR]

Source: "Replication Data for: Satellite radar advances carbon emissions accountability over tropical peat", DR-NTU (Data),
doi:10.21979/N9/JGQE4O (Dataverse), published 2025-10-04, licence CC BY-NC 4.0 (attribution, non-commercial). Paper: Tay et al.
(2025), Communications Earth & Environment 6, 971, doi:10.1038/s43247-025-02926-6. ALOS-2 ScanSAR path 28, 2018-10-12 to
2024-08-09, about 180 m pixels, over Palangka Raya, Central Kalimantan (KHG Kahayan-Sebangau). Files: long-term rate and
2019 El Nino maximum subsidence (GeoTIFF), displacement time series at the 8 peat camera sites (tab-separated), README.txt.
The file list is read from the Dataverse API, so a new dataset version is picked up. Files already present with the
listed size are skipped (resumable). Output: <DATA_DIR>/insar/tay2025/<file> and source.json (DOI, version, date,
per-file size and sha256).
"""
import argparse
import hashlib
import json
import os
import urllib.request
from datetime import date
from pathlib import Path

API = "https://researchdata.ntu.edu.sg/api"
DOI = "doi:10.21979/N9/JGQE4O"
UA = {"User-Agent": "RE-PEAT research"}


def get(url, timeout=600):
    return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("data_dir", nargs="?", default=os.environ.get("REPEAT_DATA", "../_data"))
    a = ap.parse_args()
    d = Path(a.data_dir) / "insar" / "tay2025"
    d.mkdir(parents=True, exist_ok=True)
    with get(f"{API}/datasets/:persistentId/?persistentId={DOI}", 120) as r:
        v = json.load(r)["data"]["latestVersion"]
    files = []
    for f in v["files"]:
        df = f["dataFile"]
        # .tab files are Dataverse-ingested tables; format=original returns the file as uploaded
        name = df.get("originalFileName") or df["filename"]
        size = df.get("originalFileSize") or df["filesize"]
        out = d / name
        if not (out.exists() and out.stat().st_size == size):
            tmp = out.with_suffix(out.suffix + ".part")
            q = "?format=original" if df.get("originalFileName") else ""
            with get(f"{API}/access/datafile/{df['id']}{q}") as r, open(tmp, "wb") as w:
                while b := r.read(1 << 20):
                    w.write(b)
            tmp.replace(out)
            print(f"wrote {out} ({out.stat().st_size / 1e6:.2f} MB)")
        files.append({"file": name, "id": df["id"], "bytes": out.stat().st_size,
                      "sha256": hashlib.sha256(out.read_bytes()).hexdigest()})
    (d / "source.json").write_text(json.dumps({
        "doi": DOI, "version": f"{v['versionNumber']}.{v['versionMinorNumber']}", "fetched": str(date.today()),
        "licence": (v.get("license") or {}).get("name"), "citation": "Tay et al. (2025), Commun. Earth Environ. 6, 971, "
        "doi:10.1038/s43247-025-02926-6; data doi:10.21979/N9/JGQE4O", "tool": "repeat_common.fetch_insar_tay2025",
        "files": files}, indent=1), encoding="utf-8")
    print(f"{len(files)} files in {d}")


if __name__ == "__main__":
    main()
