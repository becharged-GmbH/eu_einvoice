from __future__ import annotations

from typing import TYPE_CHECKING

import frappe
from drafthorse.models.accounting import ApplicableTradeTax, AppliedTradeTax
from drafthorse.models.document import Document, IncludedNote
from drafthorse.models.party import TaxRegistration
from drafthorse.models.trade import LogisticsServiceCharge
from drafthorse.models.tradelines import LineItem
from frappe import _
from frappe.core.utils import html2text
from frappe.utils.data import flt, getdate, to_markdown

from eu_einvoice.european_e_invoice.custom.sales_invoice import (
	EInvoiceGenerator,
	duty_tax_fee_category_codes,
	get_item_rate,
	payment_means_codes,
	uom_codes,
	validate_vat_id,
	vat_exemption_reason_codes,
)
from eu_einvoice.utils import EInvoiceProfile, get_drafthorse_schema

if TYPE_CHECKING:
	from erpnext.accounts.doctype.purchase_invoice.purchase_invoice import PurchaseInvoice
	from erpnext.accounts.doctype.purchase_invoice_item.purchase_invoice_item import PurchaseInvoiceItem
	from erpnext.buying.doctype.supplier.supplier import Supplier
	from erpnext.setup.doctype.company.company import Company
	from frappe.contacts.doctype.address.address import Address
	from frappe.contacts.doctype.contact.contact import Contact


def get_einvoice(invoice: str | PurchaseInvoice) -> bytes:
	"""Return the e-invoice XML of a self-billed Purchase Invoice."""
	if isinstance(invoice, str):
		invoice = frappe.get_doc("Purchase Invoice", invoice)

	invoice.check_permission("read")
	if invoice.is_return:
		# Self-billed credit notes (code 261) are not supported.
		frappe.throw(_("E-invoices are not supported for Purchase Invoice returns."))

	invoice.run_method("before_einvoice_generation")

	profile = EInvoiceProfile(invoice.einvoice_profile)
	generator = PurchaseInvoiceEInvoiceGenerator(
		profile=profile,
		invoice=invoice,
		company=frappe.get_doc("Company", invoice.company),
		supplier=frappe.get_doc("Supplier", invoice.supplier),
		seller_address=_get_doc_or_none("Address", invoice.supplier_address),
		buyer_address=_get_doc_or_none("Address", invoice.billing_address),
		seller_contact=_get_doc_or_none("Contact", invoice.contact_person),
	)
	generator.create_einvoice()
	doc = generator.get_einvoice()

	invoice.run_method("after_einvoice_generation", doc)

	return doc.serialize(schema=get_drafthorse_schema(profile))


