# BikeBetter — shared agent instructions

Read this file and `docs/bikebetter-spec.md` before changing the project. This is
the shared handoff for every teammate and coding agent working in this repo.

## Product and scope

Build a **website** for Toronto cyclists: a full-viewport Leaflet map backed by
Flask and a locally cached OSMnx/NetworkX bike graph. Compare the shortest route
with the route chosen for the rider's style (Beginner, Intermediate, or Confident)
using recorded cyclist collisions relative to estimated ridership, bike lanes, and
the current Toronto hour. The user explicitly confirmed the browser website format.

Toronto routing is implemented. The user subsequently authorized Firebase
Google sign-in, private bike registration, optional rental listings, and rental
requests. This supersedes the original spec's no-accounts/database scope.
The user also authorized Stripe Connect in test mode, with 0% platform commission.
No New York, turn-by-turn navigation, or real payments.
Live HERE traffic exists only as a display-only, opt-in map overlay
(`traffic.py`, see README); it never feeds routing, and only while the switch is
on does it feed the traffic term of the safety score.
Never fabricate collision statistics.

## Beta scope: routing only

The current beta is **routing only**. Google sign-in, bike rentals, Stripe payments,
rewards, and missing-bike reporting are kept in the repo (`payments.py`, `rewards.py`,
`firebase_*.py`, `stripe_connect.py`, `rentals.html`, `missing-bikes.html`,
`static/*` for those pages) but are **unhooked from the running app**. `app.py` gates
them behind `ACCOUNTS_ENABLED` (env `BIKEBETTER_ENABLE_ACCOUNTS=1`, or
`create_app(accounts=True)`); when off, the app does not import Stripe/Firebase, the
`/rentals`, `/missing`, and `/api/payments/*`, `/api/rewards/*` routes are absent, and
`/api/config` returns only `carto_key`. The map navbar is the brand plus a "Routing
beta" badge (no account links or sign-in). To reintroduce a feature, enable accounts
and restore the navbar links; `tests/test_beta_scope.py` pins the boundary and
`tests/test_navbar.py` covers both the beta map navbar and the preserved rentals navbar.
The Firebase/rentals/Stripe sections below still describe that preserved code.

## Decisions and data pitfalls

- Source spec: `docs/bikebetter-spec.md`. Follow its light civic design, palette,
  IBM Plex Sans, quiet flat panels, and prominent comparison counts.
- The current Toronto CSV has **changed schema**: `collision_id` replaces
  `ACCNUM`; `accdate` contains date and time; `cyclist` uses `true`/`false`;
  fatal severity is `Fatal Injury` (legacy: `Fatal`).
  Support these and the legacy uppercase fields / Yes flags. Group involved
  persons by collision ID, keep a group if any row flags cyclist involvement,
  and preserve fatal severity if any row reports it.
- A deduplicated collision is not a count of injured people. Label UI totals
  as recorded cyclist collisions (all severities since 2014) with the KSI subset
  beside them, explaining that KSI means killed or seriously injured. Raw counts rise
  with ridership, so lead with the per-rider comparison. Do not claim a predicted
  probability of injury.
- **Wording (user rule for scoring-v4):** in new UI copy say "fewer recorded
  collisions" (per rider, where that is what is meant), never "safer" or "safe".
  `tests/test_page_copy.py` checks the page. Raw counts can be higher on the route
  with fewer collisions per rider; the cards show both raw counts, and the comparison
  line stays per rider only (the user asked for no "(more in total)" suffix). The
  card label "Safety score" predates the rule and was left as it was; ask the user
  before renaming it.
- The UI shows a 0-100 **score** per route (`scoring.py`): 100 minus points for the
  route's collision rate relative to ridership, for riding without a bike lane, and
  for live traffic. It is a heuristic index for comparing routes, not a prediction:
  keep the on-screen note saying so, never describe it as a probability or guarantee,
  and remember that a low rate is not proof of safety. Traffic joins the score only
  while the Live traffic switch is on and fresh HERE data is cached; a route request
  must never call HERE. Constants and rationale live in `scoring.py` and the README.
- **Card order (user request):** "Your route" is the first card and the prominent one;
  the direct route sits below it as a compact reference card (beside it, narrower, on
  phones). Each card's ETA is still its largest text. `tests/test_page_copy.py` pins
  the order.
