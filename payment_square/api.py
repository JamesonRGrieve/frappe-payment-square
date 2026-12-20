# SPDX-License-Identifier: AGPL-3.0-or-later
"""Whitelisted endpoints: the checkout page's charge call, Square's webhook, and a manager-only
refund. Settling a Payment Request follows frappe/payments (MIT; see NOTICE): run the reference's
``on_payment_authorized`` hook. ERPNext's own Payment Request has no such hook and the webshop's
skips guests, so when the hook leaves the request unpaid this module records the payment itself.

What a Square gift card paid is booked first, as its own Payment Entry to the gift card liability (it
spends a balance the store already owes, it isn't money received); the rest then settles as usual."""

import json
from decimal import Decimal
from typing import TYPE_CHECKING, TypedDict, cast

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import fmt_money, now_datetime
from payment_square import cards, square_client
from payment_square.checkout import GIFT_CARD_BRAND
from payment_square.payment_square.doctype.square_settings.square_settings import GATEWAY_PREFIX

if TYPE_CHECKING:
	from erpnext.accounts.doctype.payment_entry.payment_entry import PaymentEntry
	from erpnext.accounts.doctype.payment_request.payment_request import PaymentRequest
	from payment_square.payment_square.doctype.square_settings.square_settings import SquareSettings


class RefundLog(TypedDict):
	"""The columns ``refund`` reads of a completed Integration Request."""

	name: str
	output: str | None


class PaymentShare(TypedDict):
	"""One Square payment of a charge and what it took, as the Integration Request's output lists it."""

	id: str
	amount: str


class RefundOutput(TypedDict, total=False):
	"""A completed Integration Request's output: every payment, or the one payment of an older charge."""

	payments: list[PaymentShare]
	payment_id: str


PAYABLE_STATUSES = ("Requested", "Initiated", "Partially Paid")
SUCCESS_PAGE = "payment-success"
FAILED_PAGE = "payment-failed"
# Per visitor address.
CARD_SAVES_PER_HOUR = 20


def payable_request(name: str) -> tuple[PaymentRequest, SquareSettings]:
	"""The submitted, unpaid Payment Request ``name`` and its Square Settings, or a 404/validation error."""
	if not frappe.db.exists("Payment Request", name):
		raise frappe.DoesNotExistError
	request: PaymentRequest = frappe.get_doc("Payment Request", name)
	gateway = request.payment_gateway or ""
	if request.docstatus != 1 or not gateway.startswith(GATEWAY_PREFIX):
		frappe.throw(_("This payment request cannot be paid with Square."))
	if request.status not in PAYABLE_STATUSES:
		frappe.throw(_("This payment request is already {0}.").format(_(request.status)))
	controller = str(frappe.db.get_value("Payment Gateway", gateway, "gateway_controller"))
	return request, cast("SquareSettings", frappe.get_doc("Square Settings", controller))


def book_gift_card_part(
	request: PaymentRequest, settings: SquareSettings | None, amount: Decimal
) -> PaymentEntry:
	"""A Payment Entry for the part of ``request`` a Square gift card paid: to the gift card liability
	account, with the gift card mode of payment. It leaves the rest of the request outstanding."""
	assert settings is not None
	outstanding = request.outstanding_amount
	request.outstanding_amount = float(amount)
	try:
		entry: PaymentEntry = request.create_payment_entry(submit=False)
	finally:
		request.outstanding_amount = outstanding
	entry.paid_to = cast("str", settings.gift_card_liability_account)
	entry.mode_of_payment = settings.gift_card_mode_of_payment
	entry.remarks = f"{entry.remarks} (Square gift card)"
	entry.insert(ignore_permissions=True)
	entry.submit()
	request.reload()
	return entry


def settle(
	request: PaymentRequest, settings: SquareSettings | None = None, gift_card_amount: Decimal = Decimal(0)
) -> str | None:
	"""Mark ``request`` paid after a completed Square payment; returns where to send the buyer."""
	if gift_card_amount:
		user = frappe.session.user
		try:
			frappe.set_user("Administrator")
			book_gift_card_part(request, settings, gift_card_amount)
		finally:
			frappe.set_user(user)
	redirect_to = cast("str | None", request.run_method("on_payment_authorized", "Completed"))
	request.reload()
	if request.status != "Paid":
		user = frappe.session.user
		try:
			frappe.set_user("Administrator")  # a guest paying an emailed link may not create a Payment Entry
			request.set_as_paid()
		finally:
			frappe.set_user(user)
	return redirect_to


@frappe.whitelist(allow_guest=True, methods=["POST"])
def make_payment(
	payment_request: str, source_id: str | None = None, gift_card_source_id: str | None = None
) -> dict[str, object]:
	"""Charge Payment Request ``payment_request`` with the Web Payments SDK token(s): a card
	``source_id``, a Square gift card ``gift_card_source_id``, or both. When the gift card covers only
	part and there is no card, nothing is taken and the buyer is asked for a card for the rest."""
	if not (source_id or gift_card_source_id):
		frappe.throw(_("Enter a card or a gift card."))
	request, settings = payable_request(payment_request)
	result = settings.charge(request, source_id, gift_card_source_id)
	if result.status == "needs_card":
		frappe.db.commit()
		return {
			"needs_card": True,
			"remaining": fmt_money(result.remaining, currency=request.currency),
			"gift_card_amount": fmt_money(result.gift_card_amount, currency=request.currency),
		}
	if not result.completed:
		frappe.db.commit()  # keep the failed Integration Request for the audit trail
		return {"redirect_to": FAILED_PAGE}
	redirect_to = settle(request, settings, result.gift_card_amount)
	frappe.db.commit()
	success = f"{SUCCESS_PAGE}?doctype=Payment%20Request&docname={request.name}"
	return {"redirect_to": redirect_to or success}


