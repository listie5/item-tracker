"""Exercise the polling cycle with a temporary database and fake HTTP services."""

import json
from dataclasses import replace

import httpx
import pytest

from app import IntegrationError
from app.database import DAY, Database
from app.ebay import Browse
from app.config import ConfigError, load_config
from app.main import main
from app.tracker import check
from app.notifier import send_message

WATCHLIST = """\
settings:
  delivery_country: CZ
  daily_api_budget: 100
  listing_retention_hours: 48
  account_deletion_ready: true
products:
  - id: manga-box-1
    name: Fairy Tail Manga Box Set 1
    isbn: "9781632368850"
    keywords: Fairy Tail Manga Box Set 1
"""


class Services:
    def __init__(self):
        self.item = {
            "itemId": "v1|123|0",
            "title": "Fairy Tail Manga Box Set 1",
            "price": {"value": "100.00", "currency": "EUR"},
            "buyingOptions": ["FIXED_PRICE"],
            "itemWebUrl": "https://www.ebay.de/itm/123",
            "shippingOptions": [{"shippingCost": {"value": "0.00", "currency": "EUR"}}],
        }
        self.country = "CZ"
        self.pages = {}
        self.failed_sites = set()
        self.search_statuses = []
        self.searches = []
        self.auth_count = 0
        self.details_count = 0
        self.seller_user_id = "immutable-seller"
        self.telegram_ok = True
        self.alerts = []

    def reply(self, request):
        if request.url.path.endswith("/token"):
            self.auth_count += 1
            return httpx.Response(200, json={
                "access_token": f"token-{self.auth_count}", "expires_in": 7200,
            })
        if request.url.path.endswith("/sendMessage"):
            if self.telegram_ok:
                # Parse the same serialized payload Telegram receives.
                self.alerts.append(json.loads(request.content)["text"])
            return httpx.Response(200, json={"ok": self.telegram_ok})
        assert request.headers["Authorization"] == f"Bearer token-{self.auth_count}"
        marketplace = request.headers["X-EBAY-C-MARKETPLACE-ID"]
        params = request.url.params
        if "/browse/v1/item/" in request.url.path:
            assert params["fieldgroups"] == "ADDITIONAL_SELLER_DETAILS"
            self.details_count += 1
            return httpx.Response(200, json={
                "itemId": request.url.path.rsplit("/", 1)[-1],
                "seller": {"username": "mutable-name", "userId": self.seller_user_id},
            })
        assert request.url.path.endswith("/item_summary/search")
        assert f"deliveryCountry:{self.country}" in params["filter"]
        assert "conditions:{NEW|USED}" in params["filter"]
        assert "buyingOptions:{FIXED_PRICE}" in params["filter"]
        assert params["limit"] == "20"
        assert ("gtin" in params) != ("q" in params)
        field = "gtin" if "gtin" in params else "q"
        self.searches.append((marketplace, field))
        if self.search_statuses:
            return httpx.Response(self.search_statuses.pop(0), headers={"Retry-After": "60"})
        if marketplace in self.failed_sites:
            return httpx.Response(403, text="private response")
        page = self.pages.get(field, [self.item])
        if not page:
            return httpx.Response(200, json={"total": 0})
        return httpx.Response(200, json={"total": len(page), "itemSummaries": page})


@pytest.fixture
def tracker(tmp_path):
    config = tmp_path / "products.yaml"
    services = Services()
    path = tmp_path / "tracker.sqlite3"

    def run(*, sites=("EBAY_DE",), preview=False, verify_seller_ids=False, now=DAY, retention=48,
            blocked=()):
        config.write_text(WATCHLIST.replace("settings:\n", f"settings:\n  blocked_listing_ids: {json.dumps(blocked)}\n"),
                          encoding="utf-8")
        settings, products = load_config(config)
        active_settings = replace(settings, marketplaces=sites, listing_retention_hours=retention,
                                  delivery_country=services.country)
        with Database(path, clock=lambda: now) as db, httpx.Client(transport=httpx.MockTransport(services.reply)) as client:
            browse = Browse(client, "app", "secret", lambda: db.reserve_browse_call(settings.daily_api_budget))

            def send(message):
                send_message(client, "fake-telegram-token", "123", message)

            return check(db, browse, active_settings, products, send=None if preview else send,
                         verify_seller_ids=verify_seller_ids)

    return services, run, path