- **One fixed navbar on every page** (`static/navbar.css`): BikeBetter (Toronto) on
  the left, Map / Rentals in the centre, Sign in with Google / Sign out on the right.
  The markup is copied into `index.html` and `rentals.html`; keep the copies identical
  (`tests/test_navbar.py` enforces it) and change only the `aria-current` link. Pages
  leave room for the bar with `--nav-h` (64px, 56px on phones). The map page wires the
  sign-in button in `static/nav-auth.js`; the Rentals page wires the same button ids in
  `rentals.js`. Keep the button wording ("Sign in with Google", "Sign out",
  "Unavailable") the same in both.
- **Bike thefts and the yellow parking leg.** The map plots Toronto Police bike
  thefts (`static/bike-thefts.json`, coordinates + year + premises only: never
  publish the event id) and every route response carries `parking`: the nearest bike
  parking by riding distance from the destination (`routing.py`, `_parking`),
  drawn yellow under the blue route. A spot within 30 m of the destination pin
  means no separate path. Parking must never change the blue routes, their scores,
  or the riding-style selection (`tests/test_parking.py` enforces it). Keep parking
  layers out of `state.routes`. The data files come from
  `scripts/build_bike_data.py`; keep the Open Government Licence – Ontario credit
  and the "not a theft rate" caveat visible.
- There is **no time-of-day control and no forecasting**. The website always sends
  the current Toronto hour, read fresh on every request; the API `hour` field and
  the model's hour weighting remain (a collision within two hours of the trip hour
  counts double in `risk.py`).
- Direct route is **pure distance**, without lane multipliers. This resolves
  a contradiction between the spec's alpha=0 formula and its stated baseline.
- Risk attaches to **junctions**: graph nodes within 25 m of each other are one
  intersection (`ridership.assign_junctions`), and a collision belongs to the junction
  of the nearest node within 30 metres, never to a road edge. Route totals use
  distinct collision IDs within 30 m of any route node, even if several nodes share
  a record. The router works these out from record coordinates; node `collision_ids`
  are no longer stored or exported.
- Hour comparisons wrap around midnight. Missing times receive no hour boost.
- GeoJSON uses `[longitude, latitude]`; API input uses `[latitude, longitude]`.
- Download official KSI CSV and Toronto cycling infrastructure only at data
  build time. Keep raw data and the trusted local graph pickle out of Git.
- Preserve actual OSM edge geometry and direction, including parallel edges.
- Do not promise the weighted route always reduces raw counts; show actual
  differences honestly, including ties, increases, and zero baselines.
- **Route choice (`ridership-risk-v4`, `routing.py`).** Confident (`level` 3) always
  gets the fastest route. Beginner (1) and Intermediate (2) minimise
  `length x lane factor + risk_m x relative junction risk` (`STYLES`), never more than
  25% / 10% longer than the fastest route (or 150 m, whichever is more); over the limit,
  the lane and risk terms are scaled back by bisection. A styled route that scores
  below the fastest is dropped for the fastest. Identical routes are expected and fine.
  The direct route stays pure distance. Lanes are a factor in both route choice and
  score again (the user reversed the v3 "distance first, lanes ignored" rule).
  Relative risk comes from `risk.RiskModel`: weighted collisions over estimated daily
  bicycles, shrunk toward the junction's (road class, lane type) stratum. Parameters
  were chosen on pre-cutoff validation years only; do not retune them on the backtest's
  held-out years, and do not change the metric or the pairs to make a model pass.
- `Router(..., lane_overrides={"bloor": "none"})` switches a named corridor's lanes
  (`ridership.CORRIDORS`: bloor, yonge, university) for a with/without view; build one
  router per case. `as_of_year` and `lane_year` build the model as of a past year.
  The router never modifies the graph.
- `legacy_routing.py` freezes the previous model (KSI per km, score thresholds 90/70,
  uncapped detours, plus the older lane-weighted v2 edge cost) for the backtest's
  baseline and for `scripts/evaluate_routing.py`, whose
  `docs/routing-evaluation.json` is a historical snapshot. Do not develop it.
- CARTO now requires a basemap API key. `CARTO_BASEMAP_KEY` enables Positron;
  without it the website uses a muted OpenStreetMap fallback. Never commit keys.
- Keep README limitations visible to developers. Current City guidance says
  serious-injury reporting can lag **six months or more**, updating the spec's
  older 2–3 month estimate.

## scoring-v4 (in progress, branch `scoring-v4`)

