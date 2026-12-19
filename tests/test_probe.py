"""Use fake HTTP responses to exercise the same functions as the CLI."""

from urllib.parse import parse_qs

import httpx
import pytest

from probe import ISBN, ProbeError, listing_message, search, send_test, show_quota


@pytest.mark.parametrize("keywords,marketplace", [(None, "EBAY_DE"), ("Fairy Tail", "EBAY_GB")])
def test_search(keywords, marketplace, capsys):
    # MockTransport passes each outgoing request to reply() so we can inspect
    # the OAuth form and the Browse query before returning fake responses.
    def reply(request):
        if request.method == "POST":
            assert request.headers["Authorization"].startswith("Basic ")
            assert parse_qs(request.content.decode())["grant_type"] == ["client_credentials"]
            return httpx.Response(200, json={"access_token": "fake-token"})
        assert request.headers["Authorization"] == "Bearer fake-token"
        assert request.headers["X-EBAY-C-MARKETPLACE-ID"] == marketplace
        params = request.url.params
        assert params.get("gtin") == (None if keywords else ISBN)
        assert params.get("q") == keywords
        assert "deliveryCountry:CZ" in params["filter"]
        return httpx.Response(200, json={"total": 0})

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        assert search(client, "id", "secret", keywords, marketplace=marketplace) == []
    # capsys captures terminal output so we can check it for leaked tokens.
    assert "fake-token" not in capsys.readouterr().out


@pytest.mark.parametrize("failure", ["OAuth", "Browse"])
def test_denial_is_not_empty(failure):
    # Allow OAuth to succeed when testing a Browse denial. The error should
    # name the stage where the request failed.
    def reply(request):
        if failure == "Browse" and request.method == "POST":
            return httpx.Response(200, json={"access_token": "fake-token"})
        return httpx.Response(403, text="sensitive detail")

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        with pytest.raises(ProbeError, match=f"^{failure} HTTP 403$"):
            search(client, "id", "secret")


@pytest.mark.parametrize("status,ok", [(200, True), (200, False), (401, False)])
def test_telegram(status, ok):
    def reply(request):
        assert request.url.path.endswith("/sendMessage")
        return httpx.Response(status, json={"ok": ok})

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        if ok:
            send_test(client, "fake-token", "123")
        else:
            with pytest.raises(ProbeError) as error:
                send_test(client, "fake-token", "123")
            assert "fake-token" not in str(error.value)


def test_rate_limit_stops_after_one_search():
    # Record the full request sequence to catch any unexpected retry.
    methods = []

    def reply(request):
        methods.append(request.method)
        if request.method == "POST":
            return httpx.Response(200, json={"access_token": "fake-token"})
        return httpx.Response(429, headers={"Retry-After": "60"})

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        with pytest.raises(ProbeError, match="Browse HTTP 429.*after 60 seconds"):
            search(client, "id", "secret")
    assert methods == ["POST", "GET"]


def test_quota_reads_application_usage(capsys):
    def reply(request):
        if request.method == "POST":
            return httpx.Response(200, json={"access_token": "fake-token"})
        assert request.url.params["api_name"] == "browse"
        assert request.url.params["api_context"] == "buy"
        assert request.headers["Authorization"] == "Bearer fake-token"
        return httpx.Response(200, json={"rateLimits": [{"resources": [{
            "name": "browse",
            "rates": [{"timeWindow": 86400, "count": 1, "limit": 5000,
                       "remaining": 4999, "reset": "2026-12-18T00:00:00Z"}],
        }]}]})

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        show_quota(client, "id", "secret")
    assert "remaining 4999" in capsys.readouterr().out


def test_listing_message_includes_details():
    message = listing_message({
        "title": "Fairy Tail Box Set",
        "condition": "Like New",
        "price": {"value": "45.00", "currency": "EUR"},
        "itemWebUrl": "https://www.ebay.de/itm/123",
    }, marketplace="EBAY_GB")
    assert "eBay EBAY_GB listing snapshot" in message
    assert "Like New" in message
    assert "45.00 EUR" in message
    assert "https://www.ebay.de/itm/123" in message
    assert "Shipping estimates (CZ filter): unknown" in message