def test_first_alert_merges_searches_and_survives_restart(tracker):
    services, run, _ = tracker
    assert run(sites=("EBAY_DE", "EBAY_GB")) == "success"
    assert services.searches == [
        ("EBAY_DE", "gtin"), ("EBAY_GB", "gtin"), ("EBAY_DE", "q"), ("EBAY_GB", "q"),
    ]
    assert services.auth_count == 1
    assert len(services.alerts) == 1
    message = services.alerts[0]
    assert message.startswith("New listing")
    assert "eBay EBAY_DE" in message and " UTC" in message
    assert "Item price: 100.00 EUR" in message
    assert "Shipping estimates (CZ filter): 0.00 EUR" in message
    assert message.endswith(services.item["itemWebUrl"])
    assert services.details_count == 1
    assert run() == "success"
    assert len(services.alerts) == 1


def test_alert_uses_the_same_country_as_search(tracker):
    services, run, _ = tracker
    services.country = "DE"
    assert run() == "success"
    assert "Shipping estimates (DE filter)" in services.alerts[0]


def test_seven_listings_have_seven_specific_alerts(tracker):
    services, run, _ = tracker
    items = [
        dict(services.item, itemId=f"v1|{i}|0", title=f"Fairy Tail Manga Box Set 1 edition {i}",
             condition="Good", itemWebUrl=f"https://www.ebay.de/itm/{i}?var={i}")
        for i in range(101, 108)
    ]
    services.pages = {"gtin": items, "q": items}
    assert run() == "success"
    assert len(services.alerts) == 7
    for item in items:
        message, = [m for m in services.alerts if m.endswith(item["itemWebUrl"])]
        assert item["title"] in message
        assert "Condition: Good" in message
        assert services.seller_user_id not in message


def test_missing_details_do_not_create_a_generic_search_link(tracker):
    services, run, _ = tracker
    services.item.update(shippingOptions=None, itemWebUrl=None)
    assert run() == "success"
    message, = services.alerts
    assert "Shipping estimates (CZ filter): unknown" in message
    assert "Condition: unknown" in message
    assert "Listing URL unavailable" in message and services.item["itemId"] in message
    assert "/sch/" not in message


def test_blocked_item_never_reaches_seller_lookup_or_alerts(tracker):
    services, run, _ = tracker
    services.item["itemId"] = "v1|123|456"
    assert run(blocked=("123",), sites=("EBAY_DE", "EBAY_GB")) == "success"
    assert services.alerts == []
    assert services.details_count == 0

    assert run(retention=360) == "success"
    assert len(services.alerts) == 1
    assert services.details_count == 1

    # The previously notified listing is now due for a reminder.
    assert run(blocked=("123",), now=15 * DAY, retention=360) == "success"
    assert len(services.alerts) == 1
    assert services.details_count == 1

    services.item["price"]["value"] = "80.00"
    assert run(blocked=("123",), now=15 * DAY, retention=360) == "success"
    assert len(services.alerts) == 1
    assert services.details_count == 1


def test_config_rejects_unquoted_blocked_listing_number(tmp_path):
    config = tmp_path / "products.yaml"
    config.write_text(WATCHLIST.replace("settings:\n", "settings:\n  blocked_listing_ids: [123]\n"),
                      encoding="utf-8")
    with pytest.raises(ConfigError, match="blocked_listing_ids"):
        load_config(config)


def test_cumulative_drops_use_last_successfully_notified_price(tracker):
    services, run, _ = tracker
    expected_alert_counts = [
        ("100.00", 1), ("97.00", 1), ("95.01", 1), ("95.00", 2), ("91.00", 2), ("90.25", 3),
    ]
    for amount, alert_count in expected_alert_counts:
        services.item["price"]["value"] = amount
        assert run() == "success"
        assert len(services.alerts) == alert_count
    assert services.alerts[-1].startswith("Price drop")


def test_currency_change_creates_new_comparison_baseline(tracker):
    services, run, _ = tracker
    assert run() == "success"
    services.item["price"] = {"value": "80.00", "currency": "GBP"}
    assert run() == "success"
    assert len(services.alerts) == 1
    services.item["price"]["value"] = "76.00"
    assert run() == "success"
    assert len(services.alerts) == 2
    assert services.alerts[1].startswith("Price drop")
    assert "Item price: 76.00 GBP" in services.alerts[1]
    assert services.alerts[1].endswith(services.item["itemWebUrl"])


