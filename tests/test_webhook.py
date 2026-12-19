"""Verify deletion handling with generated test keys and a temporary SQLite file."""

import base64
import hashlib
import io
import json
import sqlite3
from decimal import Decimal
from wsgiref.util import setup_testing_defaults

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app import IntegrationError
from app.database import Database
from app.ebay import AppToken, Listing
from app.webhook import ROUTE, TOPIC, PublicKeys, build_app

ENDPOINT = "https://tracker.example" + ROUTE
TOKEN = "test-verification-token-for-local-use"
BODY = json.dumps({
    "metadata": {"topic": TOPIC, "schemaVersion": "1.0"},
    "notification": {"data": {"userId": "seller-1", "username": "seller-2"}},
}, indent=2).encode()


def b64(value):
    return base64.b64encode(value).decode("ascii")


def call(app, method, *, query="", body=b"", signature=""):
    env = {}
    setup_testing_defaults(env)
    env.update(PATH_INFO=ROUTE, REQUEST_METHOD=method, QUERY_STRING=query,
               CONTENT_LENGTH=str(len(body)), HTTP_X_EBAY_SIGNATURE=signature)
    env["wsgi.input"] = io.BytesIO(body)
    response = {}

    def start(status, headers):
        response.update(status=int(status.split()[0]), headers=dict(headers))

    payload = b"".join(app(env, start))
    return response["status"], response["headers"], payload


@pytest.fixture
def webhook(tmp_path):
    path = tmp_path / "tracker.sqlite3"
    item = Listing("v1|111|0", Decimal("10"), "EUR", "EBAY_DE", True)
    with Database(path) as db:
        generation = db.deletion_generation()
        db.observe("product-1", item, "seller-1", generation)
        db.observe("product-2", item, "seller-1", generation)
        db.observe("product-3", item, "seller-2", generation)
        run_id = db.begin_run()

    signing_key = ec.generate_private_key(ec.SECP256R1())
    pem = signing_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    signature = b64(json.dumps({
        "alg": "ecdsa", "digest": "SHA256", "kid": "testing-key",
        "signature": b64(signing_key.sign(BODY, ec.ECDSA(hashes.SHA256()))),
    }).encode())
    requests = []

    def reply(request):
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"access_token": "fake-oauth", "expires_in": 7200})
        assert request.url.path == "/commerce/notification/v1/public_key/testing-key"
        assert request.headers["Authorization"] == "Bearer fake-oauth"
        return httpx.Response(200, json={
            "algorithm": "ECDSA", "digest": "SHA256", "key": pem.decode().replace("\n", ""),
        })

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        keys = PublicKeys(client, AppToken(client, "fake-id", "fake-secret"))
        yield build_app(ENDPOINT, TOKEN, keys, path), path, signature, requests, item, generation, run_id


def test_endpoint_challenge_uses_configured_public_url(webhook):
    app, _, _, requests, *_ = webhook
    status, headers, payload = call(app, "GET", query="challenge_code=hello")
    expected = hashlib.sha256(f"hello{TOKEN}{ENDPOINT}".encode()).hexdigest()
    assert status == 200 and headers["Content-Type"] == "application/json"
    assert json.loads(payload) == {"challengeResponse": expected}
    assert not requests


def test_signed_notice_removes_only_that_account_and_retry_is_safe(webhook):
    app, path, signature, requests, item, generation, run_id = webhook
    for _ in range(2):
        assert call(app, "POST", body=BODY, signature=signature)[0] == 204
    assert [request.method for request in requests] == ["POST", "GET"]
    with Database(path, recover_runs=False) as db:
        assert db.connection.execute("SELECT product_id, seller_user_id FROM listings").fetchall() == [
            ("product-3", "seller-2"),
        ]
        assert db.connection.execute("SELECT status FROM check_runs WHERE id = ?", (run_id,)).fetchone() == ("running",)
        with pytest.raises(IntegrationError, match="notice arrived"):
            db.observe("product-1", item, "seller-1", generation)


def test_unsigned_and_changed_bodies_leave_rows_intact(webhook):
    app, path, signature, *_ = webhook
    assert call(app, "POST", body=BODY)[0] == 412
    assert call(app, "POST", body=BODY + b" ", signature=signature)[0] == 412
    with Database(path, recover_runs=False) as db:
        assert db.connection.execute("SELECT COUNT(*) FROM listings").fetchone() == (3,)


def test_temporary_database_failure_does_not_acknowledge_notice(webhook):
    app, path, signature, *_ = webhook
    # Fail the SQLite opener without locking the test process for its timeout.
    path.rename(path.with_suffix(".offline"))
    path.mkdir()
    assert call(app, "POST", body=BODY, signature=signature)[0] == 503


def test_empty_preview_schema_preserves_usage_on_upgrade(tmp_path):
    path = tmp_path / "tracker.sqlite3"
    with sqlite3.connect(path) as old:
        old.executescript("""
            CREATE TABLE listings (product_id TEXT, external_item_id TEXT, last_price TEXT);
            CREATE TABLE browse_calls (called_at INTEGER NOT NULL);
            INSERT INTO browse_calls VALUES (100);
        """)
    old.close()
    with Database(path) as db:
        assert db.connection.execute("SELECT seller_user_id FROM listings").fetchall() == []
        assert db.connection.execute("SELECT called_at FROM browse_calls").fetchall() == [(100,)]
