# Courier — notes for the next agent

A self-hosted dashboard for tracking 5–10 parcels. A static page (`index.html`, `styles.css`, `app.js`) shows a lane per parcel. Live status comes from a small local Python service, `scraper/server.py`, which runs our carrier scrapers.

**Carriers supported:** Austrian Post (post.at), DPD Austria (dpd.at), DHL Paket Germany (dhl.de) and Yanwen (yw56.com.cn, the YW56 site). DPD works against the live service, but its status mapping is only partly verified: see "Known gaps". DHL is **not verified end-to-end yet**: see "Known gaps". Yanwen is the only carrier that runs a browser (headless Chromium via Playwright): see "Known gaps". Every logo is a 32 × 32 hard-edged pixel drawing in flat colours. The 17track integration was removed on purpose. Do not bring it back.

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
  yanwen_tracker.py Yanwen client (track.yw56.com.cn): types the number into the site's search box in headless Chromium, then parses the results page
  test_postat_tracker.py, test_tracker_service.py, test_parcels_api.py, test_dhl_tracker.py, test_dpd_tracker.py, test_yanwen_tracker.py   offline unittest suites
  requirements.txt     requests>=2.31 and playwright (Yanwen only; server.py itself is stdlib only)
data/                  parcels.db, the saved parcel list (created on first start; git-ignored)
.venv/                 local virtualenv (created per machine; git-ignored, not part of the code)
.gitignore             ignores .venv/, data/, __pycache__/, editor/OS junk
```

## Running the server

Run everything from the project root (`~/git/courier`).

One-time setup, creating `.venv/` in the project root:

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r scraper/requirements.txt
playwright install chromium                  # Yanwen's browser, once
sudo .venv/bin/playwright install-deps chromium   # the system libraries Chromium needs, once (needs root)
```

On Debian/Ubuntu, `python3 -m venv` needs the `python3-venv` package (`sudo apt install python3-venv`). Without the last two lines the server still starts, but Yanwen lookups fail with a message saying that Chromium could not start.

Start the service:

```sh
python scraper/server.py                # http://127.0.0.1:8765/
python scraper/server.py --port 9000    # another port
```

Stop it with Ctrl+C. You don't need to activate the venv if you call its interpreter directly: `.venv/bin/python scraper/server.py`.

The saved parcel list is in `data/parcels.db` (SQLite, created on the first start). Use `--db /some/file.db` to keep it somewhere else. Back up that one file to back up the list.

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

## Deploying on a vserver (Docker)

The container runs the server on loopback only, with host networking, so nothing is published to the internet. You reach it either through an SSH tunnel from your own computer (below), or through the vserver's nginx with client-certificate login (the section after that). The server itself has no login, so never open port 8765 in the firewall, and never proxy to it without the client-certificate check.

**One-time setup** (Debian/Ubuntu):

1. Install Docker Engine and the Compose plugin by following <https://docs.docker.com/engine/install/>.
2. Let your user run Docker without sudo, then log out and back in:
   ```sh
   sudo usermod -aG docker $USER
   ```
3. Clone the repo. The vserver needs an SSH key that GitHub accepts:
   ```sh
   git clone git@github.com:emptemp/courier.git
   cd courier
   ```

**Install (start):**

```sh
docker compose up -d --build
docker compose ps        # STATUS shows "healthy" after a few seconds
```

**Open it from your computer:** run this in a terminal and leave it open:

```sh
ssh -N -L 8765:127.0.0.1:8765 <user>@<vserver>
```

Then open **http://127.0.0.1:8765/** in your browser. The port numbers must match, as in the gotchas above.

### Public access through nginx with client certificates

Only devices that hold a client certificate signed by your private CA get past the TLS handshake. Everything else is refused before a request reaches the app. Each device gets its own certificate, so one device can be cut off without touching the others. This assumes the vserver already runs nginx with a TLS certificate for your domain.

**1. Create the CA and one certificate per device.** Do this on a trusted computer, not on the vserver. It needs OpenSSL:

```sh
deploy/make-client-certs.sh macbook iphone
```

This writes into `~/courier-certs` (change it with `OUT=/some/dir`). You get `ca.crt`, `ca.key`, and one `<device>.p12` per name. You set a password for each `.p12`, and you need it when you install it. Keep `ca.key` offline, because whoever holds it can sign new devices.