@frappe.whitelist(allow_guest=True, methods=["POST"])
def webhook(gateway: str) -> dict[str, bool]:
	"""Square webhook (``?gateway=<gateway name>``): settles a completed payment the browser never
	reported back (closed tab, network loss). Unsigned or mis-signed calls are rejected."""
	settings: SquareSettings = cast("SquareSettings", frappe.get_doc("Square Settings", gateway))
	raw = frappe.request.get_data(as_text=True)
	signature = frappe.get_request_header("x-square-hmacsha256-signature")
	if not square_client.is_valid_signature(
		settings.get_password("webhook_signature_key", raise_exception=False),
		settings.webhook_url,
		raw,
		signature,
	):
		raise frappe.PermissionError
	event = cast("square_client.WebhookEvent", json.loads(raw))
	frappe.db.set_value(
		"Square Settings",
		str(settings.name),
		{"last_webhook_received": now_datetime(), "last_webhook_type": str(event.get("type") or "")},
		update_modified=False,
	)
	event_data: square_client.EventData = event.get("data") or {}
	event_object: square_client.EventObject = event_data.get("object") or {}
	payment: square_client.Payment = event_object.get("payment") or {}
	if event.get("type") == "payment.updated" and payment.get("status") == "COMPLETED":
		name = payment.get("reference_id")
		if name and frappe.db.get_value("Payment Request", name, "status") in PAYABLE_STATUSES:
			request: PaymentRequest = frappe.get_doc("Payment Request", name)
			if is_whole_card_payment(payment, request):
				settle(request)
				frappe.db.commit()
			else:
				# A gift card payment, or one part of a split: booking it here could book the gift card
				# part as money received or the request twice, so it is left for an accountant.
				frappe.log_error(
					title=f"Square payment {payment.get('id')} for {name} needs settling by hand",
					message="A gift card or split payment completed without the checkout settling it.",
				)
	return {"ok": True}


def is_whole_card_payment(payment: square_client.Payment, request: PaymentRequest) -> bool:
	"""A completed card payment of the request's whole amount (not a gift card, not part of a split)."""
	card_details: square_client.CardDetails = payment.get("card_details") or {}
	card: square_client.Card = card_details.get("card") or {}
	amount_money: square_client.Money = payment.get("amount_money") or {}
	brand = card.get("card_brand")
	whole = square_client.to_minor_units(request.grand_total, cast("str", request.currency))
	return brand != GIFT_CARD_BRAND and int(amount_money.get("amount") or 0) == whole


@frappe.whitelist(methods=["POST"])
def refund(payment_request: str, reason: str = "") -> dict[str, object]:
	"""Refund the Square payment that paid ``payment_request`` in full (Accounts Manager only). The
	accounting reversal (a return Payment Entry) stays a deliberate manual step in ERPNext."""
	frappe.only_for(("Accounts Manager", "System Manager"))
	request: PaymentRequest = frappe.get_doc("Payment Request", payment_request)
	log = cast(
		"list[RefundLog]",
		frappe.get_all(
			"Integration Request",
			filters={
				"reference_doctype": "Payment Request",
				"reference_docname": request.name,
				"integration_request_service": "Square",
				"status": "Completed",
			},
			fields=["name", "output"],
			order_by="creation desc",
			limit=1,
		),
	)
	output: RefundOutput = json.loads(str(log[0].get("output") or "{}")) if log else {}
	# Each payment back to where it came from: a gift card part to the gift card, the card part to the card.
	payments: list[PaymentShare] = output.get("payments") or (
		[{"id": cast("str", output.get("payment_id")), "amount": str(request.grand_total)}]
		if output.get("payment_id")
		else []
	)
	if not payments:
		frappe.throw(_("No completed Square payment found for {0}.").format(request.name))
	controller = str(frappe.db.get_value("Payment Gateway", request.payment_gateway, "gateway_controller"))
	settings: SquareSettings = cast("SquareSettings", frappe.get_doc("Square Settings", controller))
	results = [settings.refund(p["id"], p["amount"], cast("str", request.currency), reason) for p in payments]
	entry = frappe.get_doc("Integration Request", str(log[0]["name"]))
	for result in results:
		entry.add_comment("Info", f"Refund {result.get('id')}: {result.get('status')}")
	return {
		"refund_id": results[0].get("id"),
		"status": results[0].get("status"),
		"refunds": [{"id": r.get("id"), "status": r.get("status")} for r in results],
	}


@frappe.whitelist(methods=["POST"])
def authorize_hold(request: str, source_id: str) -> dict[str, object]:
	"""The hold page tokenised the buyer's card: authorise the hold request's own amount (never a client value)."""
	from payment_square import holds

	return holds.authorize(request, source_id, frappe.session.user)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=CARD_SAVES_PER_HOUR, seconds=60 * 60)
def save_card(request: str, key: str, source_id: str) -> cards.SaveResult:
	"""The card page tokenised the customer's card: keep it with Square for whoever asked. The link's key is the
	permission, and the limits keep the page from being used to test stolen cards."""
	return cards.save(request, key, source_id)
