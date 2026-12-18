# Copyright (c) 2026, ISOFT LDA
# For license information, please see license.txt
"""Retroactive pay (HR, December 2026).

When a salary rise reaches back into months that were already paid, the employee is owed
the difference for those months. HR records it here once; the calculation is the one HR
specified (request "NEW FEATURE REQUEST IN THE HR MODULE", decisions of 16-12-2026):

    Difference      = (current base + current allowances) − (previous base + previous allowances)
    Total           = Difference × months in the period
    INSS            = Total × employee INSS rate (3 %)
    MC              = Total − INSS
    IRT             = fixed portion + (MC − excess over) × rate, from the IRT table, on MC
                      as ONE amount (lump sum — HR/Finance's choice)
    Net             = Total − INSS − IRT

A calculated retroactive is **Pending**. The employee's next salary slip picks every
pending retroactive up and pays it in a block of its own (engine.merge_retroactive): it
becomes **In Payroll** when that slip is submitted and **Paid** when the slip's payment
is posted. Cancelling the slip gives it back (Pending). The employer's INSS (8 %) on the
total is a company cost booked and declared with that slip.
"""

import frappe
from dateutil.relativedelta import relativedelta
from frappe import _
from frappe.utils import add_days, cint, flt, getdate, nowdate

from isoft_angola_hr.isoft_angola_hr.payroll import engine

DOCTYPE = "Isoft Retroactive Pay"

PENDING = "Pending"
IN_PAYROLL = "In Payroll"
PAID = "Paid"
CANCELLED = "Cancelled"

#: What HR types (or the screen prefills): the previous and the current salary.
INPUT_FIELDS = ("employee", "profile_updated", "old_base", "old_food_allowance",
                "old_transport_allowance", "new_base", "new_food_allowance",
                "new_transport_allowance", "from_date", "to_date", "notes")
#: What the calculation writes.
RESULT_FIELDS = ("months", "difference", "retro_base", "retro_food", "retro_transport",
                 "total_retro", "inss_rate", "inss_amount", "taxable_amount", "irt_table",
                 "irt_parcela_fixa", "irt_excess_over", "irt_rate", "irt_amount", "net_amount",
                 "employer_inss_rate", "employer_inss_amount", "currency")


# --------------------------------------------------------------------------- #
# Calculation
# --------------------------------------------------------------------------- #
def months_between(from_date, to_date):
	"""Months in [from_date, to_date], both included: whole months, then any remaining
	days as days / 30. 01-01 → 30-11 is 11; 23-12 → 22-11 (a 23rd–22nd payroll) is 11."""
	start, end = getdate(from_date), getdate(to_date)
	if end < start:
		return 0.0
	span = relativedelta(add_days(end, 1), start)
	return flt(span.years * 12 + span.months + span.days / 30.0, 2)


def _profile_values(row):
	return {"base": flt(row.get("base")), "food": flt(row.get("food_allowance")),
	        "transport": flt(row.get("transport_allowance"))}


def current_salary(employee):
	"""The salary in force today: the active Salary Profile."""
	from isoft_angola_hr.isoft_angola_hr.doctype.isoft_salary_profile.isoft_salary_profile import (
		get_active_profile,
	)
	profile = get_active_profile(employee, nowdate())
	return profile, (_profile_values(profile) if profile else None)


def previous_salary(employee, profile):
	"""The salary before the one in force: the previous Salary Profile, else the last
	Salary History values that differ from today's. None when nothing older is known."""
	if not profile:
		return None
	now = _profile_values(profile)
	older = frappe.get_all(
		"Isoft Salary Profile",
		filters={"employee": employee, "from_date": ("<", profile.from_date), "name": ("!=", profile.name)},
		fields=["base", "food_allowance", "transport_allowance"],
		order_by="from_date desc", limit_page_length=1)
	if older:
		return _profile_values(older[0])
	for row in frappe.get_all(
			"Isoft Salary History", filters={"employee": employee},
			fields=["base", "food_allowance", "transport_allowance"],
			order_by="from_date desc, change_date desc", limit_page_length=50):
		values = _profile_values(row)
		if values != now:
			return values
	return None


