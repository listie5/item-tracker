"""Load the watchlist and run one check or poll on an interval."""

import argparse
import logging
import signal
import sqlite3
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv

from .http_utils import IntegrationError, setting
from .config import ConfigError, load_config
from .database import Database, process_lock
from .ebay import Browse
from .notifier import Telegram
from .tracker import check

ROOT = Path(__file__).resolve().parents[1]
LOG = logging.getLogger("tracker")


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