def test_failed_alert_keeps_listing_eligible(tracker):
    services, run, path = tracker
    services.telegram_ok = False
    assert run() == "partial"
    with Database(path) as db:
        row = db.connection.execute("SELECT seller_user_id, baseline_price, notified_at FROM listings").fetchone()
        assert row == ("immutable-seller", None, None)
    services.telegram_ok = True
    assert run() == "success"
    assert services.alerts[0].startswith("New listing")
    services.telegram_ok = False
    services.item["price"]["value"] = "94.00"
    assert run() == "partial"
    services.telegram_ok = True
    assert run() == "success"
    assert len(services.alerts) == 2
    assert services.alerts[1].startswith("Price drop")


def test_sightings_do_not_delay_reminders_and_failed_reminder_retries(tracker):
    services, run, _ = tracker
    assert run(now=DAY, retention=336) == "success"
    assert run(now=10 * DAY, retention=336) == "success"
    assert run(now=15 * DAY - 1, retention=336) == "success"
    assert len(services.alerts) == 1
    services.telegram_ok = False
    assert run(now=15 * DAY, retention=336) == "partial"
    services.telegram_ok = True
    assert run(now=15 * DAY + 1, retention=336) == "success"
    assert services.alerts[-1].startswith("Still available")
    assert services.alerts[-1].endswith(services.item["itemWebUrl"])
    assert run(now=23 * DAY, retention=336) == "success"
    assert run(now=29 * DAY, retention=336) == "success"
    assert len(services.alerts) == 2
    assert run(now=29 * DAY + 1, retention=336) == "success"
    assert len(services.alerts) == 3


def test_price_drop_at_reminder_time_takes_priority_and_restarts_timer(tracker):
    services, run, _ = tracker
    assert run(now=DAY, retention=480) == "success"
    services.item["price"]["value"] = "94.00"
    assert run(now=15 * DAY, retention=480) == "success"
    assert len(services.alerts) == 2
    assert services.alerts[-1].startswith("Price drop")
    assert run(now=16 * DAY, retention=480) == "success"
    assert len(services.alerts) == 2


def test_reminder_preserves_unexpired_price_baseline(tracker):
    services, run, _ = tracker
    assert run(now=DAY, retention=480) == "success"
    services.item["price"]["value"] = "120.00"
    assert run(now=15 * DAY, retention=480) == "success"
    assert services.alerts[-1].startswith("Still available")
    services.item["price"]["value"] = "96.00"
    assert run(now=16 * DAY, retention=480) == "success"
    assert len(services.alerts) == 2
    services.item["price"]["value"] = "95.00"
    assert run(now=17 * DAY, retention=480) == "success"
    assert services.alerts[-1].startswith("Price drop")


def test_listing_expired_from_inactivity_is_new_if_found_again(tracker):
    services, run, _ = tracker
    assert run(now=DAY, retention=336) == "success"
    assert run(now=15 * DAY, retention=336) == "success"
    assert [message.split(" · ")[0] for message in services.alerts] == ["New listing", "New listing"]


def test_missing_seller_id_skips_persistence_and_alert(tracker):
    services, run, path = tracker
    services.seller_user_id = None
    assert run() == "partial"
    assert not services.alerts
    with Database(path) as db:
        assert db.connection.execute("SELECT COUNT(*) FROM listings").fetchone() == (0,)


def test_preview_does_not_save_listings_or_send_alerts(tracker):
    services, run, path = tracker
    assert run(preview=True) == "success"
    assert not services.alerts
    assert services.details_count == 0
    with Database(path) as db:
        assert db.connection.execute("SELECT COUNT(*) FROM listings").fetchone() == (0,)
        assert db.connection.execute("SELECT COUNT(*) FROM browse_calls").fetchone() == (2,)
        assert db.connection.execute("SELECT status, results_count FROM check_runs").fetchone() == ("success", 1)


@pytest.mark.parametrize(("seller_id", "status", "count"), [
    ("immutable-seller", "success", 1),
    (None, "partial", 0),
])
def test_seller_id_preview_reports_counts_without_saving_rows(tracker, caplog, seller_id, status, count):
    services, run, path = tracker
    services.seller_user_id = seller_id
    caplog.set_level("INFO", logger="tracker")
    assert run(preview=True, verify_seller_ids=True) == status
    assert f"Seller ID preview | verified={count} candidates=1" in caplog.text
    assert "immutable-seller" not in caplog.text
    assert services.details_count == 1
    assert not services.alerts
    with Database(path) as db:
        assert db.connection.execute("SELECT COUNT(*) FROM listings").fetchone() == (0,)
        assert db.connection.execute("SELECT COUNT(*) FROM browse_calls").fetchone() == (3,)


