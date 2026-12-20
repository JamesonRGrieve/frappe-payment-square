# frappe-payment-square — Agent Operating Guide

AGPL-3.0-or-later Frappe v16 app: a Square Payment Gateway for ERPNext Payment Requests (invoice
links and frappe-webshop checkout). Requires `payments` and `erpnext`.

## Flow

1. ERPNext Payment Request → `SquareSettings.get_payment_url` → `/square_checkout?reference_doctype=Payment Request&reference_docname=<PR>`.
2. The page loads the Web Payments SDK (sandbox or production per `environment`), and `card.tokenize()` produces the `source_id`.
3. `api.make_payment(payment_request, source_id, gift_card_source_id)` → `SquareSettings.charge` → `checkout.charge`, which calls CreatePayment with the **Payment Request's** `grand_total`/`currency`, never client values. The idempotency key is sha256(PR name + token + amount). Every attempt gets an Integration Request (service `Square`) whose output lists every payment id and amount (frappe-square-sync skips those payments).
   - The `square_payment_order` hook (frappe-square-sync) may return a Square order for the PR's document: payments are taken against it.
   - Square gift card (`payments.giftCard()`): authorised with `accept_partial_authorization` and `autocomplete: false`. Covers it all → completed (or PayOrder). Covers part → the card pays the rest, both held then completed together; no card → the authorisation is cancelled and the buyer is asked for one. Any failure cancels every authorisation held.
4. On `COMPLETED`, `api.settle`:
   - books the gift card part first: a Payment Entry to the settings' gift card liability account and mode of payment (it spends a balance already owed);
   - runs `on_payment_authorized("Completed")` (the webshop override redirects store customers);
   - if the PR is still unpaid (stock ERPNext has no such hook; the webshop's skips guests), calls `set_as_paid()` as Administrator → Payment Entry.
5. Webhook `payment.updated` + `COMPLETED`, with `reference_id` = PR name: settle if still payable and it is a whole card payment; a gift card or split part is logged for an accountant instead (never booked wrong or twice).
6. Refund: each payment back to where it came from (gift card part to the gift card). Signature = base64(HMAC-SHA256(key, webhook_url + raw body)). `webhook_url` is a virtual field built from `get_url()` and the gateway name (never typed, never stored); register exactly that URL as the Square subscription's notification URL (the Settings' Copy Webhook URL button).
7. Settings status: Test Connection runs RetrieveLocation (read-only) and keeps `connection_status` / `connection_tested_on`; a webhook with a valid signature stamps `last_webhook_received` / `last_webhook_type`.

## Auction holds (frappe-auction's Authorize at Bid)

`Square Settings` implements frappe-auction's hold contract (`max_hold_days`, `get_hold_url`, `release_hold`,
`capture_hold`; see frappe-auction's `auction/holds.py`), so auctions can hold a bid on the buyer's card.

1. `get_hold_url(**request)` records an Integration Request (service `Square Hold`) with the amount, currency,
   payer, the document it is for and the callbacks, and returns `/square_hold?request=<IR>`.
2. The page (payer only) tokenises the card; `api.authorize_hold` → `holds.authorize` creates the payment with
   `autocomplete: false`, `delay_action: CANCEL`, `delay_duration: P6D` (Square's card-not-present ceiling is 7
   days) for the **request's** amount. Approved → IR Authorized, `on_authorized(docname, payment_id)`; anything
   else → IR Failed, the payment cancelled if one exists, `on_failed(docname, reason)`.
3. `capture_hold`: GetPayment; lower the amount with UpdatePayment (PUT) when capturing less than approved; then
   CompletePayment. More than approved is refused. `release_hold`: CancelPayment.

## Saved cards

The contract every Zephyrex gateway implements (`payment_square/cards.py`; App Map, Zephyrex SOP page 37680):

1. `get_card_url(**request)` records an Integration Request (service `Square Card`) and returns
   `/square_card?request=<IR>&key=<secret>`. Guests may use it: the key is the permission, a link lasts 7 days and
   ends after 5 refused cards. `api.save_card` → `cards.save`: CreateCustomer, then CreateCard, then
   `on_saved(docname, {reference, brand, last_four, expires_on})`.
2. `charge_card(card_reference, amount, currency, charge_reference, description)` → `paid`, `declined` or `unknown`.
   The idempotency key is the `charge_reference` alone: after `unknown`, ask again with the same one.
3. `forget_card`: DisableCard.

Sandbox check before any use: save, charge, decline, expire, forget, refund, and a repeated charge reference.

## Card terminals

The contract every Zephyrex gateway implements on its settings (`payment_square/terminals.py`; App Map, Zephyrex SOP page
37680): `start_terminal_payment`, `start_terminal_refund`, `check_terminal_payment`, `cancel_terminal_payment`,
`refund_charge`. One `charge_reference` never runs twice; after `unknown`, ask again with the same one.

- `till.py` is the till behind it, the same file in every gateway but for its imports and names: each request is an
  Integration Request (service `Square Terminal`), committed before Square is asked. `public/js/till.js` is the button on
  POS and Sales Invoices, `public/js/pos_till.js` the one on ERPNext's point of sale. Change one gateway's and change all.
- A `Square Terminal` row with a POS Profile makes the terminal's approval mandatory at that till.
- Square refunds Interac on the terminal and every other card through the Refunds API.

UNVERIFIED until it runs on a real terminal: a payment, a decline, a cancel from the till and on the
terminal, a payment finished while it is being cancelled, an Interac payment and refund, a lost connection.

## Rules

- No Square SDK dependency: `square_client.py` holds the request shapes and the two HTTP calls (30 s timeout).
- Secrets live only in `Square Settings` Password fields, written by the pipeline from OpenBao.
- **Nothing has run against the Square sandbox yet.** Never claim a live test.
- `square_client.transport` has `requests.request`'s signature (GET/PUT for holds as well as POST).
- Go-live gate: a sandbox round trip end to end before any store enables checkout (and, before any auction
  uses Square holds, a hold approved, one captured for less, one cancelled, and one left to Square's auto-cancel): a card payment and refund; a gift card alone; a gift card short of the total (asked for a card, then split); a declined card after a gift card authorisation (released); a webshop order paid onto its Square order; refunds of a split.

## Testing

`bench --site <site> run-tests --app payment_square`: unit tests plus checkout tests on the real ERPNext test DB, with Square replaced by `tests/replay.py` serving `tests/fixtures/*.json`. The fixtures are written by `python3 -m tools.gen_fixtures` and must pass `python3 -m tools.validate_fixtures` (each request and response against Square's OpenAPI document at a pinned commit, cached in `.cache/specs`).

UNVERIFIED until the sandbox run: that PayOrder accepts a partially authorised gift card payment beside a card payment for a webshop order; that Square reports a gift card payment's brand as `SQUARE_GIFT_CARD` in `card_details.card.card_brand`.
