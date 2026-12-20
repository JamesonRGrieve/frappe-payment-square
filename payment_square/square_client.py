# SPDX-License-Identifier: AGPL-3.0-or-later
"""Square Payments API client: the request bodies, money conversion, webhook signature check and the
HTTP calls this gateway makes (CreatePayment, CompletePayment, CancelPayment, PayOrder, RefundPayment).
No Square SDK: the API surface used is small, and keeping it here keeps the request shapes reviewable and
unit-testable (tools/validate_requests.py checks them against Square's published OpenAPI document)."""

import base64
import hashlib
import hmac
from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal
from typing import Protocol, TypedDict, cast

import requests

API_VERSION = "2026-09-16"  # Square-Version header the request shapes were written against
BASE_URLS = {"Sandbox": "https://connect.squareupsandbox.com", "Production": "https://connect.squareup.com"}
WEB_SDK_URLS = {
	"Sandbox": "https://sandbox.web.squarecdn.com/v1/square.js",
	"Production": "https://web.squarecdn.com/v1/square.js",
}
REQUEST_TIMEOUT_SECONDS = 30
IDEMPOTENCY_KEY_MAX = 45  # Square's limit
REFERENCE_ID_MAX = 40
NOTE_MAX = 500
REASON_MAX = 192
NAME_MAX = 300
TOO_MANY_REQUESTS, SERVER_ERROR = 429, 500
PAYMENT_METHOD_ERROR, REFUND_ERROR = "PAYMENT_METHOD_ERROR", "REFUND_ERROR"
# An auction hold (frappe-auction's "Authorize at Bid"): a card payment approved but not completed, which
# Square cancels by itself after HOLD_DAYS. Square's ceiling for card-not-present delayed capture is 7 days.
HOLD_DAYS = 6
HOLD_DELAY_DURATION = f"P{HOLD_DAYS}D"
# ISO 4217 currencies without minor units (Square amounts are in the smallest unit).
ZERO_DECIMAL_CURRENCIES = frozenset({"JPY", "KRW", "CLP", "ISK", "VND", "XAF", "XOF", "XPF"})

# A decoded Square JSON object.
type Json = dict[str, object]


class Money(TypedDict, total=False):
	"""A Square money object: the amount in the smallest unit, and its currency."""

	amount: int
	currency: str


class Card(TypedDict, total=False):
	"""The card on a Square payment."""

	card_brand: str


class CardDetails(TypedDict, total=False):
	"""A Square payment's card details."""

	card: Card


class Payment(TypedDict, total=False):
	"""The parts of a Square payment this app reads (a webhook's, or a reply's)."""

	id: str
	status: str
	reference_id: str
	amount_money: Money
	card_details: CardDetails


class EventObject(TypedDict, total=False):
	"""The ``data.object`` of a Square webhook event."""

	payment: Payment


class EventData(TypedDict, total=False):
	"""The ``data`` of a Square webhook event."""

	object: EventObject


class WebhookEvent(TypedDict, total=False):
	"""A Square webhook event, as far as this app reads it."""

	type: str
	data: EventData


# An amount as ERPNext hands it over (a Currency field's float, a Decimal, or text).
type Amount = Decimal | float | int | str


class SquareError(Exception):
	"""A Square API call failed; ``detail`` is Square's error list (safe to log, never shown to buyers)."""

	def __init__(self, message: str, detail: object = None, status: int = 0) -> None:
		super().__init__(message)
		self.detail = detail
		self.status = status

	@property
	def errors(self) -> list[Json]:
		"""Square's error list, empty when it sent none."""
		listed = cast("list[object]", self.detail) if isinstance(self.detail, list) else []
		return [cast("Json", error) for error in listed if isinstance(error, dict)]

	@property
	def codes(self) -> str:
		"""Square's error codes (``CARD_DECLINED``, ``CARD_EXPIRED``…)."""
		return ", ".join(str(error.get("code") or "") for error in self.errors)

	@property
	def reason(self) -> str:
		"""Square's own words for staff; empty when it sent none."""
		return " ".join(str(error.get("detail") or "") for error in self.errors).strip()

	@property
	def is_refused_card(self) -> bool:
		"""The card was refused, so nothing was taken."""
		return any(error.get("category") == PAYMENT_METHOD_ERROR for error in self.errors)

	@property
	def is_refused_refund(self) -> bool:
		"""Square won't make this refund (already refunded, too old, not enough balance)."""
		return any(error.get("category") == REFUND_ERROR for error in self.errors)

	@property
	def is_unsettled(self) -> bool:
		"""Square failed or was too busy: the request may or may not have been carried out."""
		return self.status == TOO_MANY_REQUESTS or self.status >= SERVER_ERROR


