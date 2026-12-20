# SPDX-License-Identifier: AGPL-3.0-or-later
"""Checkout against the real ERPNext test DB, with Square replaced by recorded exchanges (fixtures/,
validated against Square's OpenAPI document): a card alone, a Square gift card alone, a gift card with a
card for the rest, a gift card that needs a card, a declined card after a gift card authorisation, how each
is booked (the gift card part to the gift card liability, never as money received), the webhook's guard,
and refunding a split payment part by part; requests that can't be paid, failed authorisations, a cancel that
doesn't reach Square, the order hook, Square's signed webhook, a guest settled where the reference's hook leaves
the request unpaid, and the checkout page."""

import json
from typing import TYPE_CHECKING, cast
from unittest import mock

import frappe

# ERPNext v16 builds its test data (_Test Company 1, _Test Bank USD - _TC1, …) when this module is imported;
# at prod's erpnext v16.62.0 nothing else builds it for this app's tests.
from erpnext.tests.utils import ERPNextTestSuite
from frappe.utils import fmt_money
from payment_square import api, checkout, square_client
from payment_square.templates.pages import square_checkout as checkout_page
from payment_square.tests import helpers
from payment_square.tests.replay import Replay, Response, load

if TYPE_CHECKING:
	from collections.abc import Callable

	from erpnext.accounts.doctype.payment_request.payment_request import PaymentRequest
	from payment_square.payment_square.doctype.square_settings.square_settings import SquareSettings

GATEWAY = "_Test Square Checkout"
COMPANY = "_Test Company 1"
BANK = "_Test Bank USD - _TC1"
LIABILITY = "_Test Square Gift Cards - _TC1"
GIFT_MODE = "_Test Square Gift Card"
EMAIL = "buyer@example.com"
WEBHOOK_KEY = "test-signature-key"


def no_order(gateway: object, payment_request: PaymentRequest) -> str | None:
	return None


def an_order(gateway: object, payment_request: PaymentRequest) -> str | None:
	return "SQ-ORD-9"


def ensure_liability_account() -> None:
	if frappe.db.exists("Account", LIABILITY):
		return
	parent = frappe.db.get_value(
		"Account",
		{"company": COMPANY, "root_type": "Liability", "is_group": 1, "account_name": "Current Liabilities"},
	) or frappe.db.get_value("Account", {"company": COMPANY, "root_type": "Liability", "is_group": 1})
	frappe.get_doc(
		{
			"doctype": "Account",
			"account_name": "_Test Square Gift Cards",
			"company": COMPANY,
			"parent_account": parent,
			"root_type": "Liability",
			"account_currency": "USD",
		}
	).insert(ignore_permissions=True)


