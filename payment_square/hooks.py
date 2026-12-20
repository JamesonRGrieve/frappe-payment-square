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
# bench reads the assignment as text and needs `required_apps = [`, so the type is declared on its own line.
required_apps: list[str]
required_apps = ["frappe", "payments", "erpnext"]

# Saving a doctype in developer mode writes its fields' types into the controller (TYPE_CHECKING block).
export_python_type_annotations = True
