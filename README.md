# Availability Tracker

The tracker reads [config/products.yaml](config/products.yaml) at startup.
It searches eBay, compares matching listings with local SQLite state and
sends new-listing, price-drop and still-available alerts to your private
Telegram chat.

## Running on the VPS

The deployed tracker runs on Ubuntu 24.04 with Python 3.12 from the virtual
environment in `/home/admin/item_tracker/.venv`. The app and its account-deletion
webhook share `/home/admin/item_tracker/data/tracker.sqlite3`.

| Service | Role |
|---|---|
| `listie-tracker.service` | Runs `python -m app.main`, checks immediately on startup, then waits 30 minutes after each completed cycle |
| `listie-webhook.service` | Runs `python -m app.webhook` with Waitress on `127.0.0.1:8081` |
| `caddy.service` | Serves HTTPS and forwards `/ebay/account-deletion` to the webhook |

The tracker starts after the webhook. The deployed watchlist searches for
Fairy Tail Manga Box Sets 3–6 by ISBN and keywords on eBay Germany, the UK
and the US. It uses the Czechia delivery filter, a 5% price-drop threshold,
and a local limit of 4,000 Browse requests per rolling 24 hours.

### Check service health

Run these commands from the VPS shell.

```bash
systemctl is-active listie-tracker listie-webhook caddy
sudo journalctl -u listie-tracker -n 50 --no-pager
sudo journalctl -u listie-webhook -n 25 --no-pager
```

Expect all three services to report `active`. In the tracker log, look for
the latest `Check success` summary. A check can succeed with zero matches
or zero alerts. A `partial` or `failed` summary warrants checking the
warnings from that cycle.

### Update the live watchlist

Edit `/home/admin/item_tracker/config/products.yaml` on the VPS, then apply
the change and check the new run.

```bash
sudo systemctl restart listie-tracker
sudo journalctl -u listie-tracker -n 50 --no-pager
```

Keep the VPS watchlist, `.env`, virtual environment and `data/` in place
when copying application updates. The database holds alert history, the
rolling API budget and evidence of the signed webhook test. The tracker
holds a lock while running, so use the service logs for routine checks.
Run a manual check against the same state only while the service is stopped.

## Local development and fresh setup

The checkpoints below apply to local testing or a fresh installation.

### First checkpoint — offline tests

From PowerShell, use the Stage 1 virtual environment to install the updated
requirements and run the test suite. PyYAML reads the watchlist. The tests use
fake HTTP responses and temporary SQLite databases.

```powershell
Set-Location C:\item_tracker
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pytest -q
```

Expect the test summary to report all cases passed. If something fails, share
the failing test names and assertion messages. The tests use their own
watchlist and credentials. If you need to recreate the virtual environment,
follow the Stage 1 setup below.

### Second checkpoint — live Browse preview

