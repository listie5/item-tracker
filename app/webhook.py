"""Serve signed eBay account-deletion notices behind a local HTTPS proxy."""

import base64
import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from dotenv import load_dotenv
from waitress import serve

from .http_utils import IntegrationError, response_data, setting
from .database import Database
from .ebay import EBAY, AppToken, valid_user_id

ROOT = Path(__file__).resolve().parents[1]
LOG = logging.getLogger("tracker.webhook")
ROUTE = "/ebay/account-deletion"
TOPIC = "MARKETPLACE_ACCOUNT_DELETION"
MAX_BODY = 32 * 1024
DIGESTS = {"SHA1": hashes.SHA1, "SHA256": hashes.SHA256}


class RejectedSignature(Exception):
    """The notification signature was missing, invalid or unsupported."""


class PublicKeys:
    def __init__(self, client, auth):
        self.client = client
        self.auth = auth
        self.cache = OrderedDict()
        self.fetches = deque()
        self.lock = threading.Lock()

    def get(self, key_id):
        with self.lock:
            now = time.monotonic()
            cached = self.cache.get(key_id)
            if cached and now < cached[0]:
                self.cache.move_to_end(key_id)
                return cached[1], cached[2]
            # An unknown request-supplied key ID can cause an outbound lookup.
            while self.fetches and self.fetches[0] <= now - 60:
                self.fetches.popleft()
            if len(self.fetches) >= 10:
                raise IntegrationError("Public-key lookups temporarily limited")
            self.fetches.append(now)
            key, digest = self.fetch(key_id)
            self.cache[key_id] = (time.monotonic() + 3600, key, digest)
            self.cache.move_to_end(key_id)
            if len(self.cache) > 32:
                self.cache.popitem(last=False)
            return key, digest

    def fetch(self, key_id):
        url = EBAY + "/commerce/notification/v1/public_key/" + key_id
        response = self.client.get(url, headers={"Authorization": f"Bearer {self.auth.get()}"})
        if response.status_code == 401:
            self.auth.token = None
            response = self.client.get(url, headers={"Authorization": f"Bearer {self.auth.get()}"})
        if response.status_code in {400, 404}:
            raise RejectedSignature
        data = response_data(response, "Notification public key")
        digest = str(data.get("digest", "")).upper()
        value = data.get("key")
        if str(data.get("algorithm", "")).upper() != "ECDSA" or digest not in DIGESTS or not isinstance(value, str):
            raise IntegrationError("eBay returned unsupported public-key metadata")
        try:
            # eBay may return PEM markers and key material on a single line.
            begin, end = "-----BEGIN PUBLIC KEY-----", "-----END PUBLIC KEY-----"
            value = value.strip()
            if value.startswith(begin) and value.endswith(end):
                pem = f"{begin}\n{value[len(begin):-len(end)].strip()}\n{end}\n"
                key = serialization.load_pem_public_key(pem.encode("ascii"))
            else:
                key = serialization.load_der_public_key(base64.b64decode(value, validate=True))
        except (ValueError, UnsupportedAlgorithm):
            raise IntegrationError("eBay returned an unreadable public key") from None
        if not isinstance(key, ec.EllipticCurvePublicKey):
            raise IntegrationError("eBay returned a non-EC public key")
        return key, digest


def verify(body, header, keys):
    if not header or len(header) > 4096:
        raise RejectedSignature
    try:
        fields = json.loads(base64.b64decode(header, validate=True))
        key_id = fields["kid"]
        digest = fields["digest"].upper()
        signature = base64.b64decode(fields["signature"], validate=True)
        if (fields["alg"].upper() != "ECDSA" or digest not in DIGESTS
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key_id)):
            raise RejectedSignature
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise RejectedSignature from None
    public_key, expected_digest = keys.get(key_id)
    if digest != expected_digest:
        raise RejectedSignature
    try:
        public_key.verify(signature, body, ec.ECDSA(DIGESTS[digest]()))
    except (InvalidSignature, ValueError):
        raise RejectedSignature from None


def deletion_user_id(body):
    notice = json.loads(body)
    metadata = notice["metadata"]
    if metadata["topic"] != TOPIC or metadata["schemaVersion"] != "1.0":
        raise ValueError("Unexpected eBay notification topic or schema")
    user_id = notice["notification"]["data"]["userId"]
    if not valid_user_id(user_id):
        raise ValueError("Missing immutable userId")
    return user_id


