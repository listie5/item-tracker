"""Load the watchlist and run one check or poll on an interval."""

import argparse
import logging
import re
import signal
import sqlite3
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import httpx
import yaml
from dotenv import load_dotenv

from . import IntegrationError, setting
from .database import DAY, Database, process_lock
from .ebay import DELIVERY_COUNTRY, MARKETPLACES, Browse, normalize
from .notifier import Telegram, alert_message

ROOT = Path(__file__).resolve().parents[1]
LOG = logging.getLogger("tracker")
REMINDER_INTERVAL = 14 * DAY


class ConfigError(Exception):
    """A configuration problem that can be corrected before starting the tracker."""


@dataclass(frozen=True)
class Product:
    id: str
    name: str
    isbn: str | None
    keywords: str | None
    enabled: bool
    fixed_price_only: bool
    conditions: tuple[str, ...]


@dataclass(frozen=True)
class Settings:
    check_interval_minutes: int
    delivery_country: str
    daily_api_budget: int | None
    marketplaces: tuple[str, ...]
    minimum_price_drop_percent: Decimal
    listing_retention_hours: int | None
    account_deletion_ready: bool
    blocked_listing_ids: frozenset[str]


def mapping(value, keys, label):
    if not isinstance(value, dict) or set(value) - set(keys.split()):
        raise ConfigError(f"{label} must be a mapping with supported keys ({keys})")
    return value


def positive_integer(value, label, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ConfigError(f"{label} must be an integer from 1 to {maximum}")
    return value


def choices(value, allowed, label):
    if not isinstance(value, list) or not value or any(item not in allowed for item in value):
        raise ConfigError(f"{label} must be a nonempty list using {", ".join(allowed)}")
    if len(set(value)) != len(value):
        raise ConfigError(f"{label} cannot contain duplicates")
    return tuple(value)


def settings_from_yaml(raw):
    values = mapping(raw, "check_interval_minutes delivery_country daily_api_budget marketplaces "
                     "minimum_price_drop_percent listing_retention_hours account_deletion_ready "
                     "blocked_listing_ids", "settings")
    interval = positive_integer(values.get("check_interval_minutes", 15), "check_interval_minutes", 1440)
    country = values.get("delivery_country", DELIVERY_COUNTRY)
    if not isinstance(country, str) or not re.fullmatch("[A-Z]{2}", country):
        raise ConfigError("delivery_country must be a two-letter uppercase country code")
    budget = values.get("daily_api_budget")
    if budget is not None:
        budget = positive_integer(budget, "daily_api_budget", 1_000_000)
    sites = choices(values.get("marketplaces", list(MARKETPLACES)), MARKETPLACES, "marketplaces")
    threshold = str(values.get("minimum_price_drop_percent", 5))
    if not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,2})?", threshold) or not 0 < Decimal(threshold) <= 100:
        raise ConfigError("minimum_price_drop_percent must be greater than 0 and at most 100 (up to two decimals)")
    retention = values.get("listing_retention_hours")
    if retention is not None:
        retention = positive_integer(retention, "listing_retention_hours", 8760)
    deletion_ready = values.get("account_deletion_ready", False)
    if type(deletion_ready) is not bool:
        raise ConfigError("account_deletion_ready must be a boolean")
    blocked = values.get("blocked_listing_ids", [])
    if not isinstance(blocked, list) or any(
        not isinstance(item, str) or not re.fullmatch(r"[0-9]{1,20}", item)
        for item in blocked
    ):
        raise ConfigError("blocked_listing_ids must be a list of quoted eBay item numbers")
    return Settings(interval, country, budget, sites, Decimal(threshold), retention, deletion_ready,
                    frozenset(blocked))


