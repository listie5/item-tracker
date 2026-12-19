"""Coordinate a single watchlist check, including previews and delivery."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from .config import Product, Settings
from .database import DAY, AlertState, Database
from .ebay import Browse, Listing, normalize
from .http_utils import IntegrationError
from .notifier import AlertType, alert_message

LOG = logging.getLogger("tracker")
REMINDER_INTERVAL = 14 * DAY
Sender = Callable[[str], None]


def determine_alert(listing: Listing, state: AlertState, threshold: Decimal,
                    now: float) -> AlertType | None:
    """A qualifying drop takes precedence over a reminder due at the same time."""
    if state.last_alert_at is None:
        return AlertType.NEW_LISTING
    baseline = state.baseline
    if (listing.fixed_price and baseline is not None and listing.price < baseline
            and (baseline - listing.price) * 100 >= baseline * threshold):
        return AlertType.PRICE_DROP
    if now >= state.last_alert_at + REMINDER_INTERVAL:
        return AlertType.STILL_AVAILABLE
    return None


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


def search_product(browse: Browse, settings: Settings, product: Product, run: Run) -> list[Listing]:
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
                if listing is None or listing.item_number in settings.blocked_listing_ids:
                    continue
                previous = matches.get(listing.item_id)
                if previous is None or (listing.fixed_price and not previous.fixed_price):
                    matches[listing.item_id] = listing
    return list(matches.values())


def notify(db: Database, browse: Browse, send: Sender, settings: Settings,
           product: Product, listing: Listing, run: Run) -> None:
    generation = db.deletion_generation()
    try:
        seller_user_id = browse.seller_id(listing.marketplace, listing.item_id)
        state = db.observe(product.id, listing, seller_user_id, generation)
    except IntegrationError as exc:
        run.fail(f"{product.id} listing state", exc)
        return
    event = determine_alert(listing, state, settings.minimum_price_drop_percent, db.clock())
    if event is None:
        return
    try:
        send(alert_message(event, product.name, listing, country=settings.delivery_country))
    except IntegrationError as exc:
        run.fail(f"{product.id} {event}", exc)
        return
    db.mark_notified(product.id, listing, update_price=event != AlertType.STILL_AVAILABLE)
    run.sent += 1


def check(db: Database, browse: Browse, settings: Settings, products: list[Product], *,
          send: Sender | None = None, verify_seller_ids: bool = False) -> str:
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
