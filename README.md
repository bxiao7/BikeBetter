# BikeBetter · Toronto

A browser website that compares the fastest bike route with the route chosen for
the rider's style (Beginner, Intermediate, or Confident), using recorded cyclist
collisions relative to how many people ride each street, bike lanes, and the current
Toronto hour, and shows each route's ETA and a score. Built for Future Legends UofT
2026.

Read [AGENTS.md](AGENTS.md) for the shared teammate/agent handoff and
[the original specification](docs/bikebetter-spec.md) for the product brief.

**Beta scope: routing only.** Google sign-in, bike rentals, Stripe payments, rewards,
and missing-bike reporting are kept in the repo but unhooked from the running app, so
the beta is just the map and routing. `/rentals`, `/missing`, and the payment/reward
APIs return 404, and the navbar shows a "Routing beta" badge. Set
`BIKEBETTER_ENABLE_ACCOUNTS=1` (or call `create_app(accounts=True)`) to wire the
account features back in. See the beta-scope note in AGENTS.md.

## Run the website

Python 3.11 or newer is recommended. The frontend is one `index.html`: Leaflet
1.9.4 from its CDN, plain JavaScript, and CSS. There is no frontend build step.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python prepare_data.py
.venv/bin/python app.py
```

Open **http://127.0.0.1:5001**. Click two map locations, or search a local landmark
or street intersection. Change the riding style (Beginner, Intermediate,
Confident) to recalculate; routes always use the current Toronto hour (there is no
time-of-day control and no forecasting). A third map click starts a new route. The sample ride is a real
calculation, never a canned response.

The first data build requires internet and can take several minutes. It downloads
the official KSI CSV, every Toronto Police collision record involving a bicycle, the
street graph from OpenStreetMap for the map area (see Map coverage), Toronto's cycling
network, and the City's bicycle counts (intersection turning-movement counts and
permanent counters). Subsequent builds reuse the local source files and graph. Route requests
and place searches make **no external API calls**.

```sh
.venv/bin/python prepare_data.py --refresh       # Refresh City and police data, reuse graph
.venv/bin/python prepare_data.py --refresh-graph # Refresh OSM graph
.venv/bin/python scripts/export_routing_bundle.py # Write the committed bundle and reports
.venv/bin/python scripts/check_data.py           # Sanity checks against the committed build
.venv/bin/python -m pytest -q
```

`requirements-lock.txt` records the exact Python versions used for verification;
install that file instead of `requirements.txt` for a pinned environment.
The verified build passes the full pytest suite and the desktop/mobile browser
smoke checks described below.

Restart Flask after rebuilding data. Use `HOST=0.0.0.0 PORT=5001` before the run
command to make the development server reachable on your local network. The
repository contains a working website, but pushing to GitHub does not deploy
Flask. A public host must install requirements, run the data build, retain the
generated `data/processed/toronto.pkl`, and serve `app:create_app()` with a WSGI
server. Do not use Flask's development server for a public deployment.

## Live traffic overlay (optional, HERE)

A **Live traffic** switch on the map draws HERE's current congestion, road
closures, and incidents over the downtown map. Routes, route costs, and the
collision model never use it, and route requests still make no external calls.
While the switch is on, the server's cached snapshot also feeds the traffic part of
the route score (see Route score) without calling HERE. The overlay is **off
until someone turns the switch on**.

```sh
cp .env.example .env      # then set HERE_API_KEY; .env is git-ignored
.venv/bin/python app.py   # the dev server loads .env; deployments set real variables
```

| Variable | Default | Purpose |
| --- | --- | --- |
| `HERE_API_KEY` | none | Server-side HERE key. Never sent to the browser or logged. |
| `HERE_MONTHLY_BUDGET` | 2500 | Hard cap on HERE calls per month. **Placeholder:** set it to your real free allowance (HERE platform → profile icon → Billing & Usage). |
| `HERE_FIXTURE_DIR` | none | Serve saved `here_flow.json` and `here_incidents.json` instead of calling HERE. Costs no budget; for UI work. Overrides the key. |

Without a key or fixture directory the switch reports that live traffic is not
available and no HERE calls are made. HERE HTTPS requests supplement Python’s
system certificate store with the `certifi` CA bundle, including on macOS installs
with missing system roots. Certificate and hostname verification remain enabled.

### How it protects the HERE quota

- The browser only calls `GET /api/traffic`. Flask keeps **one in-memory snapshot
  for every viewer**, and browser polling revalidates with an `ETag` (usually a
  `304`), so viewers do not multiply HERE calls.
- Feeds refresh **only when someone is viewing the overlay**: flow every 5 minutes
  and incidents every 10. The intervals double once 50% of the month's budget is
  used and quadruple at 80%. A daily cap (15% of the monthly budget) stops a
  runaway day. Only one refresh runs at a time.
- The counter lives in `data/here_usage.json` (a counter only, never HERE data).
  If that file is unreadable the cache **fails closed** and makes no calls. Failed
  attempts count against the budget, back off, and after 3 consecutive errors
  pause refreshing for 15 minutes. A rejected key (401/403) turns it off until the
  server restarts. When the budget is spent the last snapshot stays visible,
  marked stale.
- HERE data is held **in memory only**: no archive and no copy on disk.
- Use the real key on one demo instance. Teammates should set `HERE_FIXTURE_DIR`
  so UI work costs nothing. Fixture files are HERE data: keep them in the ignored
  `data/` folder and never commit them.

### Limits to keep in mind

- HERE's flow comes from connected-car probes: it describes **car traffic**, not
  cyclists. `jamFactor` measures congestion, not danger, and no HERE incident type
  identifies cyclist crashes. Only flow with `jamFactor` ≥ 2, or closed, is drawn
  (`MIN_JAM_FACTOR` in `traffic.py`).
- HERE's developer terms are reported to restrict caching results and serving one
  response to many users. We have **not verified which terms apply to this
  account**; confirm them before any public launch.
- The overlay shows "Traffic data © HERE" while on. Confirm HERE's exact
  attribution requirements before launch.
- The 2,500 default is a placeholder; the real Traffic allowance is unconfirmed.
- Coverage is the same downtown bounding box as the routing graph.
- **Run one server process.** The cache and its call counter live in one process's
  memory (threads are fine). Several worker processes would each keep their own
  snapshot and count, multiplying HERE calls and undercounting the budget.
- The monthly and daily counters roll over on UTC dates, which may not match HERE's
  billing cycle. Leaving the overlay on around the clock would use roughly 430
  calls a day at the base intervals, so the daily cap and stretched intervals are
  what keep a month within budget.

## Bike thefts and bike parking

- **Bike theft layer.** The map draws purple dots for bicycle thefts reported to the
  Toronto Police Service, with a **Bike theft** switch in the legend. Hover a dot for
  its year and premises type. The file (`static/bike-thefts.json`, about 1,400
  points) keeps only coordinates, year, and premises type, never the police event id.
  It is the police "Bike Theft" category of *TPS Crime App YTD*: year to date, so
  nearly all points are from 2026, and locations are approximate as published.
  Counts say nothing about how likely a theft is at a given rack.
- **Yellow path to bike parking.** Every route now shows the blue route from the
  start to the destination, and a yellow path on the map from the destination to
  the **nearest bike parking** (a note in the results panel gives its distance and time). The nearest spot is by riding distance along the
  same street graph (within 1.5 km), not straight-line distance. If a spot is within
  30 m of the destination pin, the destination counts as having parking: there is no
  yellow path, and the card says so. Parking is chosen the same way for every riding
  style and never changes the blue routes or their scores. Where the yellow path
  retraces the blue route, the blue line stays on top with yellow edges.
- **Parking data** (`static/bike-parking.json`, about 13,700 existing spots in the
  map area) combines four City of Toronto Open Data sets: street bike rings, bike
  racks, high-capacity outdoor parking, and indoor bike stations. Removed and
  proposed spots are dropped. A spot is used only if a street node is within 90 m;
  the last stretch is a straight line.
- **Refreshing.** Run `.venv/bin/python scripts/build_bike_data.py` (needs internet)
  to rewrite both files, then commit them. The app never downloads these itself. If
  `static/bike-parking.json` is missing, routes simply omit the yellow path.
- **API.** `POST /api/route` adds `parking`: `null` with no parking data; otherwise
  `{at_destination, spot: {lat, lng, kind, capacity} | null, distance_m,
  duration_s, geometry}`. `geometry` is `null` when the spot is at the destination
  or none was found (`spot: null`).

Sources: Toronto Police Service (Open Government Licence – Ontario) and City of
Toronto Open Data. The City's parking datasets do not state a licence in the data
portal, so they are credited as City of Toronto Open Data. The map's attribution line
carries both credits.

## Basemap configuration

CARTO changed its service in September 2026: **Positron now requires a basemap
API key**. Without one, the website uses muted OpenStreetMap tiles so there is
no CARTO watermark. To use the specified Positron basemap, get your own key from
[CARTO](https://carto.com/basemaps/apikey/) and start the server with
`CARTO_BASEMAP_KEY` set in the environment. Never commit your key. This is a
browser-visible key; restrict its allowed website referrers in CARTO's dashboard.

Tiles, Leaflet, and Google Fonts need internet. The browser requests only its
map viewport and keeps normal HTTP caching and visible provider attribution.
No bulk or offline tile downloads. See [OSM's tile usage policy](https://operations.osmfoundation.org/policies/tiles/).

## Data and API

The December 28, 2026 build contains:

| Measure | Count |
| --- | ---: |
| Person rows in the City's KSI CSV | 21,017 |
| Distinct cyclist-involved KSI collisions citywide | 940 |
| Police-reported cyclist collisions citywide, every severity (2014 on) | 13,658 |
| Cyclist collisions inside the map after merging the two | 8,023 |
| ... of which KSI (killed or seriously injured) | 533 |
| ... placed on an intersection (within 30 m of a graph node) | 7,889 |
| Street graph nodes / directed edges | 22,327 / 54,291 |
| Intersections (junctions) / street segments | 15,159 / 21,283 |

KSI records span 2006 to November 25, 2026, and police all-severity records 2014 to
September 30, 2026. Counts will change when sources are refreshed. The page footer
shows when the data was last updated (the day the stalest source was downloaded).

### Map coverage

The map runs from just west of Islington Avenue (longitude −79.535) to the Don Valley
(−79.346) and from the lake to St. Clair (latitude 43.627 to 43.699). Until December
2026 it stopped near Roncesvalles (−79.445); the west edge was moved so that Bloor
Street West through Etobicoke is covered. `MAP_BOUNDS` in `prepare_data.py` sets the
box and `--refresh-graph` downloads it.

### Lane corrections

The City's cycling-network file lags the street. On December 28, 2026 it still listed
a cycle track on **Bloor Street West between Clissold Road and Royal York Road**
(the stretch just east of Islington Avenue), which the Province removed between
October 13 and October 30, 2026; the file was last refreshed on November 16 and its
Bloor West rows are identical to September's. Until the City catches up,
`lane_corrections.json` overrides the lane type on that stretch (42 directed edges,
1.1 km of street), citing the provincial announcement and news reports. A corrected
edge has no lane today but keeps its history: it is still a protected lane in a model
built for a year before 2026. `scripts/check_data.py` reports a correction as redundant
once the City's file agrees, and the entry should then be deleted. The ridership
estimate on that stretch still reflects counts taken while the lanes were there.

- `GET /api/health`: readiness, graph size, collision counts, coverage, build date,
  `data_updated` (when the stalest source was downloaded), and `latest_collision_date`.
- `POST /api/route`: the fastest (`direct`) route and the route chosen for the
  rider's style (`safer`, from `level`: 1 Beginner, 2 Intermediate, 3 Confident). Each
  has geometry, metres, seconds, `collisions_total` (distinct recorded cyclist
  collisions of any severity within 30 m of the route), `ksi_total` and `ksi_fatal`
  (the KSI subset), `lane_share` (`protected` and `painted`, as shares of length),
  `risk` (see below), and a `safety` score. Also `selection` (how the route was
  chosen), KSI collision points, and snapped coordinates. The optional boolean
  `traffic` asks for live traffic to be included in the score; `traffic_used` reports
  whether it was. Sending `traffic` never calls HERE.
- `GET /api/places?q=...`: local landmark/intersection search; not arbitrary
  address geocoding and no third-party geocoder.
- `GET /api/config`: browser basemap configuration.
- `GET /api/traffic`: opt-in live HERE overlay (compact flow and incident GeoJSON
  plus status and call budget), served from the server's cache and `ETag`
  revalidated. `/api/health` also reports a `traffic` block without calling HERE.
- `GET /static/collisions.json`: every published collision point (coordinates, year,
  and severity: `fatal`, `serious`, `injury`, or `pdo` for property damage only).
  These load independently of the routing endpoint and remain visible if routing
  fails.

```sh
curl http://127.0.0.1:5001/api/health
curl http://127.0.0.1:5001/api/route \
  -H 'Content-Type: application/json' \
  -d '{"origin":[43.6629,-79.3957],"destination":[43.6487,-79.3715],"level":2,"hour":8,"city":"toronto"}'