def build_app(endpoint, token, keys, database_path):
    def reply(start_response, status, payload=None):
        headers = [("Cache-Control", "no-store")]
        content = b"" if payload is None else json.dumps(payload).encode("utf-8")
        if status != 204:
            headers.append(("Content-Length", str(len(content))))
        if payload is not None:
            headers.append(("Content-Type", "application/json"))
        if status == 405:
            headers.append(("Allow", "GET, POST"))
        start_response(f"{status} {HTTPStatus(status).phrase}", headers)
        return [content] if content else []

    def app(environ, start_response):
        if environ["PATH_INFO"] != ROUTE:
            return reply(start_response, 404)
        method = environ["REQUEST_METHOD"]
        if method == "GET":
            try:
                fields = parse_qs(environ["QUERY_STRING"], keep_blank_values=True, max_num_fields=4)
                challenge, = fields.get("challenge_code", [])
                if len(challenge) > 256 or not challenge.isprintable():
                    raise ValueError
            except ValueError:
                return reply(start_response, 400)
            digest = hashlib.sha256((challenge + token + endpoint).encode("utf-8")).hexdigest()
            return reply(start_response, 200, {"challengeResponse": digest})
        if method != "POST":
            return reply(start_response, 405)
        length = environ.get("CONTENT_LENGTH", "")
        if not re.fullmatch(r"[0-9]{1,8}", length) or int(length) == 0:
            return reply(start_response, 400)
        if int(length) > MAX_BODY:
            return reply(start_response, 413)
        body = environ["wsgi.input"].read(int(length))
        if len(body) != int(length):
            return reply(start_response, 400)
        try:
            verify(body, environ.get("HTTP_X_EBAY_SIGNATURE"), keys)
        except RejectedSignature:
            return reply(start_response, 412)
        except (IntegrationError, httpx.RequestError, UnsupportedAlgorithm):
            LOG.warning("eBay signature verification temporarily unavailable")
            return reply(start_response, 503)
        try:
            user_id = deletion_user_id(body)
        except (ValueError, KeyError, TypeError, RecursionError):
            LOG.warning("Rejected a signed deletion notice with an unexpected payload")
            return reply(start_response, 400)
        try:
            with Database(database_path, recover_runs=False) as db:
                removed = db.delete_account(user_id)
        except (IntegrationError, sqlite3.Error):
            LOG.error("Unable to commit eBay deletion notice")
            return reply(start_response, 503)
        LOG.info("Verified eBay deletion notice | rows deleted=%d", removed)
        return reply(start_response, 204)

    return app


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    load_dotenv(ROOT / ".env", interpolate=False)
    try:
        endpoint = setting("EBAY_DELETION_ENDPOINT_URL")
        parts = urlsplit(endpoint)
        if (parts.scheme != "https" or not parts.hostname or parts.path != ROUTE
                or parts.query or parts.fragment or parts.username is not None):
            raise IntegrationError(f"EBAY_DELETION_ENDPOINT_URL must be a public HTTPS URL ending in {ROUTE}")
        token = setting("EBAY_DELETION_VERIFICATION_TOKEN")
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,80}", token):
            raise IntegrationError("EBAY_DELETION_VERIFICATION_TOKEN must use 32–80 letters, digits, hyphens or underscores")
        data = ROOT / "data"
        data.mkdir(exist_ok=True)
        database_path = data / "tracker.sqlite3"
        with Database(database_path, recover_runs=False):
            pass
        with httpx.Client(timeout=4.0) as client:
            auth = AppToken(client, setting("EBAY_CLIENT_ID"), setting("EBAY_CLIENT_SECRET"))
            app = build_app(endpoint, token, PublicKeys(client, auth), database_path)
            serve(app, host="127.0.0.1", port=8081, max_request_header_size=16 * 1024,
                  max_request_body_size=MAX_BODY, expose_tracebacks=False)
    except IntegrationError as exc:
        LOG.error("%s", exc)
        return 1
    except (OSError, sqlite3.Error, ValueError) as exc:
        LOG.error("Webhook startup failed (%s)", type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
