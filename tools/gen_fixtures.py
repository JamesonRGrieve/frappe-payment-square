# SPDX-License-Identifier: AGPL-3.0-or-later
"""Writes the recorded Square exchanges the checkout tests replay (payment_square/tests/fixtures/*.json).
Every shape here is checked against Square's OpenAPI document by ``python3 -m tools.validate_fixtures``;
run that after ``python3 -m tools.gen_fixtures``. ``--check`` (tools/ci.sh runs it) fails if a committed
fixture differs from what this would write."""

import json
import sys
from pathlib import Path
from typing import cast

# A recorded request, response or exchange, as JSON.
type Json = dict[str, object]

OUT = Path(__file__).resolve().parents[1] / "payment_square" / "tests" / "fixtures"
ANY = "<any>"
LOCATION = "LTEST"
EMAIL = "buyer@example.com"
CREATED = "2026-10-20T10:00:00Z"


def m(amount: int) -> Json:
	return {"amount": amount, "currency": "USD"}


FIXTURES: dict[str, str] = {}


def write(name: str, description: str, exchanges: list[Json]) -> None:
	"""Records fixture ``name``; ``main`` writes (or, with --check, compares) them all."""
	fixture = {"description": description, "exchanges": exchanges}
	FIXTURES[f"{name}.json"] = json.dumps(fixture, indent=1) + "\n"


def create(source: str, amount: int, *, split: bool, gift_card: bool = False) -> Json:
	body: Json = {
		"source_id": source,
		"idempotency_key": ANY,
		"amount_money": m(amount),
		"location_id": LOCATION,
		"reference_id": ANY,
		"autocomplete": not split,
		"note": ANY,
		"buyer_email_address": EMAIL,
	}
	if split and gift_card:
		body["accept_partial_authorization"] = True
	return body


# The card_details status that goes with a payment status (COMPLETED is CAPTURED, as is anything else).
CARD_STATUS = {"APPROVED": "AUTHORIZED", "PENDING": "AUTHORIZED", "FAILED": "FAILED"}


def payment(pid: str, status: str, amount: int, brand: str = "VISA") -> Json:
	return {
		"id": pid,
		"created_at": CREATED,
		"updated_at": CREATED,
		"amount_money": m(amount),
		"approved_money": m(amount),
		"status": status,
		"source_type": "CARD",
		"card_details": {
			"status": CARD_STATUS.get(status, "CAPTURED"),
			"card": {"card_brand": brand, "last_4": "0000"},
		},
		"location_id": LOCATION,
	}


def charge(
	source: str,
	amount: int,
	response: Json,
	*,
	split: bool,
	gift_card: bool = False,
	status: int = 200,
	order_id: str | None = None,
) -> Json:
	request = create(source, amount, split=split, gift_card=gift_card)
	if order_id:
		request["order_id"] = order_id
	exchange: Json = {"method": "POST", "path": "/v2/payments", "request": request, "response": response}
	if status != 200:
		exchange["status"] = status
	return exchange


def complete(pid: str, amount: int, brand: str = "VISA") -> Json:
	return {
		"method": "POST",
		"path": f"/v2/payments/{pid}/complete",
		"request": {},
		"response": {"payment": payment(pid, "COMPLETED", amount, brand)},
	}


def cancel(pid: str, amount: int, brand: str = "SQUARE_GIFT_CARD") -> Json:
	voided = payment(pid, "CANCELED", amount, brand)
	cast("Json", voided["card_details"])["status"] = "VOIDED"
	return {
		"method": "POST",
		"path": f"/v2/payments/{pid}/cancel",
		"request": None,
		"response": {"payment": voided},
	}


