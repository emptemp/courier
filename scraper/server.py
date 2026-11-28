"""Local tracker service: serves the parcel tracker page and its carrier lookups.

Run it from anywhere, then open the printed address in a browser:

    python scraper/server.py                # http://127.0.0.1:8765/
    python scraper/server.py --port 9000

Endpoints (GET only):

- ``/``, ``/app.js``, ``/styles.css``: the tracker page (files one level up from this folder)
- ``/api/carriers``: supported carriers, each with its tracking-number pattern, an example number, a ``tracking_url`` template and ``accepts_postcode``
- ``/api/track?carrier=post.at&number=RR123456789AT``: one normalised summary (see providers.py)
- ``/api/track?carrier=dpd.at&number=…&postcode=1000``: the same, with the recipient's postcode for carriers that accept one; empty means none

The server only listens on loopback, and it rejects requests whose Host header is
not localhost, so other machines and DNS-rebinding pages cannot use it.
"""

from __future__ import annotations

import argparse
import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from providers import CARRIERS, CarrierError

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
}


class TrackerServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int]) -> None:
        super().__init__(address, TrackerHandler)
        port = self.server_address[1]
        self.allowed_hosts = {f"{host}:{port}" for host in LOOPBACK_HOSTS}


class TrackerHandler(BaseHTTPRequestHandler):
    server_version = "parcel-tracker"

    def do_GET(self) -> None:  # noqa: N802 (name fixed by http.server)
        if self.headers.get("Host", "") not in self.server.allowed_hosts:  # type: ignore[attr-defined]
            self._json(HTTPStatus.FORBIDDEN, {"error": "Use http://127.0.0.1 or http://localhost"})
            return

        parsed = urlparse(self.path)
        if parsed.path == "/api/carriers":
            self._json(HTTPStatus.OK, [
                {"id": c.id, "name": c.name, "pattern": c.number_pattern, "example": c.example,
                 "tracking_url": c.tracking_url, "accepts_postcode": c.accepts_postcode}
                for c in CARRIERS.values()
            ])
        elif parsed.path == "/api/track":
            self._track(parse_qs(parsed.query))
        elif parsed.path in STATIC_FILES:
            self._static(parsed.path)
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve the parcel tracker page and carrier lookups.")
    parser.add_argument("--host", default="127.0.0.1", choices=LOOPBACK_HOSTS,
                        help="interface to bind (loopback only; default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="port to listen on (default: 8765)")
    args = parser.parse_args(argv)

    server = TrackerServer((args.host, args.port))
    print(f"Parcel tracker running at http://127.0.0.1:{args.port}/  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