def test_distinguishes_empty_partial_and_failed_searches(tracker):
    services, run, path = tracker
    services.failed_sites = {"EBAY_GB"}
    assert run(sites=("EBAY_GB", "EBAY_DE")) == "partial"
    assert len(services.alerts) == 1
    assert run(sites=("EBAY_GB",)) == "failed"
    services.pages = {"gtin": [], "q": []}
    assert run() == "success"
    services.pages.clear()
    assert run() == "success"
    assert len(services.alerts) == 1
    with Database(path) as db:
        history = db.connection.execute(
            "SELECT status, results_count, error_message FROM check_runs ORDER BY id",
        ).fetchall()
    assert history == [
        ("partial", 1, "Browse HTTP 403"),
        ("failed", 0, "Browse HTTP 403"),
        ("success", 0, None),
        ("success", 1, None),
    ]


def test_keyword_requires_correct_box_set_and_buying_option(tracker):
    services, run, _ = tracker
    services.pages = {
        "gtin": [],
        "q": [
            dict(services.item, itemId="wrong-box", title="Fairy Tail Manga Box Set 2 includes volume 1"),
            dict(services.item, itemId="box-only", title="Fairy Tail Manga Box Set 1 empty box"),
            dict(services.item, itemId="bundle", title="Fairy Tail Manga Box Set 1-3"),
            dict(services.item, itemId="auction", buyingOptions=["AUCTION"]),
            services.item,
        ],
    }
    assert run() == "success"
    assert len(services.alerts) == 1
    assert services.alerts[0].endswith(services.item["itemWebUrl"])


def test_401_refresh_uses_budget_and_429_defers_other_searches(tmp_path):
    services = Services()
    services.search_statuses = [401]
    with Database(tmp_path / "tracker.sqlite3") as db:
        with httpx.Client(transport=httpx.MockTransport(services.reply)) as client:
            browse = Browse(client, "id", "secret", lambda: db.reserve_browse_call(5), clock=lambda: 0)

            def search():
                return browse.search("EBAY_DE", "gtin", "9781632368850", country="CZ",
                                     conditions=("NEW", "USED"), fixed_price_only=True)

            assert search() == [services.item]
            assert services.auth_count == 2
            services.search_statuses = [429]
            with pytest.raises(IntegrationError, match="retry after 60 seconds"):
                search()
            with pytest.raises(IntegrationError, match="deferred"):
                search()
        assert db.connection.execute("SELECT COUNT(*) FROM browse_calls").fetchone() == (3,)


def test_rolling_budget_survives_a_restart_and_expires(tmp_path):
    path = tmp_path / "tracker.sqlite3"
    with Database(path, clock=lambda: 100) as db:
        db.reserve_browse_call(1)
    with Database(path, clock=lambda: 100 + DAY - 1) as db:
        with pytest.raises(IntegrationError, match="Local Browse budget exhausted"):
            db.reserve_browse_call(1)
    with Database(path, clock=lambda: 101 + DAY) as db:
        db.reserve_browse_call(1)


def test_config_rejects_unquoted_isbn(tmp_path):
    config = tmp_path / "products.yaml"
    config.write_text(WATCHLIST.replace("\"9781632368850\"", "9781632368850"), encoding="utf-8")
    with pytest.raises(ConfigError, match="quoted GTIN"):
        load_config(config)


@pytest.mark.parametrize(("old_setting", "new_setting", "diagnostic"), [
    ("listing_retention_hours: 48", "listing_retention_hours: null", "Choose listing_retention_hours"),
    ("account_deletion_ready: true", "account_deletion_ready: false", "registered and tested eBay"),
])
def test_live_storage_gate(tmp_path, monkeypatch, caplog, old_setting, new_setting, diagnostic):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "products.yaml").write_text(
        WATCHLIST.replace(old_setting, new_setting),
        encoding="utf-8",
    )
    monkeypatch.setattr("app.main.ROOT", tmp_path)
    monkeypatch.setattr("app.main.signal.signal", lambda *_args: None)
    assert main(["--once"]) == 1
    assert diagnostic in caplog.text
    assert not (tmp_path / "data").exists()


def test_live_storage_requires_a_signed_notice_in_the_same_database(tmp_path, monkeypatch, caplog):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "products.yaml").write_text(WATCHLIST, encoding="utf-8")
    monkeypatch.setattr("app.main.ROOT", tmp_path)
    monkeypatch.setattr("app.main.load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("app.main.setting", lambda _name: "fake")
    monkeypatch.setattr("app.main.signal.signal", lambda *_args: None)
    assert main(["--once"]) == 1
    assert "no processed signed eBay deletion notice" in caplog.text
