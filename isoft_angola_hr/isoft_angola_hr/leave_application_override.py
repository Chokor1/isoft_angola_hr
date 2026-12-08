"""Leave Application that may cross the end of one yearly allocation into the next.

HR, December 2026: Férias from 28-12-2026 to 05-01-2027 was refused with "Application period
cannot be across two allocation records". Allocations run 01-01 → 31-12 with no carry-forward,
and HR does not want to split such a request in two.

ERPNext already books this case correctly on approval. create_leave_ledger_entry() writes one
ledger entry up to the first allocation's end and one from the next day
(create_separate_ledger_entries), and cancelling reverses both. Only two validations stood in
the way, and only those two change here, only when the request spans two CONSECUTIVE
submitted allocations:

* validate_dates_across_allocation() lets the request through when each part fits its own
  year's remaining balance, and says which part does not fit when one does not;
* validate_balance_leaves() skips ERPNext's single combined check, which reads only the first
  allocation's balance, capped at the days left in that year, and would refuse a valid request
  with a misleading "Insufficient leave balance".

Everything else is ERPNext's own behaviour: a request inside one allocation, a Leave Type that
allows a negative balance, leave without pay, and allocations that are not consecutive (still
refused). Day counts go through the module's get_number_of_leave_days, so the app's Monday to
Friday rule (services/leave_days.py) applies to each part exactly as it does to the ledger.
"""

import frappe
from frappe import _
from frappe.utils import add_days, flt, formatdate, getdate

from erpnext.hr.doctype.leave_application import leave_application as upstream
from erpnext.hr.doctype.leave_application.leave_application import LeaveApplication


class IsoftLeaveApplication(LeaveApplication):
	def validate_dates_across_allocation(self):
		if frappe.db.get_value("Leave Type", self.leave_type, "allow_negative"):
			return super().validate_dates_across_allocation()

		first, second = self.get_allocation_based_on_application_dates()
		if (first and not second) or (second and not first):
			missing = self.to_date if first else self.from_date
			frappe.throw(
				_("There is no {0} allocation for {1} covering {2}. Create the {3} allocation "
				  "first.").format(self.leave_type, self.employee, formatdate(missing),
				                   getdate(missing).year),
				exc=upstream.LeaveAcrossAllocationsError, title=_("Leave Allocation Missing"))
		if not self._consecutive(first, second):
			return super().validate_dates_across_allocation()
		if self.status == "Rejected":
			return  # a rejected request consumes nothing (as in ERPNext's balance check)
		for part in self._parts(first, second):
			if part["days"] > part["balance"]:
				frappe.throw(
					_("Only {0} {1} days left in the {2} allocation; this request uses {3} of "
					  "them.").format(_days(part["balance"]), self.leave_type, part["label"],
					                  _days(part["days"])),
					exc=upstream.InsufficientLeaveBalanceError, title=_("Insufficient Balance"))

	def validate_balance_leaves(self):
		split = self._cross_allocation_split()
		if not split:
			return super().validate_balance_leaves()
		# ERPNext's day count and holiday check, unchanged. Its combined balance check is
		# replaced by the per-allocation check in validate_dates_across_allocation.
		self.total_leave_days = upstream.get_number_of_leave_days(
			self.employee, self.leave_type, self.from_date, self.to_date, self.half_day,
			self.half_day_date)
		if self.total_leave_days <= 0:
			frappe.throw(_("The day(s) on which you are applying for leave are holidays. You need "
			               "not apply for leave."))
		self.leave_balance = self._parts(*split)[0]["balance"]

	# ------------------------------------------------------------------ #
	def _cross_allocation_split(self):
		"""(first, second) allocation when this request spans two consecutive allocations of a
		Leave Type that does not allow a negative balance; otherwise None."""
		if not (self.from_date and self.to_date) or upstream.is_lwp(self.leave_type):
			return None
		if frappe.db.get_value("Leave Type", self.leave_type, "allow_negative"):
			return None
		first, second = self.get_allocation_based_on_application_dates()
		return (first, second) if self._consecutive(first, second) else None

	@staticmethod
	def _consecutive(first, second):
		return bool(first and second and first.name != second.name
		            and getdate(add_days(first.to_date, 1)) == getdate(second.from_date))

	def _parts(self, first, second):
		"""Each allocation's share of the request: the days it takes (counted exactly as
		create_separate_ledger_entries will book them) and the balance left on it."""
		out = []
		for alloc, start, end in ((first, self.from_date, first.to_date),
		                          (second, second.from_date, self.to_date)):
			days = upstream.get_number_of_leave_days(
				self.employee, self.leave_type, start, end, self.half_day, self.half_day_date)
			balance = upstream.get_leave_balance_on(
				self.employee, self.leave_type, start, to_date=self.to_date,
				consider_all_leaves_in_the_allocation_period=True, for_consumption=True,
			).get("leave_balance_for_consumption")
			out.append({"days": flt(days), "balance": flt(balance) + self._own_days(alloc),
			            "label": _period_label(alloc)})
		return out

	def _own_days(self, alloc):
		"""Days this request already holds on the allocation (an approved request that is saved
		again), so it is not counted against itself."""
		if self.is_new() or self.docstatus != 1:
			return 0.0
		booked = frappe.db.sql(
			"""select sum(leaves) from `tabLeave Ledger Entry`
			where transaction_type='Leave Application' and transaction_name=%s and docstatus=1
			  and from_date between %s and %s""",
			(self.name, alloc.from_date, alloc.to_date))
		return -flt(booked[0][0]) if booked else 0.0


def _period_label(alloc):
	start, end = getdate(alloc.from_date), getdate(alloc.to_date)
	if start.year == end.year:
		return str(start.year)
	return "{0} – {1}".format(formatdate(start), formatdate(end))


def _days(value):
	return "{0:g}".format(flt(value))