def to_minor_units(amount: Amount, currency: str) -> int:
	"""``amount`` (a decimal-like major-unit value) as Square's integer smallest-unit amount."""
	exponent = 0 if currency.upper() in ZERO_DECIMAL_CURRENCIES else 2
	scaled = Decimal(str(amount)).scaleb(exponent).quantize(Decimal(1), rounding=ROUND_HALF_UP)
	if scaled <= 0:
		raise ValueError(f"amount must be positive, got {amount} {currency}")
	return int(scaled)


def idempotency_key(*parts: object) -> str:
	"""A stable key from ``parts``: retrying the same attempt reuses it, so Square charges once."""
	return hashlib.sha256("\x1f".join(str(p) for p in parts).encode()).hexdigest()[:IDEMPOTENCY_KEY_MAX]


def payment_body(
	source_id: str | None,
	amount: Amount,
	currency: str,
	location_id: str,
	reference_id: str,
	note: str = "",
	buyer_email: str | None = None,
	*,
	order_id: str | None = None,
	split: bool = False,
	gift_card: bool = False,
) -> Json:
	"""A CreatePayment body. A payment that is one of several for the same checkout (``split``) is held
	approved, to be completed (or paid onto its order) once every part is approved, or cancelled. A Square
	gift card in a split may approve less than asked (partial authorisation), the rest paid by card."""
	body: Json = {
		"source_id": source_id,
		"idempotency_key": idempotency_key(reference_id, source_id, amount),
		"amount_money": {"amount": to_minor_units(amount, currency), "currency": currency.upper()},
		"location_id": location_id,
		"reference_id": reference_id[:REFERENCE_ID_MAX],
		"autocomplete": not split,
	}
	if split and gift_card:
		body["accept_partial_authorization"] = True
	if order_id:
		body["order_id"] = order_id
	if note:
		body["note"] = note[:NOTE_MAX]
	if buyer_email:
		body["buyer_email_address"] = buyer_email
	return body


def hold_body(
	source_id: str,
	amount: Amount,
	currency: str,
	location_id: str,
	reference_id: str,
	note: str = "",
	buyer_email: str | None = None,
) -> Json:
	"""A CreatePayment body that only authorises: approved, completed later (``complete_payment``) for at most
	the authorised amount, or cancelled; Square cancels it itself after HOLD_DAYS."""
	body = payment_body(source_id, amount, currency, location_id, reference_id, note, buyer_email, split=True)
	body["delay_action"] = "CANCEL"
	body["delay_duration"] = HOLD_DELAY_DURATION
	return body


def customer_body(request: str, name: str, email: str, reference_id: str) -> Json:
	"""A CreateCustomer body: Square keeps a saved card under a customer. A retry of ``request`` makes no second one."""
	body: Json = {
		"idempotency_key": idempotency_key("customer", request),
		"given_name": name[:NAME_MAX],
		"reference_id": reference_id[:REFERENCE_ID_MAX],
	}
	if email:
		body["email_address"] = email
	return body


def card_body(source_id: str, customer_id: str, reference_id: str) -> Json:
	"""A CreateCard body: the tokenised card kept for ``customer_id``."""
	return {
		"idempotency_key": idempotency_key("card", customer_id, source_id),
		"source_id": source_id,
		"card": {"customer_id": customer_id, "reference_id": reference_id[:REFERENCE_ID_MAX]},
	}


