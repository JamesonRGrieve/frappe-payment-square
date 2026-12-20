# SPDX-License-Identifier: AGPL-3.0-or-later
from . import __version__ as _version

app_name = "payment_square"
app_title = "Payment Square"
app_publisher = "Zephyrex Technologies Limited"
app_description = "Square payment gateway for Frappe/ERPNext Payment Requests and the webshop"
app_email = "info@zephyrex.ca"
app_license = "AGPL-3.0-or-later"
app_version: str = _version

# payments: Payment Gateway doctype and the payment-success/-failed pages; erpnext: Payment Request.
# The type is declared apart from the list: bench reads the list as text and can't past an annotation.
required_apps: list[str]
required_apps = ["frappe", "payments", "erpnext"]

# Saving a doctype in developer mode writes its fields' types into the controller (TYPE_CHECKING block).
export_python_type_annotations = True

# Cards at the till: an amount beside a terminal's mode of payment is sent to the terminal (payment_square.till).
doctype_js: dict[str, str] = {
	"Sales Invoice": "public/js/till.js",
	"POS Invoice": "public/js/till.js",
}
page_js: dict[str, list[str]] = {"point-of-sale": ["public/js/till.js", "public/js/pos_till.js"]}
doc_events: dict[str, dict[str, str]] = {
	"Sales Invoice": {
		"before_submit": "payment_square.till.check_invoice",
		"on_trash": "payment_square.till.check_deletion",
	},
	"POS Invoice": {
		"before_submit": "payment_square.till.check_invoice",
		"on_trash": "payment_square.till.check_deletion",
	},
}
