# Parcel Tracker — notes for the next agent

A self-hosted dashboard for tracking 5–10 parcels. A static page (`index.html`, `styles.css`, `app.js`) shows a lane per parcel. Live status comes from a small local Python service, `scraper/server.py`, which runs our carrier scrapers.

**Carriers supported:** Austrian Post (post.at) only. The 17track integration was removed on purpose. Do not bring it back.

## Layout

```
index.html, styles.css, app.js   the page (no build step, no framework)
scraper/
  server.py            local HTTP service: serves the page + JSON API
  providers.py         carrier registry; turns raw results into one shared summary
  postat_tracker.py    post.at GraphQL client (the original scraper; unchanged)
  test_postat_tracker.py, test_tracker_service.py   offline unittest suites
  requirements.txt     requests>=2.31 (server.py itself is stdlib only)
.venv/                 local virtualenv (created per machine; git-ignored, not part of the code)
.gitignore             ignores .venv/, __pycache__/, editor/OS junk
```

## Running the server

Run everything from the project root (`~/git/courier`).

One-time setup, creating `.venv/` in the project root:

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r scraper/requirements.txt
```

On Debian/Ubuntu, `python3 -m venv` needs the `python3-venv` package (`sudo apt install python3-venv`).

Start the service:

```sh
python scraper/server.py                # http://127.0.0.1:8765/
python scraper/server.py --port 9000    # another port
```

Stop it with Ctrl+C. You don't need to activate the venv if you call its interpreter directly: `.venv/bin/python scraper/server.py`.

The server only binds to 127.0.0.1 (`--host` accepts only `127.0.0.1` or `localhost`). It also rejects any request whose `Host` header is not `127.0.0.1:<port>` or `localhost:<port>`, with HTTP 403. This is intentional: it stops other machines and DNS-rebinding pages from using it.

### Viewing it from the Mac (SSH tunnel)

The server runs on the sandbox VM, and the browser runs on the Mac. Open a tunnel with this command, run **on the Mac** (it needs a `sandbox` host alias in `~/.ssh/config`):

```sh
ssh -N -L 8765:127.0.0.1:8765 sandbox
```

`-N` means no remote shell, so the terminal just sits there. Leave it open. Then, on the Mac, open **http://127.0.0.1:8765/**.

Gotchas:
- **Start the server on the VM first**, or the page shows the "service isn't running" notice.
- **Keep the port numbers equal.** The Host check compares against the port the server listens on. If you tunnel with `-L 9000:127.0.0.1:8765`, the browser sends `Host: 127.0.0.1:9000` and gets a 403. Either keep 8765 on both ends, or start the server with `--port 9000` on the VM and tunnel `-L 9000:127.0.0.1:9000`.
- A 403 page is this Host check, not a bug in the page.

## How it works

```
browser (app.js)
   │  GET /api/carriers                           → [{id, name, pattern}]
   │  GET /api/track?carrier=post.at&number=…     → summary JSON
   ▼
server.py ──► providers.py ──► postat_tracker.py ──► https://api.post.at/sendungen/sv/graphql/public
   └─ also serves index.html, app.js, styles.css (whitelisted files only)
