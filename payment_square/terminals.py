# SPDX-License-Identifier: AGPL-3.0-or-later
"""Card terminals: an amount is sent to a Square Terminal, the customer pays or is refunded there, and the caller asks
how it ended.

The contract every Zephyrex gateway implements on its settings (``start_terminal_payment``, ``start_terminal_refund``,
``check_terminal_payment``, ``cancel_terminal_payment``, ``refund_charge``):

- Starting answers at once, usually ``waiting`` with a ``terminal_reference`` to check or cancel. A request is known by
  its ``charge_reference`` and never runs twice: after ``unknown`` the caller starts it again with the same one and
  learns how it stands. Another try at the same sale needs a new one.
- ``paid`` carries the amount that was really taken (or given back) and the ``payment_reference`` a refund needs.
  ``cancelled`` and ``declined`` took nothing.
- Cancelling asks the terminal to stop. The customer may have paid by then, so the answer can still be ``paid``.
- ``refund_charge`` refunds a payment without its card, whether it was taken online, on a saved card or on a terminal.
- A request the gateway won't accept at all (a wrong token, an unpaired terminal) raises."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, TypedDict, Unpack, cast

from payment_square import square_client

if TYPE_CHECKING:
	from payment_square.payment_square.doctype.square_settings.square_settings import SquareSettings

# Square gives checkouts and refunds ids of their own, so a reference says which one it is.
CHECKOUT, REFUND = "checkout", "refund"
REFERENCE_SEPARATOR = "|"
COMPLETED, CANCELED = "COMPLETED", "CANCELED"
# What Square answers for a refund it won't make.
REFUSED = ("REJECTED", "FAILED")
# An Interac card is refunded only in the customer's hand.
INTERAC = "INTERAC"


class TerminalRequest(TypedDict):
	"""What a start takes, by keyword. ``terminal`` is the gateway's own id of the device."""

	terminal: str
	amount: square_client.Amount
	currency: str
	charge_reference: str
	description: str


class TerminalPayment(TypedDict):
	"""How a terminal request stands."""

	status: Literal["waiting", "paid", "declined", "cancelled", "unknown"]
	terminal_reference: str
	payment_reference: str
	amount: str
	brand: str
	last_four: str
	reason: str


class CardRefund(TypedDict):
	"""How a refund ended. After ``unknown``, ask again with the same ``refund_reference``."""

	status: Literal["refunded", "declined", "unknown"]
	refund_reference: str
	reason: str


def answer(
	status: Literal["waiting", "paid", "declined", "cancelled", "unknown"],
	terminal_reference: str = "",
	reason: str = "",
) -> TerminalPayment:
	return {
		"status": status,
		"terminal_reference": terminal_reference,
		"payment_reference": "",
		"amount": "0",
		"brand": "",
		"last_four": "",
		"reason": reason,
	}


def start_payment(settings: SquareSettings, **request: Unpack[TerminalRequest]) -> TerminalPayment:
	body = square_client.terminal_checkout_body(**request)
	try:
		checkout = square_client.create_terminal_checkout(*account(settings), body)
	except OSError as error:
		return answer("unknown", reason=str(error))
	except square_client.SquareError as error:
		if error.is_unsettled:
			return answer("unknown", reason=str(error))
		raise
	return checkout_state(settings, checkout)


def start_refund(
	settings: SquareSettings, payment_reference: str, **request: Unpack[TerminalRequest]
) -> TerminalPayment:
	"""An Interac payment is refunded on the terminal. Square refunds any other card without it, so that one is
	``paid`` at once."""
	try:
		payment = square_client.get_payment(*account(settings), payment_reference)
		if brand_and_digits(payment)[0] != INTERAC:
			return without_card(settings, payment_reference, request)
		refund = square_client.create_terminal_refund(
			*account(settings), square_client.terminal_refund_body(payment_reference, **request)
		)
	except OSError as error:
		return answer("unknown", reason=str(error))
	except square_client.SquareError as error:
		if error.is_unsettled:
			return answer("unknown", reason=str(error))
		raise
	return refund_state(refund)


def without_card(
	settings: SquareSettings, payment_reference: str, request: TerminalRequest
) -> TerminalPayment:
	amount, currency = request["amount"], request["currency"]
	refund = refund_charge(settings, payment_reference, amount, currency, request["charge_reference"])
	if refund["status"] != "refunded":
		return answer(refund["status"], reason=refund["reason"])
	return {**answer("paid"), "payment_reference": refund["refund_reference"], "amount": str(amount)}


