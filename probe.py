"""One-shot integration checks for eBay Browse and Telegram.

Start at main() to follow a command. An eBay search exchanges the app
credentials for a temporary token, fetches one page of listings, and displays
it. With --notify, main() can send a link to the current search results.
"""

import argparse
from datetime import UTC, datetime
from pathlib import Path

import httpx
from dotenv import load_dotenv

from app import IntegrationError as ProbeError
from app import response_data, setting
from app.ebay import DEFAULT_MARKETPLACE, DELIVERY_COUNTRY, EBAY, MARKETPLACES, mint_token, normalize, search_page
from app.notifier import alert_message, send_message, validate_chat_id

ISBN = "9781632368850"


def application_token(client, client_id, secret):
    """Exchange the production App ID and Cert ID for a temporary token."""
    token, _ = mint_token(client, client_id, secret)
    print("OAuth succeeded")
    return token


def search(client, client_id, secret, keywords=None, *, marketplace=DEFAULT_MARKETPLACE):
    """Return one page of listing summaries from eBay Browse."""
    token = application_token(client, client_id, secret)
    # Browse expects q for keyword text or gtin for a product identifier.
    # The marketplace header selects the eBay site. Delivery to Czechia
    # is a separate filter and stays the same when you switch sites.
    params = {"q": keywords} if keywords else {"gtin": ISBN}
    params.update(limit="5", filter=f"buyingOptions:{{FIXED_PRICE}},deliveryCountry:{DELIVERY_COUNTRY}")
    print("Sending one Browse search request")
    return search_page(client, token, marketplace, params)


def show_quota(client, client_id, secret):
    """Print eBay's quota counters for the production application."""
    # Keeping this on demand saves an Analytics request on each search.
    token = application_token(client, client_id, secret)
    response = client.get(
        EBAY + "/developer/analytics/v1_beta/rate_limit/",
        headers={"Authorization": f"Bearer {token}"},
        params={"api_context": "buy", "api_name": "browse"},
    )
    data = response_data(response, "Analytics")
    # Each resource can have several windows, so show the duration and
    # reset time alongside each counter.
    found = False
    for api in data.get("rateLimits", []):
        for resource in api.get("resources", []):
            for rate in resource.get("rates", []):
                found = True
                print(f"{resource.get("name", "Browse")} | window {rate.get("timeWindow")}s"
                      f" | used {rate.get("count")} | limit {rate.get("limit")}"
                      f" | remaining {rate.get("remaining")} | reset {rate.get("reset")}")
    if not found:
        raise ProbeError("Analytics did not report Browse quota")


def money(price):
    """Display eBay's amount and currency together, using its original precision."""
    if isinstance(price, dict) and price.get("value") is not None and price.get("currency"):
        return f"{price["value"]} {price["currency"]}"
    return "unknown"


def listing_message(item, marketplace=DEFAULT_MARKETPLACE):
    """Build the same listing snapshot for the terminal and Telegram."""
    # Search already returned these fields. A missing shipping quote means
    # the cost is unknown, while a returned zero is a price we can display.
    options = item.get("shippingOptions") or []
    costs = [money(o.get("shippingCost")) for o in options if isinstance(o, dict)]
    return "\n".join([
        f"eBay {marketplace} listing snapshot · {datetime.now(UTC):%Y-%m-%d %H:%M UTC}",
        str(item.get("title") or "Unknown title"),
        f"Item price: {money(item.get("price"))}",
        f"Condition: {item.get("condition") or "unknown"}",
        f"Shipping estimates (CZ filter): {", ".join(costs) or "unknown"}",
        str(item.get("itemWebUrl") or "Listing URL unavailable"),
    ])


def show_results(items, marketplace=DEFAULT_MARKETPLACE):
    """Print a numbered page of listing summaries."""
    print(f"Browse succeeded | {marketplace} | {DELIVERY_COUNTRY} filter | page count {len(items)}")
    for number, item in enumerate(items, start=1):
        print(f"\n{number}. Listing ID {item.get("itemId", "unknown")}")
        print(listing_message(item, marketplace))


def find_chat(client, token):
    """Find a single private chat from the bot's pending /start messages."""
    # Telegram includes the chat ID in each update. A set collapses repeated
    # /start messages, and multiple distinct IDs require local verification.
    response = client.get(f"https://api.telegram.org/bot{token}/getUpdates")
    data = response_data(response, "Telegram")
    if data.get("ok") is not True or not isinstance(data.get("result"), list):
        raise ProbeError("Could not read Telegram updates")
    ids = set()
    for update in data["result"]:
        message = update.get("message", {})
        chat = message.get("chat", {})
        if chat.get("type") == "private" and message.get("text") == "/start":
            ids.add(chat.get("id"))
    if len(ids) != 1 or None in ids:
        raise ProbeError("Expected exactly one private chat with /start")
    print("Verify locally before using this private chat ID:", ids.pop())


def send_test(client, token, chat_id, message="Availability Tracker test message"):
    """Send a generic test or one listing to the configured private chat."""
    validate_chat_id(chat_id)
    send_message(client, token, chat_id, message)
    print("Telegram accepted the message. Check your private chat.")


def main():
    """Parse the CLI command, load settings, and run the matching check."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    ebay = commands.add_parser("ebay", help="Search production Browse")
    ebay.add_argument("--keywords", help="Search by keywords instead of ISBN")
    ebay.add_argument("--marketplace", choices=MARKETPLACES, default=DEFAULT_MARKETPLACE,
                      help="eBay site to search (default: EBAY_DE)")
    ebay.add_argument("--notify", action="store_true", help="Send one matching listing to Telegram")
    commands.add_parser("ebay-quota", help="Read Browse limits from eBay Developer Analytics")
    commands.add_parser("telegram", help="Send one fixed test message")
    commands.add_parser("chat-id", help="Find a private /start chat on a new bot")
    args = parser.parse_args()
    # Resolve .env beside this script so launching it from another directory
    # still loads the project's settings.
    load_dotenv(Path(__file__).with_name(".env"), interpolate=False)
    try:
        with httpx.Client(timeout=15.0) as client:
            if args.command == "ebay":
                items = search(client, setting("EBAY_CLIENT_ID"),
                               setting("EBAY_CLIENT_SECRET"), args.keywords,
                               marketplace=args.marketplace)
                show_results(items, args.marketplace)
                if args.notify:
                    query = args.keywords or ISBN
                    for item in items:
                        listing = normalize(item, args.marketplace, "q" if args.keywords else "gtin",
                                            query, fixed_price_only=True)
                        if listing and listing.url:
                            send_test(client, setting("TELEGRAM_BOT_TOKEN"), setting("TELEGRAM_CHAT_ID"),
                                      alert_message("NEW_LISTING", query, listing))
                            break
                    else:
                        print("No matching listing with a direct link. No message sent.")
            elif args.command == "ebay-quota":
                show_quota(client, setting("EBAY_CLIENT_ID"), setting("EBAY_CLIENT_SECRET"))
            elif args.command == "chat-id":
                find_chat(client, setting("TELEGRAM_BOT_TOKEN"))
            else:
                send_test(client, setting("TELEGRAM_BOT_TOKEN"), setting("TELEGRAM_CHAT_ID"))
    except ProbeError as exc:
        parser.exit(1, f"{exc}\n")
    except (EOFError, KeyboardInterrupt):
        parser.exit(1, "Probe interrupted\n")
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        # Telegram embeds its token in the URL. Never print the exception text.
        parser.exit(1, f"Request failed ({type(exc).__name__})\n")


# pytest imports the functions directly. Only running the script starts the CLI.
if __name__ == "__main__":
    main()
