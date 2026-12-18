# Copyright (c) 2026, ISOFT LDA
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from isoft_angola_hr.isoft_angola_hr.services import retroactive


class IsoftRetroactivePay(Document):
	"""Back pay owed after a salary rise (services/retroactive.py): calculated once, then
	Pending until the employee's next salary slip pays it."""

	def validate(self):
		before = None if self.is_new() else self.get_doc_before_save()
		if before and before.status != retroactive.PENDING:
			frappe.throw(
				_("Retroactive {0} is {1} and can no longer be changed.{2}").format(
					self.name, _(before.status),
					_(" It is paid by salary slip {0}: cancel that slip first.").format(self.salary_slip)
					if self.salary_slip else ""),
				title=_("Retroactive Locked"))
		if before:
			retroactive.assert_not_in_approved_payroll(self.name)
		if self.is_new():
			self.status = retroactive.PENDING
			self.salary_slip = self.payroll_entry = self.paid_on = None
		if self.status == retroactive.CANCELLED:
			return  # the figures stay as they were, for the record
		retroactive.apply(self)
		retroactive.assert_no_overlap(self)

	def on_trash(self):
		retroactive.assert_not_in_approved_payroll(self.name)
		if self.status not in (retroactive.PENDING, retroactive.CANCELLED) or self.salary_slip:
			frappe.throw(_("Retroactive {0} is {1} and cannot be deleted.").format(
				self.name, _(self.status)), title=_("Retroactive Locked"))