Use the existing local `.env` and the Stage 1 integration checks below if you
still need to verify either service. Run `probe.py ebay-quota` with the project
interpreter to read your application’s Browse quota. In the watchlist, set
`daily_api_budget` below the available daily limit, allowing room for API
usage outside this tracker. For example, 4,000 leaves headroom if the app has a
5,000-call daily Browse allowance and no other substantial usage. The tracker
charges each Browse attempt, including retries, to a local rolling 24-hour
counter that survives restarts. Requests from the Stage 1 probe or other clients
use the application’s actual quota separately. [Default Browse limits](https://developer.ebay.com/develop/api/buy/api_call_limits)

```powershell
.\.venv\Scripts\python.exe -m app.main --preview
```

Expect a `Check success` line with successful search and match counts. A
successful search can return zero matches. `partial` means some requests or
alerts failed while at least one search succeeded. `failed` means every search
failed. The command exits with status 1 for partial or failed runs. Preview
saves aggregate check results and usage counters locally. Listing data stays in
memory and Telegram is idle. Share the summary line and any warning’s operation,
HTTP status and numeric eBay error code.

To confirm production Browse returns the seller IDs required for deletion,
run the same preview with `--verify-seller-ids`. It adds one Browse
item-detail lookup per candidate per watchlist product, plus any retries.
Expect a `Seller ID preview` line showing verified and candidate counts.
A zero-candidate run leaves the item-detail integration unverified. The
preview saves only aggregate diagnostics and usage counts.

### Third checkpoint — account-deletion webhook

The tracker obtains the seller's immutable `userId` with Browse `getItem`
and `fieldgroups=ADDITIONAL_SELLER_DETAILS` before storing a listing.
Each item lookup and retry counts against the same Browse budget. If the ID
is missing or the lookup fails, that listing is skipped for persistence and
alerting. The webhook matches `notification.data.userId` to the indexed
seller ID, so one verified notice removes that seller's rows for every
watchlist product. The username and EIAS token stay out of SQLite.
[Browse item details](https://developer.ebay.com/develop/guides/buy/inventory-discovery-and-refresh-guide) ·
[eBay Marketplace User Account Deletion](https://developer.ebay.com/develop/guides/buy/marketplace-user-account-deletion)

Run the webhook in a separate process on the same VPS, from the same
checkout as the tracker. Use the same SQLite file and a dedicated OS user
with access to the project’s `.env` and `data/`. Waitress listens only on
`127.0.0.1:8081`. Route the public HTTPS path `/ebay/account-deletion`
to that backend with the VPS reverse proxy, preserving the path, query,
signature header and request body. Run both processes under a supervisor
so they restart after failures. The webhook uses `cryptography` to verify
eBay's signature with a cached public key fetched directly from eBay.
[eBay Notification API](https://developer.ebay.com/develop/api/sell/notification_api)

1. Keep `account_deletion_ready: false` and `listing_retention_hours: null`.
   In the VPS checkout, install requirements with
   `./.venv/bin/python -m pip install -r requirements.txt`.
2. Set `EBAY_DELETION_ENDPOINT_URL` in the VPS `.env` to the exact public URL
   you will register, including the path. Set `EBAY_DELETION_VERIFICATION_TOKEN`
   to a random secret of 32–80 letters, digits, hyphens or underscores.
   The existing Production `EBAY_CLIENT_ID` and `EBAY_CLIENT_SECRET` let the
   webhook fetch signing keys with an application token. Use the same
   verification token in the portal and keep the credential values private.
3. From the VPS checkout start `./.venv/bin/python -m app.webhook`. With
   the HTTPS route in place, append `?challenge_code=smoke-test` to your
   endpoint URL and open it. Expect HTTP 200 and JSON with a
   `challengeResponse` field. The Portal verifies that the response uses
   the exact URL registered there.
4. Open **Application Keys** in the eBay Developer Portal, select
   **Production**, then **Notifications** next to the App ID. Switch off the
   exemption and select **Marketplace Account Deletion**. Save the alert
   email, notification URL and verification token. Use **Send Test
   Notification**. Expect HTTP 204 and `Verified eBay deletion notice |
   rows deleted=0` in the webhook logs for a database with no matching
   rows. The offline tests exercise actual deletion with fake accounts.
   Share only the HTTP status and the sanitized result line when asking for
   help. [eBay Application Keys](https://developer.ebay.com/my/keys)

The webhook acknowledges with 204 after SQLite commits. Duplicate notices
are safe. A temporary verification or SQLite failure returns 503 so eBay
can retry. A deletion committed during a seller lookup invalidates that
lookup for saving. SQLite uses `secure_delete` for the working copy.
Avoid snapshots or backups of listing state unless you have a way to handle
deleted records in those copies. During an outage of the deletion endpoint,
pause live listing checks until delivery is restored.

### Fourth checkpoint — pick retention and verify alerts

The reminder interval is 14 days from the last successful alert. A reminder
fires on the next check that finds that listing once the interval is due.
Routine sightings update `last_seen_at` and leave the last-alert timestamp
alone. A qualifying price drop takes precedence when both alerts are due.
A successful price drop or reminder starts the next 14-day interval.
A failed send leaves the timer unchanged. A reminder updates the timer
while preserving the price-drop baseline.

To recognize a returning item, SQLite needs the watchlist ID, the eBay
listing ID and the last successful alert time. The seller's immutable ID
links the row to account-deletion notices. The last-seen time controls
expiry. Comparing prices also needs the baseline amount, currency, its
timestamp and whether the price was fixed. The latest title, item URL,
shipping quote and raw API response stay outside the database.

`listing_retention_hours: 336` would mean 14 days **since last seen**.
A repeatedly seen listing can retain its ID and seller association beyond
day 14, and its last-alert time must survive long enough to reach the next
successful qualifying check. If a listing goes unseen for the full period,
its row will expire and a later sighting can send a new-listing alert. A
hard 14-day cap from first observation would remove the link across the
reminder boundary. The chosen policy is **360 hours of inactivity**
(15 days), giving a check that runs late one extra day beyond the reminder
interval. Keep the setting unset until the Developer Portal test passes.
eBay Support supplied no specific duration for this case.
[eBay API License Agreement](https://developer.ebay.com/join/api-license-agreement)

Expiry runs at the start of live checks. Old comparison prices expire
separately, so an active listing can keep its reminder timer after its old
price baseline is gone. Check history keeps 30 days of aggregate counts
and sanitized errors. Account-deletion notices remove matching rows
immediately, independent of the expiry window.

After you end the exemption, register the endpoint and pass the Portal
test, set `account_deletion_ready: true` and
`listing_retention_hours: 360` on the VPS. Run the one-shot from the same
checkout as the webhook with `./.venv/bin/python -m app.main --once`. The
tracker also checks for evidence of a processed signed notice in that
SQLite file. The GET challenge alone leaves that marker unset.

For a matching listing, expect a **New listing** message and a successful
run summary. Each Telegram alert shows the watchlist name, marketplace,
UTC message time, listing title, price, condition, shipping estimates and
direct eBay link. If the link is missing or unsupported, the tracker shows
the listing ID. The deletion webhook clears matching local database rows.
It cannot remove details already sent to Telegram.
Repeat the command. For the same listings at the same prices, expect zero
new alerts. To start continuous checking once the one-shot test works, run
`./.venv/bin/python -m app.main`. It checks immediately and waits
15 minutes after each completed cycle by default. Stop it with Ctrl+C.
Restart after editing the watchlist. A local process lock prevents two tracker
commands from running against the same state at once.

### Watchlist and behavior

To block a misleading eBay listing, replace `blocked_listing_ids: []` under
`settings` with a list of quoted item numbers. Copy the number after `/itm/`
in the alert link and omit the query string.

```yaml
settings:
  blocked_listing_ids:
    - "115526966436"
```

Keep the other settings in place. The block applies across all tracked
products and marketplaces, including price drops and 14-day reminders.
Restart the tracker after editing. Blocking a listing leaves its previous
Telegram messages and existing alert history alone.

- Keep each product’s `id` stable across edits. Set `enabled: false` to pause
  it or remove the entry from YAML. Give a materially different product its own
  ID. Quote identifiers to preserve their digits. The `isbn` field accepts an
  ISBN-13 or an 8-, 12-, 13- or 14-digit GTIN.
- Each enabled product sends one request per configured marketplace for each
  configured search method, with up to 20 results per request and no additional
  pages. The current watchlist uses four products, three marketplaces
  and two methods, or 24 searches per check. At 48 checks per day that
  would be 1,152 searches before seller lookups and retries. The tracker
  waits 30 minutes after each completed check.
- The tracker processes GTIN results first and merges search results with the
  same eBay listing ID. Keyword searches require the query’s words in the title
  and check the number for numbered box sets. Results can still vary by
  edition or language. Add a language term to the keywords if you want to
  require that term in titles, accepting that some sellers omit it.
- The default uses fixed-price listings in eBay’s broad new and used condition
  categories. Setting `fixed_price_only: false` allows new-listing alerts for
  auction-only listings too. Price-drop alerts apply to fixed prices.
- The eBay delivery-country filter checks eligibility at the country level.
  Delivery to your address and the destination used for returned shipping
  estimates remain unverified. Missing quotes appear as unknown.
  [Browse filters](https://developer.ebay.com/api-docs/buy/static/ref-buy-browse-filters.html)
- A price drop is measured against the last successful new-listing or
  price-drop alert's fixed price.
  When eBay supplies the original listing currency and price, the tracker uses
  those amounts to avoid comparing currency conversions. A currency change
  or expired comparison price establishes a fresh baseline. Small reductions
  can add up to the configured threshold.
- A failed alert is retried in a later check if the listing is still found and
  qualifies. An interruption between Telegram accepting the alert and SQLite
  recording it can result in a duplicate. Missing search results leave
  existing observations intact until expiry.

`app/main.py` handles startup, CLI options and scheduling. `app/config.py`
validates the YAML. `app/tracker.py` coordinates each check and decides
which alerts are due. The eBay module handles application
tokens and Browse results. The database module records observations separately
from delivery confirmations. The notifier formats alerts and checks Telegram’s
success response. The Stage 1 probe shares their HTTP request code.
Shared response validation and safe errors live in `app/http_utils.py`.

## Stage 1 integration probe

### Environment setup — offline tests

Run each line in PowerShell. Stop on the first failure. Only installation
requires package downloads. Tests use HTTPX MockTransport and dummy credentials.

```powershell
Set-Location C:\item_tracker
py -3.13 --version
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pytest -q tests/test_probe.py
```

Expect Python 3.13.x and ten passing cases. The explicit interpreter path
selects the project's isolated environment without activating it. HTTPX sends
requests, python-dotenv loads local settings and pytest runs the tests.

### Live checks — separate checkpoints

Only when ready, create the local file once with
`Copy-Item .env.example .env` and edit it locally. Existing environment
variables take precedence. Never share .env, tokens, request headers or raw logs.

#### eBay

The project owner confirmed with eBay Developer Support that Browse search
requires no separate approval. This check uses the production endpoint.
From [Application Keys](https://developer.ebay.com/my/keys), use Production
App ID for EBAY_CLIENT_ID and Cert ID for EBAY_CLIENT_SECRET.
Each invocation requests a short-lived application token and uses it once
for one page of up to five fixed-price results. EBAY_DE is the default.
Use `--marketplace EBAY_GB` or `--marketplace EBAY_US` to check a different
site. The delivery country stays CZ for every site. A marketplace selects
the eBay site and can include items located outside its home country.

```powershell
.\.venv\Scripts\python.exe probe.py ebay
.\.venv\Scripts\python.exe probe.py ebay --keywords "Fairy Tail Manga Box Set 1"
.\.venv\Scripts\python.exe probe.py ebay --marketplace EBAY_GB --keywords "Fairy Tail Manga Box Set 1"
```

The default query uses ISBN 9781632368850 as GTIN. If it succeeds with zero
matches, try the keyword command separately. Keyword searches can find listings
missing that identifier and can also match unrelated editions. Zero results
only describes this query. The CZ delivery filter and returned shipping quotes
do not guarantee delivery or a final cost to a specific address.
On failure, share only the operation, HTTP status and numeric error ID if shown.

Check application usage on demand with the [Developer Analytics API](https://developer.ebay.com/develop/api/sell/developer_analytics_api).

```powershell
.\.venv\Scripts\python.exe probe.py ebay-quota
```

Look for the Browse window, limit, used count, remaining count and reset.
The [public quota table](https://developer.ebay.com/develop/api/buy/api_call_limits)
lists a default of 5,000 calls/day for Browse methods other than getItems.
Use your application's reported limit. The one-shot probe stops on HTTP 429
and shows the retry time if supplied. If it is absent, check the reported quota
and reset before trying again. Enforce a budget before introducing polling.

#### Telegram

Use [BotFather](https://t.me/BotFather) and /newbot for a dedicated bot.
Set TELEGRAM_BOT_TOKEN locally. Start a private chat with the bot using /start.
For a new bot without a webhook, run this from the project directory.
It prints a candidate ID only for a single private /start chat. Keep it private.

```powershell
.\.venv\Scripts\python.exe probe.py chat-id
```

Only proceed if you can identify your own chat. Set TELEGRAM_CHAT_ID to its ID.
No group or administrator permissions are needed. Send one generic message with
`.\.venv\Scripts\python.exe probe.py telegram` and confirm receipt in Telegram.

Once both live checks work, rerun whichever search found results, this time
with `--notify` to send one detailed alert from your local machine.
This contacts production eBay and Telegram without writing tracker state.

```powershell
.\.venv\Scripts\python.exe probe.py ebay --keywords "Fairy Tail Manga Box Set 1" --marketplace EBAY_DE --notify
```

The terminal shows up to five results. The probe sends the first matching
fixed-price listing with a supported direct link, using the query as the
watchlist name. If none qualifies, it sends nothing.