```

Request coordinates are `[latitude, longitude]`; returned GeoJSON coordinates
are `[longitude, latitude]`. Inputs more than 250 m from a graph node are
rejected. Both paths respect the cached directed graph and retain the geometry
of the selected parallel edge. Duration uses 14 km/h. Pins move to the actual
street nodes; the connection from a clicked point to that node is not routed.

### How routes are chosen, in one paragraph

BikeBetter compares the fastest route with a route for your riding style. For every
intersection it counts police-reported collisions involving a cyclist and divides by
an estimate of how many people ride through it, so a busy street is not marked down
just for being busy. Serious and fatal collisions count more, older ones count less,
and collisions from before a bike lane was built count half. One collision on a quiet
street says little, so each intersection's rate is pulled toward the average for
similar intersections: the same kind of street with the same kind of bike lane. A
Beginner route prefers bike lanes and intersections with fewer recorded collisions per
rider, and is never more than 25% longer than the fastest route (10% for Intermediate);
Confident riders get the fastest route. Ridership is counted on about a third of the
map and estimated on the rest. All of this describes past records; it does not predict
what will happen on a ride.

### The model (`ridership-risk-v4`)

**Risk per intersection** (`risk.py`). Graph nodes within 25 m form one junction, so
a divided road's four nodes are one intersection. Each collision belongs to the
junction of the nearest node within 30 m. For each junction:

```text
rate = (weighted collisions + a) / (daily bicycles + a / stratum rate)
```

- *Weighted collisions.* Killed or seriously injured counts 3, other injury 1,
  property damage only 0.5. The weight halves every 6 years of age. A collision from
  before the junction's bike lane was built or upgraded (where the City gives a year)
  counts half. A collision within two hours of the trip's hour counts double.
- *Daily bicycles.* The estimated bicycles entering the junction on an average day
  (see Estimated bicycle ridership).
- *Shrinkage.* The stratum is the junction's road class (the busiest street meeting
  there) and bike-lane type. `a` = 2: the stratum's rate carries the weight of two
  ordinary injury collisions. So a single injury collision can raise a junction to at
  most 1.5 times its stratum's rate however few people ride there, a junction with no
  collisions and few riders sits at its stratum's rate rather than at zero, and a
  junction with many riders and few collisions earns a low rate. The stratum rates are
  pulled toward their road class, and the road classes toward the whole map, by the
  same formula (strength 5), so laneways and paths, which have almost no records, are
  not read as free of risk.

`relative risk` is the rate divided by the ridership-weighted mean rate of the map:
1.0 is an average intersection crossing. On the current map it runs from 0.11 (5th
percentile) to 1.6 (95th), and the strata sit where you would expect: local streets
about 0.3, collectors 0.5 to 0.9, arterials 1.0 to 2.2, with protected lanes below
unprotected streets of the same class (minor arterials 1.04 against 1.37) and painted
lanes on arterials highest of all (about 2.1). That is a
description of these records, not evidence about what lanes cause.

**Route cost** (`routing.py`).

```text
cost = Σ streets  length × lane factor   +   Σ intersections entered  risk_m × relative risk
```

| Style | `level` | Protected / painted lane factor | `risk_m` | Longest detour |
| --- | ---: | ---: | ---: | ---: |
| Beginner | 1 | 0.6 / 0.8 | 20 m | 25% |
| Intermediate | 2 | 0.8 / 0.9 | 7 m | 10% |
| Confident | 3 | none: the fastest route | 0 | 0% |

A lane factor of 0.6 means a metre on a protected lane counts as 0.6 m. `risk_m` is
the metres of riding one average intersection crossing is worth: a Beginner will ride
40 m further to avoid a crossing with three times the average rate. The **direct**
route is pure distance. If the best-cost route is longer than the limit, the lane and
risk terms are scaled back together (five bisection steps) until it fits. Any trip
may go at least 150 m further, because a quarter more of a short trip is not enough
to go round a block. A styled route that would score below the fastest route
is dropped for the fastest. The API's `selection` reports `style`, `same_route`,
`extra_distance_m`, `extra_distance_pct`, `detour_limit_pct`, `capped`, and
`kept_fastest`.

On 300 random trips of 1.5 to 5 km in the original map area, a Beginner route is a
median of 3.3% longer than the fastest (90th percentile 13%, never more than 25%) and
an Intermediate route 0.6% (90th percentile 5%). The limit itself was reached on 7 and
13 of those trips. On the 132 landmark trips the medians are 1.6% and 0.4%, and across
the whole widened map 3.6% and 0.9%. The previous model's worst Beginner detour was
293%. The search runs on arrays (`scipy.sparse.csgraph`); see Performance.

**Lane overrides.** `Router(..., lane_overrides={"bloor": "none"})` treats a named
corridor's lanes as absent (or as `painted` / `protected`) in the route cost, the lane
share, and the risk strata. Corridors are listed by street name in
`ridership.CORRIDORS` (Bloor, Yonge, University). The graph is not modified, so a
with/without view is two routers on one graph. An override does not change the
ridership estimate, which still reflects the street as it was counted.

**Counting.** `collisions_total` and `ksi_total` count distinct collisions within
30 m of any node on the route, including the origin. They are raw counts and rise with
ridership: a Beginner route passes more recorded collisions than the fastest route on
30% of trips, because it uses busier streets, while passing fewer per rider.
The page therefore leads with the per-rider comparison (`risk.relative`, the sum of
relative risk over the intersections entered), shows the raw counts beside it, and
adds "(more in total)" whenever the route with fewer per rider has the higher count.

### Route score

Each route card shows the ETA as its largest text, then a **score out of 100**
(`scoring.py`):

```text
score = 100 − collision penalty − lane penalty − traffic penalty, clamped to 0–100
```

- **Collision penalty:** 30 × `risk.ratio`, capped at 60. `risk.ratio` is the
  route's relative risk per km (routes under 1 km are divided by 1 km) as a multiple
  of what riders typically meet on this map, which is the ridership-weighted average
  over every street. A typical route loses 30 points.
- **Lane penalty:** 15 × the share of the route with no bike lane. A painted lane
  counts as half a protected one.
- **Traffic penalty:** only when the **Live traffic** switch is on and the server
  already holds fresh HERE data. The share of the route that runs along roads HERE
  reports as congested (`jamFactor` ≥ 4, matched within 15 m, ignoring crossings
  shorter than 40 m) times 30. Closed roads are ignored: a closure to cars says
  nothing about a bike. A route request never calls HERE.
- The score **compares routes; it is not a prediction.** It inherits every limit
  below. On the 300 random trips the fastest route scores a median of 56 (29 to 87)
  and the Beginner route 69 (31 to 92). Hover a score to see the points lost to each
  input.
- There is no time control and no forecasting. The website requests the current
  **Toronto** hour, read fresh on every route request.

### Collisions of every severity

`collisions.py` adds the Toronto Police Service *Traffic Collisions* open data: every
reported collision flagged as involving a bicycle, 2014 to September 2026 (13,658
records citywide, Open Government Licence – Ontario). `sources.py` pages through the
service 2,000 rows at a time and fails if the row count or the schema is not what it
expects. Against the KSI data it adds injury and property-damage-only collisions, about
15 times as many events inside the map.

- **Severity is coarse.** The police data has only yes/no flags, giving `fatal`,
  `injury`, or `pdo` (property damage only, including fail-to-remain). `major` (serious
  injury) comes only from a matching KSI record.
- **Locations are offset to the nearest intersection** by the police for privacy, and
  871 records (6%) have no coordinates. Mid-block collisions therefore sit on an
  intersection. KSI locations are not offset.
- **The two datasets share no identifier.** A serious collision since 2014 is in both,
  so they are deduplicated on what they do share: the same date, the same hour (± 1),
  and within 500 m, nearest first, one to one. Two fatal records on the same date and
  hour match up to 1.5 km apart, and a KSI record may pair with a police record that
  has no coordinates when exactly one shares its date and hour. A matched pair is one
  record with the KSI location and severity. This matches 493 of the 530 cyclist KSI
  collisions since 2014 (93%; median 8 m apart, 99% within 465 m) and 31 of the 36
  police fatal records. The 37 unmatched KSI records stay as KSI-only records, so at
  worst a few dozen events are counted twice among about 13,000. Police records without
  coordinates that match nothing (843) cannot be mapped and are dropped.
- Police event ids never leave the git-ignored `data/` folder. The public bundle
  carries coordinates, year, hour, and severity only.

Inside the current map this gives 8,023 cyclist collisions: 29 fatal, 506 serious,
5,334 other injury, 2,154 property damage only.

### Estimated bicycle ridership

`ridership.py` estimates the two-way daily bicycle volume on every street segment, at
the level of the latest count year.

1. **Counts.** The City's turning-movement counts record the bicycles entering an
   intersection from each side, on one day, for 8 hours (to 2023, manual) or 14 hours
   (from September 2023, video). Counts from 2010 on are used (15,420 citywide, 2,051
   sites on the map); a zero before 2014 is dropped because bicycles were not recorded
   in every study then.
2. **Scaling to an average day.** Each count is divided by the share of a day's cycling
   inside its counting hours (48% for the 8-hour windows, 82% for 14 hours), its
   month's factor (January 0.37 to July 1.52), and its weekday factor. All three come
   from the City's permanent counters.
3. **A common footing.** A Poisson model fitted on sites counted more than once gives
   each year a citywide level and puts the manual counts on the video counts' scale
   (manual counts see about 17% fewer bicycles).
4. **Streets.** A segment joins two neighbouring junctions. A leg's volume is twice
   the bicycles that entered from it (once on a one-way street).
5. **Gaps.** A segment with no count takes the distance-weighted average of counted
   segments on the same named street within 750 m (`same_street`), else the median for
   its road class and lane type, adjusted by counted segments within 800 m (`class`).

Every edge carries `bike_volume` and `volume_source` (`measured`, `same_street`,
`class`, or `junction` for the few metres inside an intersection), and every node its
junction's entering volume and whether that was `measured` or `estimated`.

Coverage and quality on the current map (full report: `docs/data-quality.json`):

| Measure | Value |
| --- | ---: |
| Street length with a count on it | 24% |
| ... estimated from the same street | 21% |
| ... estimated from road class, lane type, and nearby counts | 48% |
| Collisions at a junction with its own count | 78% |
| Hidden-count test: typical error, all estimates | × 1.6 |
| ... within a factor of 2 | 63% |
| ... rank correlation with the hidden counts | 0.85 |
| ... class-based estimates alone: typical error | × 2.8 |

(The remaining 6% of length is the short links inside intersections.) The hidden-count
test removes a fifth of the counted sites at a time and predicts them from the rest.
Class-based estimates are rough and read about 40% high where tested. Permanent
counters read higher than the one-day counts beside them (intersection counts are about
70% of the counter at the 11 places with both), so intersection counts are the common
yardstick and a counter only fills a segment that has no count, scaled to match.
**Ridership figures are estimates, not measurements, on three quarters of the map**,
and coverage is thinner in the western extension than downtown.

### Backtest

`scripts/backtest.py` builds each model from data up to a cutoff year (2014, 2016,
2018) and scores its routes on the collisions that came after. For the new model, "up
to the cutoff" means collisions, bicycle counts (`routing-data/backtest-counts.json.gz`),
and the bike lanes that existed then. It runs from committed files; results are in
`docs/backtest-results.json`.

Three sets of trips: 300 random pairs 1.5 to 5 km apart inside the original map area,
the 132 landmark pairs, and 300 random pairs across the whole widened map (298
routable). The first two are the sets the targets were set on. The street graph was
downloaded again when the map was widened, so the random pairs follow the same rule in
the same area but are not the identical pairs of the first run, whose results on the
original graph are kept in `docs/backtest-results-original-map.json` (Beginner 0.74 to
0.81 there). No parameter was changed between the two runs.

The primary metric is the **ridership-adjusted collision rate**: held-out collisions
of every severity within 30 m of the routes, per million estimated bicycle-km ridden
on the streets they use. All figures are ratios to the fastest route on the same
pairs, with 95% bootstrap intervals over pairs.

| Cutoff, pairs | Beginner, new model | Intermediate, new model | Beginner, previous model |
| --- | ---: | ---: | ---: |
| 2014, original area | 0.76 (0.72–0.79) | 0.81 (0.78–0.85) | 1.00 (0.98–1.03) |
| 2014, landmarks | 0.83 (0.78–0.88) | 0.88 (0.83–0.93) | 0.98 (0.93–1.04) |
| 2014, whole map | 0.78 (0.74–0.82) | 0.84 (0.81–0.87) | 1.00 (0.98–1.03) |
| 2016, original area | 0.73 (0.70–0.76) | 0.79 (0.76–0.82) | 1.00 (0.97–1.03) |
| 2016, landmarks | 0.82 (0.77–0.87) | 0.84 (0.79–0.89) | 0.99 (0.92–1.05) |
| 2016, whole map | 0.75 (0.71–0.79) | 0.82 (0.79–0.86) | 1.00 (0.97–1.03) |
| 2018, original area | 0.72 (0.68–0.75) | 0.79 (0.76–0.83) | 0.98 (0.95–1.02) |
| 2018, landmarks | 0.80 (0.75–0.86) | 0.85 (0.80–0.90) | 0.99 (0.93–1.06) |
| 2018, whole map | 0.74 (0.70–0.78) | 0.83 (0.79–0.86) | 0.94 (0.91–0.97) |

Against the three targets set for this work, on held-out years:

- **Beginner has a lower ridership-adjusted rate than the fastest route, with an
  interval that excludes no difference: met** at every cutoff on every set of pairs
  (17% to 28% lower).
- **Beginner lane share at least that of the fastest route: met.** It is 15 to 21
  points higher (for example 47% against 26% at the 2018 cutoff), where the previous
  model was 2 to 9 points lower.
- **Intermediate shows a measurable benefit: met** (12% to 21% lower, intervals
  exclude no difference) for a median detour under 1%.

Checks on that result:

- *KSI collisions only.* Beginner is 18% to 27% lower and Intermediate 12% to 19%
  lower. Every interval excludes no difference, but they are wide (the widest reaches
  0.99), and on the original graph Intermediate's interval on the landmark pairs
  included no difference at all three cutoffs. Treat the KSI result for Intermediate
  as suggestive.
- *No ridership adjustment at all.* Beginner routes pass 16% to 28% fewer held-out
  collisions per km than the fastest route. The result does not depend on the
  ridership denominator.
- *Ridership as estimated at the cutoff*, in place of today's: 22% to 34% lower. The
  result does not come from today's ridership being higher on streets that got lanes
  after the cutoff.
- *Rider-weighted rate* (each collision counted as 1 / the bicycles through its
  intersection): 13% to 29% lower.
- *The previous model* passes fewer collisions per km (0.82 of the fastest route's at
  the 2016 cutoff) but no fewer per rider (1.00): it found emptier streets.

What the backtest cannot show:

- It compares routes on recorded collisions near them. It does not measure injuries
  avoided, and a recorded collision is counted for every route that passes it.
- The intervals resample pairs. Routes overlap and collisions are few at any one
  place, so the true uncertainty is wider than the intervals.
- Lane share is measured on today's cycling map, and the primary metric's ridership
  is today's estimate.
- Ridership is an estimate on most streets, typically off by a factor of 1.5.

### Choosing the parameters

Parameters were chosen on **inner validation splits** only: for each cutoff, the model
was built from data up to two years before it and scored on those two years. The
held-out years of every cutoff were opened once, after the parameters were fixed.

- *Half-life, prior strength, pre-lane discount.* Chosen for predicting where the
  validation years' collisions fell (Poisson likelihood per junction). The junction
  model beat a stratum-only model by a wide margin at every cutoff. The half-life
  barely matters (3, 6, 10 years, or none); 6 was kept. The best prior strength fell
  from 4 to 0.5 as data grew; it is held at 2 so that one collision cannot dominate,
  which the brief requires and which costs little likelihood. The **pre-lane discount
  is a judgment, not a fitted value**: the likelihood slightly preferred no discount,
  but it predicts counts, and counts can stay level after a lane is built while
  ridership rises. Routes were insensitive to all three (the validation rate moved
  less than 2%).
- *Lane factors and `risk_m`.* A grid of 20 settings, scored on the validation years
  with the primary metric. The lane preference alone and the risk term alone each
  lowered the rate by 8% to 13%; together 15% to 25%. Beyond the chosen values the
  rate barely improved and detours kept growing.
- *Detour limits* are product choices: 25% and 10%.
- *Time-of-day boost.* Kept from the previous model. On validation years it made
  almost no difference to predicting where collisions at a given hour fell (−0.014,
  +0.005, +0.028 log-likelihood per collision).

Known leakage and soft spots:

- **One setting is used at every cutoff**, and it was read off all three inner
  splits. Collisions from 2015 to 2018 informed it, and those years lie inside the
  held-out windows of the 2014 and 2016 cutoffs. The 2014 split alone picks the same
  setting, and the 2018 cutoff is free of this.
- The seasonal and hour-of-day factors for scaling counts come from permanent-counter
  data of every year, including years after a cutoff. They describe how cycling
  varies over a day and a year, not where people ride.
- The street graph, the lane geometry, and the matching of lanes to streets are
  today's. Lane status in a past year comes from the City's install and upgrade
  years; a lane with no year is assumed to have always existed, and a removed lane
  is not in the file at all.
- The model's structure was settled while looking at the inner splits. That is not
  the held-out data, but it is not independent of the same city's later years either.

### Keeping the data current

`.github/workflows/refresh-data.yml` runs every Monday (and on demand). It rebuilds
the data from the official sources, exports the bundle, refreshes parking and theft
points, reruns the backtest, runs `scripts/check_data.py` and the tests, and then opens
or updates one pull request from the `data-refresh` branch with the check report as
its description. **It never merges, never pushes to the default branch, and never
deploys**; if a check or a test fails it stops before the pull request and keeps the
reports as a workflow artifact. The street graph is refreshed monthly (the
OpenStreetMap download is cached by month). It needs "Allow GitHub Actions to create
and approve pull requests" switched on in the repository settings, and scheduled runs
only happen on the default branch. It has not run yet: it was written and its commands
were run locally, but the branch has not been pushed.

`scripts/check_data.py` compares a fresh build with the committed one:

- **Schema:** bundle version and required fields; no police event ids or collision
  dates in the public files.
- **Row counts:** collisions, KSI records, graph size, lane edges, and counted edges
  must stay within set limits of the previous build (for example collisions −3% to
  +15%), and the citywide source files must not shrink.
- **Date range:** first years 2006 and 2014; the latest collision not in the future,
  not older than 400 days, and not earlier than the previous build's; every source
  downloaded within two days in the scheduled run.
- **Data quality:** at least 85% of cyclist KSI collisions since 2014 matched to a
  police record; at least half the hidden counts predicted within a factor of 2.
- **Lane corrections:** each entry still matches a stretch; entries the City's file
  has caught up with are flagged for deletion.
- **Model targets** on the regenerated backtest. A missed target is a warning for the
  reviewer, not a blocked refresh.

### Performance

Measured by `scripts/benchmark.py` through `/api/route` from the committed bundle, as
Vercel loads it, on a laptop (`docs/performance.json`). A cold start is a fresh Python
process importing the app; Vercel adds its own start-up and runs on a slower shared
CPU, so compare the rows with each other rather than with production.

| Build | Bundle | Cold start | Beginner route: median / 90th pct / max |
| --- | ---: | ---: | ---: |
| Previous model, original map | 1.42 MB | 0.89 s | 63 / 121 / 205 ms |
| New model, original map | 1.77 MB | 0.89 s | 5 / 7 / 18 ms |
| New model, widened map | 3.10 MB | 1.21 s | 8 / 9 / 129 ms |

Routes are far inside the 1 second budget, so no faster routing method is needed: the
slowest request on the widened map took 129 ms (a trip at its detour limit, which
runs seven searches, plus the parking search). The cost of the wider map is in the
bundle and the cold start. If cold starts on Vercel become a problem, the next steps
are: keep the graph as arrays in a binary file and stop building the NetworkX graph
and Shapely lines at start-up (reading the bundle and building them is about 0.5 s of
the 1.2 s); and round coordinates to five decimals (about 1 m), which was measured to
shrink the bundle by 14%. Neither has been done.

### Previous models (historical)

`legacy_routing.py` freezes the September 2026 model for the backtest's baseline:
KSI collisions per km with no ridership, node risk within 30 m, no lane preference,
and "the shortest route scoring above 90 (Beginner) or 70 (Intermediate)" with
uncapped detours. `scripts/evaluate_routing.py` and `docs/routing-evaluation.json`
record an older comparison still, of the original and the lane-weighted v2 edge
costs on the landmark pairs. Neither chooses routes on the website.

## Limitations

- **Not a prediction.** Routes and scores describe past police records relative to
  estimated ridership. A low rate is not proof that a street is free of danger, and
  the weights are judgments, not calibrated injury probabilities.
- **Ridership is mostly estimated.** 24% of street length has a count on it. The
  rest is inferred, typically within a factor of 1.6 and sometimes much further off,
  and class-based estimates read high where tested. Counts are single days scaled to
  a year. Laneways and paths have very few counts.
- **Collisions with motor vehicles only.** Both sources record collisions involving a
  motor vehicle or streetcar (the KSI data adds dooring from 2023). Falls, streetcar
  tracks, collisions between cyclists or with pedestrians, and near misses are not in
  the data, so off-street trails look better than they may be for those.
- **Reporting.** Minor collisions are under-reported to police, and unevenly.
  Serious-injury verification can take six months or more
  ([City guidance](https://www.toronto.ca/services-payments/streets-parking-transportation/road-safety/vision-zero/vision-zero-dashboard/seriously-injured-vision-zero/)),
  so recent months look quiet. KSI reporting criteria changed in 2014.
- **Two periods.** KSI records start in 2006, all-severity records in 2014. The age
  decay makes the early years count for little, but they are not on the same footing.
- **Locations.** Police locations are offset to the nearest intersection, and 6% of
  police records have no location and are dropped. Risk attaches to intersections;
  mid-block conditions are not modelled. 134 collisions inside the map are further
  than 30 m from any graph node and affect nothing.
- **Bike lanes.** Matching lanes to streets is approximate and does not resolve
  every directional lane, parallel street, or barrier. Install and upgrade years come
  from the City's file; a lane with no year is treated as always there. The file is
  refreshed about twice a year, so a recent removal can still be shown as a lane
  unless `lane_corrections.json` says otherwise (see Lane corrections). Only the
  Bloor West removal is corrected; further removals have been announced for Bloor,
  Yonge, and University and will each need an entry until the City's file shows them.
  Halving collisions from before a lane was built is a judgment the data neither
  supports nor contradicts.
- **Lane-matching fix.** A City bikeway row with a blank low-order type (trails,
  two-way cycle tracks) was read as "no lane" before scoring-v4; it now takes its
  high-order type. On the original map, mapped lanes rose from 2,691 to 3,405 edges.
- **Time of day.** There is no ridership by hour, so the two-hour boost shifts the
  pattern of risk without knowing how many people ride at that hour.
- **Live traffic on the wider map.** The HERE overlay requests the whole map box.
  It has not been tried on the widened box, which is twice the area; check HERE's
  limits and the call budget before switching it on.
- **Coverage:** only the bounded graph is supported. A route may leave out a better
  alternative outside the box. Search covers selected landmarks and graph
  intersections rather than every Toronto address. No live closures or turn
  restrictions beyond the downloaded graph are modelled.
- **Parking and theft data:** the parking datasets lag the street and may include
  spots that are full, private-access, or seasonal; capacity is missing for most
  street rings. Theft points are reports, not a rate, and many share one location.
  Neither is live. The yellow path ignores riding style, traffic, and collisions.
- **Historical interpretation:** cyclist involvement does not mean every
  injured person in the collision was a cyclist. Counts describe reported
  collision events involving cyclists, not cyclist casualties or present danger.

## Sources and attribution

- [Toronto KSI collision dataset](https://open.toronto.ca/dataset/motor-vehicle-collisions-involving-killed-or-seriously-injured-persons/)
- [Toronto Police Service Traffic Collisions open data](https://data.torontopolice.on.ca/datasets/TorontoPS::traffic-collisions-open-data-asr-t-tbl-001/about)
  (Open Government Licence – Ontario)
- [Toronto turning movement counts](https://open.toronto.ca/dataset/traffic-volumes-at-intersections-for-all-modes/)
  and [permanent bicycle counters](https://open.toronto.ca/dataset/permanent-bicycle-counters/)
- [Toronto cycling network](https://open.toronto.ca/dataset/cycling-network/)
- [OpenStreetMap contributors](https://www.openstreetmap.org/copyright), via
  [OSMnx](https://osmnx.readthedocs.io/en/stable/)
- [Open Government Licence – Toronto](https://open.toronto.ca/open-data-license/)

- [Toronto Police Service, TPS Crime App YTD (Bike Theft)](https://experience.arcgis.com/experience/19cd9accd61542ffb62be3b5f29ee778)
  and the [City of Toronto bicycle parking datasets](https://open.toronto.ca/dataset/street-furniture-bicycle-parking/)

Contains information licensed under the Open Government Licence – Toronto.
Bike theft and all-severity collision data contain information licensed under the
Open Government Licence – Ontario (Toronto Police Service).
The public collision JSON contains only published coordinates, year, and severity;
raw person-level data and trusted local pickle caches are excluded from Git.
Only load pickle files created locally by the build script.

## Project layout

```text
AGENTS.md                   Shared teammate and agent instructions
docs/bikebetter-spec.md      Original supplied specification
index.html                 Responsive, no-build website
app.py                     Flask website, validation, and API
routing.py                 CSV parser and the route model (riding styles, detour limit)
risk.py                    Collision rate per intersection, relative to ridership
scoring.py                 Route score (collisions per rider, lanes, optional live traffic)
legacy_routing.py          The previous model, frozen as the backtest baseline
geo.py                     Shared map projection
sources.py                 Build-time downloads (City open data, police collisions)
collisions.py              Merges police all-severity collisions with KSI records
ridership.py               Bicycle volume per street segment from City counts
traffic.py                 Opt-in HERE live-traffic cache (budget-capped, in-memory)
.env.example               Template for the git-ignored local .env
prepare_data.py             Repeatable official-data download/cache build
static/collisions.json     Minimal real records for the initial map
bikedata.py                Bike theft / parking normalising and loading (no network)
scripts/build_bike_data.py Downloads thefts and parking, writes the two files below
static/bike-thefts.json    Bike theft points (lat, lng, year, premises; no ids)
static/bike-parking.json   Existing bike parking spots (lat, lng, kind, capacity)
tests/test_parking.py      Theft/parking data, nearest-parking route, no effect on blue routes
tests/test_routing.py       Parser, model, and API regression tests
tests/test_risk.py          Shrinkage, severity, age, lane-date, and hour weights
tests/test_backtest.py      Backtest arithmetic and the frozen previous model
tests/test_traffic.py       Traffic cache, HERE client, and overlay API tests (no network)
tests/test_scoring.py       Score formula, congestion matching, and score API tests
tests/test_selection.py     Riding styles, detour limit, score guard, lane overrides
tests/test_navbar.py        Shared navbar: identical markup on both pages, fixed, layout below it
static/navbar.css           Shared fixed navbar styles (BikeBetter · Toronto, Map/Rentals, sign in/out)
static/nav-auth.js          Sign in/out for the navbar on the map page (Rentals wires its own in rentals.js)
scripts/browser_smoke.mjs   Desktop/mobile interaction and failure checks
scripts/evaluate_routing.py Historical comparison of the two oldest edge costs
docs/routing-evaluation.json Recorded comparison with source provenance
scripts/backtest.py         Out-of-time backtest with the ridership-adjusted metric
docs/backtest-results.json  Recorded backtest results (widened map)
docs/backtest-results-original-map.json  The first v4 results, on the original graph
docs/data-quality.json      Coverage and quality of the collision and ridership data
scripts/check_data.py       Sanity checks on a fresh build (schema, counts, dates)
scripts/benchmark.py        Bundle size, cold start, and route time
docs/performance.json       Recorded benchmark runs
lane_corrections.json       Sourced overrides where the City's lane file is out of date
.github/workflows/refresh-data.yml  Weekly rebuild that opens a pull request
routing-data/               Committed routing bundle and per-cutoff count volumes
tests/test_data_refresh.py  Lane corrections, sanity checks, and the workflow's limits
tests/test_page_copy.py     Wording rules for the map page
tests/test_collisions.py    Police data parsing, deduplication, paging
tests/test_ridership.py     Count scaling, street matching, gap filling
data/                      Ignored raw data and graph cache
```

## Bike registration and rentals

Open **http://127.0.0.1:5001/rentals** for Google sign-in, private bike
registration, optional rental listings, and rental requests. Serial numbers are
optional. Owners can add, replace, or remove one bike photo; it stays private
until the bike is published. Serial numbers and owner notes stay private.
Owners accept or decline requests and mark bikes
returned. Pickup is arranged directly. Stripe Connect sandbox checkout supports
owner onboarding and test rental payments with **0% BikeBetter commission**; no
real money moves. Saved routes are not implemented.

See the [Stripe integration plan and setup](docs/stripe-connect-plan.md). Owners
start at **My bikes → Set up test payments**. Renters can pay after the owner
accepts and finishes Stripe setup. Prices use the daily rate for every selected
calendar day, including both endpoints. Start the local Stripe webhook forwarder
before Flask and keep it running during payment testing.

See [Firebase setup and teammate handoff](docs/firebase-setup.md) for the current
cloud provisioning status, data permissions, setup commands, and emulator tests.
Copy the Firebase web key into the ignored `.env` as `FIREBASE_API_KEY` before
starting Flask. The map remains independent of Firebase.

```sh
npm ci
npm run test:firebase
```

Firebase tests require Java 21 and Firebase CLI and use a separate local demo
project. No test data is written to the live database.

For the browser smoke check, start Flask, start Chrome with
`--remote-debugging-port=9224 --user-data-dir=/tmp/bikebetter-browser`, and open
`http://127.0.0.1:5001`. With Node 22 or newer, run
`node scripts/browser_smoke.mjs`. It checks clicks, local search, the ETA-first
cards and scores, riding styles, stale responses, routing failure, and mobile
controls. It passes against the scoring-v4 page (run on December 28, 2026 with a
headless Chrome). Three of its assertions were updated to do so: the navbar checks,
which still expected the pre-beta Map / Rentals / sign-in bar, and the comparison
line, which is now per rider and must still say "more" when the raw count is higher. Screenshots go
to the ignored `artifacts/` directory.

For the presentation, [labelled demo listings and missing-bike reports](docs/demo-data.md)
are available. The guide includes repeatable seeding and precise cleanup commands;
these records do not represent real rentals, thefts, or payable rewards.

Live website: [bikebetter.vercel.app](https://bikebetter.vercel.app).
For hosted deployment, see [Vercel setup](docs/vercel-deployment.md). The committed
JSON routing snapshot lets the hosted site calculate routes without a local pickle.
