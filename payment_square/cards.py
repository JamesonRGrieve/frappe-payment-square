# SPDX-License-Identifier: AGPL-3.0-or-later
"""Saved cards: a customer saves a card on Square's own form, the site charges it later while nobody is there, and
forgets it on request. The card's number never reaches this site: Square keeps the card, and the caller keeps the
reference ``save`` hands it (Square's customer and card ids, which work for this merchant account alone).

The contract every Zephyrex gateway implements on its settings (``get_card_url``, ``charge_card``, ``forget_card``):

- ``get_card_url(**CardRequest)`` returns the page where the customer saves the card. Whoever holds the link can use
  it, as with a Payment Request's, so it carries a secret and lasts ``LINK_DAYS``. The caller gets
  ``on_saved(reference_docname, SavedCard)``, or ``on_failed(reference_docname, reason)`` once ``MAX_ATTEMPTS`` cards
  were refused.
- ``charge_card`` answers ``paid``, ``declined`` or ``unknown``. A charge is known by its ``charge_reference`` and is
  never taken twice: after ``unknown`` the caller asks again with the same one and learns how it ended. A new try after
  ``declined`` needs a new one.
- ``forget_card`` ends it at the gateway. Forgetting a card twice is harmless."""

from __future__ import annotations

import calendar
import hmac
from collections.abc import Callable
from datetime import date
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict, Unpack, cast
from urllib.parse import urlencode

import frappe
from frappe import _
from frappe.integrations.utils import create_request_log
from frappe.utils import add_days, get_datetime, get_url, now_datetime
from payment_square import square_client

if TYPE_CHECKING:
	from frappe.integrations.doctype.integration_request.integration_request import IntegrationRequest
	from payment_square.payment_square.doctype.square_settings.square_settings import SquareSettings

SERVICE_NAME = "Square Card"
QUEUED = "Queued"
LINK_DAYS = 7
MAX_ATTEMPTS = 5
REFERENCE_SEPARATOR = "|"
COMPLETED = "COMPLETED"
REFUSED = ("FAILED", "CANCELED")


class CardRequest(TypedDict):
	"""What ``get_card_url`` takes, by keyword. ``currency`` is the one the card will be charged in."""

	title: str
	description: str
	currency: str
	payer_name: str
	payer_email: str
	reference_doctype: str
	reference_docname: str
	on_saved: str
	on_failed: str
	return_url: str


class CardData(CardRequest):
	"""What ``start`` stores on the Integration Request."""

	key: str
	gateway_settings: str


class SavedCard(TypedDict):
	"""A saved card as the caller keeps it. ``expires_on`` is the last day it works, or empty when unknown."""

	reference: str
	brand: str
	last_four: str
	expires_on: str


class CardCharge(TypedDict):
	"""How a charge ended: ``payment_reference`` refunds it, ``reason`` says why it was declined."""

	status: Literal["paid", "declined", "unknown"]
	payment_reference: str
	reason: str


class SaveResult(TypedDict):
	"""What the page gets: where to go, or what went wrong and whether another card may be tried."""

	ok: bool
	error: NotRequired[str]
	return_url: NotRequired[str]


def start(settings: SquareSettings, **request: Unpack[CardRequest]) -> str:
	"""Records the request and returns the page where the customer saves the card."""
	settings.validate_transaction_currency(request["currency"])
	key = frappe.generate_hash(length=32)
	linked = frappe.db.exists("DocType", request["reference_doctype"])
	log = create_request_log(
		{**request, "key": key, "gateway_settings": settings.name},
		service_name=SERVICE_NAME,
		reference_doctype=request["reference_doctype"] if linked else None,
		reference_docname=request["reference_docname"] if linked else None,
	)
	return get_url(f"/square_card?{urlencode({'request': str(log.name), 'key': key})}")


def pending(request_name: str, key: str) -> tuple[IntegrationRequest, CardData, SquareSettings]:
	"""The request the link is for, or the same not-found for a wrong name, a wrong key and an old link."""
	if not frappe.db.exists(
		"Integration Request", {"name": request_name, "integration_request_service": SERVICE_NAME}
	):
		raise frappe.DoesNotExistError
	log = frappe.get_doc("Integration Request", request_name, for_update=True)
	data = cast("CardData", frappe.parse_json(log.data))
	expired = add_days(get_datetime(log.creation), LINK_DAYS) < now_datetime()
	if expired or not hmac.compare_digest(data["key"].encode(), key.encode()):
		raise frappe.DoesNotExistError
	return log, data, cast("SquareSettings", frappe.get_doc("Square Settings", data["gateway_settings"]))


def attempts(log: IntegrationRequest) -> int:
	return int(cast("dict[str, int]", frappe.parse_json(log.output or "{}") or {}).get("attempts") or 0)


