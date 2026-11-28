"""Local tracker service: serves the Courier page, keeps the parcel list and runs the carrier lookups.

Run it from anywhere, then open the printed address in a browser:

    python scraper/server.py                # http://127.0.0.1:8765/
    python scraper/server.py --port 9000
    python scraper/server.py --db /path/to/parcels.db   # default: data/parcels.db next to the project

Endpoints:

- ``GET /``, ``/app.js``, ``/styles.css``: the tracker page (files one level up from this folder)
- ``GET /api/carriers``: supported carriers, each with its tracking-number pattern, an example number, a ``tracking_url`` template, ``accepts_postcode``, the carrier's ``website`` and its ``icon`` (a path under the page)
- ``GET /api/track?carrier=post.at&number=RR123456789AT``: one normalised summary (see providers.py)
- ``GET /api/track?carrier=dpd.at&number=…&postcode=1000``: the same, with the recipient's postcode for carriers that accept one; empty means none
- ``GET /api/parcels``: the saved parcel list, in order
- ``POST /api/parcels``: add a parcel (JSON: ``carrier``, ``tracking_number``, and optional ``label``, ``sender``, ``destination``, ``postcode``)
- ``PATCH /api/parcels/<number>``: change some fields of one parcel (JSON object; the carrier-status fields and ``label``, ``sender``, ``destination``)
- ``DELETE /api/parcels/<number>``: remove one parcel
- ``PUT /api/parcels``: replace the whole list (JSON array of parcels; used by Import)

Writes must send ``Content-Type: application/json``. A plain HTML form on another site cannot do that without a
CORS preflight, which this server never grants, so it cannot change the list.

The server only listens on loopback, and it rejects requests whose Host header is
not localhost, so other machines and DNS-rebinding pages cannot use it.
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from parcel_store import COLUMNS, DuplicateParcel, ParcelStore
from providers import CARRIERS, CarrierError

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "parcels.db"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    # The app icon, plus only the logos of the registered carriers, nothing else from icons/.
    "/icons/courier.png": ("icons/courier.png", "image/png"),
    **{f"/icons/{c.icon}": (f"icons/{c.icon}", "image/png") for c in CARRIERS.values() if c.icon},
}

# Same limits as the add form in index.html (label 80, sender/destination 120).
LABEL_MAX = 80
TEXT_MAX = 120
FIELD_MAX = 500          # values the carrier fills in
MAX_BODY_BYTES = 1_000_000

# Columns a browser may change after a parcel is added. Carrier lookups and the label use these.
# The tracking number, the time it was added and the postcode are fixed once saved.
PATCHABLE = [c for c in COLUMNS if c not in ("tracking_number", "added_at", "postcode")]


class HttpError(Exception):
    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class TrackerServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], store: ParcelStore) -> None:
        super().__init__(address, TrackerHandler)
        port = self.server_address[1]
        self.allowed_hosts = {f"{host}:{port}" for host in LOOPBACK_HOSTS}
        self.store = store


class TrackerHandler(BaseHTTPRequestHandler):
    server_version = "courier"

    # ---- routing ----

    def do_GET(self) -> None:  # noqa: N802 (name fixed by http.server)
        if not self._host_ok():
            return

        parsed = urlparse(self.path)
        if parsed.path == "/api/carriers":
            self._json(HTTPStatus.OK, [
                {"id": c.id, "name": c.name, "pattern": c.number_pattern, "example": c.example,
                 "tracking_url": c.tracking_url, "accepts_postcode": c.accepts_postcode,
                 "website": c.website, "icon": f"icons/{c.icon}" if c.icon else ""}
                for c in CARRIERS.values()
            ])
        elif parsed.path == "/api/parcels":
            self._json(HTTPStatus.OK, self.server.store.all())  # type: ignore[attr-defined]
        elif parsed.path == "/api/track":
            self._track(parse_qs(parsed.query))
        elif parsed.path in STATIC_FILES:
            self._static(parsed.path)
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        self._parcel_write("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._parcel_write("PUT")

    def do_PATCH(self) -> None:  # noqa: N802
        self._parcel_write("PATCH")

    def do_DELETE(self) -> None:  # noqa: N802
        self._parcel_write("DELETE")

    def _parcel_write(self, method: str) -> None:
        if not self._host_ok():
            return
        try:
            status, payload = self._parcel_route(method, urlparse(self.path).path)
        except HttpError as exc:
            status, payload = exc.status, {"error": exc.message}
        self._json(status, payload)

    def _parcel_route(self, method: str, path: str) -> tuple[HTTPStatus, Any]:
        store: ParcelStore = self.server.store  # type: ignore[attr-defined]
        if path == "/api/parcels":
            if method == "POST":
                return HTTPStatus.CREATED, add_parcel(store, self._read_json())
            if method == "PUT":
                return HTTPStatus.OK, replace_parcels(store, self._read_json())
        elif path.startswith("/api/parcels/"):
            number = unquote(path[len("/api/parcels/"):])
            if method == "PATCH":
                return HTTPStatus.OK, patch_parcel(store, number, self._read_json())
            if method == "DELETE":
                return HTTPStatus.OK, delete_parcel(store, number)
        return HTTPStatus.NOT_FOUND, {"error": "not found"}

    # ---- helpers ----

    def _host_ok(self) -> bool:
        if self.headers.get("Host", "") in self.server.allowed_hosts:  # type: ignore[attr-defined]
            return True
        self._json(HTTPStatus.FORBIDDEN, {"error": "Use http://127.0.0.1 or http://localhost"})
        return False

    def _read_json(self) -> Any:
        ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise HttpError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "send the request body as application/json")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length < 0:
            raise HttpError(HTTPStatus.BAD_REQUEST, "missing or invalid Content-Length")
        if length > MAX_BODY_BYTES:
            raise HttpError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "request body is too large")
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            raise HttpError(HTTPStatus.BAD_REQUEST, "request body is not valid JSON") from None

    def _track(self, query: dict[str, list[str]]) -> None:
        carrier_id = (query.get("carrier") or [""])[0]
        number = (query.get("number") or [""])[0]
        postcode = (query.get("postcode") or [""])[0].strip()

        carrier = CARRIERS.get(carrier_id)
        if carrier is None:
            self._json(HTTPStatus.BAD_REQUEST, {"error": f"unsupported carrier: {carrier_id!r}"})
            return
        try:
            # Only carriers that take a postcode get one; an empty value means none was given.
            summary = carrier.lookup(number, postcode or None) if carrier.accepts_postcode else carrier.lookup(number)
        except ValueError as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except CarrierError as exc:
            self._json(HTTPStatus.BAD_GATEWAY, {"error": str(exc)})
        else:
            self._json(HTTPStatus.OK, summary)

    def _static(self, path: str) -> None:
        filename, content_type = STATIC_FILES[path]
        try:
            body = (PROJECT_ROOT / filename).read_bytes()
        except OSError:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        self._send(HTTPStatus.OK, content_type, body)

    def _json(self, status: HTTPStatus, payload: object) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, "application/json; charset=utf-8", body)

    def _send(self, status: HTTPStatus, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # keep the console readable
        print(f"{self.address_string()} {format % args}")


# ---- parcel list: validation and rules (module level so they are easy to test) ----

def _text(data: dict[str, Any], key: str, limit: int) -> str:
    value = data.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise HttpError(HTTPStatus.BAD_REQUEST, f"{key} must be text")
    value = value.strip()
    if len(value) > limit:
        raise HttpError(HTTPStatus.BAD_REQUEST, f"{key} is longer than {limit} characters")
    return value


def _object(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise HttpError(HTTPStatus.BAD_REQUEST, "expected a JSON object")
    return body


def add_parcel(store: ParcelStore, body: Any) -> dict[str, str]:
    data = _object(body)
    carrier = CARRIERS.get(_text(data, "carrier", 64))
    if carrier is None:
        raise HttpError(HTTPStatus.BAD_REQUEST, "Choose a carrier.")
    # Spaces are removed, as the page does. The carrier's pattern is the same one the page checks.
    number = re.sub(r"\s+", "", _text(data, "tracking_number", 64))
    if not re.search(carrier.number_pattern, number):
        raise HttpError(HTTPStatus.BAD_REQUEST, f"That doesn't look like a {carrier.name} tracking number.")
    # Only carriers that use a postcode keep one. Empty means none.
    postcode = _text(data, "postcode", 64) if carrier.accepts_postcode else ""
    if postcode and not re.fullmatch(r"\d{4}", postcode):
        raise HttpError(HTTPStatus.BAD_REQUEST, "An Austrian postcode has four digits.")

    parcel = {
        "tracking_number": number,
        "carrier": carrier.id,
        "label": _text(data, "label", LABEL_MAX),
        "sender": _text(data, "sender", TEXT_MAX),
        "destination": _text(data, "destination", TEXT_MAX),
        "postcode": postcode,
        "added_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
    }
    try:
        store.add(parcel)
    except DuplicateParcel as exc:
        raise HttpError(HTTPStatus.CONFLICT, str(exc)) from None
    return store.get(number) or parcel


def patch_parcel(store: ParcelStore, number: str, body: Any) -> dict[str, str]:
    data = _object(body)
    unknown = sorted(set(data) - set(PATCHABLE))
    if unknown:
        raise HttpError(HTTPStatus.BAD_REQUEST, f"these fields can't be changed: {', '.join(unknown)}")
    fields = {key: _text(data, key, LABEL_MAX if key == "label" else FIELD_MAX) for key in data}
    if not store.update(number, fields):
        raise HttpError(HTTPStatus.NOT_FOUND, "no such parcel")
    return store.get(number) or {}


def delete_parcel(store: ParcelStore, number: str) -> dict[str, str]:
    if not store.delete(number):
        raise HttpError(HTTPStatus.NOT_FOUND, "no such parcel")
    return {"deleted": number}


def replace_parcels(store: ParcelStore, body: Any) -> list[dict[str, str]]:
    if not isinstance(body, list):
        raise HttpError(HTTPStatus.BAD_REQUEST, "expected a JSON list of parcels")
    parcels = []
    for item in body:
        data = _object(item)
        if not _text(data, "tracking_number", FIELD_MAX):
            raise HttpError(HTTPStatus.BAD_REQUEST, "every parcel needs a tracking number")
        parcels.append({c: _text(data, c, LABEL_MAX if c == "label" else FIELD_MAX) for c in COLUMNS if c in data})
    try:
        store.replace_all(parcels)
    except DuplicateParcel as exc:
        raise HttpError(HTTPStatus.BAD_REQUEST, str(exc)) from None
    except ValueError as exc:
        raise HttpError(HTTPStatus.BAD_REQUEST, str(exc)) from None
    return store.all()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve the Courier page, its saved list and carrier lookups.")
    parser.add_argument("--host", default="127.0.0.1", choices=LOOPBACK_HOSTS,
                        help="interface to bind (loopback only; default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="port to listen on (default: 8765)")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH,
                        help=f"SQLite file that holds the parcel list (default: {DEFAULT_DB_PATH})")
    args = parser.parse_args(argv)

    store = ParcelStore(args.db)
    server = TrackerServer((args.host, args.port), store)
    print(f"Courier running at http://127.0.0.1:{args.port}/  (Ctrl+C to stop)")
    print(f"Parcel list: {store.path}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
