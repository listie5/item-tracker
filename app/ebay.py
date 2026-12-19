"""Use eBay Browse to return the first page of each search."""

import re
import time
from dataclasses import dataclass
from decimal import Decimal
from urllib.parse import quote

import httpx

from .http_utils import IntegrationError, response_data

EBAY = "https://api.ebay.com"
DEFAULT_MARKETPLACE = "EBAY_DE"
MARKETPLACES = (DEFAULT_MARKETPLACE, "EBAY_GB", "EBAY_US")
DELIVERY_COUNTRY = "CZ"


def mint_token(client, client_id, secret):
    response = client.post(
        EBAY + "/identity/v1/oauth2/token",
        auth=(client_id, secret),
        data={"grant_type": "client_credentials",
              "scope": "https://api.ebay.com/oauth/api_scope"},
    )
    data = response_data(response, "OAuth")
    token = data.get("access_token")
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
        raise IntegrationError("OAuth response missing a valid token")
    return token, data.get("expires_in")


def search_page(client, token, marketplace, params):
    headers = {"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": marketplace}
    response = client.get(
        EBAY + "/buy/browse/v1/item_summary/search", headers=headers, params=params,
    )
    data = response_data(response, "Browse")
    items = data.get("itemSummaries", [] if data.get("total") == 0 else None)
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise IntegrationError("Browse response missing valid results")
    return items


class AppToken:
    def __init__(self, client, client_id, secret, *, clock=time.monotonic):
        self.client = client
        self.client_id = client_id
        self.secret = secret
        self.clock = clock
        self.token = None
        self.token_deadline = 0

    def get(self):
        if self.token and self.clock() < self.token_deadline:
            return self.token
        started = self.clock()
        token, lifetime = mint_token(self.client, self.client_id, self.secret)
        if type(lifetime) is not int or not 0 < lifetime < 10**9:
            raise IntegrationError("OAuth response missing a valid token lifetime")
        self.token = token
        self.token_deadline = started + lifetime - min(60, lifetime / 2)
        return token


class Browse:
    def __init__(self, client, client_id, secret, reserve_call, *, clock=time.monotonic,
                 sleep=time.sleep):
        self.client = client
        self.auth = AppToken(client, client_id, secret, clock=clock)
        self.reserve_call = reserve_call
        self.clock = clock
        self.sleep = sleep
        self.resume_at = 0

    def search(self, marketplace, field, query, *, country, conditions, fixed_price_only):
        buying_options = "FIXED_PRICE" if fixed_price_only else "FIXED_PRICE|AUCTION"
        filters = [f"buyingOptions:{{{buying_options}}}", f"deliveryCountry:{country}"]
        filters.append("conditions:{" + "|".join(conditions) + "}")
        params = {field: query, "limit": 20, "filter": ",".join(filters)}
        return self.request(lambda token: search_page(self.client, token, marketplace, params))

    def seller_id(self, marketplace, item_id):
        def fetch(token):
            response = self.client.get(
                EBAY + "/buy/browse/v1/item/" + quote(item_id, safe=""),
                headers={"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": marketplace},
                params={"fieldgroups": "ADDITIONAL_SELLER_DETAILS"},
            )
            data = response_data(response, "Browse item details")
            seller = data.get("seller")
            user_id = seller.get("userId") if isinstance(seller, dict) else None
            if data.get("itemId") != item_id or not valid_user_id(user_id):
                raise IntegrationError("Browse item details missing a verified listing ID or seller userId")
            return user_id

        return self.request(fetch)

    def request(self, fetch):
        if self.clock() < self.resume_at:
            raise IntegrationError("eBay requests deferred by Retry-After or rate limit")
        refreshed = False
        retried = False
        while True:
            try:
                token = self.auth.get()
                self.reserve_call()
                return fetch(token)
            except httpx.RequestError as exc:
                if retried:
                    raise IntegrationError(f"eBay network error ({type(exc).__name__})") from None
                retried = True
                self.sleep(1)
            except IntegrationError as exc:
                if exc.status == 401 and exc.operation != "OAuth" and not refreshed:
                    self.auth.token = None
                    refreshed = True
                    continue
                if exc.status == 429 or (exc.retry_after is not None and exc.status == 503):
                    delay = 900 if exc.retry_after is None else exc.retry_after.total_seconds()
                    self.resume_at = self.clock() + max(1, delay)
                    raise
                if retried or exc.status not in {500, 502, 503, 504}:
                    raise
                retried = True
                self.sleep(1)


