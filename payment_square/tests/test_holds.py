# SPDX-License-Identifier: AGPL-3.0-or-later
"""Auction holds (frappe-auction's Authorize at Bid contract) against the real test DB, with Square replaced by
recorded exchanges (fixtures/hold_*.json, validated against Square's OpenAPI document): a hold authorised or
declined and the caller told either way, only the payer may authorise it, and a hold completed for less than,
or all of, what was authorised, or cancelled; a hold left PENDING, the hold page and its endpoint."""

from typing import TYPE_CHECKING, cast
from unittest import mock

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import fmt_money
from payment_square import api, holds, square_client
from payment_square.templates.pages import square_hold as hold_page
from payment_square.tests import helpers
from payment_square.tests.replay import Replay

if TYPE_CHECKING:
	from payment_square.payment_square.doctype.square_settings.square_settings import SquareSettings

GATEWAY = "_Test Square Holds"
PAYER = "buyer@example.com"
CALLS: list[tuple[str, str, str]] = []


def record_authorized(docname: str, reference: str) -> None:
	CALLS.append(("authorized", docname, reference))


def record_failed(docname: str, reason: str) -> None:
	CALLS.append(("failed", docname, reason))


class TestHolds(FrappeTestCase):
	def setUp(self) -> None:
		frappe.set_user("Administrator")
		CALLS.clear()
		if not frappe.db.exists("User", PAYER):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": PAYER,
					"first_name": "Hold",
					"send_welcome_email": 0,
					"user_type": "Website User",
				}
			).insert(ignore_permissions=True)
		if not frappe.db.exists("Square Settings", GATEWAY):
			frappe.get_doc(
				{
					"doctype": "Square Settings",
					"gateway_name": GATEWAY,
					"environment": "Sandbox",
					"application_id": "sandbox-sq0idb-test",
					"location_id": "LTEST",
					"access_token": "EAAAtest",
				}
			).insert()
		self.settings: SquareSettings = cast("SquareSettings", frappe.get_doc("Square Settings", GATEWAY))
		self.replay: Replay = Replay()

	def tearDown(self) -> None:
		square_client.transport = square_client.requests.request
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def square(self, *fixtures: str) -> Replay:
		self.replay = Replay.of(*fixtures)
		square_client.transport = self.replay
		return self.replay

	def start(self) -> str:
		url = self.settings.get_hold_url(
			amount=50.0,
			currency="USD",
			title="Booster box",
			description="Held for your bid on Booster box",
			payer_email=PAYER,
			reference_doctype="Auction Bid",
			reference_docname="bid-1",
			on_authorized="payment_square.tests.test_holds.record_authorized",
			on_failed="payment_square.tests.test_holds.record_failed",
			return_url="https://shop.example/auctions/booster-box",
		)
		self.assertIn("/square_hold?request=", url)
		return url.split("request=", 1)[1]

	def test_an_approved_hold_tells_the_caller_its_payment(self) -> None:
		request = self.start()
		self.square("hold_approved")
		result = holds.authorize(request, "cnon:hold", PAYER)
		self.replay.assert_done()
		self.assertEqual(result, {"ok": True, "return_url": "https://shop.example/auctions/booster-box"})
		self.assertEqual(CALLS, [("authorized", "bid-1", "HP1")])
		self.assertEqual(frappe.db.get_value("Integration Request", request, "status"), "Authorized")
		self.assertFalse(holds.authorize(request, "cnon:hold", PAYER)["ok"])

	def test_a_declined_hold_tells_the_caller_it_failed(self) -> None:
		request = self.start()
		self.square("hold_declined")
		result = holds.authorize(request, "cnon:declined", PAYER)
		self.replay.assert_done()
		self.assertFalse(result["ok"])
		self.assertEqual([call[:2] for call in CALLS], [("failed", "bid-1")])
		self.assertEqual(frappe.db.get_value("Integration Request", request, "status"), "Failed")

	def test_an_answer_without_a_payment_fails_the_hold(self) -> None:
		request = self.start()
		with mock.patch.object(square_client, "create_payment", return_value={}):
			result = holds.authorize(request, "cnon:hold", PAYER)
		self.assertFalse(result["ok"])
		self.assertEqual([call[:2] for call in CALLS], [("failed", "bid-1")])
		self.assertEqual(frappe.db.get_value("Integration Request", request, "status"), "Failed")

	def test_only_the_payer_may_authorise(self) -> None:
		request = self.start()
		with self.assertRaises(frappe.PermissionError):
			holds.authorize(request, "cnon:hold", "someone.else@example.com")

	def test_capturing_less_than_held_lowers_the_payment_first(self) -> None:
		self.square("hold_capture_less")
		self.assertEqual(self.settings.capture_hold("HP1", 41.0, "USD"), "HP1")
		self.replay.assert_done()

	def test_capturing_all_of_it_completes_as_held(self) -> None:
		self.square("hold_capture_full")
		self.assertEqual(self.settings.capture_hold("HP1", 50.0, "USD"), "HP1")
		self.replay.assert_done()

	def test_capturing_more_than_held_is_refused(self) -> None:
		self.square("hold_capture_full")
		with self.assertRaises(square_client.SquareError):
			self.settings.capture_hold("HP1", 60.0, "USD")

	def test_release_cancels(self) -> None:
		self.square("hold_release")
		self.settings.release_hold("HP1")
		self.replay.assert_done()

	def test_a_pending_hold_is_cancelled_and_fails(self) -> None:
		request = self.start()
		self.square("hold_pending")
		result = holds.authorize(request, "cnon:pending", PAYER)
		self.replay.assert_done()
		self.assertFalse(result["ok"])
		self.assertEqual([call[:2] for call in CALLS], [("failed", "bid-1")])
		self.assertEqual(frappe.db.get_value("Integration Request", request, "status"), "Failed")

	def test_the_payer_authorises_through_the_hold_endpoint(self) -> None:
		request = self.start()
		self.square("hold_approved")
		frappe.set_user(PAYER)
		self.assertTrue(api.authorize_hold(request, "cnon:hold")["ok"])
		self.replay.assert_done()

	def test_another_services_request_is_not_a_hold(self) -> None:
		other = frappe.get_doc(
			{
				"doctype": "Integration Request",
				"integration_request_service": "Elsewhere",
				"status": "Queued",
				"data": frappe.as_json({"payer_email": PAYER}),
			}
		).insert(ignore_permissions=True)
		with self.assertRaises(frappe.DoesNotExistError):
			holds.pending(cast("str", other.name), PAYER)

	def test_the_hold_page_sends_a_guest_to_log_in(self) -> None:
		request = self.start()
		frappe.set_user("Guest")
		with self.assertRaises(frappe.Redirect):
			helpers.page_context(self, hold_page, request=request)
		self.assertEqual(
			frappe.local.flags.redirect_location, f"/login?redirect-to=/square_hold?request={request}"
		)

	def test_the_hold_page_shows_the_holds_own_amount(self) -> None:
		request = self.start()
		frappe.set_user(PAYER)
		context = helpers.page_context(self, hold_page, request=request, amount="0.01")
		self.assertEqual(context.request, request)
		self.assertTrue(context.waiting)
		self.assertEqual(context.title, "Booster box")
		self.assertEqual(context.amount, fmt_money(50, currency="USD"))
		self.assertEqual(context.return_url, "https://shop.example/auctions/booster-box")
		self.assertEqual(context.sdk_url, square_client.WEB_SDK_URLS["Sandbox"])

	def test_the_hold_contract_is_complete(self) -> None:
		self.assertEqual(self.settings.max_hold_days, square_client.HOLD_DAYS)
		for method in ("get_hold_url", "release_hold", "capture_hold"):
			self.assertTrue(callable(getattr(self.settings, method)))