def defaults(employee, profile_updated):
	"""What the form is prefilled with when HR picks the employee.

	Ticked ("current base already updated in the profile"): the profile holds the NEW
	salary, so the current side comes from it — base AND allowances — and the previous
	side from the profile before it when one is known. Not ticked: the profile still holds
	the OLD salary, so it fills the previous side and the current side is typed.
	"""
	emp = frappe.db.get_value("Employee", employee,
	                          ["name", "employee_name", "company", "status"], as_dict=True)
	if not emp:
		frappe.throw(_("Employee {0} does not exist.").format(employee))
	profile, values = current_salary(employee)
	out = {"employee": emp.name, "employee_name": emp.employee_name, "company": emp.company,
	       "profile_updated": cint(profile_updated), "salary_profile": profile.name if profile else None,
	       "old_base": None, "old_food_allowance": None, "old_transport_allowance": None,
	       "new_base": None, "new_food_allowance": None, "new_transport_allowance": None,
	       "previous_known": 0}
	if not values:
		return out
	if cint(profile_updated):
		out.update(new_base=values["base"], new_food_allowance=values["food"],
		           new_transport_allowance=values["transport"])
		before = previous_salary(employee, profile)
		if before:
			out.update(old_base=before["base"], old_food_allowance=before["food"],
			           old_transport_allowance=before["transport"], previous_known=1)
	else:
		out.update(old_base=values["base"], old_food_allowance=values["food"],
		           old_transport_allowance=values["transport"])
	return out


