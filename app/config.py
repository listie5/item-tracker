"""Read and validate the watchlist before starting any services."""

import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import yaml

from .ebay import DELIVERY_COUNTRY, MARKETPLACES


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


def settings_from_yaml(raw) -> Settings:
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


def product_from_yaml(raw, position: int) -> Product:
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


def load_config(path: Path) -> tuple[Settings, list[Product]]:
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
