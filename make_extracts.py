"""Turn the raw downloads (data/raw, several GB) into small extracts (data/extracts, ~150 MB).

Each step reads one raw source, keeps only the covered area and the columns the site uses, and
writes Parquet (or copies small files). A step is skipped, keeping the existing extract, when its
raw input isn't on this computer, so an update only needs the new raw files.

  .venv/bin/python make_extracts.py                     # every step whose raw data is present
  .venv/bin/python make_extracts.py ppd --years 2026    # just refresh one Land Registry year
  .venv/bin/python make_extracts.py epc uprn            # re-match EPCs, refresh coordinates

Licence note: EPC address and postcode fields are NOT open data (Ordnance Survey / Royal Mail
terms). They are used here only to match certificates to sales; the extract keeps the matched
facts (floor area, rooms, rating, build period, UPRN), keyed by Land Registry transaction ID.
"""
import argparse
import io
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd
from pyproj import Transformer

sys.path.insert(0, str(Path(__file__).parent))
from pipeline_common import EXT, LADS, PPD_COLS, RATINGS, RAW, SALES_FROM, SCHOOL_PAD, age_band, norm  # noqa: E402

NUM = re.compile(r"\b\d+[A-Z]?\b")
to_bng = Transformer.from_crs(4326, 27700, always_xy=True)


def write(df, name):
    path = EXT / name
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path, compression="zstd", index=False)
    print(f"  {name}: {len(df):,} rows, {path.stat().st_size / 1e6:.1f} MB")


def covered_postcodes():
    return set(pd.read_parquet(EXT / "postcodes.parquet", columns=["pcds"]).pcds)


def area_bbox():
    """British National Grid box around the covered areas, padded for schools and stops."""
    geo = json.loads((EXT / "lsoa_2021.geojson").read_text())
    xs, ys = [], []
    for f in geo["features"]:
        g = f["geometry"]
        for poly in ([g["coordinates"]] if g["type"] == "Polygon" else g["coordinates"]):
            x, y = to_bng.transform(*np.array(poly[0]).T)
            xs.append(x)
            ys.append(y)
    xs, ys = np.concatenate(xs), np.concatenate(ys)
    return xs.min() - SCHOOL_PAD, xs.max() + SCHOOL_PAD, ys.min() - SCHOOL_PAD, ys.max() + SCHOOL_PAD


# ---------------------------------------------------------------- steps
def step_lookup():
    """ONS postcode -> LSOA/MSOA/LAD lookup, covered councils only."""
    zf = next((RAW / "ons").glob("pcd_lsoa_*.zip"), None)
    if not zf:
        return False
    lk = pd.read_csv(zf, usecols=["pcds", "lsoa21cd", "msoa21cd", "ladcd"], dtype=str, encoding="latin-1")
    write(lk[lk.ladcd.isin(LADS)], "postcodes.parquet")
    return True


def step_geo():
    """Small files copied as they are: LSOA boundaries and neighbourhood names."""
    done = False
    for src, dst in [(RAW / "boundaries" / "lsoa_2021.geojson", EXT / "lsoa_2021.geojson"),
                     (RAW / "names" / "msoa_names.csv", EXT / "msoa_names.csv")]:
        if src.exists():
            EXT.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            print(f"  {dst.name}: copied")
            done = True
    return done


def step_iod():
    """IoD 2025 domains, covered councils only."""
    f = next((RAW / "iod2025").glob("File_2_*.xlsx"), None)
    if not f:
        return False
    iod = pd.read_excel(f, sheet_name="IoD2025 Domains")
    iod = iod[iod["Local Authority District code (2024)"].isin(LADS)]
    write(iod, "iod2025_domains.parquet")
    return True


def step_ppd(years=None):
    """Land Registry Price Paid Data: one Parquet file per year, covered postcodes only.
    One file per year means an update only rewrites the years that changed."""
    files = {int(p.stem[3:]): p for p in (RAW / "land_registry").glob("pp-*.csv") if p.stem[3:].isdigit()}
    if years:
        files = {y: p for y, p in files.items() if y in years}
    if not files:
        return False
    pcs = covered_postcodes()
    for y, p in sorted(files.items()):
        parts = [c[c.postcode.isin(pcs)] for c in
                 pd.read_csv(p, header=None, names=PPD_COLS, dtype=str, chunksize=1_000_000)]
        write(pd.concat(parts, ignore_index=True), f"ppd/pp-{y}.parquet")
    return True


def analysed_sales(since=SALES_FROM):
    """Standard (category A) sales from the extracts, from year `since` (default: the analysed period)."""
    years = sorted(int(p.stem[3:]) for p in (EXT / "ppd").glob("pp-*.parquet"))
    df = pd.concat([pd.read_parquet(EXT / "ppd" / f"pp-{y}.parquet") for y in years if y >= since])
    return df[df.category == "A"]


HEAT_TYPES = ["Mains gas", "Electric storage heaters", "Electric heating", "Heat pump", "Oil boiler", "LPG",
              "Communal or district heating", "Other"]


def heat_type(desc, fuel):
    """EPC main heating, grouped: index into HEAT_TYPES. The description decides; the fuel only
    fills gaps (its text says "(not community)" for ordinary homes, so match "(community)" exactly)."""
    d, f = desc.lower(), fuel.lower()
    if "heat pump" in d:
        return 3
    if "community scheme" in d or ("(community)" in f and "not community" not in f):
        return 6
    if "storage heater" in d:
        return 1
    if "mains gas" in d or (("boiler" in d or "warm air" in d) and "gas" in f and "lpg" not in f and "bottled" not in f):
        return 0
    if "oil" in d or f.startswith("oil"):
        return 4
    if "lpg" in d or "lpg" in f or "bottled" in f:
        return 5
    if "electric" in d or "electric" in f:
        return 2
    return 7


def step_epc():
    """Match every standard sale since 1995 to its EPC and keep only the matched facts.

    A sale matches a certificate with the same postcode whose address has the same house/flat
    numbers (or, for a named house, contains the name). Of several matches, the latest lodged on
    or before the sale wins, else the first after (EPCs start in 2008, so older sales take the
    home's first certificate: floor area rarely changes). Input: data/raw/epc/epc_covered.* (from
    extract_epc.py); EPC addresses stay in data/raw and are never written to the extracts."""
    src = next((p for p in [RAW / "epc" / "epc_covered.parquet", RAW / "epc" / "epc_covered.csv"] if p.exists()), None)
    if not src:
        return False
    sales = analysed_sales(since=0)
    epc = pd.read_parquet(src) if src.suffix == ".parquet" else pd.read_csv(src, dtype=str)
    epc = epc[epc.postcode.isin(set(sales.postcode))].copy()
    epc["full"] = (epc.address1.fillna("") + " " + epc.address2.fillna("") + " " + epc.address3.fillna("")).map(norm)
    epc["nums"] = epc.full.map(lambda t: frozenset(NUM.findall(t)))
    epc["area"] = pd.to_numeric(epc.total_floor_area, errors="coerce")
    epc["rooms"] = pd.to_numeric(epc.number_habitable_rooms, errors="coerce")
    # running costs on the certificate (heating + hot water + lighting, £ a year at the prices when
    # it was assessed), heating type, fabric efficiency (0 very poor .. 4 very good) and solar panels
    if "heating_cost_current" in epc:
        epc["cost"] = sum(pd.to_numeric(epc[c], errors="coerce").fillna(0)
                          for c in ["heating_cost_current", "hot_water_cost_current", "lighting_cost_current"])
        epc["heat"] = [heat_type(d, f) for d, f in zip(epc.mainheat_description.fillna(""), epc.main_fuel.fillna(""))]
        EFF = {"Very Poor": 0, "Poor": 1, "Average": 2, "Good": 3, "Very Good": 4}
        for c in ["walls_energy_eff", "roof_energy_eff", "windows_energy_eff"]:
            epc[c[:-11]] = epc[c].map(EFF).fillna(-1).astype(int)
        epc["pv"] = (pd.to_numeric(epc.photo_supply, errors="coerce").fillna(0) > 0).astype(int)
    else:
        epc["cost"], epc["heat"], epc["walls"], epc["roof"], epc["windows"], epc["pv"] = 0, -1, -1, -1, -1, 0
        epc["potential_energy_rating"] = ""
    # stable, fully specified order so ties (same lodgement date) always resolve the same way
    epc = epc.sort_values(["lodgement_date", "full", "uprn", "total_floor_area"], kind="mergesort", na_position="first")
    by_pc = {pc: g[["full", "nums", "lodgement_date", "area", "rooms", "current_energy_rating",
                    "construction_age_band", "uprn", "cost", "potential_energy_rating", "heat", "walls", "roof",
                    "windows", "pv"]].to_numpy() for pc, g in epc.groupby("postcode")}
    rows = []
    for r in sales.itertuples():
        cands = by_pc.get(r.postcode)
        if cands is None:
            continue
        label = norm(f"{r.saon if isinstance(r.saon, str) else ''} {r.paon if isinstance(r.paon, str) else ''}")
        nums = frozenset(NUM.findall(label))
        sale_day = r.date[:10]
        best = None
        for c in cands:
            ok = c[1] == nums if nums else (label and label in c[0] and not c[1])
            if not ok or not (c[3] > 0):
                continue
            if c[2] <= sale_day or best is None or best[2] > sale_day:
                best = c  # sorted by date: keeps the latest before the sale, else the first after
                if c[2] > sale_day:
                    break
        if best is not None:
            rows.append((r.id, int(r.date[:4]), int(round(best[3])), int(best[4]) if best[4] == best[4] else 0,
                         RATINGS.index(best[5]) if best[5] in RATINGS else -1, age_band(best[6]),
                         str(best[7]).split(".")[0] if isinstance(best[7], str) else "",
                         int(best[8]) if best[8] == best[8] else 0, int(best[2][:4]) if isinstance(best[2], str) else 0,
                         RATINGS.index(best[9]) if best[9] in RATINGS else -1, int(best[10]), int(best[11]), int(best[12]),
                         int(best[13]), int(best[14])))
    out = pd.DataFrame(rows, columns=["id", "year", "floor_m2", "rooms", "rating", "age_band", "uprn",
                                      "cost", "cost_year", "potential", "heat", "walls", "roof", "windows", "pv"])
    print(f"  EPC matched: {len(out) / len(sales):.0%} of {len(sales):,} sales")
    # one file per sale year: an update rewrites only the years whose matches changed
    old = EXT / "epc_matches.parquet"
    if old.exists():
        old.unlink()
    (EXT / "epc_matches").mkdir(exist_ok=True)
    for y, g in out.groupby("year"):
        g.drop(columns="year").to_parquet(EXT / "epc_matches" / f"{y}.parquet", compression="zstd", index=False)
    print(f"  epc_matches/: {out.year.nunique()} yearly files, "
          f"{sum(f.stat().st_size for f in (EXT / 'epc_matches').glob('*.parquet')) / 1e6:.1f} MB")
    return True


