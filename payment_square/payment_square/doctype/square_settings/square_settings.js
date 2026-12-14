// SPDX-License-Identifier: AGPL-3.0-or-later
// The webhook URL is built on the server (a virtual field); these buttons copy it and run Square's connection test.
/** @typedef {FrappeDoc & { readonly webhook_url: string }} SquareSettingsDoc */
frappe.ui.form.on(
	"Square Settings",
	/** @type {Record<string, FrappeFormEvent<SquareSettingsDoc>>} */ ({
		refresh(frm) {
			if (frm.is_new()) return;
			frm.add_custom_button(__("Copy Webhook URL"), () => frappe.utils.copy_to_clipboard(frm.doc.webhook_url));
			frm.add_custom_button(__("Test Connection"), () =>
				frm.call({ method: "test_connection", doc: frm.doc, freeze: true }).then(() => frm.reload_doc())
			);
		},
	})
);