def calculate(data, on_date=None):
	"""The whole calculation for these inputs, without saving anything.

	``data`` carries the INPUT_FIELDS and optionally ``difference`` as typed by HR: it is
	checked against the formula and refused when it does not match (HR's request: the
	difference may be typed, but it must agree with the salaries entered)."""
	data = frappe._dict(data or {})
	if not data.get("employee"):
		frappe.throw(_("Select the employee."), title=_("Retroactive Pay"))
	emp = frappe.db.get_value("Employee", data.employee, ["employee_name", "company"], as_dict=True)
	if not emp:
		frappe.throw(_("Employee {0} does not exist.").format(data.employee))
	if not (data.get("from_date") and data.get("to_date")):
		frappe.throw(_("Enter the start and end of the period that was underpaid."),
		             title=_("Retroactive Pay"))
	if getdate(data.to_date) < getdate(data.from_date):
		frappe.throw(_("The end of the period ({0}) is before its start ({1}).").format(
			frappe.format(getdate(data.to_date), "Date"), frappe.format(getdate(data.from_date), "Date")),
			title=_("Retroactive Pay"))

	parts = {
		"base": flt(data.get("new_base")) - flt(data.get("old_base")),
		"food": flt(data.get("new_food_allowance")) - flt(data.get("old_food_allowance")),
		"transport": flt(data.get("new_transport_allowance")) - flt(data.get("old_transport_allowance")),
	}
	labels = {"base": _("base salary"), "food": _("food allowance"), "transport": _("transport allowance")}
	down = [labels[k] for k, v in parts.items() if flt(v, 2) < 0]
	if down:
		frappe.throw(_("The current {0} is lower than the previous one. A retroactive only pays "
		               "what is owed for a rise: check the amounts entered.").format(", ".join(down)),
		             title=_("Retroactive Pay"))
	difference = flt(sum(parts.values()), 2)
	if difference <= 0:
		frappe.throw(_("The current salary is not higher than the previous one, so there is "
		               "nothing to pay. Enter the previous and the current amounts."),
		             title=_("Retroactive Pay"))
	typed = data.get("difference")
	if typed not in (None, "") and abs(flt(typed) - difference) > 0.01:
		frappe.throw(
			_("The difference entered ({0}) does not match the salaries entered: (current base + "
			  "current allowances) − (previous base + previous allowances) = {1}. Correct the "
			  "amounts or the difference.").format(_money(typed), _money(difference)),
			title=_("Difference Does Not Match"))

	months = months_between(data.from_date, data.to_date)
	if months <= 0:
		frappe.throw(_("The period has no days."), title=_("Retroactive Pay"))
	retro = {k: flt(v * months, 2) for k, v in parts.items()}
	total = flt(difference * months, 2)

	on_date = getdate(on_date or nowdate())
	from isoft_angola_hr.isoft_angola_hr.doctype.isoft_statutory_rate.isoft_statutory_rate import (
		get_statutory_rates,
	)
	from isoft_angola_hr.isoft_angola_hr.doctype.irt_table.irt_table import resolve_irt

	settings = engine.get_settings()
	rates = get_statutory_rates(emp.company, on_date, settings=settings)
	exempt = cint(engine.inss_exempt(data.employee))
	inss_rate = 0.0 if exempt else flt(rates.get("ss_employee_rate"))
	employer_rate = 0.0 if exempt else flt(rates.get("ss_employer_rate"))
	inss = flt(total * inss_rate / 100.0, 2)
	taxable = flt(total - inss, 2)

	profile, _values = current_salary(data.employee)
	# the same table the salary slip uses: the profile's own, else the Settings default
	table_name = (profile.get("irt_table") if profile else None) or settings.get("default_irt_table")
	table = frappe.get_cached_doc("IRT Table", table_name) if table_name else None
	trace = resolve_irt(taxable, company=emp.company, on_date=on_date, table=table)
	irt = flt(trace.amount, 2)

	currency = frappe.get_cached_value("Company", emp.company, "default_currency")
	return {
		"employee": data.employee, "employee_name": emp.employee_name, "company": emp.company,
		"currency": currency, "months": months, "difference": difference,
		"retro_base": retro["base"], "retro_food": retro["food"], "retro_transport": retro["transport"],
		"total_retro": total, "inss_rate": inss_rate, "inss_amount": inss,
		"taxable_amount": taxable, "irt_table": trace.table, "irt_parcela_fixa": flt(trace.parcela_fixa),
		"irt_excess_over": flt(trace.excess_over), "irt_rate": flt(trace.rate), "irt_amount": irt,
		"net_amount": flt(total - inss - irt, 2),
		"employer_inss_rate": employer_rate, "employer_inss_amount": flt(total * employer_rate / 100.0, 2),
	}


def _money(value):
	return frappe.utils.fmt_money(flt(value), 2)


def apply(doc):
	"""Write the calculation onto a retroactive document (its validate)."""
	result = calculate({f: doc.get(f) for f in INPUT_FIELDS + ("difference",)})
	for field in RESULT_FIELDS:
		doc.set(field, result.get(field))
	doc.employee_name = result["employee_name"]
	doc.company = result["company"]


def assert_no_overlap(doc):
	"""One retroactive per employee and period: two would pay the same months twice.

	Two saves for the same employee arriving together (a double click) would each pass a
	plain read before either commits. Locking the Employee row serialises them, and the
	locking read below then sees the other's committed row, whatever the isolation level."""
	frappe.db.sql("select name from `tabEmployee` where name=%s for update", doc.employee)
	clash = frappe.db.sql(
		"""select name, from_date, to_date from `tabIsoft Retroactive Pay`
		where employee=%s and name!=%s and status!=%s and from_date<=%s and to_date>=%s
		limit 1 for update""",
		(doc.employee, doc.name or "", CANCELLED, getdate(doc.to_date), getdate(doc.from_date)),
		as_dict=True)
	if clash:
		frappe.throw(
			_("{0} already has retroactive {1} for {2} – {3}, which overlaps this period. The "
			  "same months cannot be paid twice: cancel {1} first if it is wrong.").format(
				frappe.bold(doc.employee_name or doc.employee), clash[0].name,
				frappe.format(clash[0].from_date, "Date"), frappe.format(clash[0].to_date, "Date")),
			title=_("Retroactive Already Exists"))


