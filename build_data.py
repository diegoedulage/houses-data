"""Build the website data (site/*.js) from the small extracts in data/extracts.

Needs only data/extracts (in git), not the multi-GB raw downloads: those are turned into extracts
by make_extracts.py. See pipeline_common.py for the three data layers.

Outputs (site/):
  data.js        areas + sales (columnar) used by index.html
  addresses.js   address and coordinates of every sale, loaded when an area is opened
  history.js     every Land Registry sale since 1995 of the same homes (price histories)
  boundaries.js  LSOA polygons
  schools.js     schools, Ofsted grades, pupil census
  stops.js       bus, tram and rail stops
  zones.js       nearest-school zones (state primaries and secondaries), loaded when shown
  coal.js        coal mining risk areas (Coal Authority), loaded when shown
  clay.js        clay shrink-swell 5 km hexagons (BGS GeoSure), loaded when shown
  allpc.js       postcodes with no sales, so the search finds them (loaded on first postcode search)

Run:  .venv/bin/python -I build_data.py
"""
import json
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from pyproj import Transformer
import shapely
from shapely.geometry import MultiPoint, shape
from shapely.ops import transform as shp_transform

sys.path.insert(0, str(Path(__file__).parent))
from pipeline_common import (AGE_BANDS, EXT, LADS, RATINGS, REGIONS, SALES_FROM, SCHOOL_PAD, SITE,  # noqa: E402
                             home_key)

OUT = SITE
OUT.mkdir(exist_ok=True)

# ---------------------------------------------------------------- sales
# The analysis covers standard (category A) sales from SALES_FROM on; older years only feed each
# home's price history (see "sale history" below).
PPD_YEARS = sorted(int(p.stem[3:]) for p in (EXT / "ppd").glob("pp-*.parquet"))
sales = pd.concat([pd.read_parquet(EXT / "ppd" / f"pp-{y}.parquet") for y in PPD_YEARS if y >= SALES_FROM],
                  ignore_index=True)
sales = sales[sales.category == "A"].reset_index(drop=True)
print(f"Land Registry: {len(sales):,} standard sales from {SALES_FROM} in the covered postcodes")
sales["price"] = sales.price.astype(int)
sales["date"] = pd.to_datetime(sales.date)

# ---------------------------------------------------------------- postcode -> LSOA
lookup = pd.read_parquet(EXT / "postcodes.parquet")
lsoa_msoa = dict(zip(lookup.lsoa21cd, lookup.msoa21cd))
sales = sales.merge(lookup[["pcds", "lsoa21cd"]], left_on="postcode", right_on="pcds", how="inner")
print(f"Sales in covered areas: {len(sales):,}")

# ---------------------------------------------------------------- deprivation
iod = pd.read_parquet(EXT / "iod2025_domains.parquet")


def col(prefix, kind):
    return next(c for c in iod.columns if c.startswith(prefix) and kind in c)


DOMAINS = {
    "imd": "Index of Multiple Deprivation",
    "income": "Income",
    "employment": "Employment",
    "education": "Education, Skills and Training",
    "health": "Health Deprivation and Disability",
    "crime": "Crime",
    "housing": "Barriers to Housing and Services",
    "environment": "Living Environment",
}

geo = json.loads((EXT / "lsoa_2021.geojson").read_text())

names = pd.read_csv(EXT / "msoa_names.csv", encoding="utf-8-sig")
msoa_name = dict(zip(names.msoa21cd, names.msoa21hclnm))
geo_codes = {f["properties"]["LSOA21CD"] for f in geo["features"]}

areas = []
for _, r in iod.iterrows():
    a = {
        "code": r["LSOA code (2021)"],
        "name": r["LSOA name (2021)"],
        "lad": r["Local Authority District name (2024)"],
        "region": REGIONS[r["Local Authority District code (2024)"]],
        "hood": msoa_name.get(lsoa_msoa.get(r["LSOA code (2021)"]), ""),
        "rank": int(r[col(DOMAINS["imd"], "Rank")]),
        "ladcd": r["Local Authority District code (2024)"],
    }
    for key, label in DOMAINS.items():
        a[key] = int(r[col(label, "Decile")])
    areas.append(a)
areas.sort(key=lambda a: a["code"])
idx = {a["code"]: i for i, a in enumerate(areas)}
print(f"Areas: {len(areas)} (with boundary: {len(geo_codes & set(idx))})")

sales = sales[sales.lsoa21cd.isin(idx)].sort_values("date").reset_index(drop=True)
epoch = pd.Timestamp("2023-01-01")
TYPES = "DSTFO"

# ---------------------------------------------------------------- EPC facts and coordinates
# Matched by make_extracts.py (step "epc"): floor area, rooms, rating, build period and UPRN per
# Land Registry transaction. Coordinates come from OS Open UPRN via the UPRN.
em_files = sorted((EXT / "epc_matches").glob("*.parquet"))
em_all = pd.concat([pd.read_parquet(f) for f in em_files], ignore_index=True) if em_files else None
if em_all is not None:
    em = em_all.set_index("id")
    sales["f"] = sales.id.map(em.floor_m2).fillna(0).astype(int)
    sales["r"] = sales.id.map(em.rooms).fillna(0).astype(int)
    sales["e"] = sales.id.map(em.rating).fillna(-1).astype(int)
    sales["g"] = sales.id.map(em.age_band).fillna(-1).astype(int)
    sales["uprn"] = sales.id.map(em.uprn).fillna("")
    # running costs on the certificate (£/year at the prices when assessed, and that year), potential
    # rating, heating type (HEAT_TYPES) and solar panels
    for col_, src_, na_ in [("ec", "cost", 0), ("ey", "cost_year", 0), ("ep", "potential", -1), ("eh", "heat", -1), ("pv", "pv", 0)]:
        sales[col_] = sales.id.map(em[src_]).fillna(na_).astype(int) if src_ in em else na_
    print(f"EPC matched: {(sales.f > 0).mean():.0%} of sales")
else:
    sales[["f", "r", "e", "g", "ec", "ey", "ep", "eh", "pv"]] = [0, 0, -1, -1, 0, 0, -1, -1, 0]
    sales["uprn"] = ""
    print("No EPC matches (data/extracts/epc_matches/): sizes and ratings left empty")

sale_lat = sale_lon = [0] * len(sales)
c = EXT / "uprn_coords.parquet"
if c.exists():
    coords = pd.read_parquet(c)
    ll = dict(zip(coords.UPRN, zip(coords.LATITUDE, coords.LONGITUDE)))
    got = [ll.get(u) for u in sales.uprn]
    sale_lat = [int(round(g[0] * 1e5)) if g else 0 for g in got]
    sale_lon = [int(round(g[1] * 1e5)) if g else 0 for g in got]
    print(f"Coordinates: {sum(1 for g in got if g) / len(sales):.0%} of sales")


def address(r):
    parts = [r.saon, r.paon, r.street]
    return " ".join(p for p in parts if isinstance(p, str) and p).title() + ", " + r.postcode


# ---------------------------------------------------------------- schools
# Ofsted grades -> one shared colour category. The old 4-point scale (to 2024) and the
# report-card scale (from Nov 2025) are different, so this is only a rough common ground.
CAT = {"Exceptional": 1, "Strong standard": 2, "Expected standard": 3, "Needs attention": 4, "Urgent improvement": 5,
       "1": 1, "2": 2, "3": 4, "4": 5}
OLD = {"1": "Outstanding", "2": "Good", "3": "Requires improvement", "4": "Inadequate"}
RC_AREAS = ["Achievement", "Curriculum and teaching", "Inclusion", "Attendance and behaviour",
            "Personal development and wellbeing", "Leadership and governance",
            "Early years (where applicable)", "Post-16 provision (where applicable)"]
OLD_AREAS = {"Quality of education": "Latest OEIF quality of education",
             "Behaviour and attitudes": "Latest OEIF behaviour and attitudes",
             "Personal development": "Latest OEIF personal development",
             "Leadership and management": "Latest OEIF effectiveness of leadership and management",
             "Early years": "Latest OEIF early years provision (where applicable)",
             "Sixth form": "Latest OEIF sixth form provision (where applicable)"}

to_bng = Transformer.from_crs(4326, 27700, always_xy=True)
to_wgs = Transformer.from_crs(27700, 4326, always_xy=True)


