"""drive_relay.py -- stream Drive files from the source tenant to the target through another host (a cloud VM).

Uploads are not counted against Google's daily COPY limit (probed on a. -> b., 6 Dec 2026: an a. user's copy refused, its
upload and every b. write accepted), so a host with a fast line can carry what the source may not copy today; l3novo's own
line (~1.3 MB/s down) cannot. The box running the migration keeps the ledger and decides; this only moves the bytes of one
file at a time -- read from the source by byte range, written into one resumable upload as the target, nothing on disk --
and answers with the new file's id, md5 and modifiedTime. No ledger, no state: the VM can be thrown away at any time.

    # on the VM (keys copied there, mode 600; token in /etc/bitport/relay.token, mode 600):
    python drive_relay.py serve --source-key /etc/bitport/source-sa.json --target-key /etc/bitport/target-sa.json \\
        --host <tailscale ip> --port 8765
    # on the box (drive_engine._upload_streamed then goes through it):
    DRIVE_RELAY_URL=http://<tailscale ip>:8765 DRIVE_RELAY_TOKEN_FILE=/etc/bitport/relay.token

The source is only ever read (files.get_media): the relay has no call that writes to it. Every request carries the token,
compared in constant time; it listens on one address (default 127.0.0.1), never all of them unless told.
"""
from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("drive_relay")
SOURCE_SCOPE = os.getenv("RELAY_SOURCE_SCOPE", "https://www.googleapis.com/auth/drive.readonly")
TARGET_SCOPE = "https://www.googleapis.com/auth/drive"
RESOURCE_KEYS = "X-Goog-Drive-Resource-Keys"
TIMEOUT_SEC = int(os.getenv("DRIVE_RELAY_TIMEOUT_SEC", str(24 * 3600)))     # one file; a big one at a slow line takes hours


# ---- the box's side ---------------------------------------------------------------------------------------------------

def _token(path: str | None) -> str | None:
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip() or None
    except OSError:
        return None


def client():
    """send(item, body, source_user, target_user) -> {id, md5Checksum, modifiedTime}, or None when no relay is configured.
    A refusal comes back as the same exception the local upload would raise: PermanentAPIError for what retrying will not
    fix (so with_carried_fallback still works), RuntimeError otherwise -- with Google's own text, so `userRateLimitExceeded`
    is still recognised as the daily limit."""
    url = os.getenv("DRIVE_RELAY_URL", "").rstrip("/")
    token = _token(os.getenv("DRIVE_RELAY_TOKEN_FILE"))
    if not url or not token:
        return None
    import urllib.error
    import urllib.request
    from resilience import PermanentAPIError

    def send(item: dict, body: dict, source_user: str, target_user: str) -> dict:
        data = json.dumps({"item": {k: item.get(k) for k in ("id", "name", "mimeType", "size", "md5Checksum", "resourceKey")},
                           "body": body, "source_user": source_user, "target_user": target_user}).encode()
        req = urllib.request.Request(url + "/stream", data=data, method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as exc:
            try:
                err = json.loads(exc.read()).get("error") or str(exc)
            except ValueError:
                err = str(exc)
            if 400 <= exc.code < 500 and exc.code not in (408, 429):
                raise PermanentAPIError(f"relay: {err}") from exc
            raise RuntimeError(f"relay: {err}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise RuntimeError(f"relay unreachable: {exc}") from exc
    return send


# ---- the VM's side ----------------------------------------------------------------------------------------------------

class Relay:
    def __init__(self, source_key: str, target_key: str):
        self.source_key, self.target_key = source_key, target_key
        self._local = threading.local()      # a Drive client is not thread-safe

    def _drive(self, key: str, scope: str, user: str):
        cache = self._local.__dict__.setdefault("clients", {})
        if (key, user) not in cache:
            from google.oauth2 import service_account
            from google_auth_httplib2 import AuthorizedHttp
            from googleapiclient.discovery import build
            from auth import _http
            creds = service_account.Credentials.from_service_account_file(key, scopes=[scope]).with_subject(user)
            cache[(key, user)] = build("drive", "v3", http=AuthorizedHttp(creds, http=_http()), cache_discovery=False)
        return cache[(key, user)]

    def stream(self, item: dict, body: dict, source_user: str, target_user: str) -> dict:
        from drive_engine import _RangedUpload, with_carried_fallback
        from resilience import retry_on_google_error
        src = self._drive(self.source_key, SOURCE_SCOPE, source_user)
        tgt = self._drive(self.target_key, TARGET_SCOPE, target_user)
        size = int(item.get("size") or 0)

        def fetch(start: int, end: int) -> bytes:
            def get():
                req = src.files().get_media(fileId=item["id"], supportsAllDrives=True)
                req.headers["Range"] = f"bytes={start}-{end}"
                if item.get("resourceKey"):
                    req.headers[RESOURCE_KEYS] = f"{item['id']}/{item['resourceKey']}"
                return req.execute()
            return retry_on_google_error(label="relay.get_media")(get)()

        media = _RangedUpload(fetch, size, item.get("mimeType") or "application/octet-stream")

        def upload(b):
            req = tgt.files().create(body=b, media_body=media, supportsAllDrives=True, fields="id,md5Checksum,modifiedTime")
            return retry_on_google_error(label="relay.files.create")(req.execute)()     # same request: resumes
        return with_carried_fallback(upload, body)


def _handler(relay: Relay, token: str):
    class H(BaseHTTPRequestHandler):
        def _send(self, code: int, obj: dict) -> None:
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/health" and self._authorised():
                return self._send(200, {"ok": True})
            return self._send(404, {"error": "not found"})

        def _authorised(self) -> bool:
            got = self.headers.get("Authorization", "")
            return hmac.compare_digest(got.encode(), ("Bearer " + token).encode())

        def do_POST(self):
            if self.path != "/stream":
                return self._send(404, {"error": "not found"})
            if not self._authorised():
                return self._send(401, {"error": "unauthorised"})
            try:
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                item, body = req["item"], req["body"]
                if not (item.get("id") and body.get("parents") and req.get("source_user") and req.get("target_user")):
                    return self._send(400, {"error": "item.id, body.parents, source_user and target_user are required"})
            except (ValueError, KeyError, TypeError) as exc:
                return self._send(400, {"error": f"bad request: {exc}"})
            from resilience import PermanentAPIError
            try:
                return self._send(200, relay.stream(item, body, req["source_user"], req["target_user"]))
            except PermanentAPIError as exc:
                return self._send(422, {"error": str(exc)[:2000]})
            except Exception as exc:      # noqa: BLE001 - the box decides what a failure means
                return self._send(502, {"error": f"{type(exc).__name__}: {str(exc)[:2000]}"})

        def log_message(self, fmt, *args):
            log.info("%s %s", self.address_string(), fmt % args)
    return H


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--source-key", required=True)
    s.add_argument("--target-key", required=True)
    s.add_argument("--token-file", default="/etc/bitport/relay.token")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    args = ap.parse_args(argv)
    token = _token(args.token_file)
    if not token or len(token) < 24:
        print(f"REFUSED: no token of at least 24 characters in {args.token_file}")
        return 2
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    srv = ThreadingHTTPServer((args.host, args.port), _handler(Relay(args.source_key, args.target_key), token))
    log.info("relay listening on %s:%d", args.host, args.port)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
