"""Format listing alerts and send them to a private Telegram chat."""

import re
import time
from datetime import UTC, datetime

import httpx

from . import IntegrationError, response_data

from .ebay import DELIVERY_COUNTRY, Listing

ALERT_LABELS = {
    "NEW_LISTING": "New listing",
    "PRICE_DROP": "Price drop",
    "STILL_AVAILABLE": "Still available",
}

def validate_chat_id(chat_id):
    if not re.fullmatch(r"[0-9]{1,16}", chat_id) or not 0 < int(chat_id) < 2**52:
        raise IntegrationError("Expected a positive private chat ID")


def send_message(client, token, chat_id, message):
    try:
        response = client.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message,
                  "link_preview_options": {"is_disabled": True}},
        )
    except (httpx.RequestError, httpx.InvalidURL) as exc:
        raise IntegrationError(f"Telegram network error ({type(exc).__name__})") from None
    if response_data(response, "Telegram").get("ok") is not True:
        raise IntegrationError("Telegram did not confirm delivery")


class Telegram:
    def __init__(self, client, token, chat_id):
        validate_chat_id(chat_id)
        self.client = client
        self.token = token
        self.chat_id = chat_id
        self.resume_at = 0
        self.next_message_at = 0

    def send(self, message):
        now = time.monotonic()
        if now < self.resume_at:
            raise IntegrationError("Telegram requests deferred by rate limit")
        if now < self.next_message_at:
            time.sleep(self.next_message_at - now)
        self.next_message_at = time.monotonic() + 1
        try:
            send_message(self.client, self.token, self.chat_id, message)
        except IntegrationError as exc:
            if exc.status == 429:
                delay = 60 if exc.retry_after is None else exc.retry_after.total_seconds()
                self.resume_at = time.monotonic() + max(1, delay)
            raise


def alert_message(event, product_name, listing: Listing):
    costs = ", ".join(f"{amount} {currency}" for amount, currency in listing.shipping)
    price_label = "Item price" if listing.fixed_price else "Auction price"
    return "\n".join([
        f"{ALERT_LABELS[event]} · {product_name[:150]}",
        f"eBay {listing.marketplace} · {datetime.now(UTC):%Y-%m-%d %H:%M UTC}",
        listing.title,
        f"{price_label}: {listing.price} {listing.currency}",
        f"Condition: {listing.condition}",
        f"Shipping estimates ({DELIVERY_COUNTRY} filter): {costs or "unknown"}",
        listing.url or f"Listing URL unavailable · eBay ID {listing.item_id}",
    ])