def centroid(geom):
    """Area-weighted centroid (BNG metres) of the largest polygon."""
    polys = [geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"]
    best = None
    for poly in polys:
        x, y = to_bng.transform(*np.array(poly[0]).T)
        cross = x[:-1] * y[1:] - x[1:] * y[:-1]
        a = cross.sum() / 2
        if best is None or abs(a) > abs(best[0]):
            cx = ((x[:-1] + x[1:]) * cross).sum() / (6 * a)
            cy = ((y[:-1] + y[1:]) * cross).sum() / (6 * a)
            best = (a, cx, cy)
    return best[1], best[2]


cent = {f["properties"]["LSOA21CD"]: centroid(f["geometry"]) for f in geo["features"]}
ax = np.array([cent[a["code"]] for a in areas])

gias = pd.read_parquet(EXT / "schools" / "gias.parquet").rename(columns={"Postcode": "SchoolPostcode"})  # Ofsted files have a Postcode too
gias = gias[(gias["EstablishmentStatus (name)"] == "Open") & gias.Easting.notna()]
gias["e"], gias["n"] = gias.Easting.astype(float), gias.Northing.astype(float)
gias["laestab"] = gias["LA (code)"].fillna("") + gias["EstablishmentNumber"].fillna("").str.zfill(4)
pad = SCHOOL_PAD  # include schools just over the border
gias = gias[gias.e.between(ax[:, 0].min() - pad, ax[:, 0].max() + pad) &
            gias.n.between(ax[:, 1].min() - pad, ax[:, 1].max() + pad)]

# State schools: Ofsted's state-funded file decides phase.
ofs = pd.read_parquet(EXT / "schools" / "ofsted_state.parquet")
ofs = ofs[ofs["Ofsted phase"].isin(["Primary", "Secondary"])].rename(columns={"Web Link": "link"})
state = ofs.merge(gias, on="URN")
state["phase"] = state["Ofsted phase"].str[0]
state["sector"] = "State"

# Private (independent) mainstream schools: every one is in the DfE register; Ofsted grades
# only the "non-association" ones, the rest are inspected by ISI (no published grades file).
ind = gias[gias["EstablishmentTypeGroup (name)"] == "Independent schools"].copy()
ind_ofs = pd.read_parquet(EXT / "schools" / "ofsted_independent.parquet")
ind_ofs = ind_ofs.rename(columns={"Web link to Ofsted provider page (opens in new window)": "link",
                                  "Inspection start date of latest OEIF standard inspection":
                                      "Inspection start date of latest OEIF graded inspection"})
ind = ind.merge(ind_ofs.drop(columns=["School name"]), on="URN", how="left")
ind["School name"] = ind["EstablishmentName"]
lo, hi = ind.StatutoryLowAge.astype(float), ind.StatutoryHighAge.astype(float)
# Prep schools (to 13) count as primary; senior schools (from 11) as secondary; 3-18 as both.
ind["phase"] = np.where(lo >= 11, "S", np.where(hi <= 13, "P", "PS"))
ind["sector"] = "Private"
sch = pd.concat([state, ind], ignore_index=True)
for c in ["Achievement", "Latest OEIF overall effectiveness", "Ungraded inspection overall outcome",
          "Date of latest ungraded inspection", "Inspection start date", "Safeguarding standards",
          "Latest OEIF quality of education", "link"]:
    if c not in sch:
        sch[c] = np.nan


# School census (DfE "Schools, pupils and their characteristics", Jan 2026): pupils, ethnicity,
# free school meals, first language. Matched on LA+establishment number: the file's URN column is
# mangled (e.g. "1e+05").
census = {}
if (EXT / "schools" / "census.parquet").exists():
    cz = pd.read_parquet(EXT / "schools" / "census.parquet")

    def num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None  # suppressed ("c", "x", "z") or missing

    for le, g in cz.groupby("school_laestab"):
        row = {r.breakdown: (num(r.pupil_count), num(r.pupil_percent)) for r in g.itertuples()
               if r.breakdown_topic != "Ethnicity minor" and r.sex == "Total"}
        by_sex = {r.sex: num(r.pupil_count) for r in g.itertuples() if r.breakdown_topic == "Total" and r.sex in ("Female", "Male")}
        eth = [[r.breakdown, num(r.pupil_percent)] for r in g.itertuples()
               if r.breakdown_topic == "Ethnicity minor" and r.sex == "Total" and (num(r.pupil_percent) or 0) > 0]
        census[le] = {"pupils": int(row.get("Total", (0,))[0] or 0) or None,
                      "fsm": row.get("FSM eligible", (None, None))[1],
                      "eal": row.get("First language other than English", (None, None))[1],
                      "eth": sorted(eth, key=lambda x: -x[1]),
                      "girls": int(by_sex["Female"]) if by_sex.get("Female") is not None else None,
                      "boys": int(by_sex["Male"]) if by_sex.get("Male") is not None else None}
    print(f"School census: {len(census):,} schools matched")


def fmt_date(s):
    return pd.to_datetime(s, dayfirst=True).strftime("%Y-%m-%d") if isinstance(s, str) and s else ""


def txt(v):
    return v if isinstance(v, str) else ""


schools = []
for row in sch.to_dict("records"):
    faith = txt(row["ReligiousCharacter (name)"])
    s = {"name": row["School name"], "phase": row["phase"], "sector": row["sector"], "urn": row["URN"],
         "la": txt(row["LA (name)"]), "type": txt(row["TypeOfEstablishment (name)"]),
         "pupils": int(row["NumberOfPupils"]) if isinstance(row["NumberOfPupils"], str) else None,
         "ages": f'{row["StatutoryLowAge"]}-{row["StatutoryHighAge"]}' if isinstance(row["StatutoryLowAge"], str) else "",
         "gender": txt(row["Gender (name)"]) if txt(row["Gender (name)"]) in ("Boys", "Girls") else "",
         "faith": "" if faith in ("", "None", "Does not apply", "Unknown") else faith,
         "web": txt(row["SchoolWebsite"]), "link": txt(row["link"]),
         "addr": ", ".join(x for x in [txt(row.get("Street")), txt(row.get("Locality")), txt(row.get("Town")), txt(row.get("SchoolPostcode"))] if x),
         "phone": txt(row.get("TelephoneNum")),
         "headteacher": " ".join(x for x in [txt(row.get("HeadTitle (name)")).replace("Not applicable", ""), txt(row.get("HeadFirstName")), txt(row.get("HeadLastName"))] if x),
         "headRole": txt(row.get("HeadPreferredJobTitle")),
         "admissions": txt(row.get("AdmissionsPolicy (name)")).replace("Not applicable", ""),
         "nursery": txt(row.get("NurseryProvision (name)")),
         "sixth": txt(row.get("OfficialSixthForm (name)")),
         "trust": txt(row.get("Trusts (name)")),
         "capacity": int(row["SchoolCapacity"]) if isinstance(row["SchoolCapacity"], str) and row["SchoolCapacity"].isdigit() else None,
         **({"census": census[row["laestab"]]} if row["laestab"] in census else {}),
         "cat": 0, "scheme": "", "date": "", "head": "", "grades": []}
    if isinstance(row["Achievement"], str):  # report card (renewed framework, Nov 2025+)
        s.update(scheme="Report card", date=fmt_date(row["Inspection start date"]),
                 head="Achievement: " + row["Achievement"], cat=CAT.get(row["Achievement"], 0),
                 grades=[[k.replace(" (where applicable)", ""), row[k]] for k in RC_AREAS if isinstance(row[k], str)]
                 + ([["Safeguarding", row["Safeguarding standards"]]] if isinstance(row["Safeguarding standards"], str) else []))
    elif isinstance(row["Latest OEIF overall effectiveness"], str):
        oe = row["Latest OEIF overall effectiveness"]
        s.update(scheme="Graded inspection", date=fmt_date(row["Inspection start date of latest OEIF graded inspection"]),
                 grades=[[k, OLD[row[c]]] for k, c in OLD_AREAS.items() if row.get(c) in OLD])
        if oe in OLD:
            s.update(head=OLD[oe], cat=CAT[oe])
        elif row["Latest OEIF quality of education"] in OLD:  # Sept 2024+ inspections have no overall grade
            q = row["Latest OEIF quality of education"]
            s.update(head="Quality of education: " + OLD[q], cat=CAT[q])
        ug = row["Ungraded inspection overall outcome"]
        if isinstance(ug, str) and fmt_date(row["Date of latest ungraded inspection"]) > s["date"]:
            s["later"] = [fmt_date(row["Date of latest ungraded inspection"]), ug]
    ug = row["Ungraded inspection overall outcome"]
    if not s["scheme"] and isinstance(ug, str):  # only a short (ungraded) inspection on record
        s.update(scheme="Ungraded inspection", date=fmt_date(row["Date of latest ungraded inspection"]), head=ug,
                 cat=1 if ug.startswith("School remains Outstanding") else 2 if ug.startswith("School remains Good") else 0)
    if not s["scheme"] and s["sector"] == "Private":
        insp = txt(row["InspectorateName (name)"])
        s["head"] = "Inspected by ISI (no grades)" if insp == "ISI" else "No Ofsted grade on record"
        s["insp"] = insp
    lon, lat = to_wgs.transform(row["e"], row["n"])
    s["lon"], s["lat"] = round(lon, 5), round(lat, 5)
    schools.append(s)

sx = sch[["e", "n"]].to_numpy()
for i, a in enumerate(areas):
    d = np.hypot(sx[:, 0] - ax[i, 0], sx[:, 1] - ax[i, 1])
    order = np.argsort(d)
    near = []
    for ph in ("P", "S"):  # 3 nearest state primaries and secondaries
        near += [[int(j), int(round(d[j], -1))] for j in
                 [j for j in order[:400] if schools[j]["sector"] == "State" and schools[j]["phase"] == ph][:3]]
    near += [[int(j), int(round(d[j], -1))] for j in  # 2 nearest private schools of any phase
             [j for j in order[:400] if schools[j]["sector"] == "Private"][:2]]
    a["sch"] = near
n_priv = sum(s["sector"] == "Private" for s in schools)
print(f"Schools: {len(schools) - n_priv:,} state and {n_priv:,} private in or near the covered areas")
# DfE results (make_extracts.py performance): KS2 for primaries, KS4 (GCSE) for secondaries
perf_eng = None
if (EXT / "schools" / "performance.parquet").exists():
    pf = pd.read_parquet(EXT / "schools" / "performance.parquet").set_index("urn")
    perf_eng = json.loads((EXT / "schools" / "performance_england.json").read_text())
    rnd = lambda v: None if pd.isna(v) else round(float(v), 1)
    n_perf = 0
    for s_ in schools:
        if str(s_["urn"]) not in pf.index:
            continue
        r = pf.loc[str(s_["urn"])]
        ks2 = [rnd(r.ks2_exp), rnd(r.ks2_high)] if s_["phase"] in ("P", "PS") and pd.notna(r.ks2_exp) else None
        ks4 = [rnd(r.a8), rnd(r.em95), rnd(r.em94)] if s_["phase"] in ("S", "PS") and pd.notna(r.a8) and s_["sector"] == "State" else None
        if ks2 or ks4:
            s_["res"] = {k: v for k, v in (("ks2", ks2), ("ks4", ks4)) if v}
            n_perf += 1
    print(f"School results: {n_perf:,} schools with KS2 or KS4 results")
# admissions (make_extracts.py admissions): places, first-choice applications and first-choice offers
adm_year = None
if (EXT / "schools" / "admissions.parquet").exists():
    ad = pd.read_parquet(EXT / "schools" / "admissions.parquet")
    adm_year = ad.year.iloc[0] if len(ad) else None
    adm = {r.urn: [int(r.places), int(r.first_apps), int(r.first_offers)] for r in ad.itertuples()
           if pd.notna(r.places) and pd.notna(r.first_apps) and pd.notna(r.first_offers)}
    n_adm = 0
    for s_ in schools:
        if str(s_["urn"]) in adm:
            s_["adm"] = adm[str(s_["urn"])]
            n_adm += 1
    print(f"Admissions: {n_adm:,} schools with first-choice applications and offers")
(OUT / "schools.js").write_text("window.GM_SCHOOLS=" + json.dumps(schools, separators=(",", ":")) + ";"
                                + "window.GM_RESULTS_ENGLAND=" + json.dumps(perf_eng) + ";"
                                + "window.GM_ADM_YEAR=" + json.dumps(adm_year) + ";")

# Nearest-school zones: for each state primary and secondary, the part of the covered areas that is
# closer to it (straight line) than to any other school of that phase. A rough stand-in for
# catchment areas, which are not published as open data (most councils here allocate places by
# distance, and the cut-off moves every year). Schools just over the border take part so zones at
# the edge are right; zones are clipped to the covered areas. Left out: junior-only schools (they
# admit at 7 from linked infant schools), selective grammar schools (entry by test), and 14-19
# schools (UTCs, studio schools).
region = shapely.union_all([shp_transform(lambda x, y: to_bng.transform(x, y), shape(f["geometry"]))
                            for f in geo["features"]]).buffer(0)
zones = {}
for ph in ("P", "S"):
    zidx = [j for j, s in enumerate(schools) if s["sector"] == "State" and s["phase"] == ph
           and s["admissions"] != "Selective" and s["ages"] and int(s["ages"].split("-")[0]) <= (5 if ph == "P" else 11)]
    pts = sch.loc[zidx, ["e", "n"]].to_numpy()
    pts = pts + np.arange(len(pts))[:, None] * 1e-3  # split schools sharing one site
    cells = shapely.voronoi_polygons(MultiPoint(pts), extend_to=region.envelope.buffer(5000), ordered=True).geoms
    out = []
    for j, cell in zip(zidx, cells):
        z = cell.intersection(region).simplify(8)
        if z.is_empty or z.area < 100:
            continue
        polys = [z] if z.geom_type == "Polygon" else [g for g in getattr(z, "geoms", []) if g.geom_type == "Polygon"]
        parts = []  # Leaflet multipolygon: polygons -> rings (outer first, then holes) -> [lat, lon]
        for poly in polys:
            rings = []
            for ring in [poly.exterior, *poly.interiors]:
                lon, lat = to_wgs.transform(*np.array(ring.coords).T)
                rings.append([[round(b, 5), round(a, 5)] for a, b in zip(lon, lat)])
            parts.append(rings)
        if parts:  # [school index, area in hectares, polygons]
            out.append([j, int(round(z.area / 1e4)), parts])
    zones[ph] = out
    print(f"Nearest-school zones ({'primary' if ph == 'P' else 'secondary'}): {len(out):,}")
(OUT / "zones.js").write_text("window.GM_ZONES=" + json.dumps(zones, separators=(",", ":")) + ";")

# ---------------------------------------------------------------- public transport
# DfT NaPTAN stops: active bus stops, Metrolink tram stops and National Rail stations.
# Heritage railways (listed with trams in NaPTAN) are left out.
nap = pd.read_parquet(EXT / "naptan.parquet")
nap = nap[(nap.Status == "active") & nap.Easting.notna()]
nap["mode"] = np.select([nap.StopType.isin(["BCT", "BCS", "BCQ"]),
                         (nap.StopType == "MET") & nap.CommonName.str.contains("Metrolink", na=False),
                         nap.StopType == "RLY"], ["b", "t", "r"], "")
nap = nap[nap["mode"] != ""].copy()
nap["e"], nap["n"] = nap.Easting.astype(float), nap.Northing.astype(float)
nap = nap[nap.e.between(ax[:, 0].min() - pad, ax[:, 0].max() + pad) &
          nap.n.between(ax[:, 1].min() - pad, ax[:, 1].max() + pad)].reset_index(drop=True)


def stop_name(r):
    n = re.sub(r"\s*\((Manchester Metrolink)\)$", "", r.CommonName)
    n = re.sub(r"\s+Rail Station$", "", n)
    if r.mode == "b":
        ind = r.Indicator if isinstance(r.Indicator, str) else ""
        n = f"{n} ({ind})" if ind else n
        if isinstance(r.LocalityName, str) and r.LocalityName not in n:
            n += f", {r.LocalityName}"
    return n


stops = {"m": nap["mode"].tolist(), "name": [stop_name(r) for r in nap.itertuples()], "atco": nap.ATCOCode.tolist(),
         "lat": [round(float(v), 5) for v in nap.Latitude], "lon": [round(float(v), 5) for v in nap.Longitude]}
(OUT / "stops.js").write_text("window.GM_STOPS=" + json.dumps(stops, separators=(",", ":")) + ";")

# Lines serving each stop (bus: BODS GTFS; tram: TfGM GTFS), loaded by the page on demand
if (EXT / "stop_lines.parquet").exists():
    sl = pd.read_parquet(EXT / "stop_lines.parquet")
    sl = sl[sl.stop.isin(set(nap.ATCOCode))]

    def clean_towards(t):
        seen = []
        for h in t.split(" / "):
            h = re.sub(r"\s*\(Manchester Metrolink\)$", "", h).strip()
            if h and h not in seen:
                seen.append(h)
        return " / ".join(seen[:3])

    def line_sort(line):  # 7, 7A, 50, 192, X50, Blue Line: numbers first, in numeric order
        m = re.match(r"(\D*)(\d+)(.*)", line)
        return (0, int(m.group(2)), m.group(1), m.group(3)) if m and not m.group(1) else (1, 0, line, "")

    lines = {}
    for stop, g in sl.groupby("stop"):
        rows = sorted(g.itertuples(), key=lambda r: line_sort(r.line))
        lines[stop] = [[r.line, clean_towards(r.towards), r.operator, 1 if r.trips < 10 else 0] for r in rows]
    (OUT / "lines.js").write_text("window.GM_LINES=" + json.dumps(lines, separators=(",", ":")) + ";")
    print(f"Lines: {len(lines):,} stops with bus or tram lines (site/lines.js {(OUT / 'lines.js').stat().st_size / 1e6:.1f} MB)")

px = nap[["e", "n"]].to_numpy()
mode = nap["mode"].to_numpy()
for i, a in enumerate(areas):
    d = np.hypot(px[:, 0] - ax[i, 0], px[:, 1] - ax[i, 1])
    tr = {}
    for m in ("r", "t"):
        of_mode = np.where(mode == m)[0]
        j = of_mode[np.argmin(d[of_mode])]
        tr[m] = [int(j), int(round(d[j], -1))]
    tr["b400"] = int(((mode == "b") & (d <= 400)).sum())  # bus stops within ~5 minutes' walk
    tr["rt"] = min(tr["r"][1], tr["t"][1])                 # nearest train or tram stop, metres
    a["tr"] = tr
counts = nap["mode"].value_counts().to_dict()
print(f"Transport: {counts.get('b', 0):,} bus stops, {counts.get('t', 0)} tram stops, {counts.get('r', 0)} rail stations")

# ---------------------------------------------------------------- amenities (OpenStreetMap)
# Places for the map (site/amenities.js, loaded when an amenity layer is switched on) and, per area,
# the nearest of a few everyday places plus how many places to eat/drink are within ~800 m (10-min walk).
AMENITY_CATS = ["attractions", "services", "food", "leisure", "shopping", "healthcare"]
NEAREST_KINDS = ["Supermarket", "GP surgery", "Pharmacy", "Dentist", "Park", "Playground"]
if (EXT / "amenities.parquet").exists():
    am = pd.read_parquet(EXT / "amenities.parquet").reset_index(drop=True)
    kinds = sorted(am.kind.unique())
    # CQC overall rating for GP surgeries: same postcode (and, if several, the closest name), else the
    # same postcode district with clearly matching name words
    am_cqc = [""] * len(am)
    if (EXT / "cqc_gp.parquet").exists():
        cq = pd.read_parquet(EXT / "cqc_gp.parquet")
        words = lambda t: set(re.findall(r"[a-z]{3,}", str(t).lower())) - {"the", "surgery", "medical", "centre", "center", "practice", "health", "group", "and", "doctors", "family"}
        gp_ix = np.where(am.kind.to_numpy() == "GP surgery")[0]
        ae, an = to_bng.transform(am.lon.to_numpy(), am.lat.to_numpy())
        pc_lsoa = dict(zip(lookup.pcds, lookup.lsoa21cd))
        cq_xy = {p_: tuple(ax[idx[pc_lsoa[p_]]]) for p_ in cq.postcode if pc_lsoa.get(p_) in idx}  # area centre of each CQC postcode
        code = {"Outstanding": "O", "Good": "G", "Requires improvement": "R", "Inadequate": "I"}
        used = 0
        for j in gp_ix:
            pc, nw = str(am.postcode.iat[j]).upper().strip(), words(am.name.iat[j])
            cand = cq[cq.postcode == pc]
            if not len(cand) and nw:
                dist = pc.split(" ")[0]
                cand = cq[cq.postcode.str.split(" ").str[0].eq(dist)]
                cand = cand[[len(nw & words(n)) >= max(1, len(nw) // 2) for n in cand.name]]
            if not len(cand) and nw:  # no usable postcode: same name words, CQC postcode's area within 2.5 km
                cand = cq[[len(nw & words(n)) >= max(1, len(nw) // 2) for n in cq.name]]
                cand = cand[[np.hypot(*(np.array(cq_xy.get(p_, (1e9, 1e9))) - np.array([ae[j], an[j]]))) <= 2500 for p_ in cand.postcode]]
            if len(cand):
                r = cand.iloc[int(np.argmax([len(nw & words(n)) for n in cand.name]))]
                am_cqc[j] = f"{code.get(r.rating, '')}|{r.date}|{r.cqc_id}|{r['name']}"
                used += 1
        print(f"CQC: {used} of {len(gp_ix)} GP surgeries on the map matched to a CQC rating")
    (OUT / "amenities.js").write_text("window.GM_AMEN=" + json.dumps({
        "cqc": am_cqc,
        "kinds": kinds, "cats": AMENITY_CATS,
        "c": [AMENITY_CATS.index(c) for c in am.cat], "k": [kinds.index(k) for k in am.kind],
        "name": am.name.tolist(), "lat": am.lat.tolist(), "lon": am.lon.tolist(),
        "hours": am.hours.tolist(), "web": am.website.tolist(), "phone": am.phone.tolist(),
        "addr": [", ".join(x for x in [st, pc] if x) for st, pc in zip(am.street, am.postcode)],
    }, separators=(",", ":")) + ";")
    ae, an = to_bng.transform(am.lon.to_numpy(), am.lat.to_numpy())
    kind_arr, food = am.kind.to_numpy(), (am.cat == "food").to_numpy()
    by_kind = {k: np.where(kind_arr == k)[0] for k in NEAREST_KINDS}
    for i, a in enumerate(areas):
        d = np.hypot(ae - ax[i, 0], an - ax[i, 1])
        near = {}
        for k, ix in by_kind.items():
            if len(ix):
                j = ix[np.argmin(d[ix])]
                near[k] = [int(j), int(round(d[j], -1))]
        a["am"] = {"near": near, "food800": int((food & (d <= 800)).sum())}
        if "GP surgery" in near and am_cqc[near["GP surgery"][0]]:
            a["am"]["gpr"] = am_cqc[near["GP surgery"][0]].split("|")[0]
    print(f"Amenities: {len(am):,} places from OpenStreetMap (site/amenities.js {(OUT / 'amenities.js').stat().st_size / 1e6:.1f} MB)")

# ---------------------------------------------------------------- noise (road, rail, aircraft)
# Defra strategic noise maps, Round 4 (2021 modelling), Lden (day-evening-night average), fetched as
# palette PNG tiles by fetch_noise.py. Each palette colour is one 5 dB band, the same bands and
# colours on all three maps. Each home takes the band of the 10 m cell it sits in. For road and rail
# (modelled everywhere), a cell with no value takes the median of the 5 x 5 cells around it. (Taking
# the loudest nearby cell instead overstates exposure: 91% vs 38% at 55 dB+ for road.) The aircraft
# map only covers the airports' contours; homes outside them are quieter than the lowest contour
# and get no band (-1).
NOISE_BANDS = ["under 40", "40-45", "45-50", "50-55", "55-60", "60-65", "65-70", "70-75", "75-80", "80+"]
NOISE_COLORS = ["#ffffff", "#b8d6d1", "#cee4cc", "#e2f2bf", "#f3c683", "#e87e4d", "#cd463e", "#a11a4d", "#75085c", "#430a4a"]
NOISE_TILE = 20_000


def noise_at(prefix, fill_gaps):
    from PIL import Image
    out = np.full(len(sales), -1, dtype=int)
    tiles = {}
    for f in (EXT / "noise").glob(f"{prefix}_*_*.png"):
        _, e0, n0 = f.stem.split("_")
        img = Image.open(f)
        if img.mode != "P":
            img = img.convert("RGBA").quantize(colors=256, method=Image.Quantize.FASTOCTREE)
        pal = img.getpalette() or []
        trans = img.info.get("transparency")
        lut = np.full(256, -1, dtype=np.int8)
        for k in range(len(pal) // 3):
            hexc = "#%02x%02x%02x" % tuple(pal[3 * k:3 * k + 3])
            alpha = trans[k] if isinstance(trans, (bytes, list, tuple)) and k < len(trans) else (0 if trans == k else 255)
            if alpha and hexc in NOISE_COLORS:
                lut[k] = NOISE_COLORS.index(hexc)
        tiles[(int(e0), int(n0))] = lut[np.asarray(img)]
    if not tiles:
        return None
    for k in np.where(np.array(sale_lat) != 0)[0]:
        e0, n0 = int(sx_[k] // NOISE_TILE * NOISE_TILE), int(sy_[k] // NOISE_TILE * NOISE_TILE)
        t = tiles.get((e0, n0))
        if t is None:
            continue
        c, r = int((sx_[k] - e0) // 10), int((n0 + NOISE_TILE - sy_[k]) // 10)
        if 0 <= r < t.shape[0] and 0 <= c < t.shape[1] and t[r, c] >= 0:
            out[k] = int(t[r, c])
        elif fill_gaps:
            win = t[max(r - 2, 0):r + 3, max(c - 2, 0):c + 3]
            win = win[win >= 0]
            out[k] = int(np.median(win)) if win.size else -1
    return out


sx_, sy_ = to_bng.transform(np.array(sale_lon) / 1e5, np.array(sale_lat) / 1e5)
placed_sales = (np.array(sale_lat) != 0).sum()
noise_src = {}
for key, prefix, label, fill in [("z", "lden", "Road", True), ("zr", "rail", "Rail", True), ("za", "air", "Aircraft", False)]:
    v = noise_at(prefix, fill)
    if v is None:
        print(f"No {label.lower()} noise tiles (data/extracts/noise/{prefix}_*): run fetch_noise.py, then make_extracts.py noise")
        v = np.full(len(sales), -1, dtype=int)
    else:
        print(f"{label} noise: {(v >= 0).sum() / max(placed_sales, 1):.0%} of placed sales with a band, "
              f"{(v >= 4).sum() / max(placed_sales, 1):.1%} at 55 dB Lden or more")
    noise_src[key] = v
noise = noise_src["z"]
# ---------------------------------------------------------------- flood risk
# Environment Agency National Flood Risk Assessment (2025): risk of flooding from rivers and sea, and
# from surface water, fetched as palette PNG tiles by fetch_flood.py. Each home takes the band of the
# 10 m square it sits in. (Taking the highest band within ~15 m instead mostly picks up the road in
# front, where surface water runs: 15% vs 4% of homes at medium/high surface-water risk; the point value
# matches the Environment Agency's national figures.) Thin grey zone outlines in the rivers map are
# skipped by taking the highest band in the cell's 3 x 3 neighbourhood only when the cell itself is
# an outline or empty edge pixel next to a zone. Bands (annual chance of flooding):
# High > 3.3%, Medium 1-3.3%, Low 0.1-1%, Very low < 0.1% (rivers and sea only). -1 = not in a mapped area.
FLOOD_BANDS = ["Very low", "Low", "Medium", "High"]
FLOOD_COLORS = ["#c8f7ff", "#c3e0ff", "#9a9fde", "#555b9d"]


def band_tiles(folder, prefix, colors):
    """{(east, north): 2-D array of band index (-1 = none)} from palette PNG tiles."""
    from PIL import Image
    tiles = {}
    for f in folder.glob(f"{prefix}_*_*.png"):
        _, e0, n0 = f.stem.split("_")
        img = Image.open(f)
        pal = img.getpalette() or []
        trans = img.info.get("transparency")
        lut = np.full(256, -1, dtype=np.int8)
        for k in range(len(pal) // 3):
            hexc = "#%02x%02x%02x" % tuple(pal[3 * k:3 * k + 3])
            alpha = trans[k] if isinstance(trans, (bytes, list, tuple)) and k < len(trans) else (0 if trans == k else 255)
            if alpha and hexc in colors:
                lut[k] = colors.index(hexc)
        tiles[(int(e0), int(n0))] = lut[np.asarray(img)]
    return tiles


def band_at(tiles, raw, xs, ys, has, tile=20_000):
    """Band of the 10 m cell each home sits in; on a zone outline pixel, the band of its neighbours."""
    out = np.full(len(xs), -1, dtype=int)
    for k in np.where(has)[0]:
        e0, n0 = int(xs[k] // tile * tile), int(ys[k] // tile * tile)
        t = tiles.get((e0, n0))
        if t is None:
            continue
        c, rr = int((xs[k] - e0) // 10), int((n0 + tile - ys[k]) // 10)
        if not (0 <= rr < t.shape[0] and 0 <= c < t.shape[1]):
            continue
        out[k] = int(t[rr, c])
        if out[k] < 0 and raw[(e0, n0)][rr, c]:  # an outline pixel (opaque but not a band colour)
            win = t[max(rr - 1, 0):rr + 2, max(c - 1, 0):c + 2]
            out[k] = int(win.max())
    return out


def opaque_tiles(folder, prefix):
    """{tile: bool array} of opaque pixels (a band colour or a zone outline)."""
    from PIL import Image
    out = {}
    for f in folder.glob(f"{prefix}_*_*.png"):
        _, e0, n0 = f.stem.split("_")
        img = Image.open(f)
        trans = img.info.get("transparency")
        alpha = np.full(256, 255, dtype=np.uint8)
        if isinstance(trans, (bytes, list, tuple)):
            alpha[:len(trans)] = list(trans)
        elif isinstance(trans, int):
            alpha[trans] = 0
        out[(int(e0), int(n0))] = alpha[np.asarray(img)] > 0
    return out


flood_r = flood_s = np.full(len(sales), -1, dtype=int)
if (EXT / "flood").exists():
    has = np.array(sale_lat) != 0
    fx, fy = to_bng.transform(np.array(sale_lon) / 1e5, np.array(sale_lat) / 1e5)
    flood_r = band_at(band_tiles(EXT / "flood", "rivers", FLOOD_COLORS), opaque_tiles(EXT / "flood", "rivers"), fx, fy, has)
    flood_s = band_at(band_tiles(EXT / "flood", "surface", FLOOD_COLORS), opaque_tiles(EXT / "flood", "surface"), fx, fy, has)
    med_hi = (flood_r >= 2) | (flood_s >= 2)
    print(f"Flood risk: {(flood_r >= 2).sum():,} sales at medium/high risk from rivers or sea, "
          f"{(flood_s >= 2).sum():,} from surface water ({med_hi[has].mean():.1%} of placed sales either)")
else:
    print("No flood tiles (data/extracts/flood/): run fetch_flood.py, then make_extracts.py flood")

# ---------------------------------------------------------------- coal mining (ground stability)
# Coal Authority coal mining risk areas (fetch_ground.py -> make_extracts.py ground). Each placed home
# is 2 = in a Development High Risk Area (recorded mine entries or shallow workings that may affect
# the surface), 1 = elsewhere in the Coal Mining Reporting Area (low risk), 0 = outside the
# coalfield, -1 = not placed. The map layer (site/coal.js) uses the same shapes, simplified to 5 m.
coal = np.full(len(sales), -1, dtype=int)
coal_geo = {}
if (EXT / "ground" / "coal_high.wkb").exists():
    placed_k = np.where(np.array(sale_lat) != 0)[0]
    coal[placed_k] = 0
    for code, k in ((1, "low"), (2, "high")):
        g = shapely.from_wkb((EXT / "ground" / f"coal_{k}.wkb").read_bytes())
        shapely.prepare(g)
        inside = shapely.contains_xy(g, sx_[placed_k], sy_[placed_k])
        coal[placed_k[inside]] = np.maximum(coal[placed_k[inside]], code)
        polys = []  # Leaflet multipolygon: polygons -> rings -> [lat, lon]
        for poly in getattr(g.simplify(5), "geoms", [g.simplify(5)]):
            if poly.geom_type != "Polygon" or poly.area < 25:
                continue
            rings = []
            for ring in [poly.exterior, *poly.interiors]:
                lon, lat = to_wgs.transform(*np.array(ring.coords).T)
                rings.append([[round(b, 5), round(a, 5)] for a, b in zip(lon, lat)])
            polys.append(rings)
        coal_geo[k] = polys
    (OUT / "coal.js").write_text("window.GM_COAL=" + json.dumps(coal_geo, separators=(",", ":")) + ";")
    print(f"Coal mining: {(coal == 2).sum() / max(len(placed_k), 1):.1%} of placed sales in a high risk area, "
          f"{(coal >= 1).sum() / max(len(placed_k), 1):.1%} in the reporting area")
else:
    print("No coal mining areas (data/extracts/ground/): run fetch_ground.py, then make_extracts.py ground")

# ---------------------------------------------------------------- clay shrink-swell (BGS GeoSure 5 km hex grid)
# Generalised for a national overview, NOT for a single site: each home takes its 5 km hexagon's
# class: 1 Low, 2 Moderate, 3 Significant, 0 = hexagon not in the grid (very low or none), -1 not
# placed; +10 when BGS flags localised significant spots inside the hexagon. site/clay.js = hexagons.
clay = np.full(len(sales), -1, dtype=int)
if (EXT / "ground" / "shrink_swell.parquet").exists():
    hx = pd.read_parquet(EXT / "ground" / "shrink_swell.parquet")
    hg = shapely.from_wkb(hx.wkb.to_numpy())
    placed_k = np.where(np.array(sale_lat) != 0)[0]
    clay[placed_k] = 0
    for j, g in enumerate(hg):
        shapely.prepare(g)
        inside = placed_k[shapely.contains_xy(g, sx_[placed_k], sy_[placed_k])]
        clay[inside] = int(hx.cls.iloc[j]) + (10 if hx.local.iloc[j] else 0)
    hexes = []
    for j, g in enumerate(hg):
        poly = max(getattr(g, "geoms", [g]), key=lambda p: p.area)
        lon, lat = to_wgs.transform(*np.array(poly.exterior.coords).T)
        hexes.append([int(hx.cls.iloc[j]), int(hx.local.iloc[j]), [[round(b, 4), round(a, 4)] for a, b in zip(lon, lat)]])
    (OUT / "clay.js").write_text("window.GM_CLAY=" + json.dumps(hexes, separators=(",", ":")) + ";")
    c = clay[placed_k] % 10
    print(f"Clay shrink-swell (5 km): placed sales " + ", ".join(f"{n} {(c == k).mean():.0%}" for k, n in
          enumerate(["not rated", "low", "moderate", "significant"])))
else:
    print("No clay shrink-swell hexagons (data/extracts/ground/shrink_swell.parquet): see README")

sales_idx_area = np.array([idx[c] for c in sales.lsoa21cd])
# energy per area (sold homes with an EPC): share rated C or better, most common heating, median
# running costs on certificates assessed since 2023 (older ones used older, lower energy prices)
_e, _h, _c, _y = sales.e.to_numpy(), sales.eh.to_numpy(), sales.ec.to_numpy(), sales.ey.to_numpy()
for i, a in enumerate(areas):
    m = (sales_idx_area == i) & (_e >= 0)
    if m.sum() >= 5:
        en = {"c_plus": round(float((_e[m] <= 2).mean()) * 100), "n": int(m.sum())}
        hh = _h[m][_h[m] >= 0]
        if len(hh):
            top = np.bincount(hh, minlength=8)
            en["heat"] = [int(top.argmax()), round(float(top.max() / len(hh)) * 100)]
        cc = _c[m & (_y >= 23) & (_c > 0)]
        if len(cc) >= 3:
            en["cost"] = int(round(float(np.median(cc)), -1))
        a["en"] = en
for i, a in enumerate(areas):
    z = noise[(sales_idx_area == i) & (noise >= 0)]
    a["noisy"] = round(float((z >= 4).mean()) * 100) if len(z) else None  # % of sold homes at 55 dB+
    placed = (sales_idx_area == i) & (np.array(sale_lat) != 0)
    if placed.any() and (coal >= 0).any():  # % of placed homes in the coal mining high risk area / reporting area
        a["coalHigh"] = round(float((coal[placed] == 2).mean()) * 100, 1)
        a["coalArea"] = round(float((coal[placed] >= 1).mean()) * 100)
    if placed.any() and (clay >= 0).any():  # clay shrink-swell class of the area's homes (most common)
        cl = clay[placed] % 10
        a["clay"] = int(np.bincount(cl, minlength=4).argmax())
    for key, name in (("zr", "railNoisy"), ("za", "airNoisy")):  # % of placed homes at 55 dB+ (no band = quieter)
        a[name] = round(float((noise_src[key][placed] >= 4).mean()) * 100, 1) if placed.any() else None
    a["flood"] = round(float(((flood_r[placed] >= 2) | (flood_s[placed] >= 2)).mean()) * 100) if placed.any() else None

# ---------------------------------------------------------------- commute (make_extracts.py commute)
# door-to-door minutes to Manchester city centre by public transport (bus, Metrolink and, when the Darwin
# rail file is present, train) for a morning arrival, whether the quickest route uses a train, and
# buses/trams per hour leaving stops within 400 m, 07:00-09:00
if (EXT / "commute.parquet").exists():
    cm = pd.read_parquet(EXT / "commute.parquet").set_index("lsoa21cd")
    for a in areas:
        if a["code"] in cm.index:
            r = cm.loc[a["code"]]
            a["ptph"] = int(r.pt_per_hour)
            if pd.notna(r.commute_min):
                a["cc"] = int(r.commute_min)
                if "by_train" in r and bool(r.by_train):
                    a["ccr"] = 1
    commute_rail = bool(cm.with_rail.any()) if "with_rail" in cm else False
    print(f"Commute: {sum('cc' in a for a in areas):,} areas with a time to the city centre"
          f" ({'with' if commute_rail else 'without'} trains; quickest by train for {sum('ccr' in a for a in areas):,})")

# ---------------------------------------------------------------- Census 2021 profile (make_extracts.py census2021)
CENSUS_KEYS = ["age_0_15", "age_16_29", "age_30_64", "age_65", "median_age", "hh_single", "hh_children", "hh_66",
               "own_outright", "own_mortgage", "rent_social", "rent_private", "no_car", "cars_2", "work_home", "work_car",
               "work_bus", "work_train", "work_tram", "work_walk_cycle", "degree", "no_quals", "health_good", "health_bad",
               "eth_white", "eth_asian", "eth_black", "eth_mixed", "eth_other", "prof", "students"]
census_avg = None
if (EXT / "census2021_lsoa.parquet").exists():
    ce = pd.read_parquet(EXT / "census2021_lsoa.parquet").set_index("lsoa21cd")
    for a in areas:
        if a["code"] in ce.index:
            r = ce.loc[a["code"]]
            a["ce"] = [round(float(r[k]), 1) for k in CENSUS_KEYS]
            a["hh"] = int(r.households)
    census_avg = {k: round(float(ce[k].mean()), 1) for k in CENSUS_KEYS}
    print(f"Census 2021: {sum('ce' in a for a in areas):,} areas")
# turnover: standard sales a year per 100 households (Census 2021), over the full calendar years
_yrs = sales.date.dt.year
_full = [y for y in sorted(_yrs.unique()) if ((sales.date.dt.year == y) & (sales.date.dt.month == 12)).any()]
if _full:
    _cnt = np.bincount(sales_idx_area[_yrs.isin(_full).to_numpy()], minlength=len(areas))
    for i, a in enumerate(areas):
        if a.get("hh"):
            a["to"] = round(_cnt[i] / len(_full) / a["hh"] * 100, 1)

# ---------------------------------------------------------------- crime (make_extracts.py crime)
# Cheshire: police.uk street-level crime, last 12 months per neighbourhood by group, rate per 1,000
# residents (Census 2021) and change on the 12 months before. Greater Manchester Police publishes no
# street-level data, so every area also gets its council's ONS rates (in data.js "crimeCouncil").
CRIME_GROUPS = {"Violence and sexual offences": "violence", "Anti-social behaviour": "asb", "Burglary": "burglary",
                "Vehicle crime": "vehicle", "Shoplifting": "theft", "Other theft": "theft", "Theft from the person": "theft",
                "Bicycle theft": "theft", "Robbery": "robbery", "Criminal damage and arson": "damage", "Drugs": "drugs",
                "Public order": "publicorder", "Possession of weapons": "other", "Other crime": "other"}
crime_council, crime_meta = None, None
if (EXT / "crime" / "police_uk_lsoa_month.parquet").exists():
    pcr = pd.read_parquet(EXT / "crime" / "police_uk_lsoa_month.parquet")
    pop = pd.read_parquet(EXT / "population.parquet").set_index("lsoa21cd").population
    months = sorted(pcr.month.unique())
    last12, prev12 = months[-12:], months[-24:-12]
    pcr["g"] = pcr.type.map(CRIME_GROUPS).fillna("other")
    cur = pcr[pcr.month.isin(last12)]
    by = cur.pivot_table(index="lsoa21cd", columns="g", values="n", aggfunc="sum", fill_value=0)
    crimes_only = cur[cur.g != "asb"].groupby("lsoa21cd").n.sum()
    prev = pcr[pcr.month.isin(prev12) & (pcr.g != "asb")].groupby("lsoa21cd").n.sum()
    ches = [a for a in areas if a["region"] == "Cheshire"]
    tot_pop = sum(int(pop.get(a["code"], 0)) for a in ches)
    for a in ches:
        p_ = int(pop.get(a["code"], 0))
        if not p_:
            continue
        row = by.loc[a["code"]] if a["code"] in by.index else pd.Series(dtype=float)
        n_all = int(crimes_only.get(a["code"], 0))
        a["cr"] = {"rate": round(n_all / p_ * 1000, 1), "n": n_all, "pop": p_,
                   "prev": int(prev.get(a["code"], 0)),
                   "g": {g: int(row.get(g, 0)) for g in ["violence", "asb", "burglary", "vehicle", "theft", "damage", "drugs", "robbery", "publicorder", "other"]}}
    ches_total = by.loc[by.index.isin([a["code"] for a in ches])].sum()
    crime_meta = {"from": last12[0], "to": last12[-1],
                  "cheshire": {"rate": round(float(crimes_only[crimes_only.index.isin([a["code"] for a in ches])].sum()) / tot_pop * 1000, 1),
                               "g": {g: round(float(v) / tot_pop * 1000, 2) for g, v in ches_total.items()}}}
    crime_council = json.loads((EXT / "crime" / "council_rates.json").read_text())
    print(f"Crime: {sum('cr' in a for a in areas):,} Cheshire areas with police.uk crime ({last12[0]} to {last12[-1]}); "
          f"Cheshire {crime_meta['cheshire']['rate']} crimes per 1,000 residents; council rates for {len(crime_council) - 2} councils")

# ---------------------------------------------------------------- environment, heritage, council tax
placed_i = np.where(np.array(sale_lat) != 0)[0]
n_s = len(sales)
# air (Defra 1 km background, 2026): NO2 and PM2.5 at each home's 1 km square, and at each area's centre
aq_no2 = np.full(n_s, -1, dtype=int)
if (EXT / "environment" / "air_2026.parquet").exists():
    air = pd.read_parquet(EXT / "environment" / "air_2026.parquet")
    for c_ in ["x", "y", "no2", "pm25"]:
        air[c_] = pd.to_numeric(air[c_], errors="coerce")
    air = air.dropna()
    cell = {(int(x), int(y)): (n2, pm) for x, y, n2, pm in air[["x", "y", "no2", "pm25"]].itertuples(index=False)}
    key = lambda x, y: (int(x // 1000 * 1000 + 500), int(y // 1000 * 1000 + 500))
    for k in placed_i:
        v = cell.get(key(sx_[k], sy_[k]))
        if v:
            aq_no2[k] = int(round(v[0] * 10))
    for i, a in enumerate(areas):
        v = cell.get(key(*ax[i]))
        if v:
            a["aq"] = [round(v[0], 1), round(v[1], 1)]
    # map layer: 1 km squares (NO2), only those touching the covered areas
    # each 1 km square as its 4 corners in lat/lon (computed here so the browser needs no projection code)
    xs_, ys_ = air.x.to_numpy(), air.y.to_numpy()
    corners = [to_wgs.transform(xs_ + dx, ys_ + dy) for dx, dy in [(-500, -500), (500, -500), (500, 500), (-500, 500)]]
    aq_cells = [[[[round(corners[c][1][i], 5), round(corners[c][0][i], 5)] for c in range(4)], round(float(v), 1)]
                for i, v in enumerate(air.no2.to_numpy())]
    print(f"Air quality: NO2 at {(aq_no2 >= 0).mean():.0%} of sales")
else:
    aq_cells = []
# broadband (Ofcom, by postcode): % of premises with gigabit-capable broadband
bb_g = np.full(n_s, -1, dtype=int)
if (EXT / "environment" / "broadband_postcode.parquet").exists():
    bb = pd.read_parquet(EXT / "environment" / "broadband_postcode.parquet").set_index("pcds")
    bb_g = sales.postcode.map(bb.gigabit).fillna(-1).round().astype(int).to_numpy()
    lk = lookup[lookup.lsoa21cd.isin(idx)].merge(bb, left_on="pcds", right_index=True)
    for code_, g in lk.groupby("lsoa21cd"):
        areas[idx[code_]]["bb"] = [round(float(g.gigabit.mean())), round(float(g.no_decent.mean()), 1)]
    print(f"Broadband: gigabit for {(bb_g >= 50).sum() / max((bb_g >= 0).sum(), 1):.0%} of sales' postcodes")
# road safety (DfT, last 5 years): injury collisions per area: total, killed or seriously injured, pedestrian, cyclist
road_meta, coll_pts = None, []
if (EXT / "environment" / "collisions.parquet").exists():
    co = pd.read_parquet(EXT / "environment" / "collisions.parquet")
    yrs = (int(co.collision_year.min()), int(co.collision_year.max()))
    for code_, g in co.groupby("lsoa21cd"):
        if code_ in idx:
            areas[idx[code_]]["rd"] = [len(g), int((g.sev <= 2).sum()), int(g.get("ped", pd.Series(0)).sum()), int(g.get("cyc", pd.Series(0)).sum())]
    pop_all = pd.read_parquet(EXT / "population.parquet").population.sum() if (EXT / "population.parquet").exists() else None
    road_meta = {"from": yrs[0], "to": yrs[1], "per1000": round(len(co) / pop_all * 1000, 2) if pop_all else None,
                 "ksi1000": round(int((co.sev <= 2).sum()) / pop_all * 1000, 2) if pop_all else None}
    coll_pts = [[round(r.latitude, 5), round(r.longitude, 5), int(r.sev), int(getattr(r, "ped", 0)), int(getattr(r, "cyc", 0)), int(r.collision_year) % 100]
                for r in co.itertuples() if r.latitude == r.latitude]
    print(f"Road safety: {len(co):,} injury collisions {yrs[0]}-{yrs[1]}")
# conservation areas (home inside one) and listed buildings (a listed building within 12 m of the home)
in_ca = np.full(n_s, -1, dtype=int)
listed = np.full(n_s, -1, dtype=int)
ca_geo, lb_pts, ca_names = [], [], []
if (EXT / "heritage" / "conservation_areas.parquet").exists():
    ca = pd.read_parquet(EXT / "heritage" / "conservation_areas.parquet")
    cg = shapely.from_wkb(ca.wkb.to_numpy())
    tree = shapely.STRtree(cg)
    pts = shapely.points(sx_[placed_i], sy_[placed_i])
    pi, gi = tree.query(pts, predicate="within")
    in_ca[placed_i] = 0
    in_ca[placed_i[pi]] = gi
    ca_names = ca.name.tolist()
    for i, a in enumerate(areas):
        m = (sales_idx_area == i) & (in_ca >= -0)
        pl = (sales_idx_area == i) & (np.array(sale_lat) != 0)
        if pl.any():
            share = float((in_ca[pl] > 0).mean()) if False else float(np.isin(np.where(pl)[0], placed_i[pi]).mean())
            if share > 0:
                a["ca"] = round(share * 100)
    for g in cg:
        polys = []
        for poly in getattr(g.simplify(4), "geoms", [g.simplify(4)]):
            if poly.geom_type != "Polygon":
                continue
            lon, lat = to_wgs.transform(*np.array(poly.exterior.coords).T)
            polys.append([[[round(b, 5), round(a_, 5)] for a_, b in zip(lon, lat)]])
        ca_geo.append(polys)
    # in_ca: -1 not placed, else index+1 of the conservation area (0 = none)
    in_ca[placed_i] = 0
    in_ca[placed_i[pi]] = gi + 1
    print(f"Conservation areas: {len(ca)} areas; {(in_ca > 0).sum() / max(len(placed_i), 1):.1%} of placed sales inside one")
LB_GRADES = ["I", "II*", "II"]
if (EXT / "heritage" / "listed_buildings.parquet").exists():
    lbd = pd.read_parquet(EXT / "heritage" / "listed_buildings.parquet").reset_index(drop=True)
    lx, ly = to_bng.transform(lbd.lon.to_numpy(), lbd.lat.to_numpy())
    ltree = shapely.STRtree(shapely.points(lx, ly))
    pi, li = ltree.query(shapely.points(sx_[placed_i], sy_[placed_i]), predicate="dwithin", distance=12)
    listed[placed_i] = -1
    for p_, l_ in zip(pi, li):
        listed[placed_i[p_]] = l_
    lb_pts = [[round(r.lat, 5), round(r.lon, 5), LB_GRADES.index(r.grade) if r.grade in LB_GRADES else 2, r.name or "", r.reference]
              for r in lbd.itertuples()]
    print(f"Listed buildings: {len(lbd):,}; {(listed >= 0).sum():,} sales within 12 m of one")
(OUT / "layers.js").write_text("window.GM_LAYERS=" + json.dumps({"ca": ca_geo, "caNames": ca_names, "lb": lb_pts,
                                                                 "coll": coll_pts, "aq": aq_cells}, separators=(",", ":")) + ";")
# council tax: band mix per area (VOA, 31 March 2026) and each council's charge per band (2026/27)
tax_meta = None
if (EXT / "counciltax" / "bands_lsoa.parquet").exists():
    bl = pd.read_parquet(EXT / "counciltax" / "bands_lsoa.parquet").set_index("lsoa21cd")
    for a in areas:
        if a["code"] in bl.index:
            a["ct"] = [int(v) for v in bl.loc[a["code"]].values]
    tax_meta = json.loads((EXT / "counciltax" / "band_charges.json").read_text())

POSTCODES = sorted(sales.postcode.unique())      # sale postcodes, for postcode search and filtering
# Every other postcode in the covered areas (no sale since SALES_FROM: new builds, flats not yet resold,
# businesses), so the search can still find it and show its neighbourhood. site/allpc.js, loaded on
# first postcode search: [[area index, "PC1|PC2|..."], ...].
_np = lookup[lookup.lsoa21cd.isin(idx) & ~lookup.pcds.isin(set(POSTCODES))]
_np = _np.assign(a=_np.lsoa21cd.map(idx)).sort_values(["a", "pcds"])
(OUT / "allpc.js").write_text("window.GM_ALLPC=" + json.dumps([[int(a), "|".join(g.pcds)] for a, g in _np.groupby("a")],
                                                                separators=(",", ":")) + ";")
print(f"Postcodes without sales (searchable): {len(_np):,}")
pc_index = {p: i for i, p in enumerate(POSTCODES)}

data = {
    "postcodes": POSTCODES,
    "updated": sales.date.max().strftime("%Y-%m-%d"),
    "first": sales.date.min().strftime("%Y-%m-%d"),
    "areas": areas,
    "ratings": RATINGS,
    "ageBands": AGE_BANDS,
    "noiseBands": NOISE_BANDS,
    "noiseColors": NOISE_COLORS,
    "floodBands": FLOOD_BANDS,
    "floodColors": FLOOD_COLORS,
    "crimeCouncil": crime_council,
    "commuteRail": commute_rail if (EXT / "commute.parquet").exists() else False,
    "censusKeys": CENSUS_KEYS,
    "roadMeta": road_meta,
    "tax": tax_meta,
    "censusAvg": census_avg,
    "heatTypes": ["Mains gas", "Electric storage heaters", "Electric heating", "Heat pump", "Oil boiler", "LPG",
                  "Communal or district heating", "Other"],
    "crimeMeta": crime_meta,
    "sales": {
        "a": [idx[c] for c in sales.lsoa21cd],
        "p": sales.price.tolist(),
        "d": ((sales.date - epoch).dt.days).tolist(),
        "t": [TYPES.index(t) for t in sales.type],
        "n": [1 if n == "Y" else 0 for n in sales.new],
        "l": [1 if t == "L" else 0 for t in sales.tenure],  # 1 = leasehold, 0 = freehold
        "pc": sales.postcode.map(pc_index).tolist(),          # postcode index into "postcodes"
        "f": sales.f.astype(int).tolist(),   # floor area m2 (0 = no EPC match)
        "r": sales.r.astype(int).tolist(),   # habitable rooms
        "e": sales.e.astype(int).tolist(),   # EPC rating index into RATINGS (-1 = none)
        "ec": sales.ec.astype(int).tolist(),  # EPC running costs, £ a year (heating + hot water + lighting) at the prices in year "ey"
        "ey": (sales.ey % 100).astype(int).tolist(),  # year the EPC was assessed (2 digits)
        "ep": sales.ep.astype(int).tolist(),  # potential EPC rating (index into RATINGS)
        "eh": sales.eh.astype(int).tolist(),  # main heating type (index into heatTypes)
        "pv": sales.pv.astype(int).tolist(),  # solar panels on the certificate
        "g": sales.g.astype(int).tolist(),
        "fr": flood_r.tolist(),              # flood risk from rivers and sea, index into FLOOD_BANDS (-1 = none)
        "fs": flood_s.tolist(),              # flood risk from surface water (-1 = none)
        "cl": clay.tolist(),                 # clay shrink-swell (5 km hexagon): 0 not rated, 1 low, 2 moderate, 3 significant, +10 localised significant spots
        "cm": coal.tolist(),
        "aq": aq_no2.tolist(),               # NO2 at the home's 1 km square, x10 µg/m³ (-1 unknown)
        "bb": bb_g.tolist(),                 # % of premises at the postcode with gigabit broadband (-1 unknown)
        "ca": in_ca.tolist(),                # conservation area: index+1 into layers.js caNames (0 none, -1 not placed)
        "lb": listed.tolist(),               # listed building within 12 m: index into layers.js lb (-1 none)                 # coal mining: 2 high risk area, 1 reporting area (low risk), 0 outside, -1 unknown
        "zr": noise_src["zr"].tolist(),      # rail noise band (-1 = unknown)
        "za": noise_src["za"].tolist(),      # aircraft noise band (-1 = outside the airports' contours)
        "z": noise.tolist(),                 # road noise band index into NOISE_BANDS (-1 = unknown)   # construction age band index into AGE_BANDS
    },
}
(OUT / "data.js").write_text("window.GM_DATA=" + json.dumps(data, separators=(",", ":")) + ";")
# ---------------------------------------------------------------- sale history
# Every Land Registry sale since 1995 of the same home (same postcode + flat/house + street), for
# the price history shown when a house is clicked. Includes category B sales (e.g. repossessions,
# buy-to-let to companies), flagged.
pcs = set(sales.postcode)
allp = pd.concat([pd.read_parquet(EXT / "ppd" / f"pp-{y}.parquet") for y in PPD_YEARS], ignore_index=True)
allp = allp[allp.postcode.isin(pcs)].drop_duplicates("id")
old_years = [y for y in PPD_YEARS if y < SALES_FROM]


allp["key"] = home_key(allp)
sale_keys = home_key(sales)
allp = allp[allp.key.isin(set(sale_keys))]  # only homes sold in the analysed period
allp["d"] = allp.date.str[:10].str.replace("-", "").astype(int)  # yyyymmdd
allp = allp.sort_values(["key", "d", "id"], kind="mergesort")
# split the sorted rows into one block per home in a single pass (groupby per home is very slow)
kv = allp.key.to_numpy(dtype=object)
cols = allp[["d", "price", "type", "tenure", "new", "category"]].astype(object).to_numpy()
cuts = np.flatnonzero(kv[1:] != kv[:-1]) + 1
starts = np.r_[0, cuts]
ends = np.r_[cuts, len(kv)]
hist_lists = {kv[s0]: cols[s0:e0] for s0, e0 in zip(starts, ends)}
keys, key_idx = [], {}
hist_of_sale = []
for k in sale_keys:
    h = hist_lists.get(k)
    if h is None or len(h) < 2:      # only this sale on record: nothing extra to show
        hist_of_sale.append(-1)
        continue
    if k not in key_idx:
        key_idx[k] = len(keys)
        keys.append([[int(d), int(pr), t, ten, 1 if nw == "Y" else 0, 1 if cat == "B" else 0]
                     for d, pr, t, ten, nw, cat in h])
    hist_of_sale.append(key_idx[k])
with_hist = sum(1 for h in hist_of_sale if h >= 0)
print(f"Sale history: {with_hist:,} sales ({with_hist / len(sales):.0%}) have earlier or later sales of the same home"
      f" (records back to {min(old_years) if old_years else SALES_FROM})")
# Price growth per area from repeat sales: each sale since SALES_FROM of a home with an earlier
# standard sale at least 4 years before gives an annual growth rate (CAGR); the area's median and
# count are kept. Mix-free (same home both times), but improvements between sales are included.
growth = {}
for i, k in enumerate(sale_keys):
    h = hist_lists.get(k)
    if h is None or len(h) < 2:
        continue
    d1, p1 = int(sales.date.iat[i].strftime("%Y%m%d")), int(sales.price.iat[i])
    prev = [r for r in h if int(r[0]) <= d1 - 40000 and r[5] != "B"]  # >= 4 years earlier, category A
    if not prev:
        continue
    d0, p0 = int(prev[-1][0]), int(prev[-1][1])
    yrs = (d1 - d0) / 10000
    if p0 > 0 and 4 <= yrs <= 30:
        growth.setdefault(idx[sales.lsoa21cd.iat[i]], []).append((p1 / p0) ** (1 / yrs) - 1)
all_g = [g for v in growth.values() for g in v]
for j, v in growth.items():
    if len(v) >= 5:
        areas[j]["gr"] = [round(float(np.median(v)) * 100, 1), len(v)]
growth_meta = {"median": round(float(np.median(all_g)) * 100, 1), "n": len(all_g)} if all_g else None
print(f"Price growth: {len(all_g):,} repeat sales; median {growth_meta['median'] if growth_meta else '-'}% a year; "
      f"{sum('gr' in a for a in areas):,} areas with 5+")
data["growthMeta"] = growth_meta  # data.js is written above; write it again now that areas carry growth
(OUT / "data.js").write_text("window.GM_DATA=" + json.dumps(data, separators=(",", ":")) + ";")
(OUT / "history.js").write_text("window.GM_HIST=" + json.dumps({"homes": keys, "sale": hist_of_sale}, separators=(",", ":")) + ";")

# ---------------------------------------------------------------- price per m2 over time
# Mean £/m² per area, year and property type for every standard sale since 1995 with an EPC floor
# area. Stored as sums and counts so any set of areas and types combines exactly in the browser.
# Implausible values (under £300 or over £20,000 per m², floor areas under 15 m²) are left out.
if em_all is not None:
    t = pd.concat([pd.read_parquet(EXT / "ppd" / f"pp-{y}.parquet", columns=["id", "price", "date", "postcode", "type", "category"])
                   for y in PPD_YEARS], ignore_index=True)
    t = t[t.category == "A"].merge(lookup[["pcds", "lsoa21cd"]], left_on="postcode", right_on="pcds")
    t = t[t.lsoa21cd.isin(idx)].merge(em_all[["id", "floor_m2"]], on="id")
    t["ppm"] = t.price.astype(float) / t.floor_m2
    t = t[(t.floor_m2 >= 15) & t.ppm.between(300, 20000)]
    t["y"] = t.date.str[:4].astype(int)
    years = list(range(min(PPD_YEARS), max(PPD_YEARS) + 1))
    nA, nY, nT = len(areas), len(years), len(TYPES)
    flat = (t.lsoa21cd.map(idx).to_numpy() * nY + (t.y.to_numpy() - years[0])) * nT + t.type.map(TYPES.index).to_numpy()
    sums = np.bincount(flat, weights=t.ppm.to_numpy(), minlength=nA * nY * nT)
    cnts = np.bincount(flat, minlength=nA * nY * nT)
    (OUT / "trends.js").write_text("window.GM_TREND=" + json.dumps(
        {"years": years, "types": TYPES, "sum": [int(round(v)) for v in sums], "n": cnts.tolist()}, separators=(",", ":")) + ";")
    print(f"Price per m² trend: {len(t):,} sales {years[0]}-{years[-1]} "
          f"(site/trends.js {(OUT / 'trends.js').stat().st_size / 1e6:.1f} MB)")

(OUT / "addresses.js").write_text(
    "window.GM_ADDR=" + json.dumps([address(r) for r in sales.itertuples()], separators=(",", ":")) + ";\n"
    # house coordinates x 1e5 (0 = unknown), for Street View links
    + "window.GM_LL=" + json.dumps({"lat": sale_lat, "lon": sale_lon}, separators=(",", ":")) + ";")

for f in geo["features"]:
    f["properties"] = {"code": f["properties"]["LSOA21CD"]}
(OUT / "boundaries.js").write_text("window.GM_GEO=" + json.dumps(geo, separators=(",", ":")) + ";")

print(f"Sales written: {len(sales):,}  ({data['first']} to {data['updated']})")
for p in ("data.js", "addresses.js", "boundaries.js"):
    print(f"  site/{p}: {(OUT / p).stat().st_size / 1e6:.1f} MB")
