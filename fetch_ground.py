"""Download the Coal Authority's coal mining risk areas for the covered area.

The Coal Authority (now the Mining Remediation Authority) splits the coalfield it reports on (the
"Coal Mining Reporting Area") into two parts, published as open data (Open Government Licence):

  high  Development High Risk Area: recorded mine entries, shallow workings, fissures and other
        coal mining features that may affect ground stability at the surface
  low   Development Low Risk Area: the rest of the reporting area (deep or no recorded workings)

Together they are the Coal Mining Reporting Area, where a coal mining search is advised when buying.

Output: data/raw/ground/coal_<high|low>.geojson  (British National Grid, EPSG:27700)
Run:    .venv/bin/python -I fetch_ground.py

Ground shrink-swell (clay) comes from the BGS GeoSure 5 km hex grid, which BGS only offers through a
download form: save its GeoPackage into data/raw/ground/ by hand (see README).
"""
import json
import subprocess
import time
import urllib.parse
from pathlib import Path

import numpy as np
from pyproj import Transformer

ROOT = Path(__file__).parent
OUT = ROOT / "data" / "raw" / "ground"
OUT.mkdir(parents=True, exist_ok=True)
SERVICE = "https://services-eu1.arcgis.com/Qn4lKcPDVHNivEyr/arcgis/rest/services/{}/FeatureServer/0/query"
LAYERS = {"high": "DevelopmentHighRiskArea", "low": "DevelopmentLowRiskArea"}
PAGE = 1000

# extent of the covered areas (British National Grid) from the boundaries, + 2 km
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
bbox = f"{xs.min() - 2000:.0f},{ys.min() - 2000:.0f},{xs.max() + 2000:.0f},{ys.max() + 2000:.0f}"


def get(url):
    """curl uses the system's certificate store (python.org builds often have none installed)."""
    for attempt in range(3):
        r = subprocess.run(["curl", "-sSf", "--max-time", "300", url], capture_output=True)
        if r.returncode == 0:
            return json.loads(r.stdout)
        print("retry", r.stderr.decode()[:200], flush=True)
        time.sleep(5)
    raise SystemExit(f"Failed: {url}")


for key, layer in LAYERS.items():
    feats, offset = [], 0
    while True:
        q = urllib.parse.urlencode({"where": "1=1", "geometry": bbox, "geometryType": "esriGeometryEnvelope",
                                    "inSR": 27700, "spatialRel": "esriSpatialRelIntersects", "outFields": "FEATURE_TY",
                                    "outSR": 27700, "returnGeometry": "true", "resultOffset": offset,
                                    "resultRecordCount": PAGE, "orderByFields": "FID", "f": "geojson"})
        page = get(f"{SERVICE.format(layer)}?{q}")
        feats += page["features"]
        if len(page["features"]) < PAGE:
            break
        offset += PAGE
    out = OUT / f"coal_{key}.geojson"
    out.write_text(json.dumps({"type": "FeatureCollection", "features": feats}))
    print(f"{out.name}: {len(feats):,} areas, {out.stat().st_size / 1e6:.1f} MB", flush=True)
