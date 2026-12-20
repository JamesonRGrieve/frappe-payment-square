# SPDX-License-Identifier: AGPL-3.0-or-later
"""Square Terminal with Square replaced by recorded exchanges (fixtures/terminal_*.json, validated against Square's
OpenAPI document): an amount sent, waited for, paid, cancelled and left unknown, Interac refunded on the terminal and
other cards without it, and a payment refunded without its card."""

from typing import TYPE_CHECKING
from unittest import mock

import frappe
from frappe.tests.utils import FrappeTestCase
from payment_square import square_client
from payment_square.tests import helpers
from payment_square.tests.replay import Replay, unreachable

if TYPE_CHECKING:
	from payment_square.payment_square.doctype.square_settings.square_settings import SquareSettings
	from payment_square.terminals import CardRefund, TerminalPayment

CHECKOUT, REFUND = "checkout|CHECKOUT-1", "refund|TREFUND-01"


class TestTerminals(FrappeTestCase):
	def setUp(self) -> None:
		self.settings: SquareSettings = helpers.ensure_settings(
			"_Test Square Terminals",
			environment="Sandbox",
			application_id="sandbox-sq0idb-test",
			location_id="LTEST",
			access_token="EAAAtest",
		)

	def square(self, fixture: str) -> None:
		"""Square answers with ``fixture`` until the test ends, and every exchange in it has to be used."""
		replay = Replay.of(fixture)
		patched = mock.patch.object(square_client, "transport", replay)
		patched.start()
		self.addCleanup(replay.assert_done)
		self.addCleanup(patched.stop)

	def pay(self) -> TerminalPayment:
		return self.settings.start_terminal_payment(
			terminal="DEVICE1", amount=42, currency="USD", charge_reference="till-1", description="INV-1"
		)

	def refund(self) -> TerminalPayment:
		return self.settings.start_terminal_refund(
			"TP1",
			terminal="DEVICE1",
			amount=42,
			currency="USD",
			charge_reference="till-2",
			description="INV-1",
		)

	def refund_charge(self) -> CardRefund:
		return self.settings.refund_charge("TP1", 42, "USD", "refund-1")

	def test_an_amount_waits_at_the_terminal_and_is_paid(self) -> None:
		self.square("terminal_sent")
		sent = self.pay()
		self.assertEqual((sent["status"], sent["terminal_reference"]), ("waiting", CHECKOUT))
		self.square("terminal_waiting")
		self.assertEqual(self.settings.check_terminal_payment(CHECKOUT)["status"], "waiting")
		self.square("terminal_paid")
		self.assertEqual(
			self.settings.check_terminal_payment(CHECKOUT),
			{
				"status": "paid",
				"terminal_reference": CHECKOUT,
				"payment_reference": "TP1",
				"amount": "42.00",
				"brand": "Visa",
				"last_four": "0000",
				"reason": "",
			},
		)

	def test_a_repeat_is_the_same_request_to_square(self) -> None:
		def key(reference: str) -> object:
			return square_client.terminal_checkout_body("D", 42, "USD", reference, "")["idempotency_key"]

		self.assertEqual(key("till-1"), key("till-1"))
		self.assertNotEqual(key("till-1"), key("till-2"))

	def test_cancelling(self) -> None:
		self.square("terminal_cancelling")
		self.assertEqual(self.settings.cancel_terminal_payment(CHECKOUT)["status"], "waiting")
		self.square("terminal_cancelled")
		ended = self.settings.check_terminal_payment(CHECKOUT)
		self.assertEqual((ended["status"], ended["reason"]), ("cancelled", "SELLER_CANCELED"))

	def test_a_cancellation_that_comes_too_late_tells_of_the_payment(self) -> None:
		exchanges = Replay.of("terminal_cancel_too_late", "terminal_paid")
		with mock.patch.object(square_client, "transport", exchanges):
			self.assertEqual(self.settings.cancel_terminal_payment(CHECKOUT)["status"], "paid")
		exchanges.assert_done()

	def test_no_answer_is_unknown(self) -> None:
		self.square("terminal_unsettled")
		self.assertEqual(self.pay()["status"], "unknown")
		self.square("terminal_check_unsettled")
		checked = self.settings.check_terminal_payment(CHECKOUT)
		self.assertEqual((checked["status"], checked["terminal_reference"]), ("unknown", CHECKOUT))
		self.square("terminal_refund_unsettled")
		self.assertEqual(self.refund()["status"], "unknown")
		self.square("charge_refund_unsettled")
		self.assertEqual(self.refund_charge()["status"], "unknown")
		with mock.patch.object(square_client, "transport", unreachable):
			self.assertEqual(self.pay()["status"], "unknown")
			self.assertEqual(self.refund()["status"], "unknown")
			self.assertEqual(self.refund_charge()["status"], "unknown")
			self.assertEqual(self.settings.check_terminal_payment(CHECKOUT)["status"], "unknown")

	def test_a_fault_of_ours_is_raised(self) -> None:
		self.square("terminal_refused")
		self.assertRaises(square_client.SquareError, self.pay)
		self.square("terminal_refund_refused")
		self.assertRaises(square_client.SquareError, self.refund)
		self.square("charge_refund_unauthorized")
		self.assertRaises(square_client.SquareError, self.refund_charge)
		self.square("terminal_check_refused")
		self.assertRaises(square_client.SquareError, self.settings.check_terminal_payment, CHECKOUT)
		for reference in ("", "checkout|", "payment|TP1"):
			self.assertRaises(square_client.SquareError, self.settings.check_terminal_payment, reference)
		with self.assertRaises(frappe.ValidationError):
			self.settings.start_terminal_payment(
				terminal="DEVICE1", amount=1, currency="ZAR", charge_reference="r", description=""
			)

	def test_a_credit_card_is_refunded_without_the_card(self) -> None:
		self.square("terminal_refund_visa")
		refunded = self.refund()
		self.assertEqual(
			(refunded["status"], refunded["payment_reference"], refunded["amount"]), ("paid", "REFUND1", "42")
		)
		self.square("terminal_refund_visa_rejected")
		rejected = self.refund()
		self.assertEqual((rejected["status"], rejected["reason"]), ("declined", "REJECTED"))

	def test_interac_is_refunded_on_the_terminal(self) -> None:
		self.square("terminal_refund_interac")
		sent = self.refund()
		self.assertEqual((sent["status"], sent["terminal_reference"]), ("waiting", REFUND))
		self.square("terminal_refund_waiting")
		self.assertEqual(self.settings.check_terminal_payment(REFUND)["status"], "waiting")
		self.square("terminal_refund_paid")
		refunded = self.settings.check_terminal_payment(REFUND)
		self.assertEqual(
			(refunded["status"], refunded["payment_reference"], refunded["amount"]),
			("paid", "REFUND1", "42.00"),
		)
		self.square("terminal_refund_cancelled")
		ended = self.settings.check_terminal_payment(REFUND)
		self.assertEqual((ended["status"], ended["reason"]), ("cancelled", "TIMED_OUT"))

	def test_a_charge_is_refunded(self) -> None:
		self.square("charge_refunded")
		self.assertEqual(
			self.refund_charge(), {"status": "refunded", "refund_reference": "REFUND1", "reason": ""}
		)
		self.square("charge_refund_refused")
		refused = self.refund_charge()
		self.assertEqual((refused["status"], refused["reason"]), ("declined", "REFUND_ALREADY_PENDING"))