GIFT = "SQUARE_GIFT_CARD"
write(
	"card_only",
	"A card pays the whole request, completed at once.",
	[charge("cnon:card", 3000, {"payment": payment("CP0", "COMPLETED", 3000)}, split=False)],
)
write(
	"gift_card_whole",
	"A gift card covers the whole request: authorised with partial authorisation allowed, then completed.",
	[
		charge(
			"gftc:whole",
			3000,
			{"payment": payment("GP1", "APPROVED", 3000, GIFT)},
			split=True,
			gift_card=True,
		),
		complete("GP1", 3000, GIFT),
	],
)
write(
	"split",
	"A gift card covers 10.00 of 30.00; the card pays the other 20.00; both are completed together.",
	[
		charge(
			"gftc:part", 3000, {"payment": payment("GP2", "APPROVED", 1000, GIFT)}, split=True, gift_card=True
		),
		charge("cnon:rest", 2000, {"payment": payment("CP2", "APPROVED", 2000)}, split=True),
		complete("GP2", 1000, GIFT),
		complete("CP2", 2000),
	],
)
write(
	"needs_card",
	"A gift card covers only part and there is no card: its authorisation is cancelled, nothing is taken.",
	[
		charge(
			"gftc:part", 3000, {"payment": payment("GP3", "APPROVED", 1000, GIFT)}, split=True, gift_card=True
		),
		cancel("GP3", 1000),
	],
)
write(
	"gift_card_failed",
	"The gift card's authorisation comes back FAILED: nothing was approved, so nothing is cancelled.",
	[
		charge(
			"gftc:failed",
			3000,
			{"payment": payment("GP6", "FAILED", 3000, GIFT)},
			split=True,
			gift_card=True,
		)
	],
)
write(
	"card_failed",
	"The card for the rest comes back FAILED (not declined): the gift card authorisation is cancelled.",
	[
		charge(
			"gftc:part", 3000, {"payment": payment("GP7", "APPROVED", 1000, GIFT)}, split=True, gift_card=True
		),
		charge("cnon:failed", 2000, {"payment": payment("CP7", "FAILED", 2000)}, split=True),
		cancel("GP7", 1000),
	],
)
write(
	"card_declined",
	"The card for the rest is declined: the gift card authorisation is cancelled.",
	[
		charge(
			"gftc:part", 3000, {"payment": payment("GP4", "APPROVED", 1000, GIFT)}, split=True, gift_card=True
		),
		charge(
			"cnon:declined",
			2000,
			{
				"errors": [
					{"category": "PAYMENT_METHOD_ERROR", "code": "CARD_DECLINED", "detail": "Card declined."}
				]
			},
			split=True,
			status=400,
		),
		cancel("GP4", 1000),
	],
)


def refund(payment_id: str, amount: int, rid: str) -> Json:
	return {
		"method": "POST",
		"path": "/v2/refunds",
		"request": {
			"idempotency_key": ANY,
			"payment_id": payment_id,
			"amount_money": m(amount),
			"reason": "Returned",
		},
		"response": {
			"refund": {
				"id": rid,
				"status": "PENDING",
				"location_id": LOCATION,
				"amount_money": m(amount),
				"payment_id": payment_id,
				"created_at": CREATED,
				"updated_at": CREATED,
			}
		},
	}


write(
	"refund_split",
	"Refunding a split payment: each part back to where it came from (the gift card part to the gift card).",
	[refund("GP2", 1000, "RF-G"), refund("CP2", 2000, "RF-C")],
)


write(
	"split_with_order",
	"The webshop order exists in Square (frappe-square-sync): both payments are taken against it and paid onto it together.",
	[
		charge(
			"gftc:part",
			3000,
			{"payment": payment("GP5", "APPROVED", 1000, GIFT)},
			split=True,
			gift_card=True,
			order_id="SQ-ORD-1",
		),
		charge(
			"cnon:rest", 2000, {"payment": payment("CP5", "APPROVED", 2000)}, split=True, order_id="SQ-ORD-1"
		),
		{
			"method": "POST",
			"path": "/v2/orders/SQ-ORD-1/pay",
			"request": {"idempotency_key": ANY, "payment_ids": ["GP5", "CP5"]},
			"response": {
				"order": {
					"id": "SQ-ORD-1",
					"location_id": LOCATION,
					"state": "COMPLETED",
					"version": 3,
					"total_money": m(3000),
				}
			},
		},
	],
)


# frappe-auction holds (Authorize at Bid): authorise only, complete later for at most that, or cancel.
def hold(source: str, amount: int, response: Json, *, status: int = 200) -> Json:
	request = create(source, amount, split=True)
	request["reference_id"] = "bid-1"
	request["note"] = "Held for your bid on Booster box"
	request["delay_action"] = "CANCEL"
	request["delay_duration"] = "P6D"
	exchange: Json = {"method": "POST", "path": "/v2/payments", "request": request, "response": response}
	if status != 200:
		exchange["status"] = status
	return exchange


def fetch(pid: str, amount: int) -> Json:
	return {
		"method": "GET",
		"path": f"/v2/payments/{pid}",
		"request": None,
		"response": {"payment": payment(pid, "APPROVED", amount)},
	}


