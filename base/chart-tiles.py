#!/usr/bin/env python3
"""Download NOAA nautical chart tiles for an area into an MBTiles file (run by map-setup.sh).

    python3 chart-tiles.py --bbox -70.56,43.44,-69.96,43.88 --maxzoom 16 --out ~/data/map/chart.mbtiles

The tiles come from NOAA's Chart Display Service (NCDS, Office of Coast Survey): the official
electronic charts (ENCs) drawn in the usual paper-chart symbols, as 256-pixel web mercator PNGs. US
government work, public domain; not for navigation. Its level 0 is web mercator zoom 2, and it goes
down to zoom 16.

Resumable: tiles already in the file are skipped, as are tiles NOAA has no chart for (remembered in
the table `missing`), so running it again only fetches what is left. Standard library only.
"""

from __future__ import annotations

import argparse
import math
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

URL = ("https://gis.charttools.noaa.gov/arcgis/rest/services/MarineChart_Services/NOAACharts/"
       "MapServer/tile/{level}/{y}/{x}")
LEVEL0_ZOOM = 2  # the service's level 0 is web mercator zoom 2
ATTRIBUTION = "NOAA Office of Coast Survey (not for navigation)"
USER_AGENT = "drifter-base-map/1.0"


def tile_xy(lon: float, lat: float, z: int) -> tuple[int, int]:
    """The web mercator (XYZ) tile containing a point."""
    n = 2 ** z
    lat = max(min(lat, 85.0511), -85.0511)
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
    return min(max(x, 0), n - 1), min(max(y, 0), n - 1)


def tiles(bbox: tuple[float, float, float, float], minzoom: int, maxzoom: int):
    """Every (z, x, y) covering bbox = (min lon, min lat, max lon, max lat), XYZ numbering."""
    for z in range(minzoom, maxzoom + 1):
        x0, y0 = tile_xy(bbox[0], bbox[3], z)  # north-west corner
        x1, y1 = tile_xy(bbox[2], bbox[1], z)  # south-east corner
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                yield z, x, y


def tms_y(z: int, y: int) -> int:
    """MBTiles numbers rows from the south (TMS)."""
    return 2 ** z - 1 - y


def fetch(z: int, x: int, y: int, tries: int = 4) -> bytes | None:
    """The tile's PNG, or None if NOAA has no chart there (404)."""
    url = URL.format(level=z - LEVEL0_ZOOM, x=x, y=y)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            err: Exception = e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            err = e
        time.sleep(2 ** i)
    raise RuntimeError(f"tile {z}/{x}/{y}: {err}")


def open_db(path: str, bbox, minzoom: int, maxzoom: int) -> sqlite3.Connection:
    db = sqlite3.connect(path, check_same_thread=False)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS metadata (name TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS tiles (zoom_level INTEGER, tile_column INTEGER, tile_row INTEGER,
                                          tile_data BLOB, PRIMARY KEY (zoom_level, tile_column, tile_row));
        CREATE TABLE IF NOT EXISTS missing (z INTEGER, x INTEGER, y INTEGER, PRIMARY KEY (z, x, y));
    """)
    meta = {"name": "NOAA nautical chart", "format": "png", "type": "baselayer", "version": "1",
            "description": "NOAA Chart Display Service tiles (map-setup.sh)", "attribution": ATTRIBUTION,
            "bounds": ",".join(str(v) for v in bbox), "minzoom": str(minzoom), "maxzoom": str(maxzoom),
            "center": f"{(bbox[0] + bbox[2]) / 2},{(bbox[1] + bbox[3]) / 2},{min(12, maxzoom)}",
            "downloaded": time.strftime("%Y-%m-%d")}
    db.executemany("INSERT OR REPLACE INTO metadata VALUES (?, ?)", meta.items())
    db.commit()
    return db


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bbox", required=True, help="min lon,min lat,max lon,max lat")
    ap.add_argument("--minzoom", type=int, default=LEVEL0_ZOOM)
    ap.add_argument("--maxzoom", type=int, default=16)
    ap.add_argument("--out", required=True, help="the MBTiles file (added to if it exists)")
    ap.add_argument("--threads", type=int, default=4)
    a = ap.parse_args(argv)
    bbox = tuple(float(v) for v in a.bbox.split(","))
    if len(bbox) != 4:
        ap.error("--bbox needs 4 numbers")
    minzoom = max(a.minzoom, LEVEL0_ZOOM)

    db = open_db(a.out, bbox, minzoom, a.maxzoom)
    # what is already done, as XYZ (the tiles table numbers rows TMS-style; missing is XYZ)
    have = {(z, x, tms_y(z, r)) for z, x, r in db.execute("SELECT zoom_level, tile_column, tile_row FROM tiles")}
    have |= set(db.execute("SELECT z, x, y FROM missing"))
    wanted = list(tiles(bbox, minzoom, a.maxzoom))
    todo = [t for t in wanted if t not in have]
    total = len(wanted)
    print(f"  chart tiles: {total} for zoom {minzoom}-{a.maxzoom}, {len(todo)} to download", flush=True)
    if not todo:
        return 0

    lock = threading.Lock()
    done = failed = 0
    t0 = time.time()

    def one(t):
        nonlocal done, failed
        z, x, y = t
        try:
            data = fetch(z, x, y)
        except RuntimeError as e:
            with lock:
                failed += 1
                if failed <= 5:
                    print(f"  warning: {e}", file=sys.stderr, flush=True)
            return
        with lock:
            if data is None:
                db.execute("INSERT OR REPLACE INTO missing VALUES (?, ?, ?)", (z, x, y))
            else:
                db.execute("INSERT OR REPLACE INTO tiles VALUES (?, ?, ?, ?)", (z, x, tms_y(z, y), data))
            done += 1
            if done % 500 == 0:
                db.commit()
                rate = done / (time.time() - t0)
                print(f"  {done}/{len(todo)} ({rate:.0f}/s, about {(len(todo) - done) / rate / 60:.0f} min left)",
                      flush=True)

    with ThreadPoolExecutor(a.threads) as ex:
        list(ex.map(one, todo))
    db.commit()
    db.close()
    print(f"  downloaded {done} tiles in {(time.time() - t0) / 60:.1f} min" +
          (f", {failed} failed (run again to retry them)" if failed else ""), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