def read_epc_matches(columns=None):
    return pd.concat([pd.read_parquet(f, columns=columns) for f in sorted((EXT / "epc_matches").glob("*.parquet"))],
                     ignore_index=True)


def step_uprn():
    """Coordinates (OS Open UPRN) for the UPRNs of matched sales; new UPRNs are added to the extract."""
    zf = next((RAW / "uprn").glob("osopenuprn*.zip"), None)
    if not zf or not (EXT / "epc_matches").exists():
        return False
    m = read_epc_matches(columns=["id", "uprn"])
    m = m[m.id.isin(set(analysed_sales().id))]  # coordinates are only used for the analysed sales
    need = set(m.uprn) - {""}
    old = pd.read_parquet(EXT / "uprn_coords.parquet") if (EXT / "uprn_coords.parquet").exists() else None
    if old is not None and need <= set(old.UPRN):
        print("  uprn_coords.parquet: already complete")
        return True
    with zipfile.ZipFile(zf) as z:
        name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
        with z.open(name) as fh:
            parts = [c[c.UPRN.isin(need)] for c in pd.read_csv(
                fh, usecols=["UPRN", "LATITUDE", "LONGITUDE"], dtype={"UPRN": str}, chunksize=2_000_000,
                encoding="utf-8-sig")]
    write(pd.concat(parts, ignore_index=True), "uprn_coords.parquet")
    return True


def step_schools():
    """Schools register (GIAS) near the covered areas, plus their Ofsted records."""
    g = next((RAW / "schools").glob("gias_*.csv"), None)
    if not g:
        return False
    x0, x1, y0, y1 = area_bbox()
    gias = pd.read_csv(g, encoding="latin-1", dtype=str,
                       usecols=["URN", "EstablishmentName", "EstablishmentStatus (name)", "EstablishmentTypeGroup (name)",
                                "Easting", "Northing", "NumberOfPupils", "TypeOfEstablishment (name)", "Gender (name)",
                                "ReligiousCharacter (name)", "StatutoryLowAge", "StatutoryHighAge", "SchoolWebsite",
                                "InspectorateName (name)", "LA (name)", "LA (code)", "EstablishmentNumber",
                                "SchoolCapacity", "Street", "Locality", "Town", "Postcode", "TelephoneNum",
                                "HeadTitle (name)", "HeadFirstName", "HeadLastName", "HeadPreferredJobTitle",
                                "AdmissionsPolicy (name)", "NurseryProvision (name)", "OfficialSixthForm (name)",
                                "Trusts (name)"])
    gias = gias[(gias["EstablishmentStatus (name)"] == "Open") & gias.Easting.notna()]
    e, n = gias.Easting.astype(float), gias.Northing.astype(float)
    gias = gias[e.between(x0, x1) & n.between(y0, y1)]
    write(gias, "schools/gias.parquet")
    urns = set(gias.URN)
    for pattern, name in [("ofsted_state_*.csv", "ofsted_state"), ("ofsted_independent_*.csv", "ofsted_independent")]:
        f = next((RAW / "schools").glob(pattern), None)
        if f:
            o = pd.read_csv(f, encoding="utf-8-sig", dtype=str)
            write(o[o.URN.isin(urns)], f"schools/{name}.parquet")
    return True


COMMUTE_DATE = "20261217"   # a normal weekday inside both timetables (bus/tram GTFS and the rail file), no bank holiday or school break
COMMUTE_ARRIVE = 9 * 3600  # arrive in Manchester city centre by 09:00
CITY_CENTRE = [(53.4781, -2.2441), (53.4809, -2.2370), (53.4836, -2.2443)]  # St Peter's Sq, Piccadilly Gdns, Market St / Exchange Sq
WALK = 4.8 / 3.6 / 1.25    # metres per second, straight line (4.8 km/h along streets ~25% longer than the crow flies)


def read_darwin(path, date, stations):
    """Passenger trains on `date` (YYYYMMDD) from a Darwin timetable file (Rail Data Marketplace, "Darwin
    Timetable Files", *_v8.xml.gz): one row per public call at a station in `stations` (TIPLOC -> stop
    index), with arrival and departure in seconds after midnight. Operational stops, passing points,
    cancelled calls and non-passenger trains are skipped."""
    import gzip
    import xml.etree.ElementTree as ET
    day = f"{date[:4]}-{date[4:6]}-{date[6:]}"
    tsec = lambda t: int(t[:2]) * 3600 + int(t[3:5]) * 60 + (int(t[6:8]) if len(t) > 5 else 0)
    rows, n = [], 0
    with gzip.open(path) as fh:
        for ev, el in ET.iterparse(fh):
            if not el.tag.endswith("}Journey"):
                continue
            if el.get("ssd") == day and el.get("isPassengerSvc") != "false" and el.get("can") != "true":
                n += 1
                prev, offset, seq = None, 0, 0
                for loc in el:
                    kind = loc.tag.split("}")[1]
                    if kind not in ("OR", "IP", "DT") or loc.get("can") == "true":
                        continue
                    pta, ptd = loc.get("pta"), loc.get("ptd")
                    if not (pta or ptd):
                        continue
                    a, d = tsec(pta or ptd), tsec(ptd or pta)
                    if prev is not None and a + offset < prev - 6 * 3600:
                        offset += 24 * 3600  # past midnight
                    a, d = a + offset, d + offset
                    prev = d
                    seq += 1
                    s_ = stations.get(loc.get("tpl"))
                    if s_ is not None:
                        rows.append((el.get("rid"), seq, s_, a, d))
            el.clear()
    print(f"  rail: {n:,} passenger trains on {day}, {len(rows):,} calls at stations in the area")
    return pd.DataFrame(rows, columns=["trip_id", "seq", "s", "arr", "dep"])