```

- **Refresh:** every page load calls `/api/track` once per parcel, in parallel. The **Refresh status** button does the same. If one lookup fails, that lane keeps its last known data and shows the error.
- **Add parcel:** the carrier is chosen from `/api/carriers`. The tracking-number pattern comes from the server (`^[A-Za-z0-9]{6,30}$` for post.at), so validation lives in one place.
- **Summary contract** (`providers.summarise_*`): one dict with these keys: `carrier`, `carrier_name`, `tracking_number`, `found`, `retrieved_at`, `source_url`, `status`, `status_label`, `estimated_delivery` (YYYY-MM-DD), `sender`, `destination`, `last_event`, `last_location`, `last_event_time` (UTC ISO), `warnings`.
- **Normalised `status`** is one of: `unknown`, `created`, `in_transit`, `out_for_delivery`, `ready_for_pickup`, `delivered`, `attention`, `exception`. `app.js` (`STATUS_VIEW`) maps each one to a progress stage and a colour. `status_label` holds the carrier's own wording and is shown instead when present.
- **Not found** is a normal result (`found: false`), not an error. The lane then keeps its earlier details and shows a note.

### HTTP status codes from `/api/track`

| Case | Code |
|---|---|
| Bad or missing carrier / malformed tracking number | 400 |
| Carrier unreachable or returned unusable data (`CarrierError`) | 502 |
| Host header is not localhost | 403 |
| Non-whitelisted path | 404 |

## Front-end storage

- **Source of truth:** a CSV file, linked with the File System Access API. Chromium only (Chrome/Edge). The page keeps the file handle in IndexedDB. After a restart the browser may ask for permission again, which the notice bar's **Reconnect** button handles.
- **Fallback:** the CSV text is always cached in `localStorage` (`parcelTracker.csv`). Firefox and Safari use only this, plus **Export CSV** and **Import CSV** in the Storage dialog.
- **Columns** (order matters): `tracking_number,label,carrier,sender,destination,status,status_label,est_delivery,last_event,last_location,last_event_time,last_checked,added_at`. Unknown columns are ignored when reading, so old CSVs still load. The old `registered` column is gone.
- **Typed values win:** `label`, `sender` and `destination` typed by the user are never overwritten by carrier data. Blank sender/destination fields are filled from the carrier.
- **Never write a file we couldn't parse.** If the linked CSV has no `tracking_number` header, the page shows an error and leaves the file alone.

## Tests

From the project root, with the venv:

```sh
.venv/bin/python -m unittest discover -s scraper -t scraper -p "test_*.py"
```

Or from inside `scraper/`: `python -m unittest -v test_postat_tracker test_tracker_service`.

Currently 38 tests. They are fully offline: the carrier lookup is stubbed, and the HTTP tests run the real `TrackerServer` on a random port. The front-end has no automated test in the repo. The logic and UI were checked with a throwaway Playwright + Node harness outside the project, so any front-end change needs a manual check in a browser.

## Adding a carrier

1. In `scraper/providers.py`, write `summarise_<carrier>(result) -> dict` that returns `_summary(...)`. Map the carrier's status values to `STATUSES` yourself.
2. Write a `_lookup_<carrier>(number)` that calls the scraper and wraps its errors in `CarrierError`.
3. Add a `Carrier(id=..., name=..., number_pattern=..., lookup=...)` to `CARRIERS`. The page picks it up from `/api/carriers` with no front-end change.
4. Add offline tests, following `test_tracker_service.py`.

## Known gaps and cautions

- **post.at is not an official API.** The scraper calls the GraphQL endpoint that the item-details page uses. If Post changes the endpoint or its status names, `postat_tracker.py` and the `POSTAT_STATUS` table need updating. Statuses that show as "Awaiting carrier data" or with a raw label usually mean an unmapped `trackingStateKey`.
- **`POSTAT_STATUS` was built from the site's JavaScript bundle.** `deliveryHandOver` was checked against a live parcel. It means "Posted" (dropped off), not delivered, despite the name. `deliveryParked` → delivered is **not** verified against a real parcel.
- **Sender and destination are often empty.** The real test parcel (`1041523456789012345601`) returns `null` for both. Post fills them only sometimes, so this is expected.
- **Test parcel:** `1041523456789012345601` is a real post.at parcel. Its status is "Posted", in transit. Its estimate is 30 Nov 2026. Useful for live checks, but its status will change over time.
- **Server has no auth.** It relies on loopback binding and the Host check. Don't change `--host` to allow other interfaces without adding authentication.
- **Front-end file-linking** (Create/Open CSV, Reconnect) has not been exercised with the native file picker, only the fallback path. Test it manually in Chrome.
- **Git:** the repo is new. `.gitignore` excludes `.venv/`, `__pycache__/`, and macOS `._*` metadata files. Only the first draft is committed so far.

## Debugging quick reference

```sh
curl -s http://127.0.0.1:8765/api/carriers
curl -s "http://127.0.0.1:8765/api/track?carrier=post.at&number=1041523456789012345601"
```

- Connection refused → the server isn't running on the VM (or the tunnel is down).
- 403 → the Host header doesn't match the server port (see the gotchas above).
- 502 with a message → Post is unreachable or returned an error. The message comes from `postat_tracker.PostAtError`.
- Page shows "Not checked yet" forever → the service was never reached; check the notice bar.