class PurchaseInvoiceEInvoiceGenerator(EInvoiceGenerator):
	"""Self-billing: the company issues the invoice, so the supplier is the seller."""

	def __init__(
		self,
		profile: EInvoiceProfile,
		invoice: PurchaseInvoice,
		company: Company,
		supplier: Supplier,
		seller_address: Address | None = None,
		buyer_address: Address | None = None,
		seller_contact: Contact | None = None,
	):
		super().__init__(
			profile=profile,
			invoice=invoice,
			company=company,
			customer=None,
			seller_address=seller_address,
			buyer_address=buyer_address,
			seller_contact=seller_contact,
		)
		self.supplier = supplier

	def create_einvoice(self):
		"""Same steps as for a Sales Invoice, without the fields a Purchase Invoice does not have."""
		self.doc = Document()

		self._set_context()
		self._set_header()
		self._set_seller()
		self._set_buyer()

		for item in self.invoice.items:
			self._add_line_item(item)

		tax_added = self._add_taxes_and_charges()
		if not tax_added:
			self._add_empty_tax()

		self.doc.trade.settlement.currency_code = self.invoice.currency
		self._add_payment_means()

		if self.invoice.from_date:
			self.doc.trade.settlement.period.start = getdate(self.invoice.from_date)

		if self.invoice.to_date:
			self.doc.trade.settlement.period.end = getdate(self.invoice.to_date)

		self._add_delivery_date()
		self._add_payment_terms()
		self._set_totals()

	def _set_header(self):
		self.doc.header.id = self.invoice.name
		# UNTDID 1001: 389 = Self-billed invoice
		self.doc.header.type_code = "389"

		if self.invoice.amended_from:
			# BG-3: the invoice this one replaces
			self.doc.trade.settlement.invoice_referenced_document.issuer_assigned_id = (
				self.invoice.amended_from
			)
			self.doc.trade.settlement.invoice_referenced_document.issue_date_time = frappe.db.get_value(
				"Purchase Invoice", self.invoice.amended_from, "posting_date"
			)

		self.doc.header.issue_date_time = getdate(self.invoice.posting_date)
		self._add_header_notes()

	def _add_header_notes(self):
		if self.invoice.terms:
			note = IncludedNote(subject_code="ABC")  # Conditions of sale or purchase
			note.content.add(to_markdown(self.invoice.terms).strip())
			self.doc.header.notes.add(note)

		if self.invoice.incoterm:
			note = IncludedNote(subject_code="AAR")  # Terms of delivery
			note.content.add(f"{self.invoice.incoterm} {self.invoice.named_place or ''}".strip())
			self.doc.header.notes.add(note)

	def _set_seller(self):
		seller = self.doc.trade.agreement.seller
		seller.name = self.invoice.supplier_name
		seller.id = self.invoice.supplier

		if tax_registration := _get_tax_registration(self.invoice.tax_id or self.supplier.tax_id):
			seller.tax_registrations.add(tax_registration)

		if self.profile > EInvoiceProfile.BASIC:
			self._set_seller_contact()

		self._set_seller_electronic_address()
		self._set_seller_address()

	def _set_seller_contact(self):
		if not self.seller_contact:
			return

		contact = self.doc.trade.agreement.seller.contact
		contact.person_name = self.seller_contact.full_name
		if self.seller_contact.department:
			contact.department_name = self.seller_contact.department
		if self.seller_contact.email_id:
			contact.email.address = self.seller_contact.email_id

		phone = self.seller_contact.phone or self.seller_contact.mobile_no
		if phone and self.profile >= EInvoiceProfile.EN16931:
			contact.telephone.number = phone

	def _set_seller_electronic_address(self):
		seller = self.doc.trade.agreement.seller
		if self.supplier.electronic_address_scheme and self.supplier.electronic_address:
			seller.electronic_address.uri_ID = (
				frappe.db.get_value("Common Code", self.supplier.electronic_address_scheme, "common_code"),
				self.supplier.electronic_address,
			)
			return

		email = (
			(self.seller_contact and self.seller_contact.email_id)
			or self.invoice.contact_email
			or self.supplier.email_id
		)
		if email:
			seller.electronic_address.uri_ID = ("EM", email)

	def _set_buyer(self):
		buyer = self.doc.trade.agreement.buyer
		buyer.name = self.invoice.company

		if buyer_id := self._get_buyer_id():
			buyer.id = buyer_id

		if tax_registration := _get_tax_registration(self.company.tax_id):
			buyer.tax_registrations.add(tax_registration)

		self._set_buyer_electronic_address()
		self._set_buyer_address()

	def _get_buyer_id(self) -> str | None:
		"""Customer number the supplier has assigned to this company."""
		for row in self.supplier.customer_numbers:
			if row.company == self.invoice.company and row.customer_number:
				return row.customer_number

	def _set_buyer_electronic_address(self):
		buyer = self.doc.trade.agreement.buyer
		if self.company.electronic_address_scheme and self.company.electronic_address:
			buyer.electronic_address.uri_ID = (
				frappe.db.get_value("Common Code", self.company.electronic_address_scheme, "common_code"),
				self.company.electronic_address,
			)
		elif self.company.email:
			buyer.electronic_address.uri_ID = ("EM", self.company.email)

	def _add_line_item(self, item: PurchaseInvoiceItem):
		li = LineItem()
		li.document.line_id = str(item.idx)
		li.product.name = item.item_name

		if self.profile > EInvoiceProfile.BASIC:
			li.product.buyer_assigned_id = item.item_code
			li.product.description = html2text(item.description)

		# BR-27 forbids negative prices: send a negative quantity instead.
		multiplier = -1 if item.net_rate < 0 and item.qty > 0 else 1

		li.agreement.net.amount = flt(item.net_rate, item.precision("net_rate")) * multiplier
		li.delivery.billed_quantity = (
			flt(item.qty, item.precision("qty")) * multiplier,
			uom_codes.get([("UOM", item.uom)]),
		)

		self._set_line_tax(li, item)
		li.settlement.monetary_summation.total_amount = flt(item.net_amount, item.precision("net_amount"))
		self.doc.trade.items.add(li)

	def _set_line_tax(self, li: LineItem, item: PurchaseInvoiceItem):
		code_sources = self._get_tax_code_sources(
			("Item Tax Template", item.item_tax_template),
			("Account", item.expense_account),
		)

		tax = li.settlement.trade_tax
		tax.type_code = "VAT"
		tax.category_code = duty_tax_fee_category_codes.get(code_sources)
		if tax.category_code._text in ("AE", "E", "G", "K", "Z"):
			# BR-AE-05, BR-E-05, BR-G-05, BR-IC-05, BR-Z-05
			tax.rate_applicable_percent = 0
		else:
			item_tax_rate = get_item_rate(item.item_tax_template, self.invoice.taxes)
			self.item_tax_rates.add(item_tax_rate)
			tax.rate_applicable_percent = item_tax_rate

		if tax.rate_applicable_percent._value == 0:
			tax.exemption_reason_code = vat_exemption_reason_codes.get(code_sources).upper()

	# The tax methods below follow the base class. Only the code lookup differs:
	# it uses the Purchase Taxes and Charges Template.
	def _add_taxes_and_charges(self) -> bool:
		tax_added = False
		for i, tax in enumerate(self.invoice.taxes):
			if tax.charge_type == "Actual" and self.profile >= EInvoiceProfile.EXTENDED:
				self._add_service_charge(i, tax)
			elif tax.charge_type == "On Net Total":
				self._add_net_total_tax(tax)
				tax_added = True
			elif tax.charge_type in ("On Previous Row Amount", "On Previous Row Total"):
				self._add_previous_row_tax(i, tax)
				tax_added = True

		return tax_added

	def _add_service_charge(self, i: int, tax):
		service_charge = LogisticsServiceCharge()
		service_charge.description = tax.description
		service_charge.applied_amount = tax.tax_amount

		if len(self.invoice.taxes) > i + 1:
			vat_line = self.invoice.taxes[i + 1]
			if vat_line.charge_type in ("On Previous Row Amount", "On Previous Row Total"):
				# Add applied VAT for the service charge (BR-FXEXT-S-08)
				service_charge_tax = AppliedTradeTax()
				service_charge_tax.type_code = "VAT"
				service_charge_tax.rate_applicable_percent = vat_line.rate
				service_charge_tax.category_code = duty_tax_fee_category_codes.get(
					self._get_tax_code_sources(("Account", vat_line.account_head))
				)
				service_charge.trade_tax.add(service_charge_tax)

		self.doc.trade.settlement.service_charge.add(service_charge)

	def _add_net_total_tax(self, tax):
		trade_tax = ApplicableTradeTax()
		trade_tax.calculated_amount = tax.tax_amount
		trade_tax.type_code = "VAT"
		trade_tax.category_code = duty_tax_fee_category_codes.get(
			self._get_tax_code_sources(("Account", tax.account_head))
		)
		tax_rate = tax.rate or frappe.db.get_value("Account", tax.account_head, "tax_rate") or 0
		trade_tax.rate_applicable_percent = tax_rate

		if len(self.invoice.taxes) == 1:
			trade_tax.basis_amount = self.invoice.net_total
			if len(self.item_tax_rates) == 1 and tax_rate == 0:
				# The tax row has no rate, so use the one rate of the line items.
				trade_tax.rate_applicable_percent = self.item_tax_rates.pop()
		elif hasattr(tax, "net_amount"):
			trade_tax.basis_amount = tax.net_amount
		elif hasattr(tax, "custom_net_amount"):
			trade_tax.basis_amount = tax.custom_net_amount
		elif tax.tax_amount and tax_rate:
			# Basis amount unknown: calculate it back from the tax amount.
			trade_tax.basis_amount = round(tax.tax_amount / tax_rate * 100, 2)
		else:
			trade_tax.basis_amount = 0

		self.doc.trade.settlement.trade_tax.add(trade_tax)

	def _add_previous_row_tax(self, i: int, tax):
		previous_row = self.invoice.taxes[i - 1]

		trade_tax = ApplicableTradeTax()
		if tax.charge_type == "On Previous Row Amount":
			trade_tax.basis_amount = previous_row.tax_amount
		else:
			trade_tax.basis_amount = previous_row.total
		trade_tax.rate_applicable_percent = tax.rate
		trade_tax.calculated_amount = tax.tax_amount

		# VAT on a service charge, otherwise a surcharge on existing taxes
		trade_tax.type_code = "VAT" if previous_row.charge_type == "Actual" else "SUR"
		trade_tax.category_code = duty_tax_fee_category_codes.get(
			self._get_tax_code_sources(("Account", tax.account_head))
		)
		self.doc.trade.settlement.trade_tax.add(trade_tax)

	def _add_empty_tax(self):
		"""Add a 0% tax, because a VAT breakdown is mandatory."""
		code_sources = self._get_tax_code_sources()

		trade_tax = ApplicableTradeTax()
		trade_tax.type_code = "VAT"  # [CII-DT-037] - TypeCode shall be 'VAT'
		trade_tax.category_code = duty_tax_fee_category_codes.get(code_sources)
		trade_tax.basis_amount = self.invoice.net_total
		trade_tax.rate_applicable_percent = 0
		trade_tax.calculated_amount = 0
		trade_tax.exemption_reason_code = vat_exemption_reason_codes.get(code_sources).upper()
		self.doc.trade.settlement.trade_tax.add(trade_tax)

	def _get_tax_code_sources(self, *records: tuple[str, str | None]) -> list[tuple[str, str | None]]:
		"""Records to look up tax codes from, most specific first."""
		return [
			*records,
			("Tax Category", self.invoice.tax_category),
			("Purchase Taxes and Charges Template", self.invoice.taxes_and_charges),
		]

	def _add_payment_means(self):
		# The base class would add the company's own IBAN, but here the supplier is the payee.
		self.doc.trade.settlement.payment_means.type_code = payment_means_codes.get(
			[("Payment Terms Template", self.invoice.payment_terms_template)]
			+ [("Mode of Payment", term.mode_of_payment) for term in self.invoice.payment_schedule]
		)


def _get_doc_or_none(doctype: str, name: str | None):
	return frappe.get_doc(doctype, name) if name else None


def _get_tax_registration(tax_id: str | None) -> TaxRegistration | None:
	"""VAT ID if it looks like one ("VA"), otherwise a local tax number ("FC")."""
	if not tax_id:
		return None

	tax_id = tax_id.strip()
	try:
		return TaxRegistration(id=("VA", validate_vat_id(tax_id)))
	except ValueError:
		return TaxRegistration(id=("FC", tax_id))