def saved_card_payment_body(
	customer_id: str,
	card_id: str,
	amount: Amount,
	currency: str,
	location_id: str,
	charge_reference: str,
	note: str = "",
) -> Json:
	"""A CreatePayment body on a saved card, made by the seller while the customer is away. The idempotency key is
	the charge's reference alone, so a repeat can't charge again, whatever else changed."""
	body = payment_body(card_id, amount, currency, location_id, charge_reference, note)
	body["idempotency_key"] = idempotency_key("saved card", charge_reference)
	body["customer_id"] = customer_id
	body["customer_details"] = {"customer_initiated": False, "seller_keyed_in": False}
	return body


def terminal_checkout_body(
	terminal: str, amount: Amount, currency: str, charge_reference: str, description: str
) -> Json:
	"""A CreateTerminalCheckout body. No tip screen: the till asked for the invoice's amount, and that's what is paid."""
	return {
		"idempotency_key": idempotency_key("terminal checkout", charge_reference),
		"checkout": {
			"amount_money": {"amount": to_minor_units(amount, currency), "currency": currency.upper()},
			"reference_id": charge_reference[:REFERENCE_ID_MAX],
			"note": description[:NOTE_MAX],
			"device_options": {"device_id": terminal, "tip_settings": {"allow_tipping": False}},
		},
	}


def terminal_refund_body(
	payment_id: str, terminal: str, amount: Amount, currency: str, charge_reference: str, description: str
) -> Json:
	"""A CreateTerminalRefund body: the customer presents the Interac card they paid with."""
	return {
		"idempotency_key": idempotency_key("terminal refund", charge_reference),
		"refund": {
			"payment_id": payment_id,
			"amount_money": {"amount": to_minor_units(amount, currency), "currency": currency.upper()},
			"reason": description[:REASON_MAX],
			"device_id": terminal,
		},
	}


def update_amount_body(payment_id: str, amount: Amount, currency: str) -> Json:
	"""An UpdatePayment body lowering an approved payment's amount before it is completed."""
	return {
		"idempotency_key": idempotency_key("update", payment_id, amount),
		"payment": {
			"amount_money": {"amount": to_minor_units(amount, currency), "currency": currency.upper()}
		},
	}


def refund_body(payment_id: str, amount: Amount, currency: str, reason: str = "") -> Json:
	body: Json = {
		"idempotency_key": idempotency_key("refund", payment_id, amount),
		"payment_id": payment_id,
		"amount_money": {"amount": to_minor_units(amount, currency), "currency": currency.upper()},
	}
	if reason:
		body["reason"] = reason[:REASON_MAX]
	return body


def pay_order_body(order_id: str, payment_ids: Sequence[str]) -> Json:
	return {
		"idempotency_key": idempotency_key("pay", order_id, *payment_ids),
		"payment_ids": list(payment_ids),
	}


def from_minor_units(money: Money) -> Decimal:
	"""Square Money → Decimal major units."""
	exponent = 0 if (money.get("currency") or "").upper() in ZERO_DECIMAL_CURRENCIES else 2
	return Decimal(int(money.get("amount") or 0)).scaleb(-exponent)


def is_valid_signature(
	signature_key: str | None, notification_url: str, raw_body: str, signature_header: str | None
) -> bool:
	"""Square's webhook check: base64(HMAC-SHA256(key, notification URL + raw body)), constant-time."""
	if not (signature_key and signature_header):
		return False
	digest = hmac.new(signature_key.encode(), (notification_url + raw_body).encode(), hashlib.sha256).digest()
	return hmac.compare_digest(base64.b64encode(digest).decode(), signature_header)


class Response(Protocol):
	"""What this module reads of an HTTP response (a ``requests.Response`` or a recorded one)."""

	@property
	def status_code(self) -> int: ...

	@property
	def content(self) -> bytes: ...

	def json(self) -> object: ...


class Transport(Protocol):
	"""The part of ``requests.request``'s signature this module uses."""

	def __call__(
		self,
		method: str,
		url: str,
		*,
		json: Json | None = None,
		headers: dict[str, str] | None = None,
		timeout: float | None = None,
	) -> Response: ...


