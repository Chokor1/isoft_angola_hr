# Copyright (c) 2026, ISOFT LDA
# For license information, please see license.txt
"""The vacation year: one allocation per calendar year, unused days usable until 31 March.

HR, December 2026: "put a default leave allocation for vacation from 01/01 of the current
year to 31/03 of the next year; registering allocations one by one is tiresome". HR had
started stretching each 2026 Férias allocation to 31-03-2027 by hand (cancel, amend, submit),
one employee at a time.

That range cannot be kept as an allocation period. ERPNext refuses two allocations of the
same Leave Type whose periods overlap (LeaveAllocation.validate_allocation_overlap), so with
2026 running to 31-03-2027 no 2027 allocation (01-01-2027 → …) could be created at all.

The same rule in ERPNext's own terms, agreed with the user on 2026-12-31:

* one allocation per calendar year, 01-01 → 31-12, 22 days by default;
* the vacation Leave Type carries forward, and carried days expire 90 days after 01-01
  (31 March; 30 March in a leap year). ERPNext computes the carried days, books them as a
  separate ledger entry and expires what is left of them (process_expired_allocation), so
  last year's days stay usable until the end of March on top of the new 22.

Two parts live here:

* ``allocation_defaults`` / ``bulk_rows``: what the console's New Allocation and Bulk
  Allocate dialogs open with, so a year's allocations are one click;
* ``adopt_vacation_year``: the one-off move, run by the patch of the same name. It turns on
  carry-forward for the vacation Leave Type and puts every allocation already stretched to
  31 March back to 31 December. Submitted allocations cannot be cancelled once leave was
  taken against them (validate_leave_allocation_against_leave_application), so the end date
  is moved in place together with the allocation's ledger entry, and the leave requests
  that cross the new year end get their ledger rebuilt by ERPNext's own
  create_leave_ledger_entry, which books one entry per year.
"""

import unicodedata
from datetime import date

import frappe
from frappe import _
from frappe.utils import cint, flt, formatdate, getdate, nowdate

#: the yearly entitlement HR gives by default (Lei Geral do Trabalho: 22 working days)
DEFAULT_VACATION_DAYS = 22
#: 01-01 + 90 days - 1 = 31 March (30 March in a leap year)
CARRY_FORWARD_EXPIRY_DAYS = 90


def _plain(text):
	text = unicodedata.normalize("NFKD", text or "")
	return "".join(c for c in text if not unicodedata.combining(c)).strip().lower()


def vacation_leave_type():
	"""The Leave Type HR uses for annual vacation: among those whose name contains "Férias"
	("Férias", "GUIA DE FÉRIAS", accents optional), the one with the most submitted
	allocations; on a tie the one called exactly "Férias". None when the site has none."""
	names = [n for n in frappe.get_all("Leave Type", filters={"is_lwp": 0}, pluck="name",
	                                   order_by="name") if "ferias" in _plain(n)]
	if len(names) <= 1:
		return names[0] if names else None
	used = dict(frappe.db.sql(
		"""select leave_type, count(*) from `tabLeave Allocation`
		where docstatus=1 and leave_type in %s group by leave_type""", (names,)))
	return max(names, key=lambda n: (used.get(n, 0), _plain(n) == "ferias"))


def default_period(today=None):
	"""The calendar year a new allocation is for. In December it is already next year's."""
	today = getdate(today or nowdate())
	year = today.year + 1 if today.month == 12 else today.year
	return date(year, 1, 1), date(year, 12, 31)


def allocation_defaults(leave_type=None, today=None):
	"""What a new allocation opens with: the vacation type, the year, 22 days, and carry
	forward when the Leave Type allows it (ERPNext refuses it otherwise)."""
	leave_type = leave_type or vacation_leave_type()
	frm, to = default_period(today)
	lt = frappe.db.get_value(
		"Leave Type", leave_type,
		["is_carry_forward", "expire_carry_forwarded_leaves_after_days"], as_dict=True,
	) if leave_type else None
	is_vacation = bool(leave_type) and leave_type == vacation_leave_type()
	return {
		"leave_type": leave_type,
		"is_vacation": is_vacation,
		"is_carry_forward": cint(lt and lt.is_carry_forward),
		"expire_days": cint(lt and lt.expire_carry_forwarded_leaves_after_days),
		"from_date": str(frm),
		"to_date": str(to),
		"days": DEFAULT_VACATION_DAYS if is_vacation else 0,
	}