write(
	"hold_approved",
	"An auction hold: the card is authorised for 50.00, approved and not completed.",
	[hold("cnon:hold", 5000, {"payment": payment("HP1", "APPROVED", 5000)})],
)
write(
	"hold_declined",
	"An auction hold the card declines.",
	[
		hold(
			"cnon:declined",
			5000,
			{
				"errors": [
					{"category": "PAYMENT_METHOD_ERROR", "code": "CARD_DECLINED", "detail": "Card declined."}
				]
			},
			status=400,
		)
	],
)
lowered = payment("HP1", "APPROVED", 4100)
lowered["approved_money"] = m(5000)
write(
	"hold_capture_less",
	"The winner pays 41.00 of a 50.00 hold: the approved payment is lowered, then completed.",
	[
		fetch("HP1", 5000),
		{
			"method": "PUT",
			"path": "/v2/payments/HP1",
			"request": {"idempotency_key": ANY, "payment": {"amount_money": m(4100)}},
			"response": {"payment": lowered},
		},
		complete("HP1", 4100),
	],
)
write(
	"hold_capture_full",
	"The winner pays the whole hold: completed as it is.",
	[fetch("HP1", 5000), complete("HP1", 5000)],
)
write("hold_release", "A losing bidder's hold is cancelled.", [cancel("HP1", 5000)])
write(
	"hold_pending",
	"An auction hold that comes back PENDING, not APPROVED: it is cancelled rather than left to approve later.",
	[
		hold("cnon:pending", 5000, {"payment": payment("HP2", "PENDING", 5000)}),
		cancel("HP2", 5000, "VISA"),
	],
)


# Saved cards: a card kept for a customer, charged while they are away, and disabled.
def declined(code: str) -> Json:
	return {"errors": [{"category": "PAYMENT_METHOD_ERROR", "code": code, "detail": "Declined."}]}


def unauthorized() -> Json:
	return {"errors": [{"category": "AUTHENTICATION_ERROR", "code": "UNAUTHORIZED", "detail": "No."}]}


SAVED_CARD: Json = {
	"id": "ccof:CARD1",
	"card_brand": "AMERICAN_EXPRESS",
	"last_4": "1111",
	"exp_month": 2,
	"exp_year": 2028,
	"customer_id": "CUST1",
	"reference_id": "permission-1",
	"enabled": True,
	"version": 1,
}
NEW_CUSTOMER: Json = {
	"method": "POST",
	"path": "/v2/customers",
	"request": {
		"idempotency_key": ANY,
		"given_name": "Robin Buyer",
		"reference_id": "permission-1",
		"email_address": EMAIL,
	},
	"response": {"customer": {"id": "CUST1", "given_name": "Robin Buyer", "email_address": EMAIL}},
}


def store_card(source: str, response: Json, status: int = 200) -> Json:
	exchange: Json = {
		"method": "POST",
		"path": "/v2/cards",
		"request": {
			"idempotency_key": ANY,
			"source_id": source,
			"card": {"customer_id": "CUST1", "reference_id": "permission-1"},
		},
		"response": response,
	}
	if status != 200:
		exchange["status"] = status
	return exchange


def charge_saved(response: Json, status: int = 200) -> Json:
	exchange: Json = {
		"method": "POST",
		"path": "/v2/payments",
		"request": {
			"source_id": "ccof:CARD1",
			"idempotency_key": ANY,
			"amount_money": m(4200),
			"location_id": LOCATION,
			"reference_id": "charge-1",
			"autocomplete": True,
			"note": "December dues",
			"customer_id": "CUST1",
			"customer_details": {"customer_initiated": False, "seller_keyed_in": False},
		},
		"response": response,
	}
	if status != 200:
		exchange["status"] = status
	return exchange


write(
	"card_saved",
	"A customer's card is kept: a customer is made, then the card stored under it.",
	[NEW_CUSTOMER, store_card("cnon:save", {"card": SAVED_CARD})],
)
write(
	"card_save_refused",
	"The card to keep is refused.",
	[NEW_CUSTOMER, store_card("cnon:bad", declined("CARD_DECLINED"), 400)],
)
write(
	"card_save_unauthorized",
	"Square refuses the token itself, which says nothing about the card.",
	[{**NEW_CUSTOMER, "status": 401, "response": unauthorized()}],
)
write(
	"card_charged",
	"A saved card is charged while its customer is away.",
	[charge_saved({"payment": payment("SP1", "COMPLETED", 4200)})],
)
write("card_charge_declined", "A saved card has expired.", [charge_saved(declined("CARD_EXPIRED"), 400)])
write(
	"card_charge_failed",
	"Square answers with a payment that failed.",
	[charge_saved({"payment": payment("SP2", "FAILED", 4200)})],
)
write(
	"card_charge_unsettled",
	"Square fails without saying whether the card was charged.",
	[
		charge_saved(
			{"errors": [{"category": "API_ERROR", "code": "INTERNAL_SERVER_ERROR", "detail": "Failed."}]}, 500
		)
	],
)
write("card_charge_unauthorized", "Square refuses the token.", [charge_saved(unauthorized(), 401)])
write(
	"card_forgotten",
	"A saved card is disabled.",
	[
		{
			"method": "POST",
			"path": "/v2/cards/ccof:CARD1/disable",
			"request": None,
			"response": {"card": {**SAVED_CARD, "enabled": False, "disabled_at": CREATED, "version": 2}},
		}
	],
)


