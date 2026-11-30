# Courier

## Contents

- [What it is](#what-it-is)
- [Screenshots](#screenshots)
- [How to use it](#how-to-use-it)
- [Install](#install)
  - [Option 1: the VM (run it directly)](#option-1-the-vm-run-it-directly)
  - [Option 2: vserver (Docker)](#option-2-vserver-docker)
  - [Public access with client certificates (optional)](#public-access-with-client-certificates-optional)
  - [Update, backup and remove](#update-backup-and-remove)
- [Known issues](#known-issues)
- [TBD](#tbd)
- [Notes for the agent](#notes-for-the-agent)

## What it is

A self-hosted dashboard for tracking 5–10 parcels. Each parcel gets a lane with its status, last event and expected delivery. A small Python service runs on your own machine or server and asks the carriers for the data. The page itself is plain HTML, CSS and JavaScript, with no build step.

| Carrier | State |
|---|---|
| Austrian Post (post.at) | Works. Uses post.at's unofficial API. |
| DPD Austria (dpd.at) | Works. Sender and recipient need the postcode. Status partly verified. |
| DHL Paket Germany (dhl.de) | **Not working** on the VM or the vserver (DHL's bot protection). Waiting for an API key or another solution. |
| DHL Freight (dhl.com) | **Not working.** dhl.com blocks lookups from the server, and DHL's tracking API needs an API key. Added so the parcel can be saved; the lane shows the reason. |
| Yanwen (yw56.com.cn) | Works through headless Chromium, which must be installed on the server. |

## Screenshots

On a phone, each parcel is a card:

<img src="docs/screenshots/iphone.png" alt="Courier on an iPhone" width="320">

On a computer, the parcels are a table:

![Courier in a macOS browser](docs/screenshots/macbook.png)

## How to use it

1. Open the page (see [Install](#install)).
2. **+ Add parcel:** pick the carrier, type the tracking number and an optional name. The number is checked against the carrier's format. For DPD you can also enter the postcode; it can't be changed later, so delete and re-add the parcel if it was wrong.
3. **Refresh:** every page load updates all parcels. **Refresh status** does it on demand. If one lookup fails, that lane keeps its last data and shows the error.
4. **Order:** the most advanced parcels are at the top (a delivered parcel first), the soonest deliveries next, and problems or unchecked parcels at the bottom. The saved order stays the same; only the display changes.
5. **Carrier box:** click it to open the carrier's tracking page in a new tab. For DPD and Yanwen that page doesn't open the parcel, so paste the number there.
6. **Name:** click the name to type it. Enter or clicking away saves, Escape undoes.
7. **Storage:** Export CSV downloads the list as a backup. Import replaces the whole list from a CSV file and asks first.

The list lives on the server, so every browser and device sees the same parcels.

## Install

Two ways to run it:

| | VM (run it directly) | vserver (Docker) |
|---|---|---|
| Runs as | `python scraper/server.py` | `docker compose up -d --build` |
| Reached through | SSH tunnel | SSH tunnel, or public with client certificates |
| Good for | trying it out, a machine you're already on | always on, reachable from phone and laptop |

Either way the server listens on `127.0.0.1` only, and nothing is published to the internet by default.

### Option 1: the VM (run it directly)

One-time setup, from the project root:

```sh
python3 -m venv .venv                              # Debian/Ubuntu: sudo apt install python3-venv first
.venv/bin/pip install -r scraper/requirements.txt
.venv/bin/playwright install chromium              # Yanwen's browser
sudo .venv/bin/playwright install-deps chromium    # Chromium's system libraries (needs root)
```

Without the last two lines the server still starts, but Yanwen lookups fail with a message that Chromium could not start. The other carriers are not affected.

Start it:

```sh
.venv/bin/python scraper/server.py                 # http://127.0.0.1:8765/
.venv/bin/python scraper/server.py --port 9000     # another port
```

Stop with Ctrl+C. The list is in `data/parcels.db` (created on first start). Use `--db /some/file.db` to keep it elsewhere.

**Open it from your computer.** Start the server on the VM first. Then run this on your computer and leave the terminal open (replace `sandbox` with your VM's SSH host, or `<user>@<host>`):

```sh
ssh -N -L 8765:127.0.0.1:8765 sandbox
```

Open **http://127.0.0.1:8765/** in your browser.

Gotchas:
- **Keep the port numbers equal.** With `-L 9000:127.0.0.1:8765` the browser gets a 403. Either keep 8765 on both ends, or run `--port 9000` on the VM and tunnel `-L 9000:127.0.0.1:9000`.
- A 403 page is the server's Host check, not a page bug.
- "Not checked yet" forever, or "service isn't running": the server isn't running on the VM, or the tunnel is down.

### Option 2: vserver (Docker)

The container runs the server on loopback with host networking. Nothing is published to the internet. The server has **no login of its own**, so never open port 8765 in the firewall.

One-time setup (Debian/Ubuntu):

1. Install Docker Engine and the Compose plugin: <https://docs.docker.com/engine/install/>.
2. Let your user run Docker without sudo, then log out and back in:
   ```sh
   sudo usermod -aG docker $USER
   ```
3. Clone the repo. The vserver needs an SSH key that GitHub accepts:
   ```sh
   git clone git@github.com:emptemp/courier.git
   cd courier
   ```

Install:

```sh
docker compose up -d --build
docker compose ps        # STATUS shows "healthy" after a few seconds
```

**Open it from your computer** (leave the terminal open):

```sh
ssh -N -L 8765:127.0.0.1:8765 <user>@<vserver>
```

Then open **http://127.0.0.1:8765/**. The port numbers must match, as above.

For access from phones and other devices without a tunnel, use the client-certificate setup below.

### Public access with client certificates (optional)

Only devices holding a client certificate signed by your own CA get past the TLS handshake. Each device has its own certificate, so one can be cut off without touching the others. This assumes the vserver already runs nginx with a TLS certificate.

**1. Create the CA and one certificate per device** on a trusted computer, not the vserver (needs OpenSSL):

```sh
deploy/make-client-certs.sh macbook iphone
```

This writes to `~/courier-certs` (change with `OUT=/some/dir`): `ca.crt`, `ca.key`, and one `<device>.p12` per name. Set a password on each `.p12`. Keep `ca.key` offline, because whoever holds it can sign new devices.

**2. Copy only the CA certificate to the vserver:**

```sh
scp ~/courier-certs/ca.crt <user>@<vserver>:/tmp/courier-ca.crt
ssh <user>@<vserver> 'sudo install -m 644 /tmp/courier-ca.crt /etc/nginx/courier-ca.crt && rm /tmp/courier-ca.crt'
```

**3. nginx.** Pick one.

*(a) Its own subdomain* (`https://courier.example.com/`), recommended:

1. DNS: an `A` record (and `AAAA` if IPv6) for `courier.example.com` pointing at the vserver.
2. Certificate, before step 4 (`nginx -t` fails without the files):
   ```sh
   sudo certbot certonly --nginx -d courier.example.com
   ```
3. Create `/etc/nginx/sites-available/courier`:
   ```nginx
   # Plain HTTP -> HTTPS
   server {
       listen 80;
       listen [::]:80;
       server_name courier.example.com;
       return 301 https://$host$request_uri;
   }

   server {
       listen 443 ssl;
       listen [::]:443 ssl;
       server_name courier.example.com;

       ssl_certificate     /etc/letsencrypt/live/courier.example.com/fullchain.pem;
       ssl_certificate_key /etc/letsencrypt/live/courier.example.com/privkey.pem;

       # Only devices with a certificate signed by your CA get past the handshake.
       ssl_client_certificate /etc/nginx/courier-ca.crt;
       ssl_verify_client on;
       ssl_verify_depth 1;

       location / {
           proxy_pass http://127.0.0.1:8765;
           proxy_set_header Host 127.0.0.1:8765;   # the server's Host check requires this
           proxy_read_timeout 120s;                 # carrier lookups can be slow
       }
   }
   ```
4. Enable it with a symlink (nginx reads only `sites-enabled`). Always give the full path as the target:
   ```sh
   sudo ln -s /etc/nginx/sites-available/courier /etc/nginx/sites-enabled/courier
   ```

*(b) A path on a domain that already serves other things* (`https://example.com/courier/`). Add this to the existing `listen 443 ssl` server block:

```nginx
ssl_client_certificate /etc/nginx/courier-ca.crt;
ssl_verify_client optional;          # 'optional' keeps the rest of the domain public

location = /courier { return 301 /courier/; }

location /courier/ {
    if ($ssl_client_verify != SUCCESS) { return 403; }
    proxy_pass http://127.0.0.1:8765/;     # the trailing slash strips the /courier/ prefix
    proxy_set_header Host 127.0.0.1:8765;  # the server's Host check requires this
}
```

**5. Test and reload:** `sudo nginx -t && sudo systemctl reload nginx`

**6. Install a certificate on each device:**
- **MacBook:** double-click `macbook.p12`, enter its password, add it to the login keychain.
- **iPhone:** send `iphone.p12` by AirDrop, tap it, allow the profile in Settings → General → VPN & Device Management, then pick the certificate when Safari asks. Delete the `.p12` from Files and Mail afterwards.

**7. Open it:** `https://courier.example.com/` (or `https://example.com/courier/`, trailing slash required).

**Check it:**
- Without a certificate, curl must be refused with "No required SSL certificate was sent" (HTTP 400): `curl -v https://courier.example.com/`
- With one: `curl --cert-type P12 --cert ~/courier-certs/macbook.p12:<password> https://courier.example.com/api/carriers` returns JSON.

**Revoking a device:** you can't revoke one device alone, because the CA is the only trust anchor. Delete the old `.p12` files, run `rm ~/courier-certs/ca.*`, run `deploy/make-client-certs.sh <the devices you still want>`, copy the new `ca.crt` to the vserver, and reload nginx. Every remaining device then needs its new `.p12`.

### Update, backup and remove

**Update** (on the vserver). This pulls the code, rebuilds, and checks that the container is healthy and the API answers. The list is not touched:

```sh
./deploy_update.sh
```

**Logs:** `docker compose logs -f`

**Back up the list** (or use Export CSV in the Storage dialog):

```sh
docker run --rm -v parcel-data:/data -v "$PWD":/backup alpine cp /data/parcels.db /backup/parcels-backup.db
```

**Remove the container and image** (the list stays in the `parcel-data` volume):

```sh
docker compose down --rmi all
```

To delete the list too, run `docker compose down -v`. This cannot be undone, so export a CSV first.

## Known issues

- **DHL is not working, on the VM or the vserver.** DHL's bot protection rejects our requests, so `/api/track?carrier=dhl.de` returns 502. Waiting for an API key or another solution. The parser is built from DHL's app bundle, not from a live response, so its status mapping is a guess.
- **DHL Freight (dhl.com) has no lookup yet.** Its tracking page answers "Your tracking attempt has been blocked" to our requests (HTTP 403), and DHL's Unified Tracking API (`https://api-eu.dhl.com/track/shipments`, header `DHL-API-Key`) answers 401 without a key. `/api/track?carrier=dhl.com` returns 502 with that reason. The number pattern is a guess from two example forms (`FRT-` plus 9 digits, and `XXX-XX-` plus 7 digits).
- **DPD:**
  - The carrier link opens DPD's parcel page, not the parcel. Paste the number there.
  - Sender and recipient appear only when the postcode was entered when adding the parcel.
  - A 15-digit number is not found, on purpose: DPD numbers have 14 digits.
  - "Out for delivery" and "ready for pickup" are not shown yet.
- **Yanwen:** the carrier link opens the site's front page without the number, so paste it. The first lookup takes about 6 s while Chromium starts. Only the "in transit" status has been checked on a live parcel.
- **post.at** uses an unofficial API. Sender and destination are often empty, as Post doesn't always send them.
- **Status updates only on page load or Refresh status.** Nothing updates while the page is closed.
- **No login on the server.** Keep it on loopback, or behind nginx with client certificates.

## TBD

- Check DPD's delivered and returned signals on a real parcel, and find a per-parcel DPD link.
- Check that post.at's `deliveryParked` really means delivered.
- Map the other Yanwen status words, and decide what "追踪结束" (end of tracking) means.
- Test the Docker image's Chromium step. It has not been run yet.
- The front end has no automated tests. Changes need a manual check in a browser.

---

# Notes for the agent

This part is for AI agents and contributors. It has the details the human sections leave out.

## Layout

```
index.html, styles.css, app.js   the page (no build step, no framework)
icons/               the app icon and the carrier logos (served only these files)
scraper/
  server.py            local HTTP service: serves the page, the parcel list API and the carrier lookups
  parcel_store.py      the saved parcel list, in SQLite (stdlib sqlite3, no extra dependency)
  providers.py         carrier registry; turns raw results into one shared summary
  postat_tracker.py    post.at GraphQL client (the original scraper; unchanged)
  dhl_tracker.py       dhl.de client: calls the tracking app's JSON API (no browser)
  dpd_tracker.py       dpd.at client: calls the mydpd.at parcel search endpoint (no browser)
  yanwen_tracker.py    Yanwen client (track.yw56.com.cn): types the number into the site's search box in headless Chromium, then parses the results page
  test_postat_tracker.py, test_tracker_service.py, test_parcels_api.py, test_dhl_tracker.py, test_dpd_tracker.py, test_yanwen_tracker.py   offline unittest suites
  requirements.txt     requests>=2.31 and playwright (Yanwen only; server.py itself is stdlib only)
data/                  parcels.db, the saved parcel list (created on first start; git-ignored)
.venv/                 local virtualenv (created per machine; git-ignored, not part of the code)
Dockerfile, compose.yaml, .dockerignore   the vserver image; volume parcel-data
deploy/make-client-certs.sh   creates the CA and per-device client certificates (OpenSSL)
deploy_update.sh     vserver update: ff-only git pull, compose rebuild, health and API check
.gitignore           ignores .venv/, data/, __pycache__/, editor/OS junk
```

## Running the server (details)

- Run everything from the project root (`~/git/courier`).
- CLI: `--port`, `--db`, and `--host` (accepts only `127.0.0.1` or `localhost`). Default is `127.0.0.1:8765`.
- `python scraper/server.py` or `.venv/bin/python scraper/server.py` are equivalent. You don't need to activate the venv.
- The Host check: the server rejects any request whose `Host` header isn't `127.0.0.1:<port>` or `localhost:<port>` (HTTP 403). This stops other machines and DNS-rebinding pages. The port in the Host header must equal the port the server listens on.
- Don't change `--host` to allow other interfaces unless the client-certificate check is in front of it. The server has no auth of its own.
- On Debian/Ubuntu, `python3 -m venv` needs `python3-venv`.

## Deployment details (vserver)

- `compose.yaml` uses `network_mode: host`, so the container's `127.0.0.1:8765` is the vserver's own loopback. `restart: unless-stopped`.
- The named volume `parcel-data` is mounted at `/app/data`. `docker compose down -v` deletes it. The fixed name is what the backup command relies on.
- The Dockerfile base is `python:3.14-slim`. It installs `libatomic1` first, because Playwright's Node driver needs it before `playwright install --with-deps chromium` runs. Chromium goes to `/ms-playwright`, readable by all. The container runs as user `app` (UID 10001), with `/app/data` writable by that user.
- Layout inside the image matches the repo (`server.py` serves `index.html`, `app.js`, `styles.css` from the folder above `scraper/`).
- HEALTHCHECK polls `/api/carriers` every 30 s.
- nginx notes: `ssl_verify_client optional` plus the `if ($ssl_client_verify != SUCCESS) { return 403; }` line keeps the rest of a shared domain public. `ssl_verify_client on` alone makes the handshake fail for anyone without a certificate, which is right for a dedicated subdomain. Always send `Host 127.0.0.1:8765` upstream. The subdomain config sets `proxy_read_timeout 120s` because carrier lookups can be slow.
- `certbot` may have created `/etc/letsencrypt/options-ssl-nginx.conf`. Optional: include it and `ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;` in the `443` block.
- If the `/courier/` path setup was used earlier and the subdomain is added later, delete the old path block. It is harmless but unused.
- The CA file lives at `/etc/nginx/courier-ca.crt`. Only the CA's public certificate goes to the vserver, never `ca.key`.
- **iOS home-screen web apps** keep their own storage and may not offer the client certificate. Test from Safari itself.
- Port 8765 stays closed in the firewall. Only 80 and 443 need to be open.
- `deploy_update.sh` uses `--remove-orphans`, which also removes an old `parcel-tracker` container if one is still there.

## How it works

```
browser (app.js)
   │  GET /api/carriers                           → [{id, name, pattern, example, tracking_url, accepts_postcode, website, icon}]
   │  GET /api/track?carrier=post.at&number=…     → summary JSON
   │  GET|POST /api/parcels, PATCH|DELETE /api/parcels/<number>, PUT /api/parcels
   ▼
server.py ──► providers.py ──┬─► postat_tracker.py ──► https://api.post.at/sendungen/sv/graphql/public
   │                         ├─► dhl_tracker.py    ──► https://www.dhl.de/int-verfolgen/data/{config,search}
   │                         ├─► dpd_tracker.py    ──► https://www.mydpd.at/jws.php/parcel/search
   │                         └─► yanwen_tracker.py ──► https://track.yw56.com.cn/en/index (headless Chromium: types the number, reads the results page)
   ├─► parcel_store.py ──► data/parcels.db (SQLite: the saved list)
   └─ also serves index.html, app.js, styles.css and icons/ (whitelisted files only)
```

- **Refresh:** every page load calls `/api/track` once per parcel, in parallel. The **Refresh status** button does the same. A failed lookup keeps the lane's last known data and shows the error.
- **Add parcel:** the carrier comes from `/api/carriers`. The number pattern comes from the server (`^[A-Za-z0-9]{6,30}$` post.at, `^[0-9]{10,22}$` dhl.de, `^[0-9]{14,20}$` dpd.at, `^[A-Z]{2}[0-9]{9}[A-Z]{2}$` yw56.com.cn, `^[A-Za-z]{3}(-[A-Za-z]{2})?-[0-9]{7,9}$` dhl.com), so validation lives in one place. The input placeholder shows the carrier's `example`.
- **Postcode (optional, DPD only):** shown when the carrier has `accepts_postcode: true` (only dpd.at). Empty means no postcode: the parcel is tracked as before. A wrong postcode gives the same unknown details plus a warning in the lane. A correct one unlocks sender, recipient, the status detail and the full history. The page checks the postcode is four digits before saving. It cannot be edited once added.
- **Lane layout:** name (click to type; saved on blur or Enter, Escape undoes; stored in the `label` column), then one carrier box: `icon` from `/api/carriers`, the carrier name and the tracking number, in one System 7 style box. The whole box is one link to the carrier's tracking page, opening in a new tab. Where `tracking_url` has `{number}` (post.at, dhl.de, dhl.com), the number goes into the link. Where it doesn't (dpd.at, yw56.com.cn), the user pastes the number on the carrier's page. The actions column at the right has three buttons: a pen (edit), a copy button that copies the tracking number on every row, and the bin (delete). The pen opens the Add parcel dialog filled in with the entry. Carrier, number and postcode are greyed out there, since the server keeps them fixed, so only the nickname, sender and destination change. The `website` is not shown in the lane. The page hard-codes no carrier URL.
- **Sort order** (display only; the saved list keeps its own order): most bars first (furthest along, so a delivered parcel is at the top), then soonest expected delivery, then the rest. Problems and unchecked parcels go to the bottom.
- **Summary contract** (`providers.summarise_*`): one dict with keys `carrier`, `carrier_name`, `tracking_number`, `found`, `retrieved_at`, `source_url`, `status`, `status_label`, `estimated_delivery` (YYYY-MM-DD), `sender`, `destination`, `last_event`, `last_location`, `last_event_time` (UTC ISO), `status_detail` (plain text), `events` (newest first, each `{time, text, location}`), `warnings`. `status_detail` and `events` are empty unless the carrier provides them; only dpd.at does, and only from a verified record.
- **Normalised `status`:** one of `unknown`, `created`, `in_transit`, `out_for_delivery`, `ready_for_pickup`, `delivered`, `attention`, `exception`. `app.js` (`STATUS_VIEW`) maps each to a progress stage and colour. `status_label` holds the carrier's own wording and is shown instead when present.
- **Not found** is a normal result (`found: false`), not an error. The lane keeps its earlier details and shows a note.

### HTTP status codes from `/api/track`

| Case | Code |
|---|---|
| Bad or missing carrier / malformed tracking number | 400 |
| Carrier unreachable or returned unusable data (`CarrierError`) | 502 |
| Host header is not localhost | 403 |
| Non-whitelisted path | 404 |

## Front-end storage

- **Source of truth:** the server's SQLite file, `data/parcels.db`, through `parcel_store.py`. The page loads the list on start and sends each change as it happens: add, delete, rename, and each status refresh. Only changed columns are sent, so a rename in another tab is not overwritten.
- **API:** `GET /api/parcels` (ordered list), `POST /api/parcels` (add; the server checks carrier, number pattern, postcode and duplicates, and answers 409 for a duplicate), `PATCH /api/parcels/<number>` (only `label`, `sender`, `destination` and the lookup fields; the number, `added_at` and `postcode` are fixed), `DELETE /api/parcels/<number>`, and `PUT /api/parcels` (replace the whole list; used by Import).
- **Writes must be JSON.** Other `Content-Type`s get 415. A cross-site HTML form can't send JSON without a CORS preflight, which the server never grants, so it cannot change the list.
- **Failures:** if a save fails, the notice bar says so and the change stays on screen until reload. If the service is down on page open, the notice bar offers **Retry**.
- **Migration:** an older version kept the list as CSV in `localStorage` (`parcelTracker.csv`). On load, if the server's list is empty and that copy exists, the page sends it to the server once and removes the copy. It does not run again. Open the page at the address where the parcels were saved to move them; otherwise export the CSV there and import it here.
- **Export / Import:** the Storage dialog downloads the list as CSV and replaces it from a CSV file. Import asks for confirmation. A CSV without a `tracking_number` column is refused and the list stays as it was.
- **Columns** (order matters in CSV): `tracking_number,label,carrier,sender,destination,status,status_label,est_delivery,last_event,last_location,last_event_time,last_checked,added_at,postcode`. Unknown columns are ignored on read, so old CSVs load (a missing `postcode` reads as empty). The old `registered` column is gone. `postcode` is stored as typed, in plain text. Status detail and history are not saved; they are fetched on every lookup.
- **Typed values win:** `label`, `sender` and `destination` typed by the user are never overwritten by carrier data. Blank sender/destination are filled from the carrier.

## Tests

From the project root, with the venv:

```sh
.venv/bin/python -m unittest discover -s scraper -t scraper -p "test_*.py"
```

Or from inside `scraper/`: `python -m unittest -v test_postat_tracker test_tracker_service`.

Currently 208 tests. All are offline: the carrier lookup is stubbed, the DHL and DPD clients get a fake session, the Yanwen tests give the tracker a fake results page and never start a browser, and the HTTP tests run the real `TrackerServer` on a random port with a temporary database. `test_parcels_api.py` covers the store and the `/api/parcels` routes. The DHL fixtures are built from field names in DHL's app bundle, not a captured response. The DPD fixtures copy the shape of a live `parcel/search` response, with synthetic numbers and places. There is no automated front-end test. The UI logic was checked with a throwaway Playwright + Node harness outside the project, so any front-end change needs a manual browser check.

## Adding a carrier

1. In `scraper/providers.py`, write `summarise_<carrier>(result) -> dict` that returns `_summary(...)`. Map the carrier's status values to `STATUSES` yourself.
2. Write `_lookup_<carrier>(number)` that calls the scraper and wraps its errors in `CarrierError`.
3. Add a `Carrier(id=..., name=..., number_pattern=..., lookup=..., tracking_url=..., example=..., website=..., icon=...)` to `CARRIERS`. `tracking_url` is the carrier's tracking page with `{number}` where the number goes. `website` is the home page. `icon` is a file name in `icons/` (32-cell pixel logo, PNG, transparent background). The server serves only icons of registered carriers. The page picks everything up from `/api/carriers`, with no front-end change.
4. Add offline tests, following `test_tracker_service.py`.

## Known gaps and cautions (full detail)

- **DPD carrier link:** `tracking_url` is `https://www.mydpd.at/webpaket`. Its search box takes the number only as typed input (a JavaScript form, no URL parameter found), so the user pastes it. `https://www.mydpd.at/?f=parcel.load&p=<number>&v=info` redirects to `https://www.mydpd.at/meine-pakete` (the logged-in list), so there is no public per-parcel link. The post.at and DHL links are the URLs the scrapers report as `source_url`. They were checked for HTTP 200 only, not opened in a logged-in or real browser.
- **dpd.at lookup lives on mydpd.at:** the dpd.at search redirects to `https://www.mydpd.at/` and drops the number. `dpd_tracker.py` makes the same POST the tracker page makes, to `https://www.mydpd.at/jws.php/parcel/search`, with the number as a JSON string. It is an unofficial endpoint, like post.at. On 2026-11-27 the VM got plain JSON with no captcha or bot check.
- **15-digit input is not found, on purpose.** DPD numbers have 14 digits, and the site's placeholder says so. For 15 digits, `parcel/search` answers with a *different* parcel and `parcel/refresh` with nothing. The client never shows another parcel's data: it returns `found: false` with a warning. The 14-digit form is the real one.
- **Some made-up numbers come back as found.** `00000000000000` and `99999999999999` return lifecycle data, while neighbouring numbers in the same series (not shown here) behave like real parcels. A "found" for the all-zero or all-nines pattern may be placeholder data.
- **DPD status mapping is partly verified.** Live responses showed lifecycle state 1 ("handed over to DPD") and 2 ("on its way"), with `state.name` ORDER_DATA, HANDOVER, DRIVER_PICKUP and ON_THE_WAY. Stage 5 = delivered, `state.delivered` = delivered, and `return`/`isRetoure` = returned come from the page's JavaScript and are **not** seen on a real delivered or returned parcel. `out_for_delivery` and `ready_for_pickup` are not produced, as no verified signal exists.
- **DPD sender and recipient need the postcode.** Without it both are empty, as for post.at. `dpd_tracker.track(number, postcode="1000")` (or `python scraper/dpd_tracker.py <number> --postcode 1000`) does what the tracker page does after the user types a postcode: GET `https://www.mydpd.at/?f=parcel.load&p=<number>&v=info&s=<postcode>`, then the `window.data` JSON the page embeds. A wrong postcode gives `verified: false`, a warning, and hidden sender and recipient. The postcode is sent only when given. The web app passes the postcode saved with each parcel.
- **DPD's verified record has a more exact status.** Without the postcode, `state.statusMessage` is DPD's generic "no information" text. With it, `state.state` shows the real stage, e.g. `SHOP_AVIS` ("on its way to a Pickup Paketshop, we will notify you when it is ready"). The summary label still shows the lifecycle's `state_info` ("Paket unterwegs"), and `ready_for_pickup` is still not produced for this stage.
- **`source_url` for DPD is the tracker front page;** the per-parcel link was not verified.
- **dhl.de does not work from this sandbox, and the cause is DHL's bot protection, not our parsing.** On the Linux VM, the page's own search calls, run in headless Chromium, return 404 from DHL's Apache server, while `/config` and `/i18n` answer normally from envoy. Akamai's sensor script loads and its posts return `{"success": true}`, but the `_abck` cookie stays `~-1~` (unvalidated), and the parcel is not shown. Our requests client gets the same kind of failure. Request headers match what the page sends, so the difference is the client's trust state with DHL. The user's own browser gets data for the same URL. To separate the two, run `python scraper/dhl_tracker.py <a real DHL number>` on a machine other than the VM.
- **What the VM sees from DHL:** every search number, including `123` and the reference parcel, gets a redirect to DHL's error page (HTTP 303 → `/de/toolbar/errors/fehlermeldung.html`) or a 404, so `/api/track?carrier=dhl.de` returns 502 here. In headless Chromium, the default `HeadlessChrome` user agent got a different 404 decoy than a normal user agent. Keep that in mind when comparing results.
- **dhl.de mapping is unverified.** `summarise_dhl` and the `test_dhl_tracker.py` fixtures come from DHL's app bundle. Compare with a live response once available.
- **DHL flow:** `GET /int-verfolgen/data/config` gives a CSRF token and session cookies. `GET /int-verfolgen/data/search?piececode=…&noRedirect=true&language=de` must send that token in the `verfolgen-CSRF-token` header. Redirects are not followed, so a failure shows as a 502 instead of silently hitting DHL's error page.
- **DHL status mapping is a guess.** `istZugestellt` (delivered) is the one hard signal. Progress steps come from `sendungsverlauf.fortschritt` (1 created, 2 in transit, 3+ out for delivery). `ready_for_pickup` and `exception` are not produced. The carrier's wording goes in `status_label`.
- **post.at is not an official API.** The scraper calls the GraphQL endpoint the item-details page uses. If Post changes the endpoint or status names, update `postat_tracker.py` and the `POSTAT_STATUS` table. Statuses showing "Awaiting carrier data" or a raw label usually mean an unmapped `trackingStateKey`.
- **`POSTAT_STATUS` was built from the site's JavaScript bundle.** `deliveryHandOver` was checked against a live parcel and means "Posted" (dropped off), not delivered, despite the name. `deliveryParked` → delivered is **not** verified.
- **Sender and destination are often empty** for post.at. The real test parcel returns `null` for both. Expected.
- **Live check:** use any real post.at parcel number. The examples below use placeholder numbers.
- **Saved list:** changes are saved one parcel at a time; a failed save leaves the change on screen until reload. Status refreshes only on page load or **Refresh status**, so nothing updates while the page is closed.
- **Yanwen runs a real browser, deliberately.** The YW56 site lists a parcel only when its own search script has built the request. That script adds a code computed from the number, and a plain HTTP request without it gets an empty page. So `yanwen_tracker.py` does what a visitor does: headless Chromium opens `/en/index`, types into `#numbers_en`, presses `#search`, and parses the results. The code is never made, copied or sent by our own code. Do not replace this with a direct HTTP request: that would mean copying the site's client-side request signing, which this project does not do.
  - **Cost:** the first lookup starts Chromium (about 6 s here). Later lookups take a few seconds each. Lookups run one at a time on one browser, so several Yanwen parcels on a page load take turns. Requests to other hosts, fonts and media are blocked; images are not, because the search link is sized by its image.
  - **Setup:** the browser and its system libraries must exist on the server. Without them, Yanwen lookups show a Chromium-could-not-start message. Other carriers are not affected.
  - **Verified:** the browser path, for one parcel, returned the status and all 9 history lines. An unknown number is listed with the status "查询不到" (not found, no history); the client reports `found: false`.
  - **Status mapping:** only "运输途中" (in transit) was checked on a live parcel. Other status words come from the site's filter labels and have not been seen on a parcel in that state. "追踪结束" (end of tracking) is left as unknown, because it does not say whether the parcel was delivered.
  - **Logo:** `icons/yanwen.png` is Yanwen's mark, pixelated to 32 × 32 with hard edges and one flat blue, on transparent background, to match the other logos. Redo it from the source image if the mark changes.
  - **Tracking link:** like DPD, it opens the site's front page without the number. The site does not pre-fill its search box from a `nums` parameter (checked in the browser).
  - **Not tested here:** the Docker image. This machine could not reach the Docker daemon, so `docker compose up -d --build` with the Chromium step is untested.

## Debugging quick reference

```sh
curl -s http://127.0.0.1:8765/api/carriers
curl -s http://127.0.0.1:8765/api/parcels
curl -s "http://127.0.0.1:8765/api/track?carrier=post.at&number=1041523456789012345601"
curl -s "http://127.0.0.1:8765/api/track?carrier=dhl.de&number=00340412345678901234"
curl -s "http://127.0.0.1:8765/api/track?carrier=dpd.at&number=<14-digit DPD number>&postcode=<4-digit postcode>"
curl -s "http://127.0.0.1:8765/api/track?carrier=yw56.com.cn&number=UL123456789YP"   # Yanwen: starts Chromium on the first call
```

- Connection refused → the server isn't running on the VM (or the tunnel is down).
- 403 → the Host header doesn't match the server port (see Running the server).
- 502 with a message → Post, DPD or DHL is unreachable or returned an error. The message comes from `postat_tracker.PostAtError`, `dpd_tracker.DpdError` or `dhl_tracker.DhlDeError`.
- Page shows "Not checked yet" forever → the service was never reached; check the notice bar.