def product_from_yaml(raw, position):
    label = f"products entry {position}"
    values = mapping(raw, "id name isbn keywords enabled fixed_price_only conditions", label)
    product_id = values.get("id")
    if not isinstance(product_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", product_id):
        raise ConfigError(f"{label} needs an id using lowercase letters, digits, hyphens or underscores")
    name = values.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ConfigError(f"{label} needs a name")
    isbn = values.get("isbn")
    if isbn is not None and (not isinstance(isbn, str) or not re.fullmatch(r"[0-9]{8}|[0-9]{12,14}", isbn)):
        raise ConfigError(f"{label} isbn must be a quoted GTIN (8, 12, 13 or 14 digits, including ISBN-13)")
    keywords = values.get("keywords")
    if keywords is not None:
        if not isinstance(keywords, str) or not re.search(r"[^\W_]", keywords) or len(keywords.strip()) > 100:
            raise ConfigError(f"{label} keywords must contain letters or numbers and be at most 100 characters")
        keywords = keywords.strip()
    if not isbn and not keywords:
        raise ConfigError(f"{label} needs an isbn or keywords")
    enabled = values.get("enabled", True)
    fixed_price = values.get("fixed_price_only", True)
    if type(enabled) is not bool or type(fixed_price) is not bool:
        raise ConfigError(f"{label} enabled and fixed_price_only must be booleans")
    conditions = choices(values.get("conditions", ["new", "used"]), ("new", "used"), f"{label} conditions")
    return Product(product_id, name.strip(), isbn, keywords, enabled, fixed_price,
                   tuple(condition.upper() for condition in conditions))


def load_config(path):
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f" at line {mark.line + 1}" if mark else ""
        raise ConfigError(f"Invalid watchlist YAML{location}") from None
    except (OSError, UnicodeError):
        raise ConfigError(f"Could not read the watchlist at {path}") from None
    root = mapping(raw, "settings products", "watchlist")
    settings = settings_from_yaml(root.get("settings", {}))
    products = root.get("products")
    if not isinstance(products, list):
        raise ConfigError("products must be a list")
    entries = [product_from_yaml(product, position) for position, product in enumerate(products, start=1)]
    if len({product.id for product in entries}) != len(entries):
        raise ConfigError("Product ids must be unique")
    return settings, entries


@dataclass
class Run:
    successful_searches: int = 0
    results: int = 0
    sent: int = 0
    failures: int = 0
    first_error: str | None = None

    def fail(self, context, error):
        LOG.warning("%s | %s", context, error)
        self.failures += 1
        if self.first_error is None:
            self.first_error = str(error)

    def status(self):
        if self.failures:
            return "partial" if self.successful_searches else "failed"
        return "success"


def search_product(browse, settings, product, run):
    matches = {}
    for field, query in (("gtin", product.isbn), ("q", product.keywords)):
        if query is None:
            continue
        for site in settings.marketplaces:
            try:
                page = browse.search(site, field, query, country=settings.delivery_country,
                                     conditions=product.conditions, fixed_price_only=product.fixed_price_only)
            except IntegrationError as exc:
                run.fail(f"{product.id} {site} {field}", exc)
                continue
            run.successful_searches += 1
            LOG.info("%s %s %s | Browse returned %d results", product.id, site, field, len(page))
            for item in page:
                listing = normalize(item, site, field, query,
                                    fixed_price_only=product.fixed_price_only)
                if listing is None:
                    continue
                # Browse wraps the number from the listing URL as v1|number|variation.
                item_id = listing.item_id
                item_number = item_id.split("|", 2)[1] if item_id.startswith("v1|") else item_id
                if item_number in settings.blocked_listing_ids:
                    continue
                previous = matches.get(listing.item_id)
                if previous is None or (listing.fixed_price and not previous.fixed_price):
                    matches[listing.item_id] = listing
    return matches.values()


def notify(db, browse, send, settings, product, listing, run):
    generation = db.deletion_generation()
    try:
        seller_user_id = browse.seller_id(listing.marketplace, listing.item_id)
        last_alert_at, baseline = db.observe(product.id, listing, seller_user_id, generation)
    except IntegrationError as exc:
        run.fail(f"{product.id} listing state", exc)
        return
    if last_alert_at is None:
        event = "NEW_LISTING"
    elif (listing.fixed_price and listing.price < baseline
          and (baseline - listing.price) * 100 >= baseline * settings.minimum_price_drop_percent):
        event = "PRICE_DROP"
    elif db.clock() >= last_alert_at + REMINDER_INTERVAL:
        event = "STILL_AVAILABLE"
    else:
        return
    try:
        send(alert_message(event, product.name, listing))
    except IntegrationError as exc:
        run.fail(f"{product.id} {event}", exc)
        return
    db.mark_notified(product.id, listing, update_price=event != "STILL_AVAILABLE")
    run.sent += 1


def check(db, browse, settings, products, *, send=None, verify_seller_ids=False):
    retention = settings.listing_retention_hours if send is not None else None
    db.prune(retention)
    run = Run()
    run_id = db.begin_run()
    status = "failed"
    verified = 0
    try:
        for product in products:
            if not product.enabled:
                continue
            matches = search_product(browse, settings, product, run)
            run.results += len(matches)
            LOG.info("%s | %d unique matches", product.id, len(matches))
            if send is not None:
                for listing in matches:
                    notify(db, browse, send, settings, product, listing, run)
            elif verify_seller_ids:
                for listing in matches:
                    try:
                        browse.seller_id(listing.marketplace, listing.item_id)
                    except IntegrationError as exc:
                        run.fail(f"{product.id} {listing.marketplace} seller ID lookup", exc)
                    else:
                        verified += 1
        status = run.status()
    except KeyboardInterrupt:
        status = "interrupted"
        raise
    finally:
        db.finish_run(run_id, status, run.results, run.first_error)
    if verify_seller_ids:
        LOG.info("Seller ID preview | verified=%d candidates=%d", verified, run.results)
    LOG.info("Check %s | successful searches=%d matches=%d alerts=%d failures=%d",
             status, run.successful_searches, run.results, run.sent, run.failures)
    return status


def stop(_signum, _frame):
    raise KeyboardInterrupt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Run one check with SQLite state and Telegram alerts")
    mode.add_argument("--preview", action="store_true", help="Search once and log counts only")
    parser.add_argument("--verify-seller-ids", action="store_true",
                        help="In preview mode, count candidates with valid seller IDs")
    args = parser.parse_args(argv)
    if args.verify_seller_ids and not args.preview:
        parser.error("--verify-seller-ids requires --preview")
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(level=logging.INFO, format="%(asctime)sZ %(levelname)s %(message)s")
    # HTTPX request logs contain full URLs, including Telegram's token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    signal.signal(signal.SIGTERM, stop)
    try:
        settings, products = load_config(ROOT / "config" / "products.yaml")
        if not any(product.enabled for product in products):
            LOG.info("Watchlist has no enabled products")
            return 0
        if settings.daily_api_budget is None:
            raise ConfigError("Set daily_api_budget using the application's Browse quota first")
        if not args.preview and settings.listing_retention_hours is None:
            raise ConfigError("Choose listing_retention_hours before enabling live listing storage, or use --preview")
        if not args.preview and not settings.account_deletion_ready:
            raise ConfigError("Live listing storage requires a registered and tested eBay account-deletion webhook")

        load_dotenv(ROOT / ".env", interpolate=False)
        client_id, secret = setting("EBAY_CLIENT_ID"), setting("EBAY_CLIENT_SECRET")
        data_dir = ROOT / "data"
        data_dir.mkdir(exist_ok=True)
        with process_lock(data_dir / "tracker.lock"), Database(data_dir / "tracker.sqlite3") as db:
            if not args.preview and db.deletion_generation() == 0:
                raise ConfigError("This SQLite file has no processed signed eBay deletion notice. "
                                  "Run the Developer Portal webhook test before enabling live storage.")
            with httpx.Client(timeout=15.0) as client:
                send = None
                if not args.preview:
                    send = Telegram(client, setting("TELEGRAM_BOT_TOKEN"), setting("TELEGRAM_CHAT_ID")).send
                browse = Browse(client, client_id, secret, lambda: db.reserve_browse_call(settings.daily_api_budget))
                while True:
                    status = check(db, browse, settings, products, send=send,
                                   verify_seller_ids=args.verify_seller_ids)
                    if args.once or args.preview:
                        return 0 if status == "success" else 1
                    time.sleep(settings.check_interval_minutes * 60)
    except (ConfigError, IntegrationError) as exc:
        LOG.error("%s", exc)
        return 1
    except (OSError, sqlite3.Error) as exc:
        LOG.error("Local tracker storage error (%s)", type(exc).__name__)
        return 1
    except KeyboardInterrupt:
        LOG.info("Tracker stopped")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