**2. Copy only the CA certificate to the vserver:**

```sh
scp ~/courier-certs/ca.crt <user>@<vserver>:/tmp/courier-ca.crt
ssh <user>@<vserver> 'sudo install -m 644 /tmp/courier-ca.crt /etc/nginx/courier-ca.crt && rm /tmp/courier-ca.crt'
```

**3. Add this to the existing nginx `server` block for your domain** (the one with `listen 443 ssl`):

```nginx
ssl_client_certificate /etc/nginx/courier-ca.crt;
ssl_verify_client optional;          # 'optional' keeps the rest of this domain public

location = /courier { return 301 /courier/; }

location /courier/ {
    if ($ssl_client_verify != SUCCESS) { return 403; }
    proxy_pass http://127.0.0.1:8765/;     # the trailing slash strips the /courier/ prefix
    proxy_set_header Host 127.0.0.1:8765;  # the server's Host check requires this
}
```

If courier is the only thing on the domain, use `ssl_verify_client on;` and delete the `if` line. Then the handshake itself fails for anyone without a certificate.

Test and reload: `sudo nginx -t && sudo systemctl reload nginx`.

**4. Install a certificate on each device:**

- **MacBook:** double-click `macbook.p12`, enter its password, and add it to the login keychain. Safari and Chrome then offer it when you open the site.
- **iPhone:** send `iphone.p12` to the phone (AirDrop works), tap it, and allow the profile in Settings → General → VPN & Device Management. Then pick the certificate when Safari asks for it. Delete the `.p12` from Files and Mail afterwards.

**5. Open `https://<your-domain>/courier/`** (the trailing slash matters; without it nginx redirects you).

Things to know:
- **The parcel list lives on the server**, so every address and device shows the same list. Nothing needs copying between addresses. A list an older version kept in one browser moves to the server automatically, once, when the server's list is empty. Open the page at the address where those parcels were saved to move them. Otherwise export the CSV there and import it here.
- **Revoking a device:** the CA is the only trust anchor, so you cannot revoke one device alone. Delete the old `.p12` files, run `rm ~/courier-certs/ca.*`, run `deploy/make-client-certs.sh <the devices you still want>`, copy the new `ca.crt` to the vserver, and reload nginx. Every remaining device then needs its new `.p12`.
- **iOS home-screen web apps** keep their own storage and may not offer the client certificate. Test from Safari itself, not from an icon on the home screen.

### Option B: a dedicated subdomain

The steps above put courier under a path (`https://<domain>/courier/`) inside a domain that already serves other things. To give courier its own address instead (`https://courier.<domain>/`), use a separate nginx config file. Replace `courier.example.com` with your subdomain everywhere below.

**1. DNS:** add an `A` record (and `AAAA` if the vserver has IPv6) for `courier.example.com` pointing at the vserver.

**2. Certificate:** create one for the subdomain, unless you already have a wildcard certificate for `*.example.com`. Do this before step 4, because `nginx -t` fails while the certificate files are missing:

```sh
sudo certbot certonly --nginx -d courier.example.com
```

**3. Client CA:** `/etc/nginx/courier-ca.crt` must already be in place (step 2 above).

**4. Create the config file** `/etc/nginx/sites-available/courier`:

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

`ssl_verify_client on` is right here because the subdomain serves only courier. If certbot created `/etc/letsencrypt/options-ssl-nginx.conf`, you can add `include /etc/letsencrypt/options-ssl-nginx.conf;` and `ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;` to the `443` block. They're optional.

**5. Enable the config with a symlink.** nginx reads only the files in `/etc/nginx/sites-enabled/`. That folder holds symlinks that point at the real files in `/etc/nginx/sites-available/`. Edit the file in `sites-available`, and link it once:

```sh
sudo ln -s /etc/nginx/sites-available/courier /etc/nginx/sites-enabled/courier
```

`ln -s TARGET LINK` creates the link. Always give the full path to the real file as `TARGET`, so the link still works if you move into another folder. To disable the site later, delete only the link, not the config: `sudo rm /etc/nginx/sites-enabled/courier`.

**6. Test and reload:**

