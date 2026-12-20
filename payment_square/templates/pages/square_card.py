# SPDX-License-Identifier: AGPL-3.0-or-later
"""Square card page (``?request=<Integration Request>&key=<secret>``, from ``SquareSettings.get_card_url``): the
customer saves a card, which is not charged now."""

import frappe
from frappe import _
from payment_square import cards, square_client

no_cache = 1


def get_context(context: frappe._dict[str, object]) -> None:
	"""Fill the page ``context``."""
	context.no_cache = 1
	key = str(frappe.form_dict.get("key") or "")
	log, data, settings = cards.pending(str(frappe.form_dict.get("request") or ""), key)
	context.title = data["title"] or _("Save your card")
	context.request = log.name
	context.key = key
	context.waiting = log.status == cards.QUEUED
	context.description = data["description"]
	context.payer_name = data["payer_name"]
	context.return_url = data["return_url"]
	context.application_id = settings.application_id
	context.location_id = settings.location_id
	context.sdk_url = square_client.WEB_SDK_URLS[settings.environment]