def bulk_rows(leave_type, from_date, to_date, company=None):
	"""Active employees for Bulk Allocate, each with the days to give and whether an
	allocation of this type already overlaps the period (those are skipped anyway).

	Days default to what the employee got in their most recent allocation of this type, so
	someone on 23 days keeps 23; a newcomer gets the default."""
	frm, to = getdate(from_date), getdate(to_date)
	filters = {"status": "Active"}
	if company:
		filters["company"] = company
	emps = frappe.get_all("Employee", filters=filters,
	                      fields=["name", "employee_name", "designation"],
	                      order_by="employee_name", limit_page_length=0)
	if not emps or not leave_type:
		return [dict(e, days=None, existing=None) for e in emps]
	names = [e.name for e in emps]
	existing = {
		r.employee: r.name for r in frappe.db.sql(
			"""select employee, name from `tabLeave Allocation`
			where leave_type=%(lt)s and docstatus<2 and employee in %(emps)s
			  and from_date<=%(to)s and to_date>=%(frm)s""",
			{"lt": leave_type, "emps": names, "frm": frm, "to": to}, as_dict=True)
	}
	last = {}
	for r in frappe.db.sql(
			"""select employee, new_leaves_allocated from `tabLeave Allocation`
			where leave_type=%(lt)s and docstatus=1 and employee in %(emps)s
			order by from_date desc, creation desc""",
			{"lt": leave_type, "emps": names}, as_dict=True):
		last.setdefault(r.employee, flt(r.new_leaves_allocated))
	fallback = DEFAULT_VACATION_DAYS if leave_type == vacation_leave_type() else None
	return [dict(e, days=last.get(e.name) or fallback, existing=existing.get(e.name))
	        for e in emps]


# --------------------------------------------------------------------------- #
# One-off move to the yearly scheme (patch adopt_vacation_year)
# --------------------------------------------------------------------------- #
def enable_carry_forward(leave_type):
	"""Carry forward on, carried days expiring after 90 days. An expiry HR already set is
	kept. Returns True when something changed."""
	doc = frappe.get_doc("Leave Type", leave_type)
	if cint(doc.is_carry_forward) and cint(doc.expire_carry_forwarded_leaves_after_days):
		return False
	doc.is_carry_forward = 1
	if not cint(doc.expire_carry_forwarded_leaves_after_days):
		doc.expire_carry_forwarded_leaves_after_days = CARRY_FORWARD_EXPIRY_DAYS
	doc.save(ignore_permissions=True)
	return True


def stretched_allocations(leave_type, today=None):
	"""Allocations 01-01-Y → 31-03-(Y+1) of this type that are still running. Once one has
	ended there is nothing left to move."""
	return frappe.db.sql(
		"""select name, employee, employee_name, leave_type, from_date, to_date, docstatus
		from `tabLeave Allocation`
		where leave_type=%s and docstatus<2
		  and month(from_date)=1 and dayofmonth(from_date)=1
		  and month(to_date)=3 and dayofmonth(to_date)=31
		  and year(to_date)=year(from_date)+1
		  and to_date>=%s
		order by employee, from_date""",
		(leave_type, getdate(today or nowdate())), as_dict=True)


def _crossing_requests(employee, leave_type, year_end):
	return frappe.get_all("Leave Application", pluck="name", filters={
		"employee": employee, "leave_type": leave_type, "docstatus": 1, "status": "Approved",
		"from_date": ("<=", year_end), "to_date": (">", year_end),
	})


def shorten_to_year_end(alloc):
	"""Move one stretched allocation's end back to 31-12 of its own year, with its ledger
	entry, and rebook the approved requests that now cross the year end. Returns the
	requests rebooked."""
	year_end = date(getdate(alloc.from_date).year, 12, 31)
	old_end = getdate(alloc.to_date)
	frappe.db.set_value("Leave Allocation", alloc.name, "to_date", year_end)
	rebooked = []
	if cint(alloc.docstatus) == 1:
		frappe.db.sql(
			"""update `tabLeave Ledger Entry` set to_date=%s
			where transaction_type='Leave Allocation' and transaction_name=%s
			  and is_expired=0 and to_date>%s""",
			(year_end, alloc.name, year_end))
		for name in _crossing_requests(alloc.employee, alloc.leave_type, year_end):
			frappe.db.delete("Leave Ledger Entry", {
				"transaction_type": "Leave Application", "transaction_name": name})
			# ERPNext's own booking: the request now spans two allocation periods, so it is
			# written as one entry up to 31-12 and one from 01-01.
			frappe.get_doc("Leave Application", name).create_leave_ledger_entry()
			rebooked.append(name)
	frappe.get_doc("Leave Allocation", alloc.name).add_comment("Info", _(
		"End date moved from {0} to {1}: vacation is now allocated per calendar year, and the "
		"days not used by 31-12 carry into the next year's allocation until 31 March.").format(
		formatdate(old_end), formatdate(year_end)))
	return rebooked


def adopt_vacation_year(dry_run=False, today=None):
	"""Carry-forward on the vacation Leave Type, then every stretched allocation back to
	31-12. Idempotent: a second run finds nothing to do."""
	leave_type = vacation_leave_type()
	out = {"leave_type": leave_type, "carry_forward_enabled": False,
	       "shortened": [], "rebooked": []}
	if not leave_type:
		return out
	allocs = stretched_allocations(leave_type, today)
	out["shortened"] = [a.name for a in allocs]
	if dry_run:
		lt = frappe.db.get_value("Leave Type", leave_type,
		                         ["is_carry_forward", "expire_carry_forwarded_leaves_after_days"])
		out["carry_forward_enabled"] = not (cint(lt[0]) and cint(lt[1]))
		for a in allocs:
			if cint(a.docstatus) == 1:
				out["rebooked"] += _crossing_requests(
					a.employee, leave_type, date(getdate(a.from_date).year, 12, 31))
		return out
	out["carry_forward_enabled"] = enable_carry_forward(leave_type)
	for a in allocs:
		out["rebooked"] += shorten_to_year_end(a)
	return out
