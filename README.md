# houses-data

Greater Manchester and Cheshire sold house prices joined to the English Indices of Deprivation 2025,
shown on an interactive web page: a map of every neighbourhood (LSOA), median price by
deprivation decile, a price vs deprivation scatter, the list of sales in each area, and
nearby schools with their Ofsted grades.

## View the page

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -I build_data.py          # ~15 s: builds site/*.js from data/extracts
python3 -m http.server 8765 --directory site
```

Then open http://localhost:8765. A fresh clone only needs these three commands: the raw
downloads are not required.

## Data: three layers

| Layer | Folder | Size | In git? | Made by |
|---|---|---|---|---|
| 1. Raw downloads | `data/raw/` | ~15 GB | No | `download_data.sh`, `fetch_noise.py`, EPC by hand |
| 2. Extracts for the covered area | `data/extracts/` | ~80 MB | Yes | `make_extracts.py` (+ `extract_epc.py`) |
| 3. Website | `site/` (`index.html` + generated `*.js`) | ~40 MB | `index.html` only | `build_data.py` |

`build_data.py` reads only layer 2, so the site can be rebuilt from git alone. Layer 2 is Parquet
(compressed, columns trimmed) with one file per Land Registry year, so an update only rewrites the
years that changed.

| Extract | What | Source |
|---|---|---|
| `ppd/pp-YYYY.parquet` | Every sale 1995–2026 in the covered postcodes | HM Land Registry Price Paid Data |
| `postcodes.parquet` | Postcode → LSOA / MSOA / council | ONS postcode lookup (May 2026) |
| `iod2025_domains.parquet` | Deprivation ranks and deciles per LSOA | MHCLG IoD 2025 |
| `lsoa_2021.geojson`, `msoa_names.csv` | Boundaries, neighbourhood names | ONS, House of Commons Library |
| `epc_matches/YYYY.parquet` | Floor area, rooms, rating, build period, UPRN per sale since 1995, one file per sale year (no EPC addresses) | MHCLG EPC, matched locally |
| `uprn_coords.parquet` | House coordinates for matched UPRNs | OS Open UPRN |
| `schools/*.parquet` | Schools register, Ofsted outcomes, school census | DfE GIAS, Ofsted, DfE |
| `naptan.parquet` | Bus, tram and rail stops | DfT NaPTAN |
| `stop_lines.parquet` | Bus and tram lines serving each stop, with main destinations | DfT Bus Open Data Service, TfGM (GTFS) |
| `noise/*.png` | Road (`lden_`), rail and aircraft noise map tiles (Lden, 10 m) | Defra Round 4 |
| `amenities.parquet` | Places in six categories (attractions, services, food & drink, leisure, shopping, healthcare) | OpenStreetMap via Geofabrik |
| `ground/shrink_swell.parquet` | Clay shrink–swell class per 5 km hexagon | BGS GeoSure 5 km hex grid |
| `ground/coal_*.wkb` | Coal mining Development High Risk Area and the rest of the Coal Mining Reporting Area (British National Grid) | Coal Authority (Mining Remediation Authority) |
| `flood/*.png` | Flood risk map tiles: rivers and sea, surface water (10 m) | Environment Agency, NaFRA 2025 |

## Updating

```bash
.venv/bin/python -I update_data.py                                  # sales, schools, stops
.venv/bin/python -I update_data.py --epc ~/Downloads/domestic-csv.zip   # + new EPCs
.venv/bin/python -I update_data.py --uprn                           # + new house coordinates
```

Only what changes is downloaded: this year's and last year's Land Registry files (older years
never change), the newest schools register and NaPTAN. With `--epc`, only this year's and last
year's certificates are read from the zip. Then the extracts are refreshed and the site rebuilt.
Commit `data/extracts/` afterwards. New Ofsted or school census releases: update their URLs in
`download_data.sh` and run `make_extracts.py schools census` after downloading.

To rebuild layer 2 from scratch: `./download_data.sh` (≈7 GB), download the EPC bulk zip by
hand (GOV.UK One Login, https://get-energy-performance-data.communities.gov.uk/) into
`data/raw/epc/`, then `.venv/bin/python -I extract_epc.py` (~20 min) and
`.venv/bin/python -I make_extracts.py epc uprn`.

## Publishing

`.github/workflows/publish-site.yml` builds the site from `data/extracts` and deploys it to GitHub
Pages. It runs only when started by hand. Read `LICENCES.md` first.

Covered: the 10 Greater Manchester boroughs and ceremonial Cheshire (Cheshire East, Cheshire West
and Chester, Warrington, Halton). To add an authority, add its code to `REGIONS` in `pipeline_common.py`,
its name to `LADS` in `download_data.sh` and its NaPTAN area code to the NaPTAN loops, then
rebuild layer 2.

Schools: each area lists its 3 nearest state primary, 3 nearest state secondary and 2 nearest
private (independent) schools by straight-line distance from the area's centre (not official
catchments). Grades come from the latest Ofsted inspection: report-card grades (from Nov 2025) or
the older 1–4 grades. Most well-known private schools are inspected by the Independent Schools
Inspectorate (ISI), which publishes no grades; those show as "Inspected by ISI".

Nearest-school zones (map layer): for each state primary or secondary, the part of the covered
areas closer to it in a straight line than to any other school of that phase (a Voronoi diagram,
built in `build_data.py` with shapely into `site/zones.js`). Official catchment areas are not
published as open data: most councils here allocate places by distance, and the cut-off changes
every year. Junior-only schools, selective grammar schools and 14–19 schools are left out;
faith and single-sex schools are kept but flagged, since they often admit by other criteria. Drawn as outlines; clicking a
school outlines its own zone, and house popups list the nearest state primary and secondary.

Floor area, rooms, EPC rating and build period come from Energy Performance Certificates. A
sale is matched to a certificate with the same postcode and the same house/flat numbers (or
house name); about 98% of sales match. "Rooms" are habitable rooms, not bedrooms. Price per m²
uses the certificate's total floor area.

Sale history: the page analyses sales from 2023 (`SALES_FROM` in `pipeline_common.py`). Older years
(1995–2022) are only used for each home's price history, shown when a house is clicked: every
Land Registry sale of the same postcode + flat/house + street, with % change between sales.

Price per m² over time: mean £/m² per area, year (1995 onwards) and property type, for standard
sales with an EPC floor area (`site/trends.js`, stored as sums and counts so any selection combines
exactly). Sales before 2008, when EPCs started, use the home's first certificate. Values under
£300 or over £20,000 per m² are left out.

Coal mining: the Coal Authority's (now Mining Remediation Authority) Development High Risk Area and
Development Low Risk Area, which together make the Coal Mining Reporting Area (`fetch_ground.py`).
Each home is in a high risk area (recorded mine entries or shallow workings that may affect the
surface), elsewhere in the reporting area (low risk), or outside the coalfield. Shown on house
popups, in the sales table's Ground column, per area, and as a map layer (`site/coal.js`).

Clay shrink–swell: the British Geological Survey's GeoSure 5 km hex grid (shrink–swell layer: low,
moderate, significant). BGS only offers it through a download form, so download the GeoPackage zip
from bgs.ac.uk/datasets/bgs-geosure-5-km-hex-grid by hand and save it in `data/raw/ground/`;
`make_extracts.py ground` keeps the hexagons over the covered areas. It is a 5 km overview, not
the ground under a home, and the site says so wherever it appears.

School results: DfE institution-level data from Explore Education Statistics (`make_extracts.py
performance`): KS2 (end of primary) % meeting the expected and higher standard in reading, writing
and maths; GCSE Attainment 8 and % grade 5+ in English and maths (Progress 8 is suspended for
2024/25 and 2025/26). Compared with the England average for state mainstream schools.

Commute: door-to-door minutes from each neighbourhood's centre to Manchester city centre (St Peter's
Square, Piccadilly Gardens or Exchange Square) by bus, Metrolink or train, for a weekday morning
(`make_extracts.py commute`: a reverse connection scan over the BODS North West timetable and the
Rail Delivery Group's Darwin timetable; quickest of arrivals by 08:00, 08:10 … 09:00; walking at
4.8 km/h up to 1 km to a stop or 2 km to a station; 1 minute to change between buses/trams, 3 at a
station). The Darwin file comes from the Rail Data Marketplace (free account, product "Darwin
Timetable Files"): download the newest `*_v8.xml.gz` into `data/raw/rail/` on a normal weekday and
set `COMMUTE_DATE` to that date. Also buses and trams per hour within 400 m, 7–9am.

Crime: police.uk street-level crime for Cheshire (last 12 months per neighbourhood by type, per 1,000
residents from Census 2021). Greater Manchester Police has not published street-level crime since
2019, so every area also shows its council's ONS recorded crime rates against England.

Who lives here: Census 2021 per neighbourhood (`make_extracts.py census2021`): age, households,
tenure, cars, travel to work (during lockdowns), qualifications, occupations, health and ethnic
groups, against the Greater Manchester & Cheshire average.

Homes & costs: price growth from repeat sales of the same home (median % a year, sales at least 4
years apart), homes sold per 100 households a year, EPC energy (share C or better, main heating,
running costs on certificates since 2023; per home: the certificate's running costs, heating, potential
rating, solar), council tax bands per neighbourhood (VOA) and charges per band (MHCLG 2026/27), and
gigabit broadband (Ofcom, by postcode).

Environment & safety: Defra background NO2 and PM2.5 (1 km, 2026), DfT injury collisions (last 5
years: severity, pedestrians, cyclists), conservation areas and listed buildings (planning.data.gov.uk),
all also as "More on map" layers (`site/layers.js`). GP surgeries carry their CQC rating.

School admissions: DfE primary and secondary applications and offers (school level, September 2026
entry; `make_extracts.py admissions`): places, families who put the school first and how many of them
got a place. Shown in school popups and lists, the area finder and the comparison.

Find areas for me: pick a budget, a maximum commute time and how important each factor is (schools,
crime, quiet, flood, deprivation, families, shops & parks, transport, price growth, broadband, air).
Each neighbourhood is ranked against all others on each factor (0–1), the ranks are averaged with the
chosen weights into a 0–100 match score, the map is coloured by it and the top 10 are listed.
Compare: up to 3 neighbourhoods side by side. The whole view (filters, layers, priorities, compared
and selected areas) is kept in the address (#v=…), so "Copy a link to this view" shares it.

Flood risk: the Environment Agency's National Flood Risk Assessment (2025), rivers and sea and
surface water, read from map tiles (`fetch_flood.py`) at each home's 10 m square (taking the highest band nearby
mostly picks up roads, where surface water runs). Bands are annual chances of flooding:
high > 3.3%, medium 1–3.3%, low 0.1–1%, very low < 0.1%. The map can overlay both maps live.

Amenities: places from OpenStreetMap (`make_extracts.py amenities` reads the Geofabrik county
extracts in `data/raw/osm`). Shown as a map layer when zoomed in, and each area lists its nearest
supermarket, GP, pharmacy, dentist, park and playground, and the number of places to eat and drink
within 800 m. OpenStreetMap is edited by volunteers, so coverage and opening hours vary.

Noise: Defra's modelled road-traffic, rail (trains and Metrolink) and airport noise (Round 4,
2021, Lden) read from map tiles at each home's 10 m square (`fetch_noise.py`). Areas show the
share of homes sold at 55 dB or more from each source; the map can overlay each of Defra's noise
maps live. The airport map only covers the airports' own contours (Manchester and Liverpool here),
and 2021 flights were still below pre-Covid levels, so it likely understates today's noise.

Schools also show pupil numbers, capacity, free school meals, first language and pupils' ethnic
groups from the January 2026 school census (state schools; private schools report totals only).

Transport: each area shows its nearest rail station and Metrolink stop and the number of bus
stops within 400 m of its centre (straight-line). The map can be coloured by distance to the
nearest train or tram stop. Stop locations only: no timetable or service frequency.

Only standard residential sales (Price Paid category A) are used. Sales are matched to
an LSOA through their postcode.

## Licences

See `LICENCES.md`.
