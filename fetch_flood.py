"""Download the Environment Agency flood risk maps (National Flood Risk Assessment, 2025) for the area.

Two maps, same approach as fetch_noise.py: palette PNG tiles from the map-image (WMS) service at
10 m per pixel in British National Grid, with anti-aliasing switched off so every pixel is exactly
one risk band colour (build_data.py reads them back, see FLOOD_BANDS there):

  rivers   Risk of flooding from rivers and sea  (layer rofrs_4band): High, Medium, Low, Very low
  surface  Risk of flooding from surface water   (layer rofsw):       High, Medium, Low

Output: data/raw/flood/<map>_<east>_<north>.png  (20 km x 20 km tiles, 2000 x 2000 px)
Run:    .venv/bin/python -I fetch_flood.py
"""
import json
import subprocess
import time
import urllib.parse
from pathlib import Path

import numpy as np
from pyproj import Transformer

ROOT = Path(__file__).parent
OUT = ROOT / "data" / "raw" / "flood"
OUT.mkdir(parents=True, exist_ok=True)
MAPS = {
    "rivers": ("https://environment.data.gov.uk/geoservices/datasets/96ab4342-82c1-4095-87f1-0082e8d84ef1/wms", "rofrs_4band"),
    "surface": ("https://environment.data.gov.uk/geoservices/datasets/b5aaa28d-6eb9-460e-8d6f-43caa71fbe0e/wms", "rofsw"),
}
TILE = 20_000  # metres; 2000 px at 10 m

# extent of the covered areas (British National Grid) from the boundaries, as in fetch_noise.py
to_bng = Transformer.from_crs(4326, 27700, always_xy=True)
geo = json.loads((ROOT / "data" / "raw" / "boundaries" / "lsoa_2021.geojson").read_text())
xs, ys = [], []
for f in geo["features"]:
    g = f["geometry"]
    for poly in ([g["coordinates"]] if g["type"] == "Polygon" else g["coordinates"]):
        x, y = to_bng.transform(*np.array(poly[0]).T)
        xs.append(x)
        ys.append(y)
xs, ys = np.concatenate(xs), np.concatenate(ys)
x0, y0 = int(xs.min() // TILE * TILE) - TILE, int(ys.min() // TILE * TILE) - TILE
x1, y1 = int(xs.max()) + 1000, int(ys.max()) + 1000

n = 0
for name, (wms, layer) in MAPS.items():
    for e in range(x0, x1, TILE):
        for nn in range(y0, y1, TILE):
            f = OUT / f"{name}_{e}_{nn}.png"
            if f.exists() and f.stat().st_size > 0:
                continue
            q = urllib.parse.urlencode({"service": "WMS", "version": "1.3.0", "request": "GetMap", "layers": layer, "styles": "",
                                        "crs": "EPSG:27700", "bbox": f"{e},{nn},{e + TILE},{nn + TILE}",
                                        "width": TILE // 10, "height": TILE // 10, "format": "image/png8",
                                        "transparent": "true", "format_options": "antialias:none"})
            # curl uses the system's certificate store (python.org builds often have none installed)
            for attempt in range(3):
                r = subprocess.run(["curl", "-sSf", "--max-time", "300", f"{wms}?{q}"], capture_output=True)
                if r.returncode == 0 and r.stdout[:4] == b"\x89PNG":
                    f.write_bytes(r.stdout)
                    break
                print("retry", f.name, r.stderr.decode()[:200] or r.stdout[:200], flush=True)
                time.sleep(5)
            else:
                raise SystemExit(f"Failed to download {f.name}")
            n += 1
            print(f"{f.name}: {f.stat().st_size // 1024} KB", flush=True)
print(f"Done: {n} tiles fetched")
