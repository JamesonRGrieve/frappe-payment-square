# SPDX-License-Identifier: AGPL-3.0-or-later
# Gateway controller shape adapted from frappe/payments' Stripe Settings (MIT, Frappe Technologies);
# see NOTICE.
"""A Square merchant account as a Frappe Payment Gateway. ERPNext's Payment Request calls
``validate_transaction_currency`` and ``get_payment_url``; the checkout page tokenises the card in
the browser and ``charge`` takes the payment for the Payment Request's own amount."""

from typing import TYPE_CHECKING, Unpack
from urllib.parse import urlencode

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import call_hook_method, get_url, now_datetime
from payment_square import square_client

if TYPE_CHECKING:
	from erpnext.accounts.doctype.payment_request.payment_request import PaymentRequest
	from payment_square.cards import CardCharge, CardRequest
	from payment_square.checkout import Checkout
	from payment_square.holds import HoldRequest
	from payment_square.terminals import CardRefund, TerminalPayment, TerminalRequest

GATEWAY_PREFIX = "Square-"
# Square accepts payments only in the seller account's own currency; these are the countries it
# serves, so a mismatched currency fails fast here instead of at Square.
SUPPORTED_CURRENCIES = frozenset({"CAD", "USD", "GBP", "EUR", "AUD", "JPY"})


def create_payment_gateway(gateway: str, settings: str, controller: str) -> None:
	"""Register ``gateway`` as a Payment Gateway (same contract as frappe/payments' helper)."""
	if not frappe.db.exists("Payment Gateway", gateway):
		frappe.get_doc(
			{
				"doctype": "Payment Gateway",
				"gateway": gateway,
				"gateway_settings": settings,
				"gateway_controller": controller,
			}
		).insert(ignore_permissions=True)


class SquareSettings(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF
		from payment_square.payment_square.doctype.square_terminal.square_terminal import SquareTerminal

		accept_gift_cards: DF.Check
		access_token: DF.Password
		application_id: DF.Data
		connection_status: DF.Data | None
		connection_tested_on: DF.Datetime | None
		environment: DF.Literal["Sandbox", "Production"]
		gateway_name: DF.Data
		gift_card_liability_account: DF.Link | None
		gift_card_mode_of_payment: DF.Link | None
		last_webhook_received: DF.Datetime | None
		last_webhook_type: DF.Data | None
		location_id: DF.Data
		terminals: DF.Table[SquareTerminal]
		webhook_signature_key: DF.Password | None
	# end: auto-generated types

	def on_update(self) -> None:
		gateway = GATEWAY_PREFIX + self.gateway_name
		create_payment_gateway(gateway, settings="Square Settings", controller=self.gateway_name)
		call_hook_method("payment_gateway_enabled", gateway=gateway)

	@property
	def webhook_url(self) -> str:
		"""The notification URL to register with Square, which Square signs with each body (a virtual field:
		built, never stored, so it can't drift from this site and this gateway)."""
		return get_url(f"/api/method/payment_square.api.webhook?{urlencode({'gateway': self.gateway_name})}")

	@frappe.whitelist()
	def test_connection(self) -> str:
		"""Square's read-only RetrieveLocation for this account's location, which proves the access token, the
		environment and the location id together; the result is kept on the record."""
		try:
			square_client.retrieve_location(
				self.environment, self.get_password("access_token"), self.location_id
			)
			status = "Connected"
		except (square_client.SquareError, OSError) as error:
			status = f"Failed: {error}"
		self.db_set(
			{"connection_status": status, "connection_tested_on": now_datetime()}, update_modified=False
		)
		return status

	def validate_transaction_currency(self, currency: str) -> None:
		if currency not in SUPPORTED_CURRENCIES:
			frappe.throw(_("Square does not support transactions in currency {0}").format(currency))

	def get_payment_url(self, **kwargs: str) -> str:
		return get_url(f"./square_checkout?{urlencode(kwargs)}")

	def charge(
		self,
		payment_request: PaymentRequest,
		source_id: str | None = None,
		gift_card_source_id: str | None = None,
	) -> Checkout:
		"""Charge ``payment_request`` (a submitted Payment Request using this gateway) with the browser
		token(s): a card ``source_id``, a Square gift card ``gift_card_source_id``, or both (see
		payment_square.checkout). The amount always comes from the Payment Request, never the client."""
		from payment_square import checkout

		if gift_card_source_id and not self.accept_gift_cards:
			frappe.throw(_("Square gift cards aren't accepted here."))
		return checkout.charge(self, payment_request, source_id, gift_card_source_id)

	# frappe-auction's hold contract (Authorize at Bid); see payment_square.holds.
	max_hold_days = square_client.HOLD_DAYS

	def get_hold_url(self, **request: Unpack[HoldRequest]) -> str:
		from payment_square import holds

		self.validate_transaction_currency(request["currency"])
		return holds.start(self, **request)

	def release_hold(self, hold_reference: str) -> None:
		from payment_square import holds

		holds.release(self, hold_reference)

	def capture_hold(self, hold_reference: str, amount: square_client.Amount, currency: str) -> str:
		from payment_square import holds

		return holds.capture(self, hold_reference, amount, currency)

	# The saved card contract every Zephyrex gateway implements; see payment_square.cards.
	def get_card_url(self, **request: Unpack[CardRequest]) -> str:
		from payment_square import cards

		return cards.start(self, **request)

	def charge_card(
		self,
		card_reference: str,
		amount: square_client.Amount,
		currency: str,
		charge_reference: str,
		description: str = "",
	) -> CardCharge:
		from payment_square import cards

		self.validate_transaction_currency(currency)
		return cards.charge(self, card_reference, amount, currency, charge_reference, description)

	def forget_card(self, card_reference: str) -> None:
		from payment_square import cards

		cards.forget(self, card_reference)

	# The card terminal contract every Zephyrex gateway implements; see payment_square.terminals.
	def start_terminal_payment(self, **request: Unpack[TerminalRequest]) -> TerminalPayment:
		from payment_square import terminals

		self.validate_transaction_currency(request["currency"])
		return terminals.start_payment(self, **request)

	def start_terminal_refund(
		self, payment_reference: str, **request: Unpack[TerminalRequest]
	) -> TerminalPayment:
		from payment_square import terminals

		self.validate_transaction_currency(request["currency"])
		return terminals.start_refund(self, payment_reference, **request)

	def check_terminal_payment(self, terminal_reference: str) -> TerminalPayment:
		from payment_square import terminals

		return terminals.check(self, terminal_reference)

	def cancel_terminal_payment(self, terminal_reference: str) -> TerminalPayment:
		from payment_square import terminals

		return terminals.cancel(self, terminal_reference)

	def refund_charge(
		self,
		payment_reference: str,
		amount: square_client.Amount,
		currency: str,
		refund_reference: str,
		reason: str = "",
	) -> CardRefund:
		from payment_square import terminals

		return terminals.refund_charge(self, payment_reference, amount, currency, refund_reference, reason)

	def refund(
		self, payment_id: str, amount: square_client.Amount, currency: str, reason: str = ""
	) -> square_client.Json:
		body = square_client.refund_body(payment_id, amount, currency, reason)
		return square_client.refund_payment(self.environment, self.get_password("access_token"), body)
