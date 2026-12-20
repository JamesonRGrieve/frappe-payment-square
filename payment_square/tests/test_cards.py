# SPDX-License-Identifier: AGPL-3.0-or-later
"""Saved cards against the real test DB, with Square replaced by recorded exchanges (fixtures/card_*.json, validated
against Square's OpenAPI document): a card kept and the caller told, cards refused until the link ends, who may use
a link, and a saved card charged, declined, left unknown and forgotten."""

from datetime import timedelta
from typing import TYPE_CHECKING
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import now_datetime
from payment_square import api, cards, square_client
from payment_square.templates.pages import square_card as card_page
from payment_square.tests import helpers
from payment_square.tests.replay import Replay, unreachable

if TYPE_CHECKING:
	from payment_square.payment_square.doctype.square_settings.square_settings import SquareSettings

GATEWAY = "_Test Square Cards"
BACK = "https://shop.example/me"
CARD = "CUST1|ccof:CARD1"
SAVED: list[tuple[str, cards.SavedCard]] = []
FAILED: list[tuple[str, str]] = []


def record_saved(docname: str, card: cards.SavedCard) -> None:
	SAVED.append((docname, card))


def record_failed(docname: str, reason: str) -> None:
	FAILED.append((docname, reason))


class TestCards(FrappeTestCase):
	def setUp(self) -> None:
		frappe.set_user("Administrator")
		SAVED.clear()
		FAILED.clear()
		self.settings: SquareSettings = helpers.ensure_settings(
			GATEWAY,
			environment="Sandbox",
			application_id="sandbox-sq0idb-test",
			location_id="LTEST",
			access_token="EAAAtest",
		)
		self.replay: Replay = Replay()

	def tearDown(self) -> None:
		square_client.transport = square_client.requests.request
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def square(self, *fixtures: str) -> None:
		self.replay = Replay.of(*fixtures)
		square_client.transport = self.replay

	def start(self) -> tuple[str, str]:
		"""A new link's request and key."""
		url = self.settings.get_card_url(
			title="Monthly dues",
			description="Charged on the first of each month",
			currency="USD",
			payer_name="Robin Buyer",
			payer_email="buyer@example.com",
			reference_doctype="Payment Permission",
			reference_docname="permission-1",
			on_saved="payment_square.tests.test_cards.record_saved",
			on_failed="payment_square.tests.test_cards.record_failed",
			return_url=BACK,
		)
		self.assertEqual(urlsplit(url).path, "/square_card")
		query = parse_qs(urlsplit(url).query)
		return query["request"][0], query["key"][0]

	def charge(self) -> cards.CardCharge:
		return self.settings.charge_card(CARD, 42, "USD", "charge-1", "December dues")

	def test_a_guest_with_the_link_saves_a_card_once(self) -> None:
		request, key = self.start()
		self.square("card_saved")
		frappe.set_user("Guest")
		self.assertEqual(api.save_card(request, key, "cnon:save"), {"ok": True, "return_url": BACK})
		self.replay.assert_done()
		card = {
			"reference": CARD,
			"brand": "American Express",
			"last_four": "1111",
			"expires_on": "2028-02-29",
		}
		self.assertEqual(SAVED, [("permission-1", card)])
		self.assertFalse(api.save_card(request, key, "cnon:save")["ok"])
		self.assertEqual(len(SAVED), 1)

	def test_refused_cards_end_the_link_after_a_few(self) -> None:
		request, key = self.start()
		for _attempt in range(cards.MAX_ATTEMPTS - 1):
			self.square("card_save_refused")
			result = cards.save(request, key, "cnon:bad")
			self.assertEqual((result["ok"], "return_url" in result), (False, False))
		self.assertEqual(FAILED, [])
		self.square("card_save_refused")
		self.assertEqual(cards.save(request, key, "cnon:bad").get("return_url"), BACK)
		self.assertEqual(FAILED, [("permission-1", "No card was accepted.")])
		self.assertEqual(frappe.db.get_value("Integration Request", request, "status"), "Failed")

	def test_trouble_at_square_is_not_held_against_the_card(self) -> None:
		request, key = self.start()
		self.square("card_save_unauthorized")
		self.assertIn("try again later", str(cards.save(request, key, "cnon:save").get("error")))
		square_client.transport = unreachable
		self.assertFalse(cards.save(request, key, "cnon:save")["ok"])
		log = frappe.get_doc("Integration Request", request)
		self.assertEqual((log.status, cards.attempts(log)), (cards.QUEUED, 0))
		self.assertIn("unreachable", str(log.error))

	def test_only_a_fresh_link_with_its_key_works(self) -> None:
		request, key = self.start()
		for name, secret in ((request, "wrong"), (request, "é"), ("nothing", key)):
			with self.assertRaises(frappe.DoesNotExistError):
				cards.pending(name, secret)
		later = now_datetime() + timedelta(days=cards.LINK_DAYS, minutes=1)
		with mock.patch.object(cards, "now_datetime", return_value=later):
			with self.assertRaises(frappe.DoesNotExistError):
				cards.pending(request, key)

	def test_the_page_shows_what_the_card_is_for(self) -> None:
		request, key = self.start()
		frappe.set_user("Guest")
		context = helpers.page_context(self, card_page, request=request, key=key)
		self.assertTrue(context.waiting)
		self.assertEqual((context.title, context.payer_name), ("Monthly dues", "Robin Buyer"))
		self.assertEqual((context.key, context.return_url), (key, BACK))
		with self.assertRaises(frappe.DoesNotExistError):
			helpers.page_context(self, card_page, request=request)

	def test_a_saved_card_is_charged(self) -> None:
		self.square("card_charged")
		self.assertEqual(self.charge(), {"status": "paid", "payment_reference": "SP1", "reason": ""})
		self.replay.assert_done()

	def test_a_repeated_charge_is_the_same_request_to_square(self) -> None:
		def key(amount: int, reference: str) -> object:
			body = square_client.saved_card_payment_body("C", "K", amount, "USD", "L", reference)
			return body["idempotency_key"]

		self.assertEqual(key(42, "charge-1"), key(43, "charge-1"))
		self.assertNotEqual(key(42, "charge-1"), key(42, "charge-2"))

	def test_declined_and_unknown_are_told_apart(self) -> None:
		for fixture, status, reference, reason in (
			("card_charge_declined", "declined", "", "CARD_EXPIRED"),
			("card_charge_failed", "declined", "SP2", "FAILED"),
			("card_charge_unsettled", "unknown", "", "HTTP 500"),
		):
			with self.subTest(fixture):
				self.square(fixture)
				result = self.charge()
				self.assertEqual((result["status"], result["payment_reference"]), (status, reference))
				self.assertIn(reason, result["reason"])
		square_client.transport = unreachable
		self.assertEqual(self.charge()["status"], "unknown")

	def test_a_fault_of_ours_is_raised_not_called_a_decline(self) -> None:
		self.square("card_charge_unauthorized")
		with self.assertRaises(square_client.SquareError):
			self.charge()
		with self.assertRaises(square_client.SquareError):
			self.settings.charge_card("not-a-card", 42, "USD", "charge-1")
		with self.assertRaises(frappe.ValidationError):
			self.settings.charge_card(CARD, 42, "ZAR", "charge-1")

	def test_forgetting_a_card_disables_it(self) -> None:
		self.square("card_forgotten")
		self.settings.forget_card(CARD)
		self.replay.assert_done()

	def test_a_customer_without_an_email_is_sent_without_one(self) -> None:
		self.assertNotIn("email_address", square_client.customer_body("R", "Robin", "", "permission-1"))

	def test_a_card_without_an_expiry_keeps_none(self) -> None:
		self.assertEqual(cards.saved_card({"id": "K"}, "C")["expires_on"], "")