class TestCheckout(ERPNextTestSuite):
	def setUp(self) -> None:
		frappe.set_user("Administrator")
		ensure_liability_account()
		if not frappe.db.exists("Mode of Payment", GIFT_MODE):
			frappe.get_doc(
				{"doctype": "Mode of Payment", "mode_of_payment": GIFT_MODE, "type": "General"}
			).insert()
		if not frappe.db.exists("Square Settings", GATEWAY):
			frappe.get_doc(
				{
					"doctype": "Square Settings",
					"gateway_name": GATEWAY,
					"environment": "Sandbox",
					"application_id": "sandbox-sq0idb-test",
					"location_id": "LTEST",
					"access_token": "EAAAtest",
					"accept_gift_cards": 1,
					"gift_card_liability_account": LIABILITY,
					"gift_card_mode_of_payment": GIFT_MODE,
				}
			).insert()
		gateway = "Square-" + GATEWAY
		self.account = frappe.db.get_value("Payment Gateway Account", {"payment_gateway": gateway})
		if not self.account:
			self.account = (
				frappe.get_doc(
					{
						"doctype": "Payment Gateway Account",
						"payment_gateway": gateway,
						"company": COMPANY,
						"payment_account": BANK,
						"currency": "USD",
					}
				)
				.insert()
				.name
			)
		self.request: PaymentRequest = self.payment_request()
		self.request_name: str = cast("str", self.request.name)
		self.replay: Replay = Replay()
		self.order_hook: Callable[[SquareSettings, PaymentRequest], str | None] = checkout.square_order_id

	def tearDown(self) -> None:
		square_client.transport = square_client.requests.request
		checkout.square_order_id = self.order_hook
		frappe.db.rollback()

	def payment_request(self) -> PaymentRequest:
		from erpnext.accounts.doctype.payment_request.payment_request import make_payment_request
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		order = make_sales_order(
			company=COMPANY,
			warehouse="Stores - _TC1",
			customer="_Test Customer",
			currency="USD",
			item_code="_Test Item",
			qty=1,
			rate=30,
		)
		request: PaymentRequest = make_payment_request(
			dt="Sales Order",
			dn=order.name,
			payment_gateway_account=self.account,
			recipient_id=EMAIL,
			submit_doc=1,
			return_doc=1,
			mute_email=1,
		)
		self.assertEqual((request.grand_total, request.currency), (30, "USD"))
		return request

	def square(self, *fixtures: str) -> Replay:
		self.replay = Replay.of(*fixtures)
		square_client.transport = self.replay
		return self.replay

	def entries(self) -> list[tuple[str | float, ...]]:
		"""(paid_to, mode of payment, amount) of each Payment Entry made for the request."""
		names = frappe.get_all(
			"Payment Entry Reference",
			filters={"payment_request": self.request_name, "docstatus": 1},
			pluck="parent",
		)
		return sorted(
			tuple(
				cast(
					"tuple[str | float, ...]",
					frappe.db.get_value(
						"Payment Entry", cast("str", name), ["paid_to", "mode_of_payment", "paid_amount"]
					),
				)
			)
			for name in set(names)
		)

	def status(self) -> str:
		return cast("str", frappe.db.get_value("Payment Request", self.request_name, "status"))

	def test_a_card_pays_the_whole_request(self) -> None:
		self.square("card_only")
		result = api.make_payment(self.request_name, source_id="cnon:card")
		self.replay.assert_done()
		self.assertIn("payment-success", cast("str", result["redirect_to"]))
		self.assertEqual(self.status(), "Paid")
		self.assertEqual([(paid_to, amount) for paid_to, _m, amount in self.entries()], [(BANK, 30)])

	def test_a_gift_card_alone_is_booked_to_the_liability(self) -> None:
		self.square("gift_card_whole")
		api.make_payment(self.request_name, gift_card_source_id="gftc:whole")
		self.replay.assert_done()
		self.assertEqual(self.status(), "Paid")
		self.assertEqual(self.entries(), [(LIABILITY, GIFT_MODE, 30)])

	def test_a_split_books_each_part_and_refunds_each_part(self) -> None:
		self.square("split")
		api.make_payment(self.request_name, source_id="cnon:rest", gift_card_source_id="gftc:part")
		self.replay.assert_done()
		self.assertEqual(self.status(), "Paid")
		entries = {paid_to: amount for paid_to, _m, amount in self.entries()}
		self.assertEqual(entries, {LIABILITY: 10, BANK: 20})
		log = frappe.get_all(
			"Integration Request",
			filters={"reference_docname": self.request_name, "status": "Completed"},
			pluck="output",
		)
		self.assertEqual(json.loads(cast("str", log[0]))["payment_ids"], ["GP2", "CP2"])
		self.square("refund_split")
		result = api.refund(self.request_name, reason="Returned")
		self.replay.assert_done()
		self.assertEqual(
			[r["id"] for r in cast("list[dict[str, object]]", result["refunds"])], ["RF-G", "RF-C"]
		)

	def test_with_a_square_order_both_payments_are_paid_onto_it(self) -> None:
		# The square_payment_order hook (frappe-square-sync) returned the webshop order's Square id.
		checkout.square_order_id = lambda settings, request: "SQ-ORD-1"
		self.square("split_with_order")
		api.make_payment(self.request_name, source_id="cnon:rest", gift_card_source_id="gftc:part")
		self.replay.assert_done()
		self.assertEqual(self.status(), "Paid")

	def test_a_gift_card_short_of_the_total_asks_for_a_card_and_takes_nothing(self) -> None:
		self.square("needs_card")
		result = api.make_payment(self.request_name, gift_card_source_id="gftc:part")
		self.replay.assert_done()
		self.assertTrue(result["needs_card"])
		self.assertIn("20", cast("str", result["remaining"]))
		self.assertEqual(self.status(), "Requested")
		self.assertEqual(self.entries(), [])

	def test_a_declined_card_cancels_the_gift_card_authorisation(self) -> None:
		self.square("card_declined")
		result = api.make_payment(
			self.request_name, source_id="cnon:declined", gift_card_source_id="gftc:part"
		)
		self.replay.assert_done()
		self.assertEqual(result["redirect_to"], api.FAILED_PAGE)
		self.assertEqual(self.entries(), [])

	def test_gift_cards_must_be_switched_on(self) -> None:
		frappe.db.set_value("Square Settings", GATEWAY, "accept_gift_cards", 0)
		with self.assertRaises(frappe.ValidationError):
			api.make_payment(self.request_name, gift_card_source_id="gftc:whole")

	def test_the_webhook_settles_only_a_whole_card_payment(self) -> None:
		whole: square_client.Payment = {
			"amount_money": {"amount": 3000, "currency": "USD"},
			"card_details": {"card": {"card_brand": "VISA"}},
		}
		self.assertTrue(api.is_whole_card_payment(whole, self.request))
		gift: square_client.Payment = {**whole, "card_details": {"card": {"card_brand": "SQUARE_GIFT_CARD"}}}
		self.assertFalse(api.is_whole_card_payment(gift, self.request))
		part: square_client.Payment = {**whole, "amount_money": {"amount": 2000, "currency": "USD"}}
		self.assertFalse(api.is_whole_card_payment(part, self.request))

	def test_an_unknown_request_is_not_found(self) -> None:
		with self.assertRaises(frappe.DoesNotExistError):
			api.make_payment("ACC-PRQ-NO-SUCH", source_id="cnon:card")

	def test_a_request_for_another_gateway_is_refused(self) -> None:
		frappe.db.set_value("Payment Request", self.request_name, "payment_gateway", "Stripe-Other")
		with self.assertRaises(frappe.ValidationError):
			api.make_payment(self.request_name, source_id="cnon:card")

	def test_a_paid_request_is_not_paid_twice(self) -> None:
		self.square("card_only")
		api.make_payment(self.request_name, source_id="cnon:card")
		with self.assertRaises(frappe.ValidationError):
			api.make_payment(self.request_name, source_id="cnon:card")

	def test_a_payment_needs_a_card_or_a_gift_card(self) -> None:
		with self.assertRaises(frappe.ValidationError):
			api.make_payment(self.request_name)

	def test_a_guest_is_settled_when_the_hook_leaves_the_request_unpaid(self) -> None:
		# ERPNext's own Payment Request may have no on_payment_authorized hook; the payment is then recorded
		# here, as Administrator, since a guest paying an emailed link may not create a Payment Entry.
		request: PaymentRequest = frappe.get_doc("Payment Request", self.request_name)
		frappe.set_user("Guest")
		with mock.patch.object(request, "run_method", return_value=None):
			self.assertIsNone(api.settle(request))
		self.assertEqual(frappe.session.user, "Guest")
		frappe.set_user("Administrator")
		self.assertEqual(self.status(), "Paid")
		self.assertEqual([(paid_to, amount) for paid_to, _m, amount in self.entries()], [(BANK, 30)])

	def test_refunding_an_unpaid_request_is_refused(self) -> None:
		self.square()
		with self.assertRaises(frappe.ValidationError):
			api.refund(self.request_name)

	def test_a_failed_gift_card_takes_nothing(self) -> None:
		self.square("gift_card_failed")
		result = api.make_payment(self.request_name, gift_card_source_id="gftc:failed")
		self.replay.assert_done()
		self.assertEqual(result["redirect_to"], api.FAILED_PAGE)
		self.assertEqual(self.entries(), [])

	def test_a_failed_card_cancels_the_gift_card_authorisation(self) -> None:
		self.square("card_failed")
		result = api.make_payment(self.request_name, source_id="cnon:failed", gift_card_source_id="gftc:part")
		self.replay.assert_done()
		self.assertEqual(result["redirect_to"], api.FAILED_PAGE)
		self.assertEqual(self.entries(), [])

	def test_a_cancel_that_does_not_reach_square_is_logged(self) -> None:
		# The needs_card exchanges, with the network down when the gift card authorisation is cancelled.
		exchanges = cast("list[square_client.Json]", load("needs_card")["exchanges"])
		replay = Replay(*(e for e in exchanges if not cast("str", e["path"]).endswith("/cancel")))

		def transport(
			method: str,
			url: str,
			*,
			json: square_client.Json | None = None,
			headers: dict[str, str] | None = None,
			timeout: float | None = None,
		) -> Response:
			if url.endswith("/cancel"):
				raise ConnectionError("network unreachable")
			return replay(method, url, json=json, headers=headers, timeout=timeout)

		square_client.transport = transport
		result = api.make_payment(self.request_name, gift_card_source_id="gftc:part")
		replay.assert_done()
		self.assertTrue(result["needs_card"])
		self.assertTrue(frappe.db.exists("Error Log", {"method": "Square authorisation GP3 not cancelled"}))

	def test_the_first_order_hook_with_an_order_names_it(self) -> None:
		hooks = [f"{__name__}.no_order", f"{__name__}.an_order"]
		with mock.patch.object(frappe, "get_hooks", return_value=hooks):
			settings = cast("SquareSettings", frappe._dict(gateway_name=GATEWAY))
			self.assertEqual(self.order_hook(settings, self.request), "SQ-ORD-9")

	def webhook(self, event: square_client.WebhookEvent, signed: bool = True) -> dict[str, bool]:
		settings: SquareSettings = cast("SquareSettings", frappe.get_doc("Square Settings", GATEWAY))
		settings.webhook_signature_key = WEBHOOK_KEY
		settings.save()
		helpers.webhook_request(self, event, GATEWAY, WEBHOOK_KEY if signed else None)
		return api.webhook(GATEWAY)

	def last_webhook(self) -> tuple[object, object]:
		return cast(
			"tuple[object, object]",
			frappe.db.get_value("Square Settings", GATEWAY, ["last_webhook_received", "last_webhook_type"]),
		)

	def completed(self, brand: str = "VISA", amount: int = 3000) -> square_client.WebhookEvent:
		payment: square_client.Payment = {
			"id": "CPW",
			"status": "COMPLETED",
			"reference_id": self.request_name,
			"amount_money": {"amount": amount, "currency": "USD"},
			"card_details": {"card": {"card_brand": brand}},
		}
		return {"type": "payment.updated", "data": {"object": {"payment": payment}}}

	def test_the_webhook_refuses_a_bad_signature(self) -> None:
		frappe.db.set_value(
			"Square Settings", GATEWAY, {"last_webhook_received": None, "last_webhook_type": None}
		)
		with self.assertRaises(frappe.PermissionError):
			self.webhook(self.completed(), signed=False)
		self.assertEqual(self.status(), "Requested")
		self.assertEqual(self.last_webhook(), (None, None))

	def test_the_webhook_settles_a_whole_card_payment_once(self) -> None:
		self.assertEqual(self.webhook(self.completed()), {"ok": True})
		self.assertEqual(self.status(), "Paid")
		self.assertEqual(self.webhook(self.completed()), {"ok": True})
		self.assertEqual([(paid_to, amount) for paid_to, _m, amount in self.entries()], [(BANK, 30)])

	def test_the_webhook_leaves_a_gift_card_payment_for_an_accountant(self) -> None:
		self.webhook(self.completed(brand="SQUARE_GIFT_CARD"))
		self.assertEqual(self.status(), "Requested")
		title = f"Square payment CPW for {self.request_name} needs settling by hand"
		self.assertTrue(frappe.db.exists("Error Log", {"method": title}))

	def test_the_webhook_ignores_other_events(self) -> None:
		self.assertEqual(self.webhook({"type": "payment.created", "data": {}}), {"ok": True})
		self.assertEqual(self.status(), "Requested")
		received, kind = self.last_webhook()
		self.assertEqual(kind, "payment.created")
		self.assertIsNotNone(received)
		self.assertEqual(self.webhook({"data": {}}), {"ok": True})
		self.assertEqual(self.last_webhook()[1], "")

	def test_the_checkout_page_shows_the_requests_own_amount(self) -> None:
		context = helpers.page_context(
			self,
			checkout_page,
			reference_doctype="Payment Request",
			reference_docname=self.request_name,
			amount="0.01",
		)
		self.assertEqual(context.payment_request, self.request_name)
		self.assertEqual(context.title, COMPANY)
		self.assertEqual(context.amount, fmt_money(30, currency="USD"))
		self.assertEqual(context.location_id, "LTEST")
		self.assertEqual(context.sdk_url, square_client.WEB_SDK_URLS["Sandbox"])
		self.assertTrue(context.accept_gift_cards)

	def test_an_incomplete_payment_link_goes_to_a_message(self) -> None:
		with self.assertRaises(frappe.Redirect):
			helpers.page_context(self, checkout_page, reference_docname=self.request_name)
		self.assertTrue(frappe.local.flags.redirect_location.startswith("/message?id="))