```sh
sudo nginx -t && sudo systemctl reload nginx
```

**7. Check it:**

- Without a certificate, the request must be refused. You should get a 400 error with "No required SSL certificate was sent":
  ```sh
  curl -v https://courier.example.com/
  ```
- With a certificate, you should get JSON. curl can read the `.p12` file directly:
  ```sh
  curl --cert-type P12 --cert ~/courier-certs/macbook.p12:<password> https://courier.example.com/api/carriers
  ```

Things to know for this option:
- The parcel list is on the server, so the new address shows the same list with no copying. A list still in an old browser copy moves over once, as described above.
- If you already added the `/courier/` block from the path setup above, delete it. It does no harm to keep, but it's unused.
- Port 8765 stays closed in the firewall. Only 80 and 443 need to be open.

**Logs:** `docker compose logs -f`

**Update:**

```sh
git pull
docker compose up -d --build
```

**Remove:**

```sh
docker compose down --rmi all
```

This removes the container and the image. The parcel list is in the `parcel-data` volume, which stays. To delete the list too, run `docker compose down -v` (this cannot be undone; export a CSV first if you want a copy). To delete the code as well, run `cd .. && rm -rf courier`.

**Back up the list:** `docker run --rm -v parcel-data:/data -v "$PWD":/backup alpine cp /data/parcels.db /backup/parcels-backup.db`. Or use Export CSV in the Storage dialog.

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