def check(settings: SquareSettings, terminal_reference: str) -> TerminalPayment:
	return look(settings, terminal_reference, cancel=False)


def cancel(settings: SquareSettings, terminal_reference: str) -> TerminalPayment:
	try:
		return look(settings, terminal_reference, cancel=True)
	except square_client.SquareError:
		# Square won't cancel what has already ended, so how it ended is the answer.
		return check(settings, terminal_reference)


def look(settings: SquareSettings, terminal_reference: str, *, cancel: bool) -> TerminalPayment:
	kind, _separator, name = terminal_reference.partition(REFERENCE_SEPARATOR)
	if kind not in (CHECKOUT, REFUND) or not name:
		raise square_client.SquareError("Not a Square terminal reference")
	ask = square_client.cancel_terminal_request if cancel else square_client.get_terminal_request
	try:
		found = ask(*account(settings), kind, name)
		return checkout_state(settings, found) if kind == CHECKOUT else refund_state(found)
	except OSError as error:
		return answer("unknown", terminal_reference, str(error))
	except square_client.SquareError as error:
		if error.is_unsettled:
			return answer("unknown", terminal_reference, str(error))
		raise


def checkout_state(settings: SquareSettings, checkout: square_client.Json) -> TerminalPayment:
	reference = f"{CHECKOUT}{REFERENCE_SEPARATOR}{checkout['id']}"
	state = checkout.get("status")
	if state == CANCELED:
		return answer("cancelled", reference, str(checkout.get("cancel_reason") or ""))
	if state != COMPLETED:
		return answer("waiting", reference)
	(payment_id, *_others) = cast("list[str]", checkout["payment_ids"])
	brand, last_four = brand_and_digits(square_client.get_payment(*account(settings), payment_id))
	return {
		**answer("paid", reference),
		"payment_reference": payment_id,
		"amount": str(square_client.from_minor_units(cast("square_client.Money", checkout["amount_money"]))),
		"brand": brand.replace("_", " ").title(),
		"last_four": last_four,
	}


def refund_state(refund: square_client.Json) -> TerminalPayment:
	reference = f"{REFUND}{REFERENCE_SEPARATOR}{refund['id']}"
	state = refund.get("status")
	if state == CANCELED:
		return answer("cancelled", reference, str(refund.get("cancel_reason") or ""))
	if state != COMPLETED:
		return answer("waiting", reference)
	return {
		**answer("paid", reference),
		"payment_reference": str(refund.get("refund_id") or ""),
		"amount": str(square_client.from_minor_units(cast("square_client.Money", refund["amount_money"]))),
	}


def refund_charge(
	settings: SquareSettings,
	payment_reference: str,
	amount: square_client.Amount,
	currency: str,
	refund_reference: str,
	reason: str = "",
) -> CardRefund:
	"""Square takes a refund as ``PENDING`` and finishes it by itself, so that counts as refunded."""
	body = square_client.refund_body(payment_reference, amount, currency, reason)
	body["idempotency_key"] = square_client.idempotency_key("refund charge", refund_reference)
	try:
		refund = square_client.refund_payment(*account(settings), body)
	except OSError as error:
		return {"status": "unknown", "refund_reference": "", "reason": str(error)}
	except square_client.SquareError as error:
		if error.is_unsettled:
			return {"status": "unknown", "refund_reference": "", "reason": str(error)}
		if error.is_refused_card or error.is_refused_refund:
			return {"status": "declined", "refund_reference": "", "reason": error.codes}
		raise
	state = str(refund.get("status") or "")
	refused = state in REFUSED
	return {
		"status": "declined" if refused else "refunded",
		"refund_reference": str(refund.get("id") or ""),
		"reason": state if refused else "",
	}


def account(settings: SquareSettings) -> tuple[str, str]:
	return settings.environment, str(settings.get_password("access_token"))


def brand_and_digits(payment: square_client.Json) -> tuple[str, str]:
	details = cast("dict[str, square_client.Json]", payment.get("card_details") or {})
	card = details.get("card") or {}
	return str(card.get("card_brand") or ""), str(card.get("last_4") or "")