def save(request_name: str, key: str, source_id: str) -> SaveResult:
	"""Stores the tokenised card with Square, then hands the caller its reference."""
	log, data, settings = pending(request_name, key)
	if log.status != QUEUED:
		return {"ok": False, "error": _("This link has already been used."), "return_url": data["return_url"]}
	token = settings.get_password("access_token")
	try:
		customer = square_client.create_customer(
			settings.environment,
			token,
			square_client.customer_body(
				str(log.name), data["payer_name"], data["payer_email"], data["reference_docname"]
			),
		)
		card = square_client.create_card(
			settings.environment,
			token,
			square_client.card_body(source_id, cast("str", customer["id"]), data["reference_docname"]),
		)
	except (square_client.SquareError, OSError) as error:
		if isinstance(error, square_client.SquareError) and error.is_refused_card:
			return refuse(log, data, error)
		log.db_set("error", described(error), update_modified=False)
		return {"ok": False, "error": _("Your card couldn't be saved just now. Please try again later.")}
	saved = saved_card(card, cast("str", customer["id"]))
	log.db_set(
		{"status": "Completed", "output": frappe.as_json({"card": saved["reference"]})}, update_modified=False
	)
	tell(data["on_saved"], data["reference_docname"], saved)
	return {"ok": True, "return_url": data["return_url"]}


def described(error: square_client.SquareError | OSError) -> str:
	return str(frappe.as_json({"error": str(error), "detail": getattr(error, "detail", None)}))


def refuse(log: IntegrationRequest, data: CardData, error: square_client.SquareError) -> SaveResult:
	"""Counts a refused card; the last one allowed ends the request."""
	count = attempts(log) + 1
	values: dict[str, object] = {"output": frappe.as_json({"attempts": count}), "error": described(error)}
	if count < MAX_ATTEMPTS:
		log.db_set(values, update_modified=False)
		return {"ok": False, "error": _("Your card wasn't accepted. Check it, or try another.")}
	reason = _("No card was accepted.")
	log.db_set({**values, "status": "Failed"}, update_modified=False)
	tell(data["on_failed"], data["reference_docname"], reason)
	return {"ok": False, "error": reason, "return_url": data["return_url"]}


def tell(path: str, docname: str, value: object) -> None:
	cast("Callable[[str, object], object]", frappe.get_attr(path))(docname, value)


def saved_card(card: square_client.Json, customer_id: str) -> SavedCard:
	month, year = cast("int", card.get("exp_month") or 0), cast("int", card.get("exp_year") or 0)
	expires = date(year, month, calendar.monthrange(year, month)[1]).isoformat() if month and year else ""
	return {
		"reference": f"{customer_id}{REFERENCE_SEPARATOR}{card['id']}",
		"brand": str(card.get("card_brand") or "").replace("_", " ").title(),
		"last_four": str(card.get("last_4") or ""),
		"expires_on": expires,
	}


def split_reference(card_reference: str) -> tuple[str, str]:
	customer_id, _separator, card_id = card_reference.partition(REFERENCE_SEPARATOR)
	if not (customer_id and card_id):
		raise square_client.SquareError("Not a Square card reference")
	return customer_id, card_id


def charge(
	settings: SquareSettings,
	card_reference: str,
	amount: square_client.Amount,
	currency: str,
	charge_reference: str,
	description: str = "",
) -> CardCharge:
	"""Charges a saved card. Square answers a repeated ``charge_reference`` with the first try's payment, so asking again
	after ``unknown`` never charges twice. A request Square won't accept at all (a wrong token or location) raises."""
	customer_id, card_id = split_reference(card_reference)
	body = square_client.saved_card_payment_body(
		customer_id, card_id, amount, currency, settings.location_id, charge_reference, note=description
	)
	try:
		payment = square_client.create_payment(
			settings.environment, settings.get_password("access_token"), body
		)
	except OSError as error:
		return {"status": "unknown", "payment_reference": "", "reason": str(error)}
	except square_client.SquareError as error:
		if error.is_unsettled:
			return {"status": "unknown", "payment_reference": "", "reason": str(error)}
		if error.is_refused_card:
			return {"status": "declined", "payment_reference": "", "reason": error.codes}
		raise
	reference, state = str(payment.get("id") or ""), payment.get("status")
	if state == COMPLETED:
		return {"status": "paid", "payment_reference": reference, "reason": ""}
	refused = state in REFUSED
	return {
		"status": "declined" if refused else "unknown",
		"payment_reference": reference,
		"reason": str(state or ""),
	}


def forget(settings: SquareSettings, card_reference: str) -> None:
	_customer_id, card_id = split_reference(card_reference)
	square_client.disable_card(settings.environment, settings.get_password("access_token"), card_id)
