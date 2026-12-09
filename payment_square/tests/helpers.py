# SPDX-License-Identifier: AGPL-3.0-or-later
"""What the tests share beyond the Square replay: a Square Settings to test with, a page's context for a given
query, and a webhook call as Square would send it."""

import base64
import hashlib
import hmac
import json

import frappe
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

SIGNATURE_HEADER = "x-square-hmacsha256-signature"


def ensure_settings(name, **fields):
	"""Square Settings ``name`` (made with ``fields`` the first time)."""
	if not frappe.db.exists("Square Settings", name):
		frappe.get_doc({"doctype": "Square Settings", "gateway_name": name, **fields}).insert()
	return frappe.get_doc("Square Settings", name)


def page_context(test, page, **form):
	"""``page.get_context`` for a request with query ``form``; the request's form, response and flags are put
	back afterwards."""
	saved = frappe.local.form_dict, frappe.local.response, frappe.local.flags.redirect_location
	frappe.local.form_dict = frappe._dict(form)
	frappe.local.response = frappe._dict()
	frappe.local.flags.redirect_location = None

	def restore():
		frappe.local.form_dict, frappe.local.response, frappe.local.flags.redirect_location = saved

	test.addCleanup(restore)
	context = frappe._dict()
	page.get_context(context)
	return context


def signature(key, url, raw):
	"""Square's webhook signature: base64(HMAC-SHA256(key, notification URL + raw body))."""
	return base64.b64encode(hmac.new(key.encode(), (url + raw).encode(), hashlib.sha256).digest()).decode()


def webhook_request(test, event, signed_with=None):
	"""Makes the current request Square's POST of ``event``, signed with ``signed_with`` (key, URL), or with a
	signature that matches nothing when that is None; the request is put back afterwards."""
	raw = json.dumps(event)
	header = signature(*signed_with, raw) if signed_with else "not-a-signature"
	request = Request(
		EnvironBuilder(
			method="POST", data=raw, headers={SIGNATURE_HEADER: header, "Content-Type": "application/json"}
		).get_environ()
	)
	saved = getattr(frappe.local, "request", None)
	frappe.local.request = request
	test.addCleanup(setattr, frappe.local, "request", saved)