def checkout(state: str, **fields: object) -> Json:
	return {
		"checkout": {
			"id": "CHECKOUT-1",
			"amount_money": m(4200),
			"reference_id": "till-1",
			"note": "INV-1",
			"device_options": {"device_id": "DEVICE1", "tip_settings": {"allow_tipping": False}},
			"status": state,
			"created_at": CREATED,
			"updated_at": CREATED,
			**fields,
		}
	}


def send_checkout(response: Json, status: int = 200) -> Json:
	return {
		"method": "POST",
		"path": "/v2/terminals/checkouts",
		"request": {
			"idempotency_key": ANY,
			"checkout": {
				"amount_money": m(4200),
				"reference_id": ANY,
				"note": ANY,
				"device_options": {"device_id": "DEVICE1", "tip_settings": {"allow_tipping": False}},
			},
		},
		"status": status,
		"response": response,
	}


def look(path: str, response: Json, *, cancel: bool = False, status: int = 200) -> Json:
	return {
		"method": "POST" if cancel else "GET",
		"path": f"{path}/cancel" if cancel else path,
		"request": None,
		"status": status,
		"response": response,
	}


def api_error() -> Json:
	return {"errors": [{"category": "API_ERROR", "code": "INTERNAL_SERVER_ERROR", "detail": "Failed."}]}


def bad_request(code: str) -> Json:
	return {"errors": [{"category": "INVALID_REQUEST_ERROR", "code": code, "detail": "Not possible."}]}


def terminal_refund(state: str, **fields: object) -> Json:
	return {
		"refund": {
			"id": "TREFUND-01",
			"payment_id": "TP1",
			"order_id": "ORDER1",
			"amount_money": m(4200),
			"reason": "INV-1",
			"device_id": "DEVICE1",
			"status": state,
			"created_at": CREATED,
			"updated_at": CREATED,
			**fields,
		}
	}


def refund_without_card(response: Json, status: int = 200) -> Json:
	return {
		"method": "POST",
		"path": "/v2/refunds",
		"request": {"idempotency_key": ANY, "payment_id": "TP1", "amount_money": m(4200)},
		"status": status,
		"response": response,
	}


def made_refund(state: str) -> Json:
	return {
		"refund": {
			"id": "REFUND1",
			"status": state,
			"amount_money": m(4200),
			"payment_id": "TP1",
			"created_at": CREATED,
		}
	}


CHECKOUT_PATH, REFUND_PATH = "/v2/terminals/checkouts/CHECKOUT-1", "/v2/terminals/refunds/TREFUND-01"
PAID_BY_VISA = look("/v2/payments/TP1", {"payment": payment("TP1", "COMPLETED", 4200)})
PAID_BY_INTERAC = look("/v2/payments/TP1", {"payment": payment("TP1", "COMPLETED", 4200, "INTERAC")})
SEND_REFUND: Json = {
	"method": "POST",
	"path": "/v2/terminals/refunds",
	"request": {
		"idempotency_key": ANY,
		"refund": {
			"payment_id": "TP1",
			"amount_money": m(4200),
			"reason": ANY,
			"device_id": "DEVICE1",
		},
	},
}