Replacing KSI-per-km risk with risk relative to ridership, in phases. Do not push or
deploy this branch without the user's say-so. Rules the user set for this work: no
invented or placeholder data (stop if a source is unavailable); never commit raw data,
person-level rows, police event ids, or keys; in new UI copy say "fewer recorded
collisions", never "safer" or "safe"; update tests that encode old behaviour and
explain each change rather than deleting or weakening them; never tune on held-out
years.

- **Phase 1 (done):** `scripts/backtest.py`, out-of-time backtest of the current model.
- **Phase 2 (done): data.**
  - `sources.py` downloads at build time (CKAN resources by exact name; the police
    ArcGIS layer paged 2,000 rows at a time with count and schema checks).
  - `collisions.py` merges police all-severity cyclist collisions (2014 on, locations
    offset to intersections, no shared id with KSI) with KSI by date, hour, and
    distance. `Collision` gained `severity` (fatal, major, injury, pdo), `source`
    (ksi, tps, both), and `date`. `Collision.ksi` is true for records in the KSI
    dataset.
  - `ridership.py` estimates `bike_volume` per edge and `junction_volume` per node from
    turning-movement counts and permanent counters, flagged `measured` or estimated
    (`volume_source`). `prepare_data.py` also stores `lane_type`, `lane_installed`,
    `lane_upgraded`, and `road_class` on edges. Lane status for a past year comes from
    `ridership.lane_type_as_of`.
  - The bundle is version 2 (`graph_bundle.py`); version 1 still loads.
    `routing-data/backtest-counts.json.gz` holds per-site count volumes using counts
    only up to 2012, 2014, 2016, 2018, and all years, so a backtest never sees later
    counts. `docs/data-quality.json` is the coverage report (30% of street length
    counted on the original map, 24% on the widened one). Both are copied by
    `scripts/export_routing_bundle.py`; rerun it after `prepare_data.py`.
  - The backtest's primary metric is held-out collisions (all severities) per million
    estimated bike-km. Do not change the metric or the pairs to make a model pass.
- **Phase 3 (done): the model.** See the route-choice bullets above and the README
  ("The model", "Backtest", "Choosing the parameters"). Held-out results at cutoffs
  2014/2016/2018 on the widened map: Beginner's ridership-adjusted rate is 17-28%
  below the fastest route's and Intermediate's 12-21% (intervals exclude no
  difference), Beginner lane share 15-21 points above. Tests that encoded the v3 rules were rewritten with a note
  on each (`tests/test_selection.py`, `tests/test_routing.py`, `tests/test_scoring.py`).
- **Phase 4 (done): coverage and updates.**
  - The map now runs west past Islington Avenue (`MAP_BOUNDS` in `prepare_data.py`;
    `CORE_BOUNDS` is the original box, kept so the backtest's target pairs stay in the
    area the targets were set on). 22,327 nodes; bundle 3.1 MB; cold start about 1.2 s
    and a route about 8 ms locally (`scripts/benchmark.py`, `docs/performance.json`).
  - `lane_corrections.json` overrides the City's lane file where it is out of date,
    each entry with public sources. Today: Bloor Street West, Clissold Road to Royal
    York Road, removed October 2026 and still a cycle track in the City's file. A
    corrected edge keeps `lane_was` / `lane_removed`, so past-year models still see the
    lane. Delete an entry when `scripts/check_data.py` reports it redundant. More
    removals are announced (Bloor, Yonge, University): add entries only from public
    sources, never from guesses.
  - `scripts/check_data.py` checks a fresh build against the committed one (schema, row
    counts, date range, data quality, corrections, model targets).
  - `.github/workflows/refresh-data.yml` rebuilds weekly and opens or updates one pull
    request from the `data-refresh` branch. It must never merge, push to the default
    branch, or deploy; `tests/test_data_refresh.py` pins that. Not yet run on GitHub.
  - The footer shows "data updated" from `metadata.data_updated`: the day the stalest
    source was downloaded, never the build time.

## Intended layout and commands