- **Refresh:** every page load calls `/api/track` once per parcel, in parallel. The **Refresh status** button does the same. If one lookup fails, that lane keeps its last known data and shows the error.
- **Add parcel:** the carrier is chosen from `/api/carriers`. The tracking-number pattern comes from the server (`^[A-Za-z0-9]{6,30}$` for post.at, `^[0-9]{10,22}$` for dhl.de, `^[0-9]{14,20}$` for dpd.at, `^[A-Z]{2}[0-9]{9}[A-Z]{2}$` for yw56.com.cn), so validation lives in one place. The input placeholder shows the carrier's `example` number.
- **Postcode (optional, DPD only):** the Add dialog shows a Postcode box when the carrier has `accepts_postcode: true` in `/api/carriers` (only dpd.at does). Empty means no postcode: the parcel is tracked as before. A wrong postcode (DPD does not accept it) gives the same unknown details plus a warning in the lane. A correct one unlocks sender, recipient, the status detail and the full history. The page checks the postcode is four digits before it saves. Once added it cannot be edited in the page: delete the parcel and add it again.
- **Lane layout:** each parcel shows a name (click it to type; saved on blur or Enter, Escape undoes), then one carrier box: the carrier's pixel logo (`icon` in `/api/carriers`), its name and the tracking number, in one System 7 style box. The whole box is one link to the carrier's tracking page, opening in a new tab. Where `tracking_url` has `{number}` (post.at, dhl.de), the number is put into that link. Where it does not (dpd.at, yw56.com.cn), the link opens the carrier's tracking page and the user pastes the number there. The name is the `label` column, so it is saved like any other field. The carrier's `website` is no longer shown in the lane. The page only fills in values the service gives it; it does not hard-code any carrier URL. **Order:** the lanes are sorted automatically for display: most bars first (the furthest along the journey, so a delivered parcel is at the top), then the soonest expected delivery, then the rest. Problems and parcels nobody has checked yet go to the bottom. The saved list keeps its own order; only the display changes.
- **Summary contract** (`providers.summarise_*`): one dict with these keys: `carrier`, `carrier_name`, `tracking_number`, `found`, `retrieved_at`, `source_url`, `status`, `status_label`, `estimated_delivery` (YYYY-MM-DD), `sender`, `destination`, `last_event`, `last_location`, `last_event_time` (UTC ISO), `status_detail` (the carrier's longer status text, plain), `events` (the history, newest first, each `{time, text, location}`), `warnings`. `status_detail` and `events` are empty unless the carrier provides them; only dpd.at does, and only from a verified record.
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

- **Source of truth:** the server's SQLite file, `data/parcels.db`, through `parcel_store.py`. Every browser and device uses the same list. The page loads it on start and sends each change as it happens: adding and deleting, renaming, and each status refresh. Only the changed columns are sent, so a rename made in another tab is not overwritten.
- **API:** `GET /api/parcels` (the list, in order), `POST /api/parcels` (add; the server checks the carrier, the number pattern, the postcode and duplicates, and answers 409 for a duplicate), `PATCH /api/parcels/<number>` (only `label`, `sender`, `destination` and the lookup fields; the number, `added_at` and `postcode` are fixed), `DELETE /api/parcels/<number>`, and `PUT /api/parcels` (replace the whole list; used by Import).
- **Writes must be JSON.** Requests with another `Content-Type` get 415. A plain HTML form on another site cannot send JSON without a CORS preflight, which the server never grants, so it cannot change the list.
- **Failures:** if a save fails, the notice bar says so and the change stays on screen until you reload. If the service is down when the page opens, the notice bar offers **Retry**.
- **Migration:** an older version kept the list as CSV text in `localStorage` (`parcelTracker.csv`). On load, if the server's list is empty and that copy exists, the page sends it to the server once and removes the copy. It does not run again.
- **Export / Import:** the Storage dialog downloads the list as CSV and replaces the list from a CSV file. Export is the backup route. Import asks for confirmation before it replaces anything.
- **Columns** (order matters in CSV): `tracking_number,label,carrier,sender,destination,status,status_label,est_delivery,last_event,last_location,last_event_time,last_checked,added_at,postcode`. Unknown columns are ignored when reading, so old CSVs still load (a missing `postcode` reads as empty). The old `registered` column is gone. `postcode` is the recipient's postcode as typed, in plain text. Status detail and history are not saved: they are fetched on every lookup.
- **Typed values win:** `label`, `sender` and `destination` typed by the user are never overwritten by carrier data. Blank sender/destination fields are filled from the carrier.
- **Never store a list we couldn't read.** A CSV without a `tracking_number` column is refused on Import, and the list stays as it was.

## Tests

From the project root, with the venv:

```sh
.venv/bin/python -m unittest discover -s scraper -t scraper -p "test_*.py"
```

Or from inside `scraper/`: `python -m unittest -v test_postat_tracker test_tracker_service`.

Currently 206 tests. They are fully offline: the carrier lookup is stubbed, the DHL and DPD clients get a fake session, the Yanwen tests give the tracker a fake results page and never start a browser, and the HTTP tests run the real `TrackerServer` on a random port with a temporary database. `test_parcels_api.py` covers the saved list (the store and the `/api/parcels` routes). The DHL fixtures are built from field names in DHL's app bundle, not captured from a live response. The DPD fixtures copy the shape of a live `parcel/search` response, with synthetic numbers and places. The front-end has no automated test in the repo. The logic and UI were checked with a throwaway Playwright + Node harness outside the project, so any front-end change needs a manual check in a browser.

## Adding a carrier

1. In `scraper/providers.py`, write `summarise_<carrier>(result) -> dict` that returns `_summary(...)`. Map the carrier's status values to `STATUSES` yourself.
2. Write a `_lookup_<carrier>(number)` that calls the scraper and wraps its errors in `CarrierError`.
3. Add a `Carrier(id=..., name=..., number_pattern=..., lookup=..., tracking_url=..., example=..., website=..., icon=...)` to `CARRIERS`. `tracking_url` is the carrier's tracking page with `{number}` where the number goes. `website` is the carrier's home page. `icon` is a file name in `icons/` (a 32-cell pixel logo, PNG, transparent background). The server serves only the icons of registered carriers. The page picks all of these up from `/api/carriers` with no front-end change.
4. Add offline tests, following `test_tracker_service.py`.

## Known gaps and cautions

- **The DPD carrier link does not open the parcel.** `tracking_url` for dpd.at is `https://www.mydpd.at/webpaket`, the Austrian parcel page. Its search box takes the number only as typed input (a JavaScript form, no URL parameter was found), so the user pastes the number. Checked again: `https://www.mydpd.at/?f=parcel.load&p=<number>&v=info` redirects to `https://www.mydpd.at/meine-pakete` (the logged-in parcel list), so there is no public per-parcel link to use. The post.at and DHL links use the same URLs the scrapers report as `source_url`. Those links were checked for HTTP 200 only, not opened in a logged-in or real browser.
- **dpd.at: the parcel lookup lives on mydpd.at.** The search box on dpd.at redirects to `https://www.mydpd.at/` and drops the number. `dpd_tracker.py` makes the same POST the tracker page makes, to `https://www.mydpd.at/jws.php/parcel/search`, with the number as a JSON string. It is an unofficial endpoint, like post.at. On 2026-11-27 the VM got plain JSON with no captcha or bot check. 
- **A 15-digit input is not found, and that is deliberate.** DPD parcel numbers have 14 digits, and the site's own placeholder says so. For a 15-digit input, `parcel/search` answers with a *different* parcel, and `parcel/refresh` answers with nothing. The client never shows another parcel's data: it returns `found: false` with a warning. The user's parcel was typed with one digit too many. Its 14-digit form is the real one and is found normally.
- **Some made-up numbers come back as found.** `00000000000000` and `99999999999999` return lifecycle data, but neighbouring numbers such as `08123456789090` (not found) and `08123456789091` (found) behave like real parcels. So a "found" answer for the all-zero or all-nines pattern may be placeholder data, and it is not proof of a real parcel.
- **DPD's status mapping is partly verified.** Live responses showed lifecycle state 1 ("handed over to DPD") and state 2 ("on its way"), with `state.name` values ORDER_DATA, HANDOVER, DRIVER_PICKUP and ON_THE_WAY. Stage 5 = delivered, `state.delivered` = delivered, and `return`/`isRetoure` = returned are read from the page's JavaScript and are **not** seen on a real delivered or returned parcel. `out_for_delivery` and `ready_for_pickup` are not produced yet, because no verified signal exists for them.
- **DPD sender and recipient need the postcode.** Without it, both are empty, as for post.at. `dpd_tracker.track(number, postcode="1000")` (or `python scraper/dpd_tracker.py <number> --postcode 1000`) does what the tracker page does after the user types their postcode: a GET of `https://www.mydpd.at/?f=parcel.load&p=<number>&v=info&s=<postcode>`, then the `window.data` JSON the page embeds. A wrong postcode gives `verified: false` and a warning, and sender and recipient stay hidden. The postcode is sent only when given. The web app passes the postcode saved with each parcel (see "Postcode" under Add parcel above).
- **DPD's verified record has a more exact status.** Without the postcode, `state.statusMessage` is DPD's generic "no information" text. With it, `state.state` shows the real stage, for example `SHOP_AVIS` with the message "on its way to a Pickup Paketshop, we will notify you when it is ready". The summary label still shows the lifecycle's `state_info` ("Paket unterwegs"), and `ready_for_pickup` is still not produced for this stage.
- **`source_url` is the tracker front page:** DPD's per-parcel link was not verified.

- **dhl.de does not work from this sandbox, and the cause is DHL's bot protection, not our parsing.** Checked on the Linux VM: the page's own search calls, run in headless Chromium, return 404 from DHL's Apache server, while `/config` and `/i18n` answer normally from envoy. Akamai's sensor script is loaded and its posts return `{"success": true}`, but the `_abck` cookie never leaves `~-1~` (unvalidated), and the parcel is not shown on the page. Our requests client gets the same kind of failure. The request headers match what the page sends, so the difference is the client's trust state with DHL. The user's own browser gets data for the same URL. Test that separates the two: run `python scraper/dhl_tracker.py <a real DHL number>` on a machine other than the VM.
- **What the VM sees.** Every search number, including `123` and the reference parcel, gets a redirect to DHL's error page (HTTP 303 → `/de/toolbar/errors/fehlermeldung.html`) or a 404, so `/api/track?carrier=dhl.de` returns 502 from this machine. In headless Chromium, the default `HeadlessChrome` user agent got a different 404 decoy than a normal user agent. Keep that in mind when comparing results.
- **dhl.de mapping is unverified.** `summarise_dhl` and the fixtures in `test_dhl_tracker.py` are built from DHL's app bundle. Once a live response is available (see the first bullet), compare it with them.
- **DHL flow:** `GET /int-verfolgen/data/config` gives a CSRF token and session cookies. `GET /int-verfolgen/data/search?piececode=…&noRedirect=true&language=de` must send that token in the `verfolgen-CSRF-token` header. Redirects are not followed, so a failure shows as a 502 instead of silently hitting DHL's error page.
- **DHL status mapping is a guess.** `istZugestellt` (delivered) is the one hard signal. Progress steps come from `sendungsverlauf.fortschritt` (1 created, 2 in transit, 3 or more out for delivery). `ready_for_pickup` and `exception` are not produced yet. The carrier's own wording goes in `status_label`.
- **post.at is not an official API.** The scraper calls the GraphQL endpoint that the item-details page uses. If Post changes the endpoint or its status names, `postat_tracker.py` and the `POSTAT_STATUS` table need updating. Statuses that show as "Awaiting carrier data" or with a raw label usually mean an unmapped `trackingStateKey`.
- **`POSTAT_STATUS` was built from the site's JavaScript bundle.** `deliveryHandOver` was checked against a live parcel. It means "Posted" (dropped off), not delivered, despite the name. `deliveryParked` → delivered is **not** verified against a real parcel.
- **Sender and destination are often empty.** The real test parcel (`1041523456789012345601`) returns `null` for both. Post fills them only sometimes, so this is expected.
- **Test parcel:** `1041523456789012345601` is a real post.at parcel. Its status is "Posted", in transit. Its estimate is 30 Nov 2026. Useful for live checks, but its status will change over time.
- **Server has no auth of its own.** It relies on loopback binding and the Host check. On the vserver, the only public path is nginx with client certificates (see "Public access through nginx with client certificates"). Don't change `--host` to allow other interfaces unless that check is in front of it.
- **The saved list is one database on the server.** Changes are saved one parcel at a time, and a failed save leaves the change on screen until a reload. Status is still refreshed only when the page loads or **Refresh status** is pressed, so nothing updates while the page is closed.
- **Yanwen runs a real browser, and that is deliberate.** The site (YW56, Yanwen, at `track.yw56.com.cn`) lists a parcel only when its own search script has built the request. That script adds a code computed from the number, and a plain HTTP request without it gets an empty page. So `yanwen_tracker.py` does what a visitor does: headless Chromium opens `/en/index`, types the number into `#numbers_en`, presses `#search`, and parses the results page. The code is never made, copied or sent by our own code. Do not replace this with a direct HTTP request: that means copying the site's client-side request signing, which this project does not do.
  - **Cost:** the first lookup starts Chromium (about 6 s here). Later ones are a few seconds each. Lookups run one at a time on one browser, so several Yanwen parcels on a page load take turns. Requests to other hosts, fonts and media are blocked; images are not, because the search link is sized by its image.
  - **Setup:** the browser and its system libraries must exist on the server (see the setup section). Without them, Yanwen lookups show a message that Chromium could not start; the other carriers are not affected.
  - **Verified:** the browser path, for the parcel UL123456789YP, returned the status and all 9 history lines. An unknown number is listed by the site with the status "查询不到" (not found, no history); the client reports that as `found: false`.
  - **Status mapping:** only "运输途中" (in transit) was checked against a live parcel. The other status words come from the site's own filter labels and are not yet seen on a parcel in that state. "追踪结束" (end of tracking) is left as unknown, because it does not say whether the parcel was delivered.
  - **Logo:** `icons/yanwen.png` is Yanwen's mark, pixelated to 32 × 32 with hard edges and one flat blue, on a transparent background, to match the other carriers' logos. Redo it from the source image if the mark changes.
  - **Tracking link:** like DPD, the carrier's link opens the site's front page without the number. The site does not pre-fill its search box from a `nums` parameter (checked in the browser), so the user pastes the number there.
  - **Not tested here:** the Docker image. This machine could not reach the Docker daemon, so `docker compose up -d --build` with the Chromium step is untested.
- **Git:** the repo is new. `.gitignore` excludes `.venv/`, `__pycache__/`, and macOS `._*` metadata files. Only the first draft is committed so far.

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
- 403 → the Host header doesn't match the server port (see the gotchas above).
- 502 with a message → Post (or DPD, or DHL) is unreachable or returned an error. The message comes from `postat_tracker.PostAtError`, `dpd_tracker.DpdError` or `dhl_tracker.DhlDeError`.
- Page shows "Not checked yet" forever → the service was never reached; check the notice bar.