write("terminal_sent", "An amount goes to a terminal.", [send_checkout(checkout("PENDING"))])
write("terminal_unsettled", "Square fails while taking a checkout.", [send_checkout(api_error(), 500)])
write("terminal_refused", "Square doesn't know the device.", [send_checkout(bad_request("NOT_FOUND"), 400)])
write("terminal_waiting", "The customer is at the terminal.", [look(CHECKOUT_PATH, checkout("IN_PROGRESS"))])
write(
	"terminal_paid",
	"The customer paid.",
	[look(CHECKOUT_PATH, checkout("COMPLETED", payment_ids=["TP1"])), PAID_BY_VISA],
)
write(
	"terminal_check_unsettled",
	"Square fails while asked about a checkout.",
	[look(CHECKOUT_PATH, api_error(), status=500)],
)
write(
	"terminal_check_refused",
	"Square refuses the question.",
	[look(CHECKOUT_PATH, unauthorized(), status=401)],
)
write(
	"terminal_cancelling",
	"The terminal is asked to stop.",
	[look(CHECKOUT_PATH, checkout("CANCEL_REQUESTED"), cancel=True)],
)
write(
	"terminal_cancelled",
	"The checkout ended without a payment.",
	[look(CHECKOUT_PATH, checkout("CANCELED", cancel_reason="SELLER_CANCELED"))],
)
write(
	"terminal_cancel_too_late",
	"The customer paid before the cancellation.",
	[look(CHECKOUT_PATH, bad_request("BAD_REQUEST"), cancel=True, status=400)],
)
write(
	"terminal_refund_visa",
	"Square refunds a credit card without the card.",
	[PAID_BY_VISA, refund_without_card(made_refund("PENDING"))],
)
write(
	"terminal_refund_visa_rejected",
	"Square rejects the refund.",
	[PAID_BY_VISA, refund_without_card(made_refund("REJECTED"))],
)
write(
	"terminal_refund_interac",
	"An Interac refund goes to the terminal.",
	[PAID_BY_INTERAC, {**SEND_REFUND, "response": terminal_refund("PENDING")}],
)
write(
	"terminal_refund_unsettled",
	"Square fails while taking a refund.",
	[PAID_BY_INTERAC, {**SEND_REFUND, "status": 500, "response": api_error()}],
)
write(
	"terminal_refund_refused",
	"Square refuses the token.",
	[look("/v2/payments/TP1", unauthorized(), status=401)],
)
write(
	"terminal_refund_waiting",
	"The customer is to present their card.",
	[look(REFUND_PATH, terminal_refund("IN_PROGRESS"))],
)
write(
	"terminal_refund_paid",
	"The refund is on the customer's card.",
	[look(REFUND_PATH, terminal_refund("COMPLETED", refund_id="REFUND1"))],
)
write(
	"terminal_refund_cancelled",
	"The refund timed out.",
	[look(REFUND_PATH, terminal_refund("CANCELED", cancel_reason="TIMED_OUT"))],
)
write(
	"charge_refunded",
	"A payment is refunded without its card.",
	[refund_without_card(made_refund("COMPLETED"))],
)
write("charge_refund_unsettled", "Square fails while refunding.", [refund_without_card(api_error(), 500)])
write(
	"charge_refund_refused",
	"The payment is already refunded.",
	[
		refund_without_card(
			{
				"errors": [
					{"category": "REFUND_ERROR", "code": "REFUND_ALREADY_PENDING", "detail": "Already."}
				]
			},
			400,
		)
	],
)
write("charge_refund_unauthorized", "Square refuses the token.", [refund_without_card(unauthorized(), 401)])
write(
	"location",
	"The Settings' connection test: RetrieveLocation answers with the account's location.",
	[
		{
			"method": "GET",
			"path": f"/v2/locations/{LOCATION}",
			"request": None,
			"response": {"location": {"id": LOCATION, "name": "Test Store", "status": "ACTIVE"}},
		}
	],
)
write(
	"location_unauthorized",
	"The Settings' connection test with a token Square refuses.",
	[
		{
			"method": "GET",
			"path": f"/v2/locations/{LOCATION}",
			"request": None,
			"status": 401,
			"response": {
				"errors": [
					{
						"category": "AUTHENTICATION_ERROR",
						"code": "UNAUTHORIZED",
						"detail": "This request could not be authorized.",
					}
				]
			},
		}
	],
)


def check() -> int:
	"""The committed fixtures are exactly what this writes: none edited by hand, none missing or extra."""
	have = {path.name: path.read_text() for path in OUT.glob("*.json")}
	drift = sorted(name for name in FIXTURES.keys() | have.keys() if FIXTURES.get(name) != have.get(name))
	for name in drift:
		print(f"fixture out of step with tools/gen_fixtures.py: {name}")
	print(f"{len(FIXTURES)} fixtures, {len(drift)} out of step")
	return 1 if drift else 0


def main() -> int:
	if sys.argv[1:] == ["--check"]:
		return check()
	OUT.mkdir(parents=True, exist_ok=True)
	for name, text in FIXTURES.items():
		(OUT / name).write_text(text)
	print(f"{len(FIXTURES)} fixtures written to {OUT}")
	return 0


if __name__ == "__main__":
	raise SystemExit(main())