def valid_user_id(value):
    return isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable() and value == value.strip()


def money(price, *, original=False):
    """Parse eBay's decimal string and preserve its precision."""
    if not isinstance(price, dict):
        return None
    amount, currency = price.get("value"), price.get("currency")
    if original and price.get("convertedFromValue") and price.get("convertedFromCurrency"):
        amount, currency = price["convertedFromValue"], price["convertedFromCurrency"]
    if not isinstance(amount, str) or not re.fullmatch(r"[0-9]{1,14}(?:\.[0-9]{1,8})?", amount):
        return None
    if not isinstance(currency, str) or not re.fullmatch("[A-Z]{3}", currency):
        return None
    return Decimal(amount), currency


def title_matches(title, query):
    words = r"[^\W_]+"
    if not set(re.findall(words, query.casefold())) <= set(re.findall(words, title.casefold())):
        return False
    # A query for box set 1 should not match box set 2 with volume 1 in the title.
    box = r"\bbox[\s-]*set[\s:#-]*([0-9]+)\b"
    requested_box = re.search(box, query, re.IGNORECASE)
    if requested_box:
        actual_boxes = set(re.findall(box, title, re.IGNORECASE))
        if actual_boxes != {requested_box[1]}:
            return False
        if re.search(box + r"\s*(?:[-–—/&]|\bto\b)\s*[0-9]+\b", title, re.IGNORECASE):
            return False
        if re.search(r"\b(?:empty box|box only|no books)\b", title, re.IGNORECASE):
            return False
    return True


@dataclass(frozen=True)
class Listing:
    item_id: str
    price: Decimal
    currency: str
    marketplace: str
    fixed_price: bool
    title: str = ""
    condition: str = "unknown"
    shipping: tuple[tuple[Decimal, str], ...] = ()
    url: str | None = None

    @property
    def item_number(self) -> str:
        """All variations share the same item number in the listing URL."""
        return self.item_id.split("|", 2)[1] if self.item_id.startswith("v1|") else self.item_id


def normalize(item, marketplace, field, query, *, fixed_price_only):
    buying_options = item.get("buyingOptions")
    if not isinstance(buying_options, list):
        return None
    fixed_price = "FIXED_PRICE" in buying_options
    if not fixed_price and (fixed_price_only or "AUCTION" not in buying_options):
        return None
    price_field = item.get("price") if fixed_price else item.get("currentBidPrice") or item.get("price")
    price = money(price_field, original=True)
    item_id, title = item.get("itemId"), item.get("title")
    if not price or not all(isinstance(v, str) and v.strip() for v in (item_id, title)):
        return None
    if field == "q" and not title_matches(title, query):
        return None
    options = item.get("shippingOptions")
    shipping = []
    if isinstance(options, list):
        for option in options:
            cost = money(option.get("shippingCost"), original=True) if isinstance(option, dict) else None
            if cost and cost not in shipping:
                shipping.append(cost)
    condition = item.get("condition")
    url = item.get("itemWebUrl")
    if not isinstance(url, str) or not re.fullmatch(
        r"https://(?:www\.)?ebay\.(?:de|co\.uk|com)/itm/\S+", url, re.IGNORECASE
    ):
        url = None
    return Listing(
        item_id, *price, marketplace, fixed_price, title=title,
        condition=condition if isinstance(condition, str) and condition.strip() else "unknown",
        shipping=tuple(shipping), url=url,
    )
