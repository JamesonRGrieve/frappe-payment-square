# SPDX-License-Identifier: AGPL-3.0-or-later
"""What the tests share beyond the Square replay: a Square Settings to test with, a page's context for a given
query, and a webhook call as Square would send it."""

import base64
import hashlib
import hmac
import json
from types import ModuleType
from typing import TYPE_CHECKING, cast
from unittest import TestCase

from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

import frappe

if TYPE_CHECKING:
	from payment_square import square_client
	from payment_square.payment_square.doctype.square_settings.square_settings import SquareSettings

SIGNATURE_HEADER = "x-square-hmacsha256-signature"


def ensure_settings(name: str, **fields: str) -> SquareSettings:
	"""Square Settings ``name`` (made with ``fields`` the first time)."""
	if not frappe.db.exists("Square Settings", name):
		frappe.get_doc({"doctype": "Square Settings", "gateway_name": name, **fields}).insert()
	return frappe.get_doc("Square Settings", name)


def page_context(test: TestCase, page: ModuleType, **form: str) -> frappe._dict[str, object]:
	"""``page.get_context`` for a request with query ``form``; the request's form, response and flags are put
	back afterwards."""
	saved = frappe.local.form_dict, frappe.local.response, frappe.local.flags.redirect_location
	frappe.local.form_dict = frappe._dict(form)
	frappe.local.response = frappe._dict()
	frappe.local.flags.redirect_location = None

	def restore() -> None:
		frappe.local.form_dict, frappe.local.response, frappe.local.flags.redirect_location = saved

	test.addCleanup(restore)
	context: frappe._dict[str, object] = frappe._dict()
	page.get_context(context)
	return context


def signature(key: str, url: str, raw: str) -> str:
	"""Square's webhook signature: base64(HMAC-SHA256(key, notification URL + raw body))."""
	return base64.b64encode(hmac.new(key.encode(), (url + raw).encode(), hashlib.sha256).digest()).decode()


def webhook_request(
	test: TestCase, event: square_client.WebhookEvent, gateway: str, key: str | None = None
) -> None:
	"""Makes the current request Square's POST of ``event`` to ``gateway``, signed with ``key`` over the webhook
	URL its Square Settings build under this very request (as Square signs the URL it was given), or with a
	signature that matches nothing when ``key`` is None; the request is put back afterwards."""
	raw = json.dumps(event)

	def install(headers: dict[str, str]) -> None:
		frappe.local.request = Request(
			EnvironBuilder(
				method="POST", data=raw, headers=list({"Content-Type": "application/json", **headers}.items())
			).get_environ()
		)

	saved = getattr(frappe.local, "request", None)
	test.addCleanup(setattr, frappe.local, "request", saved)
	install({})
	settings: SquareSettings = cast("SquareSettings", frappe.get_doc("Square Settings", gateway))
	url = settings.webhook_url
	install({SIGNATURE_HEADER: signature(key, url, raw) if key else "not-a-signature"})
