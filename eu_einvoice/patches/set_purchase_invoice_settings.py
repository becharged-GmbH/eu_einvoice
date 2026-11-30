import frappe


def execute():
	"""Set the default Purchase Invoice options in 'E Invoice Settings'."""
	frappe.db.set_single_value(
		"E Invoice Settings",
		{
			"validate_purchase_invoice_on_save": 1,
			"validate_purchase_invoice_on_submit": 1,
			"purchase_invoice_error_action_on_save": "",
			"purchase_invoice_error_action_on_submit": "",
		},
	)