def assert_not_in_approved_payroll(name):
	"""A Pending retroactive already on the draft slip of a payroll sent for approval (or
	approved) is what the approver signed: changing it now would change their figure when
	the slips are submitted. The payroll has to go back first."""
	rows = frappe.db.sql(
		"""select s.name slip, s.payroll_entry, e.status
		from `tabIsoft Salary Slip` s join `tabIsoft Payroll Entry` e on e.name = s.payroll_entry
		where s.docstatus = 0 and concat(', ', ifnull(s.retroactive_pays, ''), ',') like %s
		  and e.status in %s limit 1""",
		("%, {0},%".format(name), ("Pending Approval", "Approved")), as_dict=True)
	if rows:
		frappe.throw(
			_("Retroactive {0} is on salary slip {1} of payroll {2}, which is {3}. Reject or "
			  "cancel that payroll first, then change the retroactive and recalculate.").format(
				name, rows[0].slip, rows[0].payroll_entry, _(rows[0].status)),
			title=_("Retroactive Locked"))


# --------------------------------------------------------------------------- #
# The salary slip that pays it
# --------------------------------------------------------------------------- #
def pending_for(employee, company):
	"""Retroactives waiting to be paid to this employee."""
	return frappe.get_all(
		DOCTYPE, filters={"employee": employee, "company": company, "status": PENDING},
		fields=["name", "from_date", "to_date", "retro_base", "retro_food", "retro_transport",
		        "total_retro", "inss_amount", "irt_amount", "net_amount", "employer_inss_amount",
		        "taxable_amount"],
		order_by="from_date asc, name asc")


def for_slip(slip):
	"""The retroactives a salary slip pays: every pending one of the employee, plus any this
	slip already took (a submitted slip recalculated keeps its own)."""
	if not slip.employee or not slip.company:
		return []
	rows = pending_for(slip.employee, slip.company)
	if slip.name and not slip.is_new():
		taken = frappe.get_all(
			DOCTYPE, filters={"salary_slip": slip.name, "status": ("in", (IN_PAYROLL, PAID))},
			fields=["name", "from_date", "to_date", "retro_base", "retro_food", "retro_transport",
			        "total_retro", "inss_amount", "irt_amount", "net_amount", "employer_inss_amount",
			        "taxable_amount"])
		rows = taken + [r for r in rows if r.name not in {t.name for t in taken}]
	return rows


def totals(rows):
	"""The block a salary slip pays for these retroactives (engine.merge_retroactive)."""
	if not rows:
		return None
	out = {
		"names": [r["name"] for r in rows],
		"from_date": min(getdate(r["from_date"]) for r in rows),
		"to_date": max(getdate(r["to_date"]) for r in rows),
	}
	for key, field in (("base", "retro_base"), ("food", "retro_food"), ("transport", "retro_transport"),
	                   ("gross", "total_retro"), ("inss", "inss_amount"), ("irt", "irt_amount"),
	                   ("net", "net_amount"), ("employer_inss", "employer_inss_amount"),
	                   ("taxable", "taxable_amount")):
		out[key] = flt(sum(flt(r.get(field)) for r in rows), 2)
	return out


#: Salary slip field ← key of :func:`totals`.
SLIP_FIELDS = (("retro_base", "base"), ("retro_food", "food"), ("retro_transport", "transport"),
               ("retro_gross", "gross"), ("retro_inss", "inss"), ("retro_irt", "irt"),
               ("retro_net", "net"), ("retro_employer_inss", "employer_inss"),
               ("retro_from", "from_date"), ("retro_to", "to_date"))