`prepare_data.py`: download, clean, cache graph, match infrastructure, apply lane
corrections, estimate ridership. After it, run `scripts/export_routing_bundle.py`,
`scripts/check_data.py`, and the tests. `sources.py`, `collisions.py`, `ridership.py`: see scoring-v4 above.
`routing.py`: parsing and routing model. `risk.py`: junction risk. `app.py`: Flask API
and website. `scoring.py`: route score formula and constants (see README).
`legacy_routing.py`: the previous model, for the backtest only.
`traffic.py`: opt-in HERE live-traffic overlay cache; memory-only and call-budget
capped (see README). `.env.example`: template for the git-ignored local `.env`.
`index.html`: single-file, no-build Leaflet frontend. `tests/`: model/API tests.
`data/`: ignored source/cache artifacts. `static/`: shareable map data artifacts.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python prepare_data.py
.venv/bin/python app.py
# Open http://127.0.0.1:5001
.venv/bin/python -m pytest
```

The setup command downloads real data and needs internet. Normal route requests
must work from disk without external routing/data APIs. Map tiles, font, and
Leaflet CDN assets still need internet in the browser.

## Collaboration

- Read `README.md` for current setup, verification, and limitations.
- Check `git status` before editing; preserve teammates' work.
- Keep this file current when behavior, commands, or responsibilities change.
- Do not commit credentials, `.venv`, raw person-level CSVs, or pickle caches.
- Test meaningful data/model/API changes, especially deduplication, midnight,
  geometry coordinate order, and multigraph edge selection.
- Do not add optional product scope until the Toronto routing website works.

## Firebase and bike rentals

- `rentals.html` and `static/rentals.js` are the no-build account/rental UI.
  `static/firebase-client.js` connects the Firebase web SDK;
  `static/bike-store.js` contains shared transaction and validation logic.
- Project: `blyatbike`. Google sign-in only. A registration is private by
  default; publishing a rental listing is a separate, unchecked option.
  Live Auth and the default Firestore database (Toronto / northamerica-northeast2)
  are configured, with rules and indexes deployed as of 2026-09-19.
- Public-safe fields live in `bikes/{id}` (readable publicly only if published).
  Serial numbers and private notes live in `bikes/{id}/private/details` with
  owner-only rules. Never put private data in the public document: Firestore
  rules cannot hide individual fields from an otherwise readable document.
- Serial numbers are optional; store an empty string when omitted. One optional
  bike photo lives in `bikes/{id}/photos/main`, readable by its owner or when the
  bike is published. `static/bike-photo.js` compresses JPEG/PNG/WebP uploads
  (15 MB input maximum) to a JPEG data URL capped at 220,000 characters, stripping
  original metadata. Keep photo data out of listing documents and Firestore
  indexes. Save/replace/remove photos atomically with bike edits. The current
  project has no billing enabled, so this bounded photo uses existing Firestore;
  full-resolution galleries would need a separate storage design.
- `rentalRequests/{id}` is readable only by the verified owner and renter.
  Request creation shares the renter's Google email; acceptance shares the
  owner's email. UI must disclose this before each action.
- Acceptance atomically reserves one bike for one request. Completion releases
  it. Do not replace these transactions with independent writes. This is a
  simple one-active-rental workflow, not a date-based booking calendar.
- `firestore.rules` enforces ownership, field types, money in integer cents,
  price snapshots, valid state transitions, and private/public separation.
  Test data changes with `npm ci && npm run test:firebase` (Node 22+, Java 21,
  Firebase CLI). Tests use only `demo-bikebetter` emulators, never live data.
- `FIREBASE_API_KEY` is read from the ignored `.env` by the dev server. It is
  browser configuration, not an admin credential. HERE_API_KEY stays server-only.
  Never commit actual key values or add service-account credentials to the UI.
- `firebase.json` manages Google auth, rules, and indexes; no Hosting deploy is
  configured because the website requires its Flask routing backend. See
  `docs/firebase-setup.md` for service status, setup, and browser testing.

## Current handoff

The Toronto website, local data builder, Flask API, real collision layer, rider
controls, ETA-first route cards with a score, local place search, and
regression tests are implemented.
The verified local build has 22,327 nodes, 54,291 edges, 15,159 junctions, and 8,023
cyclist collisions in coverage (533 KSI; 7,889 within 30 metres of a node). KSI
records span 2006–2026 and police all-severity records 2014–2026.
See README for setup and model limitations; the public map JSON is committed,
but each teammate must run `prepare_data.py` for their local graph cache.

The opt-in live HERE traffic overlay is implemented (`traffic.py`, `/api/traffic`,
the "Live traffic" switch, `tests/test_traffic.py`). It never feeds the route search;
it feeds the score only while the switch is on (`tests/test_scoring.py`), and through
the score it can make a styled route lose to the fastest one.
Protect the shared HERE quota: use `HERE_FIXTURE_DIR` for UI work,
keep the real key on one demo instance, and never commit `.env` or HERE data.
`HereClient` adds `certifi` roots to the default SSL context so macOS Python
installs without system roots work; never disable certificate/hostname verification.
Unresolved: the real Traffic free allowance (default budget 2500 is a placeholder)
and whether HERE's terms allow the shared server cache. See the README limits.

## Stripe Connect (test only)

- See `docs/stripe-connect-plan.md` for the official MCP planner result, setup,
  webhook events, responsibilities, and limitations. Test mode only; reject live keys.
- `payments.py` controls CAD daily-inclusive Checkout totals and payment state;
  `stripe_connect.py` owns Accounts v2 onboarding/readiness. Owner destination and
  price come only from server records; never accept them from browser input.
- `firebase_server.py` verifies Firebase tokens and accesses Firestore with Admin
  credentials. ADC in deployment; explicit Firebase CLI credential opt-in locally.
- Server-only writes: `rentalPayments/{requestId}`, `stripeAccounts/{ownerUid}`.
  Payment attempts use immutable Stripe idempotency keys; paid is monotonic.
  Do not release bikes while checkout is creating/open/processing.
- Use hosted onboarding + Express; v2 recipient capability, destination charges,
  `application_fee_amount=0`. The sandbox platform pays processing fees. No real
  payouts, tax calculation, deposits, refunds/dispute UI, or escrow functionality.
- Signed Checkout webhooks and Accounts v2 thin webhooks are required. Run
  `.venv/bin/python scripts/stripe-listen.py` before starting local Flask; this
  saves signing secrets to ignored `.env` without printing them.
- `static/stripe-connect-loader.js` is the unmodified official npm loading wrapper
  (with its MIT license alongside), committed so Flask can serve it without
  runtime `node_modules`. The build checks it against the locked npm package;
  refresh it when upgrading `@stripe/connect-js`. Embedded components load from Stripe.
- Never commit API/signing keys, account-session secrets, or onboarding URLs.
  Prefer restricted keys and a hosted secret store for deployment.

## Fictional presentation data

- The user authorized demo rental listings and missing-bike reports in Firestore.
  See `docs/demo-data.md` and `scripts/seed_demo_data.py` for exact records and cleanup.
- `bikebetter-demo-owner-v1` is a synthetic owner, not an Auth or Stripe account.
  Demo IDs start with `demo-`; retain explicit demo labels and do not present sample
  rewards as real offers. `isDemoRecord` in `static/bike-store.js` identifies them.
- Sample listings are not bookable; real listings are unaffected. Keep all collision
  statistics and the police theft-map dataset authentic.

<!-- stripe-projects-cli managed:agents-md:start -->
## Stripe Projects CLI

This repository is initialized for the Stripe project "Future-Legends-UofT-2026".

## Tools used

- [Stripe CLI](https://docs.stripe.com/stripe-cli) with the `projects` plugin to manage third-party services, credentials, and deployments for this project. Use the stripe-projects-cli to manage deploying and access to third party services.
<!-- stripe-projects-cli managed:agents-md:end -->

## Vercel hosting

- Live site: `https://bikebetter.vercel.app`, free Hobby plan. CLI deployments;
  GitHub push does not yet trigger a build. Firebase and sandbox Stripe secrets
  are configured in Vercel, never in the repository or frontend.
- Commit the CLI-generated `.projects/state.json` and `.projects/state.local.json`
  manifests: Stripe hackathon submission requires both configuration and resource
  associations. Do not hand-edit them. Keep all other `.projects` files (especially
  vault/cache/test state) and `.env` ignored. Scan manifests for credentials before pushing.
- See `docs/vercel-deployment.md`. The Flask entrypoint loads a committed, minimal
  JSON routing snapshot in Vercel; trusted pickle and raw data remain local.
- Regenerate `routing-data/toronto.json.gz` using `scripts/export_routing_bundle.py`
  after data rebuilds. Preserve parallel edges, geometry, and deduplicated risk.
- Runtime dependencies are in `requirements.txt`; local data/test dependencies
  are in `requirements-dev.txt`. Hosted secrets belong in environment variables.
- HERE traffic requires a shared quota strategy before enabling it on Vercel.
  Never reuse a per-instance or temporary counter as a global spending limit.