def step_commute():
    """Time to Manchester city centre by public transport (bus, Metrolink and train), and how often
    buses and trams run nearby, for each neighbourhood (LSOA). Buses and Metrolink: the Bus Open Data
    Service North West timetable (GTFS). Trains: the Rail Delivery Group's Darwin timetable file
    (data/raw/rail/*_v8.xml.gz, from the Rail Data Marketplace; needs a free account), when present.

    Commute: on COMMUTE_DATE, the latest time you can leave the neighbourhood's centre and still reach
    St Peter's Square, Piccadilly Gardens or Exchange Square by a given time, walking the last part from any
    stop or station within 1 km (reverse connection scan; walking at 4.8 km/h up to 1 km to a bus or tram stop or
    2 km to a station, and 400 m between stops; 1 minute to change between buses or trams, 3 at a station). Minutes =
    the arrival time minus that, taking the quickest of arrivals by 08:00, 08:10 ... 09:00, so it is the
    door-to-door journey time including walking and changes, not waiting at either end.
    Frequency: buses and trams leaving stops within 400 m of the centre between 07:00 and 09:00, per hour."""
    bods = RAW / "gtfs" / "bods_north_west.zip"
    if not bods.exists():
        return False
    to_bng = Transformer.from_crs(4326, 27700, always_xy=True)
    geo = json.loads((EXT / "lsoa_2021.geojson").read_text())
    codes, cx, cy = [], [], []
    for f in geo["features"]:
        g = f["geometry"]
        poly = max(([g["coordinates"]] if g["type"] == "Polygon" else g["coordinates"]), key=lambda p: len(p[0]))
        x, y = to_bng.transform(*np.array(poly[0]).T)
        a = x[:-1] * y[1:] - x[1:] * y[:-1]
        codes.append(f["properties"]["LSOA21CD"])
        cx.append(((x[:-1] + x[1:]) * a).sum() / (3 * a.sum()))
        cy.append(((y[:-1] + y[1:]) * a).sum() / (3 * a.sum()))
    cx, cy = np.array(cx), np.array(cy)
    pad = 25_000
    box = (cx.min() - pad, cx.max() + pad, cy.min() - pad, cy.max() + pad)

    def hms(t):
        h, m, sec = t.str.split(":", expand=True).astype(int).values.T
        return h * 3600 + m * 60 + sec

    with zipfile.ZipFile(bods) as z:
        stops = pd.read_csv(z.open("stops.txt"), dtype={"stop_id": str}, usecols=["stop_id", "stop_lat", "stop_lon"])
        sx, sy = to_bng.transform(stops.stop_lon.values, stops.stop_lat.values)
        stops["x"], stops["y"] = sx, sy
        stops = stops[(stops.x > box[0]) & (stops.x < box[1]) & (stops.y > box[2]) & (stops.y < box[3])].reset_index(drop=True)
        sidx = {s: i for i, s in enumerate(stops.stop_id)}
        # services running on the day
        cal = pd.read_csv(z.open("calendar.txt"), dtype=str)
        dow = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"][
            pd.Timestamp(COMMUTE_DATE).dayofweek]
        on = set(cal.service_id[(cal[dow] == "1") & (cal.start_date <= COMMUTE_DATE) & (cal.end_date >= COMMUTE_DATE)])
        cd = pd.read_csv(z.open("calendar_dates.txt"), dtype=str)
        cd = cd[cd.date == COMMUTE_DATE]
        on |= set(cd.service_id[cd.exception_type == "1"])
        on -= set(cd.service_id[cd.exception_type == "2"])
        routes = pd.read_csv(z.open("routes.txt"), dtype=str, usecols=["route_id", "route_type"])
        trips = pd.read_csv(z.open("trips.txt"), dtype=str, usecols=["route_id", "service_id", "trip_id"])
        trips = trips[trips.service_id.isin(on)].merge(routes, on="route_id")
        trips = trips[trips.route_type.isin(["0", "3"])]  # tram and bus (not coaches or ferries)
        tmode = dict(zip(trips.trip_id, trips.route_type))
        parts = []
        for c in pd.read_csv(z.open("stop_times.txt"), dtype=str, chunksize=4_000_000,
                             usecols=["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"]):
            c = c[c.trip_id.isin(tmode.keys()) & c.stop_id.isin(sidx.keys())]
            parts.append(c)
    # rail stations (NaPTAN "9100" + TIPLOC) as extra stops after the bus/tram ones
    rail_files = sorted((RAW / "rail").glob("*_v8.xml.gz")) if (RAW / "rail").exists() else []
    n_bus = len(stops)
    rail = None
    if rail_files:
        nap = pd.read_parquet(EXT / "naptan.parquet")
        rs = nap[(nap.StopType == "RLY") & nap.ATCOCode.str.startswith("9100")].drop_duplicates("ATCOCode")
        rx, ry = rs.Easting.astype(float).to_numpy(), rs.Northing.astype(float).to_numpy()
        rs = rs.assign(x=rx, y=ry)
        rs = rs[(rs.x > box[0]) & (rs.x < box[1]) & (rs.y > box[2]) & (rs.y < box[3])]
        stations = {code[4:]: n_bus + k for k, code in enumerate(rs.ATCOCode)}
        stops = pd.concat([stops, pd.DataFrame({"stop_id": "RAIL:" + rs.ATCOCode.str[4:], "stop_lat": rs.Latitude.astype(float),
                                                "stop_lon": rs.Longitude.astype(float), "x": rs.x, "y": rs.y})], ignore_index=True)
        rail = read_darwin(rail_files[-1], COMMUTE_DATE, stations)
    is_rail_stop = np.arange(len(stops)) >= n_bus
    st = pd.concat(parts)
    st["arr"], st["dep"] = hms(st.arrival_time), hms(st.departure_time)
    st = st[(st.dep >= 5 * 3600) & (st.arr <= COMMUTE_ARRIVE + 600)]
    st["s"] = st.stop_id.map(sidx)
    st["seq"] = st.stop_sequence.astype(int)
    st = st.sort_values(["trip_id", "seq"])
    # connections: consecutive stops of the same trip
    same = st.trip_id.values[1:] == st.trip_id.values[:-1]
    con = pd.DataFrame({"trip": st.trip_id.values[:-1][same], "a": st.s.values[:-1][same], "b": st.s.values[1:][same],
                        "td": st.dep.values[:-1][same], "ta": st.arr.values[1:][same], "rail": False})
    if rail is not None and len(rail):
        r = rail[(rail.dep >= 5 * 3600) & (rail.arr <= COMMUTE_ARRIVE + 600)].sort_values(["trip_id", "seq"])
        same_r = r.trip_id.values[1:] == r.trip_id.values[:-1]
        con = pd.concat([con, pd.DataFrame({"trip": "R" + r.trip_id.values[:-1][same_r], "a": r.s.values[:-1][same_r],
                                            "b": r.s.values[1:][same_r], "td": r.dep.values[:-1][same_r],
                                            "ta": r.arr.values[1:][same_r], "rail": True})], ignore_index=True)
    con = con[con.ta <= COMMUTE_ARRIVE].sort_values("td", ascending=False)
    trip_id = {t: i for i, t in enumerate(con.trip.unique())}
    ctrip = con.trip.map(trip_id).values
    ca, cb, ctd, cta, crail = con.a.values, con.b.values, con.td.values, con.ta.values, con.rail.values
    print(f"  {len(con):,} connections before 09:00 on {COMMUTE_DATE} ({int(crail.sum()):,} by train), {len(stops):,} stops")

    # footpaths between stops within 400 m (grid hashing)
    X, Y = stops.x.values, stops.y.values
    cell = {}
    for i, (x, y) in enumerate(zip((X // 400).astype(int), (Y // 400).astype(int))):
        cell.setdefault((x, y), []).append(i)
    nbr = [[] for _ in range(len(stops))]
    for (gx, gy), ids in cell.items():
        cand = [j for dx in (-1, 0, 1) for dy in (-1, 0, 1) for j in cell.get((gx + dx, gy + dy), [])]
        cand = np.array(cand)
        for i in ids:
            d = np.hypot(X[cand] - X[i], Y[cand] - Y[i])
            m = (d <= 400) & (cand != i)
            nbr[i] = list(zip(cand[m].tolist(), (d[m] / WALK).astype(int).tolist()))

    # reverse connection scan: L[s] = latest time you can be at stop s and still arrive by `deadline`.
    # Run for arrivals by 08:00, 08:10 ... 09:00; an area's journey time is the shortest of
    # (deadline - latest departure), so waiting at the destination for 9:00 doesn't count.
    NEG = -10 ** 9
    change = np.where(is_rail_stop, 180, 60)  # minutes to change: 1 at a bus/tram stop, 3 at a station
    centre_d = [np.hypot(X - tx, Y - ty) for tx, ty in (to_bng.transform(lon, lat) for lat, lon in CITY_CENTRE)]

    def scan(deadline):
        L = np.full(len(stops), NEG, dtype=np.int64)
        for d in centre_d:
            for i in np.where(d <= 1000)[0]:  # walk the rest from any stop or station within 1 km
                L[i] = max(L[i], deadline - int(d[i] / WALK))
        for i in np.where(L > NEG)[0]:
            for j, w in nbr[i]:
                L[j] = max(L[j], L[i] - w)
        final = L.copy()  # stops from which you simply walk to the centre (no change buffer there)
        via = np.zeros(len(stops), dtype=bool)  # the route from this stop uses a train
        reach = np.zeros(len(trip_id), dtype=bool)
        trip_rail = np.zeros(len(trip_id), dtype=bool)
        for k in range(len(con)):
            if cta[k] > deadline:
                continue
            t, b = ctrip[k], cb[k]
            if not reach[t] and cta[k] <= L[b] - (0 if L[b] == final[b] else change[b]):
                reach[t] = True
                trip_rail[t] = crail[k] or via[b]
            if reach[t]:
                a, td = ca[k], ctd[k]
                if td > L[a]:
                    L[a] = td
                    via[a] = trip_rail[t]
                    for j, w in nbr[a]:
                        if td - w > L[j]:
                            L[j] = td - w
                            via[j] = trip_rail[t]
        return L, via

    runs = [(dl,) + scan(dl) for dl in range(8 * 3600, COMMUTE_ARRIVE + 1, 600)]

    # each neighbourhood: walk up to 1 km to a stop
    stops_xy = np.column_stack([X, Y])
    best = np.full(len(codes), np.nan)
    by_train = np.zeros(len(codes), dtype=bool)
    freq = np.zeros(len(codes))
    nearby = st[(st.dep >= 7 * 3600) & (st.dep < 9 * 3600)].groupby("s").trip_id.nunique()
    dep_count = np.zeros(n_bus)
    dep_count[nearby.index.values] = nearby.values
    for k, (x, y) in enumerate(zip(cx, cy)):
        d = np.hypot(X - x, Y - y)
        m = (d <= 1000) | (is_rail_stop & (d <= 2000))  # walk up to 1 km to a bus/tram stop, 2 km to a station
        if m.any():
            idx_m = np.where(m)[0]
            for dl, L, via in runs:
                v = L[idx_m] - d[idx_m] / WALK
                if v.max() > NEG / 2 and not (dl - v.max()) / 60 >= best[k]:
                    best[k] = (dl - v.max()) / 60
                    by_train[k] = via[idx_m[v.argmax()]]
        for lat, lon in CITY_CENTRE:  # in the city centre itself: walking may be quickest
            tx, ty = to_bng.transform(lon, lat)
            walk = np.hypot(x - tx, y - ty) / WALK / 60
            if walk <= 30 and not walk >= best[k]:
                best[k], by_train[k] = walk, False
        freq[k] = dep_count[d[:n_bus] <= 400].sum() / 2
    out = pd.DataFrame({"lsoa21cd": codes, "commute_min": pd.Series(np.round(best)).astype("Int64"),
                        "by_train": by_train, "pt_per_hour": np.round(freq).astype(int),
                        "with_rail": rail is not None})
    write(out, "commute.parquet")
    print(f"  median {out.commute_min.median():.0f} min to the city centre; fastest route uses a train for "
          f"{by_train.mean():.0%} of areas; {out.commute_min.isna().sum()} areas with no route arriving by 09:00")
    return True


# crime headings kept from the ONS tables (rates per 1,000 people; residential burglary per 1,000 households)
CRIME_ONS = {"total": "Total recorded crime", "violence": "Violence against the person", "sexual": "Sexual offences",
             "robbery": "Robbery", "burglary": "Residential burglary (per 1,000 household)", "vehicle": "Vehicle offences",
             "theft": "Theft offences", "damage": "Criminal damage and arson", "drugs": "Drug offences",
             "publicorder": "Public order offences"}


def step_crime():
    """Crime. Two sources, because Greater Manchester Police has not published street-level crime to
    police.uk since 2019:
      police.uk bulk archive (36 months, all forces; download_data.sh): Cheshire Constabulary's
        street-level crimes and anti-social behaviour, counted per neighbourhood (LSOA), month and type.
      ONS Crime in England and Wales, police force area tables (Table C4): recorded crime per 1,000
        people by council (Community Safety Partnership) and type for the latest year, plus England.
    Census 2021 population per LSOA (Nomis TS001) is kept for neighbourhood rates."""
    d = RAW / "crime"
    zips = sorted(d.glob("police_*.zip"))
    xls = sorted(d.glob("pfa_tables_*.xlsx"))
    if not zips or not xls:
        return False
    import openpyxl
    lsoas = set(pd.read_parquet(EXT / "postcodes.parquet", columns=["lsoa21cd"]).lsoa21cd)
    parts = []
    with zipfile.ZipFile(zips[-1]) as z:
        for n in sorted(n for n in z.namelist() if n.endswith("-cheshire-street.csv")):
            c = pd.read_csv(z.open(n), usecols=["Month", "LSOA code", "Crime type"], dtype=str)
            c = c[c["LSOA code"].isin(lsoas)]
            parts.append(c.groupby(["LSOA code", "Month", "Crime type"]).size().rename("n").reset_index())
    pc = pd.concat(parts).rename(columns={"LSOA code": "lsoa21cd", "Month": "month", "Crime type": "type"})
    write(pc, "crime/police_uk_lsoa_month.parquet")
    print(f"  police.uk: {pc.n.sum():,} Cheshire crimes and ASB, {pc.month.min()} to {pc.month.max()}, {pc.lsoa21cd.nunique():,} areas")

    wb = openpyxl.load_workbook(xls[-1], read_only=True)
    rows = list(wb["Table C4"].iter_rows(values_only=True))
    head = next(i for i, r in enumerate(rows) if r and r[0] == "Police Force Area code")
    cols = [str(x).replace("\n", " ") for x in rows[head]]
    pick = {k: next(i for i, c in enumerate(cols) if c.startswith(v)) for k, v in CRIME_ONS.items()}
    lad_i = cols.index("Local Authority code")
    rates = {}
    for r in rows[head + 1:]:
        if r and r[lad_i] in LADS:
            rates[r[lad_i]] = {k: round(float(r[i]), 1) for k, i in pick.items()}
    rows3 = list(wb["Table P3"].iter_rows(values_only=True))
    h3 = next(i for i, r in enumerate(rows3) if r and r[0] == "Area Code")
    c3 = [str(x).replace("\n", " ") for x in rows3[h3]]
    eng = next(r for r in rows3[h3 + 1:] if r and r[0] == "E92000001")
    p3 = {**CRIME_ONS, "burglary": "Residential burglary (households)"}  # same measures, worded differently in P3
    rates["england"] = {k: round(float(eng[next(i for i, c in enumerate(c3) if c.startswith(v))]), 1) for k, v in p3.items()}
    period = next((str(r[0]) for r in rows[:head] if r and r[0] and "year ending" in str(r[0]).lower()), "")
    m = re.search(r"year ending \w+ \d{4}", str(rows[0][0]) + " " + period, re.I)
    rates["_period"] = m.group(0) if m else xls[-1].stem
    (EXT / "crime" / "council_rates.json").write_text(json.dumps(rates, indent=1))
    print(f"  ONS council rates ({rates['_period']}): {len(rates) - 2} councils; England total {rates['england']['total']} per 1,000")

    pop = sorted((RAW / "census2021").glob("ts001.zip"))
    if pop:
        with zipfile.ZipFile(pop[0]) as z:
            t = pd.read_csv(z.open("census2021-ts001-lsoa.csv"))
        code = next(c for c in t.columns if "code" in c.lower())
        tot = next(c for c in t.columns if "total" in c.lower())
        t = t[t[code].isin(lsoas)][[code, tot]].set_axis(["lsoa21cd", "population"], axis=1)
        write(t, "population.parquet")
    return True


def step_admissions():
    """DfE "Primary and secondary school applications and offers" (Explore Education Statistics,
    school-level supporting file; download_data.sh): for the main entry year (Reception for primaries,
    Year 7 for secondaries), places offered, how many families put the school first, and how many of
    those got it. The best open guide to how hard a school is to get into."""
    f = next(iter(sorted((RAW / "admissions").glob("**/AppsandOffers_*SchoolLevel*.csv"))), None)
    if f is None:
        return False
    urns = set(pd.read_parquet(EXT / "schools" / "gias.parquet", columns=["URN"]).URN.astype(str))
    t = pd.read_csv(f, dtype=str, encoding="utf-8-sig")
    t = t[t.time_period == t.time_period.max()]
    t = t[t.school_urn.isin(urns) & t.entry_year.isin(["R", "7"])]
    num = lambda c: pd.to_numeric(t[c], errors="coerce")
    out = pd.DataFrame({"urn": t.school_urn, "entry": t.entry_year, "places": num("total_number_places_offered"),
                        "first_apps": num("times_put_as_1st_preference"), "first_offers": num("number_1st_preference_offers"),
                        "any_apps": num("times_put_as_any_preferred_school"), "year": t.time_period})
    write(out, "schools/admissions.parquet")
    print(f"  {len(out):,} schools, entry {out.year.iloc[0][:4]}/{out.year.iloc[0][4:]}")
    return True


def step_census2021():
    """Census 2021 neighbourhood profile (Nomis bulk tables, LSOA level; download_data.sh): shares of
    residents or households, in %, for the covered LSOAs. Column groups are found by their labels."""
    d = RAW / "census2021"
    need = ["ts007a", "ts003", "ts054", "ts045", "ts061", "ts067", "ts037", "ts021", "ts062"]
    if not all((d / f"{t}.zip").exists() for t in need):
        return False
    lsoas = set(pd.read_parquet(EXT / "postcodes.parquet", columns=["lsoa21cd"]).lsoa21cd)

    def table(t):
        with zipfile.ZipFile(d / f"{t}.zip") as z:
            df = pd.read_csv(z.open(f"census2021-{t}-lsoa.csv"))
        df = df[df["geography code"].isin(lsoas)].set_index("geography code")
        return df.drop(columns=["date", "geography"]).rename(columns=lambda c: re.sub(r";\s*measures: Value$", "", c))

    def col(df, *ends):  # sum of the columns whose label ends with any of the given texts
        cs = [c for c in df.columns if any(c.endswith(e) for e in ends)]
        assert cs, (ends, list(df.columns)[:5])
        return df[cs].sum(axis=1)

    pct = lambda part, total: (part / total * 100).round(1)
    out = pd.DataFrame(index=sorted(lsoas))
    a = table("ts007a")
    tot = a.filter(like="Total").iloc[:, 0]
    bands = [c for c in a.columns if "Aged" in c]
    out["age_0_15"] = pct(col(a, "4 years and under", "5 to 9 years", "10 to 14 years"), tot)
    out["age_16_29"] = pct(col(a, "15 to 19 years", "20 to 24 years", "25 to 29 years"), tot)
    out["age_30_64"] = pct(col(a, *[f"{x} to {x + 4} years" for x in range(30, 65, 5)]), tot)
    out["age_65"] = pct(col(a, "65 to 69 years", "70 to 74 years", "75 to 79 years", "80 to 84 years", "85 years and over"), tot)
    lo = np.array([0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60, 65, 70, 75, 80, 85])
    cum = a[bands].cumsum(axis=1).values / tot.values[:, None]
    k = (cum >= 0.5).argmax(axis=1)
    prev = np.where(k > 0, cum[np.arange(len(k)), k - 1], 0)
    share = a[bands].values[np.arange(len(k)), k] / tot.values
    out.loc[a.index, "median_age"] = np.round(lo[k] + (0.5 - prev) / np.where(share > 0, share, 1) * 5).astype(int)
    h = table("ts003")
    ht = h.filter(like="Total").iloc[:, 0]
    out["households"] = ht
    out["hh_single"] = pct(col(h, "One person household"), ht)
    out["hh_children"] = pct(col(h, "couple: Dependent children", "With dependent children"), ht)
    out["hh_66"] = pct(col(h, "One person household: Aged 66 years and over", "All aged 66 years and over"), ht)
    t = table("ts054")
    tt = t.filter(like="Total").iloc[:, 0]
    out["own_outright"] = pct(col(t, "Owned: Owns outright"), tt)
    out["own_mortgage"] = pct(col(t, "Owns with a mortgage or loan", "Shared ownership: Shared ownership"), tt)
    out["rent_social"] = pct(col(t, "Tenure of household: Social rented"), tt)
    out["rent_private"] = pct(col(t, "Tenure of household: Private rented"), tt)
    c = table("ts045")
    ct = c.filter(like="Total").iloc[:, 0]
    out["no_car"] = pct(col(c, "No cars or vans in household"), ct)
    out["cars_2"] = pct(col(c, "2 cars or vans in household", "3 or more cars or vans in household"), ct)
    w = table("ts061")
    wt = w.filter(like="Total").iloc[:, 0]
    out["work_home"] = pct(col(w, "Work mainly at or from home"), wt)
    out["work_car"] = pct(col(w, "Driving a car or van", "Passenger in a car or van"), wt)
    out["work_bus"] = pct(col(w, "minibus or coach"), wt)
    out["work_train"] = pct(col(w, "Method of travel to workplace: Train"), wt)
    out["work_tram"] = pct(col(w, " tram"), wt)
    out["work_walk_cycle"] = pct(col(w, "On foot", "Bicycle"), wt)
    q = table("ts067")
    qt = q.filter(like="Total").iloc[:, 0]
    out["degree"] = pct(col(q, "Level 4 qualifications and above"), qt)
    out["no_quals"] = pct(col(q, "No qualifications"), qt)
    g = table("ts037")
    gt = g.filter(like="Total").iloc[:, 0]
    out["health_good"] = pct(col(g, "Very good health", "General health: Good health"), gt)
    out["health_bad"] = pct(col(g, "Bad health", "Very bad health"), gt)
    e = table("ts021")
    et = e.filter(like="Total").iloc[:, 0]
    top = lambda key: [cc for cc in e.columns if re.fullmatch(rf"Ethnic group: {key}", cc)]
    for name, key in [("eth_white", "White"), ("eth_asian", "Asian, Asian British or Asian Welsh"),
                      ("eth_black", "Black, Black British, Black Welsh, Caribbean or African"),
                      ("eth_mixed", "Mixed or Multiple ethnic groups"), ("eth_other", "Other ethnic group")]:
        cs = top(key)
        assert cs, (key, [cc for cc in e.columns if cc.count(":") == 1])
        out[name] = pct(e[cs[0]], et)
    n = table("ts062")
    nt = n.filter(like="Total").iloc[:, 0]
    out["prof"] = pct(col(n, "administrative and professional occupations"), nt)
    out["students"] = pct(col(n, "L15 Full-time students"), nt)
    out.index.name = "lsoa21cd"
    write(out.reset_index(), "census2021_lsoa.parquet")
    return True


def step_environment():
    """Air quality, broadband and road safety, for the covered areas.
      air   Defra background maps (base 2021, projected for 2026), annual mean NO2 and PM2.5 per 1 km
            square (download_data.sh): kept as a grid of squares (x, y = BNG centre).
      broadband  Ofcom Connected Nations (January 2026), per postcode: % of premises with gigabit-capable
            broadband, with 300 Mbit/s+ available, and unable to get decent (10 Mbit/s) broadband.
      roads DfT road safety data, last 5 years: injury collisions (location, severity, neighbourhood) and,
            per collision, whether a pedestrian or cyclist was hurt."""
    done = False
    lsoas = set(pd.read_parquet(EXT / "postcodes.parquet", columns=["lsoa21cd"]).lsoa21cd)
    pcs = set(pd.read_parquet(EXT / "postcodes.parquet", columns=["pcds"]).pcds)
    a = RAW / "air"
    if (a / "bg_no2_2026.csv").exists() and (a / "bg_pm25_2026.csv").exists():
        def grid(f, col):
            lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
            head = next(i for i, l in enumerate(lines) if l.startswith("Local_Auth_Code"))
            g = pd.read_csv(io.StringIO("\n".join(lines[head:])))
            return g[["x", "y", next(c for c in g.columns if c.startswith(col))]].set_axis(["x", "y", col], axis=1)
        air = grid(a / "bg_no2_2026.csv", "Total_NO2").merge(grid(a / "bg_pm25_2026.csv", "Total_PM2.5"), on=["x", "y"])
        air.columns = ["x", "y", "no2", "pm25"]
        geo = json.loads((EXT / "lsoa_2021.geojson").read_text())
        to_bng = Transformer.from_crs(4326, 27700, always_xy=True)
        xs = np.concatenate([np.array(to_bng.transform(*np.array(p[0]).T)).T for f in geo["features"]
                             for p in ([f["geometry"]["coordinates"]] if f["geometry"]["type"] == "Polygon" else f["geometry"]["coordinates"])])
        air = air[air.x.between(xs[:, 0].min() - 2000, xs[:, 0].max() + 2000) & air.y.between(xs[:, 1].min() - 2000, xs[:, 1].max() + 2000)]
        write(air.round(2), "environment/air_2026.parquet")
        done = True
    bz = sorted((RAW / "broadband").glob("*fixed*coverage*.zip"))
    if bz:
        parts = []
        with zipfile.ZipFile(bz[-1]) as z:
            for n in z.namelist():
                if re.search(r"_pc_coverage_r\d+_(M|SK|WA|BL|OL|WN|CW|CH|L|ST|BB|PR|HD|SY|LL)\.csv$", n):
                    t = pd.read_csv(z.open(n), encoding="utf-8-sig")
                    t = t[t.postcode_space.isin(pcs)]
                    parts.append(pd.DataFrame({"pcds": t.postcode_space,
                                               "gigabit": t["Gigabit availability (% premises)"],
                                               "ufbb300": t["% of premises with >=300Mbit/s download speed"],
                                               "no_decent": t["% of premises unable to receive 10Mbit/s"]}))
        bb = pd.concat(parts)
        write(bb, "environment/broadband_postcode.parquet")
        print(f"  broadband: {len(bb):,} postcodes, {(bb.gigabit >= 50).mean():.0%} with gigabit for most premises")
        done = True
    rc = RAW / "roads" / "collision_last_5_years.csv"
    if rc.exists():
        c = pd.read_csv(rc, usecols=["collision_index", "collision_year", "longitude", "latitude", "collision_severity",
                                     "number_of_casualties", "lsoa_of_accident_location"], dtype={"collision_index": str})
        c = c[c.lsoa_of_accident_location.isin(lsoas)]
        cas = RAW / "roads" / "casualty_last_5_years.csv"
        if cas.exists():
            k = pd.read_csv(cas, usecols=["collision_index", "casualty_class", "casualty_type"], dtype={"collision_index": str})
            k = k[k.collision_index.isin(set(c.collision_index))]
            c["ped"] = c.collision_index.isin(set(k.collision_index[k.casualty_class == 3])).astype(int)
            c["cyc"] = c.collision_index.isin(set(k.collision_index[k.casualty_type == 1])).astype(int)
        write(c.rename(columns={"lsoa_of_accident_location": "lsoa21cd", "collision_severity": "sev"}).drop(columns="collision_index"),
              "environment/collisions.parquet")
        print(f"  collisions: {len(c):,} in {c.collision_year.min()}-{c.collision_year.max()}")
        done = True
    return done


def step_cqc():
    """CQC latest ratings (Care Quality Commission "Latest ratings" spreadsheet, .ods): the overall
    rating of every GP practice in the covered postcodes. The .ods is read by streaming its XML
    (pandas' ODS reader takes over 10 minutes on this 1 GB sheet)."""
    f = next(iter(sorted((RAW / "cqc").glob("*atest_ratings*.ods"))), None)
    if f is None:
        return False
    import xml.etree.ElementTree as ET
    T = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
    pcs = set(pd.read_parquet(EXT / "postcodes.parquet", columns=["pcds"]).pcds)
    rows, head, sheet = [], None, None
    with zipfile.ZipFile(f) as z:
        for ev, el in ET.iterparse(z.open("content.xml"), events=("start", "end")):
            if ev == "start" and el.tag == T + "table":
                sheet = el.get(T + "name")
            elif ev == "end" and el.tag == T + "table-row":
                if sheet == "Locations":
                    vals = []
                    for c in el:
                        vals += ["".join(c.itertext())] * min(int(c.get(T + "number-columns-repeated", "1")), 30)
                    if head is None:
                        head = vals
                    else:
                        r = dict(zip(head, vals))
                        if (r.get("Domain") == "Overall" and r.get("Service / Population Group") == "Overall"
                                and r.get("Location Primary Inspection Category") == "GP Practices"
                                and r.get("Location Post Code") in pcs):
                            rows.append(r)
                el.clear()
    df = pd.DataFrame(rows)[["Location ID", "Location Name", "Location Street Address", "Location Post Code", "Latest Rating", "Publication Date"]]
    df.columns = ["cqc_id", "name", "street", "postcode", "rating", "date"]
    write(df, "cqc_gp.parquet")
    print("  " + ", ".join(f"{k}: {v}" for k, v in df.rating.value_counts().items()))
    return True


def ods_rows(path, sheet_name):
    """Rows (lists of cell texts) of one sheet of an .ods file, read by streaming its XML."""
    import xml.etree.ElementTree as ET
    T = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
    out, sheet = [], None
    with zipfile.ZipFile(path) as z:
        for ev, el in ET.iterparse(z.open("content.xml"), events=("start", "end")):
            if ev == "start" and el.tag == T + "table":
                sheet = el.get(T + "name")
            elif ev == "end" and el.tag == T + "table-row":
                if sheet == sheet_name:
                    vals = []
                    for c in el:
                        vals += ["".join(c.itertext())] * min(int(c.get(T + "number-columns-repeated", "1")), 30)
                    out.append(vals)
                el.clear()
    return out


def step_heritage_tax():
    """Planning constraints and council tax (download_data.sh):
      conservation areas  planning.data.gov.uk (councils' boundaries; not every council has supplied
                          theirs yet), clipped to the covered areas, as WKB in British National Grid
      listed buildings    planning.data.gov.uk (Historic England), points with grade
      council tax         VOA stock of properties by band per LSOA (31 March 2026) and DLUHC/MHCLG
                          average council tax per band per council, 2026/27 (Table 9, incl. parish)"""
    import shapely
    from shapely.geometry import shape
    done = False
    to_bng = Transformer.from_crs(4326, 27700, always_xy=True)
    geo = json.loads((EXT / "lsoa_2021.geojson").read_text())
    tf = lambda g: shapely.transform(g, lambda c: np.column_stack(to_bng.transform(c[:, 0], c[:, 1])))
    region = shapely.union_all([tf(shape(f["geometry"])) for f in geo["features"]]).buffer(100)
    shapely.prepare(region)
    h = RAW / "heritage"
    if (h / "conservation-area.geojson").exists():
        feats = json.loads((h / "conservation-area.geojson").read_text())["features"]
        rows = []
        for f in feats:
            if not f.get("geometry") or f["properties"].get("end-date"):
                continue
            g = tf(shape(f["geometry"])).buffer(0)
            if g.intersects(region):
                rows.append((f["properties"].get("name") or "Conservation area", f["properties"].get("organisation-entity"),
                             f["properties"].get("documentation-url") or "", shapely.to_wkb(g.simplify(2))))
        ca = pd.DataFrame(rows, columns=["name", "org", "url", "wkb"])
        write(ca, "heritage/conservation_areas.parquet")
        done = True
    if (h / "listed-building.csv").exists():
        lb = pd.read_csv(h / "listed-building.csv", usecols=["name", "point", "reference", "listed-building-grade", "end-date"], dtype=str)
        lb = lb[lb["end-date"].isna() & lb.point.notna()]
        xy = lb.point.str.extract(r"POINT \(([-\d.]+) ([-\d.]+)\)").astype(float)
        lb["lon"], lb["lat"] = xy[0], xy[1]
        x, y = to_bng.transform(lb.lon.values, lb.lat.values)
        keep = shapely.contains_xy(region, x, y)
        lb = lb[keep][["name", "reference", "listed-building-grade", "lat", "lon"]].rename(columns={"listed-building-grade": "grade"})
        write(lb, "heritage/listed_buildings.parquet")
        print("  listed buildings: " + ", ".join(f"grade {k}: {v:,}" for k, v in lb.grade.value_counts().items()))
        done = True
    ct = RAW / "counciltax"
    if (ct / "CTSOP_1_1.zip").exists():
        lsoas = set(pd.read_parquet(EXT / "postcodes.parquet", columns=["lsoa21cd"]).lsoa21cd)
        with zipfile.ZipFile(ct / "CTSOP_1_1.zip") as z:
            t = pd.read_csv(z.open(next(n for n in z.namelist() if n.endswith(".csv"))), dtype=str, encoding="utf-8-sig")
        t = t[t.ecode.isin(lsoas)]
        bands = [f"band_{b}" for b in "abcdefgh"]
        out = t[["ecode"] + bands].rename(columns={"ecode": "lsoa21cd"})
        out[bands] = out[bands].apply(pd.to_numeric, errors="coerce").fillna(0).astype(int)  # "[x]" = under 5, suppressed
        write(out, "counciltax/bands_lsoa.parquet")
        done = True
    t9 = next(iter(sorted(ct.glob("Tables_1-9_*.ods"))), None)
    if t9:
        rows = ods_rows(t9, "Table_9")
        head = next(i for i, r in enumerate(rows) if r and r[0] == "E Code")
        cols = rows[head]
        num = lambda v: float(v.replace(",", "")) if v and v.replace(",", "").replace(".", "").isdigit() else None
        tax = {"_year": re.search(r"20\d\d-\d\d", t9.name).group(0).replace("-", "/")}
        for r in rows[head + 1:]:
            if len(r) > 13 and (r[1] in LADS or r[2] == "England" or r[1] == "E92000001"):
                tax["england" if r[1] not in LADS else r[1]] = [num(r[cols.index(f"Band {b}")]) for b in "ABCDEFGH"]
        # England's average area Band D (Table 7, latest year); other bands follow the fixed ratios 6/9 .. 18/9
        t7 = [r for r in ods_rows(t9, "Table_7") if r and re.match(r"20\d\d to 20\d\d", r[0])]
        d_eng = num(t7[-1][1])
        tax["england"] = [round(d_eng * k / 9, 2) for k in (6, 7, 8, 9, 11, 13, 15, 18)]
        (EXT / "counciltax" / "band_charges.json").write_text(json.dumps(tax, indent=1))
        print(f"  council tax {tax['_year']}: {len(tax) - 1} councils/England; Band D e.g. {next(v[3] for k, v in tax.items() if k != '_year')}")
        done = True
    return done


def step_performance():
    """DfE school results (Explore Education Statistics, institution level; download_data.sh):
    KS2 2024/25 (end of primary): % meeting the expected standard and the higher standard in reading,
    writing and maths; KS4 latest year (GCSE): Attainment 8 and % grade 5+ / 4+ in English and maths
    (Progress 8 when published). Kept for the covered schools, plus England averages of state-funded
    mainstream schools (pupil-weighted for KS4, mean of schools for KS2) for comparison."""
    d = RAW / "performance"
    if not (d / "ks2_institution.csv").exists() or not (d / "ks4_institution.csv").exists():
        return False
    urns = set(pd.read_parquet(EXT / "schools" / "gias.parquet", columns=["URN"]).URN.astype(str))
    num = lambda s: pd.to_numeric(s, errors="coerce")  # "c", "z", "x" = suppressed or not applicable
    k2 = pd.read_csv(d / "ks2_institution.csv", dtype=str, usecols=["time_period", "school_urn", "breakdown_topic", "subject",
                                                                      "expected_standard_pupil_percent", "higher_standard_pupil_percent"])
    k2 = k2[(k2.breakdown_topic == "All pupils") & (k2.subject == "Reading, writing and maths")]
    y2 = k2.time_period.max()
    k2 = k2[k2.time_period == y2]
    ks2 = pd.DataFrame({"urn": k2.school_urn, "ks2_exp": num(k2.expected_standard_pupil_percent),
                        "ks2_high": num(k2.higher_standard_pupil_percent)})
    k4 = pd.read_csv(d / "ks4_institution.csv", dtype=str)
    k4 = k4[k4.breakdown_topic == "Total"]
    y4 = k4.time_period.max()
    k4 = k4[k4.time_period == y4]
    state4 = ~k4.establishment_type_group.str.contains("Independent|special|Non-maintained|14-16", case=False, na=False)
    ks4 = pd.DataFrame({"urn": k4.school_urn, "a8": num(k4.attainment8_average), "em95": num(k4.engmath_95_percent),
                        "em94": num(k4.engmath_94_percent), "p8": num(k4.progress8_average), "ks4_pupils": num(k4.pupil_count)})
    w = ks4[state4.values & ks4.a8.notna().values]
    nat = {"ks2_year": f"{y2[:4]}/{y2[4:]}", "ks4_year": f"{y4[:4]}/{y4[4:]}", "ks4_version": k4.version.iloc[0],
           "ks2_exp": round(float(ks2.ks2_exp.mean()), 1), "ks2_high": round(float(ks2.ks2_high.mean()), 1),
           "a8": round(float((w.a8 * w.ks4_pupils).sum() / w.ks4_pupils.sum()), 1),
           "em95": round(float((w.em95 * w.ks4_pupils).sum() / w.ks4_pupils.sum()), 1),
           "em94": round(float((w.em94 * w.ks4_pupils).sum() / w.ks4_pupils.sum()), 1)}
    out = ks2.merge(ks4, on="urn", how="outer")
    out = out[out.urn.isin(urns)]
    write(out, "schools/performance.parquet")
    (EXT / "schools" / "performance_england.json").write_text(json.dumps(nat, indent=1))
    print(f"  England: {nat}")
    return True


def step_census():
    """DfE school census: ethnicity, free school meals, first language, totals and girls/boys per school."""
    f = next((RAW / "schools").glob("census_school_level_*.csv*"), None)
    if not f or not (EXT / "schools" / "gias.parquet").exists():
        return False
    gias = pd.read_parquet(EXT / "schools" / "gias.parquet")
    want = set(gias["LA (code)"].fillna("") + gias["EstablishmentNumber"].fillna("").str.zfill(4))
    keep = {"Ethnicity minor", "First language", "Free school meal status", "Total"}
    parts = []
    for c in pd.read_csv(f, dtype=str, chunksize=2_000_000,
                         usecols=["school_laestab", "attendance_pattern", "sex", "breakdown_topic", "breakdown",
                                  "pupil_count", "pupil_percent"]):
        # all topics for all pupils, plus the girls and boys totals (topic "Total" split by sex)
        parts.append(c[c.school_laestab.isin(want) & c.breakdown_topic.isin(keep) & (c.attendance_pattern == "Total")
                       & ((c.sex == "Total") | ((c.breakdown_topic == "Total") & c.sex.isin(["Female", "Male"])))])
    write(pd.concat(parts, ignore_index=True), "schools/census.parquet")
    return True


def step_naptan():
    """NaPTAN stops near the covered areas (all stop types; build_data.py picks bus, tram and rail)."""
    files = sorted((RAW / "naptan").glob("naptan_*.csv"))
    if not files:
        return False
    x0, x1, y0, y1 = area_bbox()
    nap = pd.concat([pd.read_csv(f, dtype=str, usecols=["ATCOCode", "CommonName", "Indicator", "LocalityName",
                                                        "Easting", "Northing", "Latitude", "Longitude",
                                                        "StopType", "Status"]) for f in files]).drop_duplicates("ATCOCode")
    nap = nap[nap.Easting.notna()]
    e, n = nap.Easting.astype(float), nap.Northing.astype(float)
    write(nap[e.between(x0, x1) & n.between(y0, y1)], "naptan.parquet")
    return True


def step_noise():
    """Defra noise map tiles (palette PNGs from fetch_noise.py: road "lden", rail, air), copied as they are."""
    tiles = sorted(t for p in ("lden", "rail", "air") for t in (RAW / "noise").glob(f"{p}_*_*.png"))
    if not tiles:
        return False
    (EXT / "noise").mkdir(parents=True, exist_ok=True)
    for t in tiles:
        shutil.copyfile(t, EXT / "noise" / t.name)
    print(f"  noise/: {len(tiles)} tiles copied")
    return True


def step_lines():
    """Bus and tram lines serving each stop, from the open GTFS timetables:
    Bus Open Data Service (North West, all bus operators, stop_id = NaPTAN code) for buses, and
    Transport for Greater Manchester (stop_code = NaPTAN code) for Metrolink trams.
    National Rail does not publish an open GTFS file, so train stations get no line list."""
    bods, tfgm = RAW / "gtfs" / "bods_north_west.zip", RAW / "gtfs" / "tfgm.zip"
    if not (bods.exists() or tfgm.exists()) or not (EXT / "naptan.parquet").exists():
        return False
    nap = pd.read_parquet(EXT / "naptan.parquet", columns=["ATCOCode", "StopType", "CommonName"])
    bus_stops = set(nap.ATCOCode[nap.StopType.isin(["BCT", "BCS", "BCQ"])])
    tram_areas = set(nap.ATCOCode[(nap.StopType == "MET") & nap.CommonName.str.contains("Metrolink", na=False)])

    def lines_from(zpath, stop_map, route_types, mode):
        """stop_map: GTFS stop_id -> our stop code. Returns one row per (stop, line)."""
        with zipfile.ZipFile(zpath) as z:
            routes = pd.read_csv(z.open("routes.txt"), dtype=str)
            routes = routes[routes.route_type.isin(route_types)]
            agency = pd.read_csv(z.open("agency.txt"), dtype=str)[["agency_id", "agency_name"]]
            trips = pd.read_csv(z.open("trips.txt"), dtype=str, usecols=["route_id", "trip_id", "trip_headsign"])
            trips = trips[trips.route_id.isin(set(routes.route_id))]
            keep_trips = set(trips.trip_id)
            hits = []
            for c in pd.read_csv(z.open("stop_times.txt"), dtype=str, usecols=["trip_id", "stop_id"], chunksize=5_000_000):
                c = c[c.stop_id.isin(stop_map.keys()) & c.trip_id.isin(keep_trips)]
                hits.append(c)
        st = pd.concat(hits).drop_duplicates()
        st["stop"] = st.stop_id.map(stop_map)
        st = st.merge(trips, on="trip_id").merge(routes[["route_id", "agency_id", "route_short_name"]], on="route_id")
        st = st.merge(agency, on="agency_id", how="left")
        st["trip_headsign"] = st.trip_headsign.fillna("").str.strip()
        out = []
        for (stop, line, op), g in st.groupby(["stop", "route_short_name", "agency_name"], dropna=False):
            heads = g.trip_headsign[g.trip_headsign != ""].value_counts().index[:3].tolist()  # main destinations
            out.append((stop, mode, str(line), op if isinstance(op, str) else "", " / ".join(heads), g.trip_id.nunique()))
        return pd.DataFrame(out, columns=["stop", "mode", "line", "operator", "towards", "trips"])

    parts = []
    if bods.exists():
        parts.append(lines_from(bods, {a: a for a in bus_stops}, {"3", "700", "702", "704", "715"}, "b"))
        print(f"  buses: {parts[-1].stop.nunique():,} stops, {parts[-1].line.nunique():,} lines")
    if tfgm.exists():
        with zipfile.ZipFile(tfgm) as z:
            gs = pd.read_csv(z.open("stops.txt"), dtype=str, usecols=["stop_id", "stop_code"])
        # Metrolink platforms are e.g. 9400ZZMASTP1 / ...2; our map uses the stop area 9400ZZMASTP
        gs["area"] = gs.stop_code.fillna("").str.replace(r"\d+$", "", regex=True)
        tmap = dict(zip(gs.stop_id[gs.area.isin(tram_areas)], gs.area[gs.area.isin(tram_areas)]))
        parts.append(lines_from(tfgm, tmap, {"0", "900"}, "t"))
        print(f"  trams: {parts[-1].stop.nunique():,} stops, {parts[-1].line.nunique():,} lines")
    write(pd.concat(parts, ignore_index=True), "stop_lines.parquet")
    return True


def step_flood():
    """Environment Agency flood risk map tiles (palette PNGs from fetch_flood.py), copied as they are."""
    tiles = sorted((RAW / "flood").glob("*_*_*.png"))
    if not tiles:
        return False
    (EXT / "flood").mkdir(parents=True, exist_ok=True)
    for t in tiles:
        shutil.copyfile(t, EXT / "flood" / t.name)
    print(f"  flood/: {len(tiles)} tiles copied")
    return True


# OpenStreetMap features kept as amenities: category -> {(key, value): label}
AMENITY_TAGS = {
    "attractions": {("tourism", "attraction"): "Attraction", ("tourism", "museum"): "Museum", ("tourism", "gallery"): "Gallery",
                    ("tourism", "zoo"): "Zoo", ("tourism", "theme_park"): "Theme park", ("tourism", "aquarium"): "Aquarium",
                    ("tourism", "viewpoint"): "Viewpoint", ("historic", "castle"): "Castle", ("historic", "ruins"): "Ruins",
                    ("historic", "monument"): "Monument"},
    "services": {("amenity", "post_office"): "Post office", ("amenity", "bank"): "Bank", ("amenity", "police"): "Police station",
                 ("amenity", "fire_station"): "Fire station", ("amenity", "community_centre"): "Community centre",
                 ("amenity", "kindergarten"): "Nursery", ("amenity", "childcare"): "Childcare", ("amenity", "townhall"): "Town hall",
                 ("amenity", "place_of_worship"): "Place of worship", ("amenity", "library"): "Library"},
    "food": {("amenity", "restaurant"): "Restaurant", ("amenity", "cafe"): "Café", ("amenity", "pub"): "Pub",
             ("amenity", "bar"): "Bar", ("amenity", "fast_food"): "Takeaway"},
    "leisure": {("leisure", "park"): "Park", ("leisure", "playground"): "Playground", ("leisure", "sports_centre"): "Sports centre",
                ("leisure", "fitness_centre"): "Gym", ("leisure", "swimming_pool"): "Swimming pool",
                ("leisure", "nature_reserve"): "Nature reserve", ("leisure", "golf_course"): "Golf course",
                ("amenity", "cinema"): "Cinema", ("amenity", "theatre"): "Theatre", ("amenity", "arts_centre"): "Arts centre"},
    "shopping": {("shop", "supermarket"): "Supermarket", ("shop", "convenience"): "Convenience store", ("shop", "bakery"): "Bakery",
                 ("shop", "butcher"): "Butcher", ("shop", "greengrocer"): "Greengrocer", ("shop", "department_store"): "Department store",
                 ("shop", "mall"): "Shopping centre", ("shop", "chemist"): "Chemist", ("shop", "deli"): "Deli"},
    "healthcare": {("amenity", "hospital"): "Hospital", ("amenity", "clinic"): "Clinic", ("amenity", "doctors"): "GP surgery",
                   ("amenity", "dentist"): "Dentist", ("amenity", "pharmacy"): "Pharmacy"},
}


def step_amenities():
    """Amenities from OpenStreetMap (Geofabrik county extracts, .osm.pbf): points of interest in six
    categories, at their location (areas such as parks at the middle of their outline). ODbL licence."""
    files = sorted((RAW / "osm").glob("*.osm.pbf"))
    if not files:
        return False
    import osmium
    lookup = {kv: (cat, label) for cat, kinds in AMENITY_TAGS.items() for kv, label in kinds.items()}
    keys = sorted({k for k, _ in lookup})
    geo = json.loads((EXT / "lsoa_2021.geojson").read_text())
    lon_lat = np.concatenate([np.array(poly[0]) for f in geo["features"]
                              for poly in ([f["geometry"]["coordinates"]] if f["geometry"]["type"] == "Polygon" else f["geometry"]["coordinates"])])
    (x0, y0), (x1, y1) = lon_lat.min(0) - 0.12, lon_lat.max(0) + 0.12  # ~8 km beyond the covered areas
    rows, seen = [], set()

    def match(tags):
        for k in keys:
            v = tags.get(k)
            if v and (k, v) in lookup:
                return lookup[(k, v)]
        return None

    def keep(kind, oid, tags, lon, lat):
        if not (x0 <= lon <= x1 and y0 <= lat <= y1) or (kind, oid) in seen:
            return
        seen.add((kind, oid))
        cat, label = match(tags)
        rows.append((f"{kind}{oid}", cat, label, tags.get("name", ""), round(lat, 6), round(lon, 6),
                     tags.get("opening_hours", ""), tags.get("website", "") or tags.get("contact:website", ""),
                     tags.get("phone", "") or tags.get("contact:phone", ""),
                     " ".join(x for x in [tags.get("addr:housenumber", ""), tags.get("addr:street", "")] if x),
                     tags.get("addr:postcode", "")))

    for f in files:
        for o in osmium.FileProcessor(str(f)).with_locations().with_filter(osmium.filter.KeyFilter(*keys)):
            tags = {t.k: t.v for t in o.tags}
            if not match(tags):
                continue
            if o.is_node():
                keep("n", o.id, tags, o.location.lon, o.location.lat)
            elif o.is_way():
                pts = [(n.location.lon, n.location.lat) for n in o.nodes if n.location.valid()]
                if pts:
                    keep("w", o.id, tags, sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
        print(f"  {f.name}: read")
    df = pd.DataFrame(rows, columns=["osm_id", "cat", "kind", "name", "lat", "lon", "hours", "website", "phone", "street", "postcode"])
    print("  " + ", ".join(f"{c}: {n:,}" for c, n in df.cat.value_counts().items()))
    write(df, "amenities.parquet")
    return True


def step_ground():
    """Coal Authority coal mining risk areas (from fetch_ground.py): each set merged into one shape,
    clipped to the covered areas (+200 m) and simplified to 2 m, saved as WKB in British National Grid."""
    files = {k: RAW / "ground" / f"coal_{k}.geojson" for k in ("high", "low")}
    if not all(f.exists() for f in files.values()):
        return False
    import shapely
    from shapely.geometry import shape
    to_bng = Transformer.from_crs(4326, 27700, always_xy=True)
    geo = json.loads((EXT / "lsoa_2021.geojson").read_text())
    region = shapely.union_all([shapely.transform(shape(f["geometry"]), lambda c: np.column_stack(to_bng.transform(c[:, 0], c[:, 1])))
                                for f in geo["features"]]).buffer(200)
    (EXT / "ground").mkdir(parents=True, exist_ok=True)
    for k, f in files.items():
        feats = json.loads(f.read_text())["features"]
        u = shapely.union_all([shape(x["geometry"]).buffer(0) for x in feats]).intersection(region).simplify(2)
        (EXT / "ground" / f"coal_{k}.wkb").write_bytes(shapely.to_wkb(u))
        print(f"  ground/coal_{k}.wkb: {len(feats):,} areas, {u.area / 1e6:,.0f} km²")
    step_clay(region)
    return True


def step_clay(region):
    """BGS GeoSure 5 km hex grid, shrink-swell layer (clay that shrinks and swells with moisture):
    the hexagons touching the covered areas, with their class (1 Low, 2 Moderate, 3 Significant) and
    whether BGS flags localised significant spots inside. Hexagons absent from the grid have no
    susceptibility rating above very low. The GeoPackage comes from BGS's download form (by hand)."""
    import sqlite3
    import shapely
    src = next(iter(sorted((RAW / "ground").glob("**/GB_Hex_5km_GeoSure_All*.gpkg"))), None)
    zips = sorted((RAW / "ground").glob("GB_Hex_5km_GeoSure_All*.zip"))
    if src is None and zips:
        with zipfile.ZipFile(zips[-1]) as z:
            z.extractall(RAW / "ground" / "bgs_hex")
        src = next(iter(sorted((RAW / "ground").glob("**/GB_Hex_5km_GeoSure_All*.gpkg"))), None)
    if src is None:
        print("  no BGS GeoSure hex grid in data/raw/ground: clay shrink-swell skipped")
        return
    con = sqlite3.connect(src)
    rows = con.execute("select geom, CLASS, Advisory from GB_Hex_5km_GS_ShrinkSwell_v8").fetchall()

    def wkb(blob):  # GeoPackage geometry = 'GP' header (8 bytes + envelope) + standard WKB
        env = (blob[3] >> 1) & 7
        return bytes(blob[8 + {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}[env]:])
    geoms = shapely.from_wkb([wkb(r[0]) for r in rows])
    keep = shapely.intersects(geoms, region)
    df = pd.DataFrame({"cls": [int(r[1]) for r in rows], "local": [bool(r[2]) for r in rows],
                       "wkb": shapely.to_wkb(geoms)})[keep]
    write(df, "ground/shrink_swell.parquet")
    print(f"  ground/shrink_swell.parquet: {len(df)} hexagons " + ", ".join(f"class {c}: {n}" for c, n in df.cls.value_counts().sort_index().items()))


STEPS = {"lookup": step_lookup, "geo": step_geo, "iod": step_iod, "ppd": step_ppd, "epc": step_epc,
         "uprn": step_uprn, "schools": step_schools, "census": step_census, "naptan": step_naptan, "lines": step_lines,
         "noise": step_noise, "flood": step_flood, "amenities": step_amenities, "ground": step_ground,
         "performance": step_performance, "commute": step_commute,
         "crime": step_crime, "census2021": step_census2021,
         "environment": step_environment, "cqc": step_cqc,
         "heritage": step_heritage_tax, "admissions": step_admissions}

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("steps", nargs="*", help=f"steps to run (default: all): {', '.join(STEPS)}")
    ap.add_argument("--years", type=int, nargs="+", help="Land Registry years for the ppd step")
    a = ap.parse_args()
    unknown = [s for s in a.steps if s not in STEPS]
    if unknown:
        ap.error(f"unknown step(s): {', '.join(unknown)}")
    for name in a.steps or STEPS:
        print(f"[{name}]")
        ok = STEPS[name](a.years) if name == "ppd" else STEPS[name]()
        if not ok:
            print("  skipped: raw input not found, existing extract kept")