def write_to_slip(slip, block):
	"""Record on the slip which retroactives it pays and how much."""
	slip.retroactive_pays = ", ".join(block["names"]) if block else None
	for field, key in SLIP_FIELDS:
		slip.set(field, (block or {}).get(key) if block else (None if key.endswith("date") else 0))


def slip_names(slip):
	return [n.strip() for n in (slip.get("retroactive_pays") or "").split(",") if n.strip()]


def attach(slip):
	"""On submit: the retroactives on the slip are now being paid by it.

	Each one must still be the pending retroactive the slip was calculated with — if HR
	cancelled or changed it meanwhile, or another slip took it, the payroll is refused
	rather than paying a figure nobody can stand behind."""
	names = slip_names(slip)
	if not names:
		return
	rows = frappe.db.sql(
		"""select name, status, salary_slip, net_amount from `tabIsoft Retroactive Pay`
		where name in ({0}) for update""".format(", ".join(["%s"] * len(names))),
		names, as_dict=True)
	found = {r.name: r for r in rows}
	for name in names:
		row = found.get(name)
		if not row:
			frappe.throw(_("Retroactive {0} on salary slip {1} no longer exists. Recalculate "
			               "the payroll.").format(name, slip.name), title=_("Retroactive Changed"))
		if row.status != PENDING and row.salary_slip != slip.name:
			frappe.throw(_("Retroactive {0} on salary slip {1} is {2}{3}. Recalculate the "
			               "payroll.").format(
				name, slip.name, _(row.status),
				_(" (salary slip {0})").format(row.salary_slip) if row.salary_slip else ""),
				title=_("Retroactive Changed"))
	if abs(sum(flt(r.net_amount) for r in rows) - flt(slip.get("retro_net"))) > 0.01:
		frappe.throw(_("A retroactive on salary slip {0} ({1}) was changed after the slip was "
		               "calculated. Recalculate the payroll.").format(slip.name, ", ".join(names)),
		             title=_("Retroactive Changed"))
	for name in names:
		frappe.db.set_value(DOCTYPE, name, {"status": IN_PAYROLL, "salary_slip": slip.name,
		                                    "payroll_entry": slip.payroll_entry, "paid_on": None})


def release(slip):
	"""On cancel: the retroactives the slip was paying are owed again."""
	for name in frappe.get_all(DOCTYPE, filters={"salary_slip": slip.name}, pluck="name"):
		frappe.db.set_value(DOCTYPE, name, {"status": PENDING, "salary_slip": None,
		                                    "payroll_entry": None, "paid_on": None})


def refresh(names=None, slips=None):
	"""Bring In Payroll / Paid in line with the slip that pays each retroactive: Paid once
	its payment entry is submitted, In Payroll while it is not, Pending if the slip is gone.
	Called after payments are posted or cancelled, and when the list is read."""
	filters = {"status": ("in", (IN_PAYROLL, PAID))}
	if names:
		filters["name"] = ("in", list(names))
	if slips:
		filters["salary_slip"] = ("in", list(slips))
	for r in frappe.get_all(DOCTYPE, filters=filters, fields=["name", "status", "salary_slip"]):
		slip = frappe.db.get_value("Isoft Salary Slip", r.salary_slip,
		                           ["docstatus", "payment_entry"], as_dict=True) if r.salary_slip else None
		if not slip or cint(slip.docstatus) != 1:
			values = {"status": PENDING, "salary_slip": None, "payroll_entry": None, "paid_on": None}
		else:
			je = frappe.db.get_value("Journal Entry", slip.payment_entry,
			                         ["docstatus", "posting_date"], as_dict=True) if slip.payment_entry else None
			if je and cint(je.docstatus) == 1:
				values = {"status": PAID, "paid_on": je.posting_date}
			else:
				values = {"status": IN_PAYROLL, "paid_on": None}
		if values.get("status") != r.status or "salary_slip" in values:
			frappe.db.set_value(DOCTYPE, r.name, values, update_modified=False)