# The HTTP transport. Tests replace it with a replay of recorded exchanges validated against Square's OpenAPI
# document (tests/replay.py); nothing else may.
transport: Transport = requests.request


def _call(method: str, environment: str, access_token: str, path: str, body: Json | None) -> Json:
	response = transport(
		method,
		BASE_URLS[environment] + path,
		json=body,
		headers={
			"Authorization": f"Bearer {access_token}",
			"Square-Version": API_VERSION,
			"Content-Type": "application/json",
		},
		timeout=REQUEST_TIMEOUT_SECONDS,
	)
	data: Json = cast("Json", response.json()) if response.content else {}
	if response.status_code >= 400 or data.get("errors"):
		raise SquareError(
			f"Square {path} failed with HTTP {response.status_code}", data.get("errors"), response.status_code
		)
	return data


def _post(environment: str, access_token: str, path: str, body: Json | None) -> Json:
	return _call("POST", environment, access_token, path, body)


def create_payment(environment: str, access_token: str, body: Json) -> Json:
	return cast("Json", _post(environment, access_token, "/v2/payments", body)["payment"])


def create_customer(environment: str, access_token: str, body: Json) -> Json:
	return cast("Json", _post(environment, access_token, "/v2/customers", body)["customer"])


def create_card(environment: str, access_token: str, body: Json) -> Json:
	return cast("Json", _post(environment, access_token, "/v2/cards", body)["card"])


def disable_card(environment: str, access_token: str, card_id: str) -> Json:
	"""DisableCard: no more charges, and no way back. Disabling twice answers the same."""
	return cast("Json", _post(environment, access_token, f"/v2/cards/{card_id}/disable", None)["card"])


def get_payment(environment: str, access_token: str, payment_id: str) -> Json:
	return cast(
		"Json", _call("GET", environment, access_token, f"/v2/payments/{payment_id}", None)["payment"]
	)


def update_payment(environment: str, access_token: str, payment_id: str, body: Json) -> Json:
	return cast(
		"Json", _call("PUT", environment, access_token, f"/v2/payments/{payment_id}", body)["payment"]
	)


def complete_payment(environment: str, access_token: str, payment_id: str) -> Json:
	return cast(
		"Json", _post(environment, access_token, f"/v2/payments/{payment_id}/complete", {})["payment"]
	)


def cancel_payment(environment: str, access_token: str, payment_id: str) -> Json:
	return cast(
		"Json", _post(environment, access_token, f"/v2/payments/{payment_id}/cancel", None)["payment"]
	)


def retrieve_location(environment: str, access_token: str, location_id: str) -> Json:
	"""RetrieveLocation: read-only, so the Settings' connection test can prove the token and location."""
	return cast(
		"Json", _call("GET", environment, access_token, f"/v2/locations/{location_id}", None)["location"]
	)


def pay_order(environment: str, access_token: str, order_id: str, payment_ids: Sequence[str]) -> Json:
	return cast(
		"Json",
		_post(environment, access_token, f"/v2/orders/{order_id}/pay", pay_order_body(order_id, payment_ids))[
			"order"
		],
	)


def refund_payment(environment: str, access_token: str, body: Json) -> Json:
	return cast("Json", _post(environment, access_token, "/v2/refunds", body)["refund"])


def create_terminal_checkout(environment: str, access_token: str, body: Json) -> Json:
	return cast("Json", _post(environment, access_token, "/v2/terminals/checkouts", body)["checkout"])


def create_terminal_refund(environment: str, access_token: str, body: Json) -> Json:
	return cast("Json", _post(environment, access_token, "/v2/terminals/refunds", body)["refund"])


def get_terminal_request(environment: str, access_token: str, kind: str, name: str) -> Json:
	"""A terminal ``checkout`` or ``refund`` (``kind``) as it stands."""
	return cast("Json", _call("GET", environment, access_token, f"/v2/terminals/{kind}s/{name}", None)[kind])


def cancel_terminal_request(environment: str, access_token: str, kind: str, name: str) -> Json:
	return cast("Json", _post(environment, access_token, f"/v2/terminals/{kind}s/{name}/cancel", None)[kind])
