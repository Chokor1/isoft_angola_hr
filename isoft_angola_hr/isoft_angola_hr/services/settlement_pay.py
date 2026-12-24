# Copyright (c) 2026, ISOFT LDA
# Author: Abbass Chokor
# For license information, please see license.txt
"""Final settlements paid by the payroll (HR, December 2026).

Every APPROVED final settlement is paid by the employee's next salary payroll, exactly as
a pending retroactive is (services/retroactive.py) — HR: "the system has to fetch all with
approved status", and the settlement is due within days of the termination (art. 245.º):

* the employee's slip in that payroll carries the settlement in a block of its own
  (rows FSB…FSD, booked on the salary's own accounts through ``account_of``);
* when the settlement's salary days cover that payroll's period, the settlement
  REPLACES the month's salary — it already pays the salary of the final days, the
  approved overtime not yet paid and the advance recovery, so the regular salary lines
  are zero (HR/Finance, Dec 2026). When its salary days come AFTER the period (an
  employee leaving on 2 January, paid with the December payroll) the slip pays the
  month's salary as usual AND the settlement (:func:`pay_mode`);
* either way the overtime and the allowances belong to the settlement, and so does the
  advance recovery; an advance typed in the payroll is refused when the settlement
  replaces the month, and deducted from the salary when it is paid on top of it (HR,
  Dec 2026). A later payroll does not pay the days the settlement paid
  (:func:`settled_employees`);
* the slip's totals include it, so the bank file, the ledger and the declarations do;
* submitting the slip moves the settlement to In Payroll and sets the employee's
  relieving date; the employee becomes Left once the termination date has passed (until
  then ERPNext still needs them Active to record their attendance); paying it moves it to
  Paid; cancelling the slip gives both back.

The approved figure is what the payroll pays. If the settlement would now calculate a
different net (a Christmas bonus run paid since, overtime approved since, an advance
recovered since), the payroll refuses it until HR edits it and it is approved again.
"""

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate, nowdate

DOCTYPE = "Isoft Final Settlement"
APPROVED = "Approved"
IN_PAYROLL = "In Payroll"
PAID = "Paid"
#: States in which a payroll is paying the settlement: it is frozen.
PAYING = (IN_PAYROLL, PAID)
#: How a slip pays it (:func:`pay_mode`).
REPLACE, ADD = "replace", "add"

#: Settlement line key → salary slip row. Earnings and deductions; anything not listed
#: goes to FSB (an earning) or FSD (a deduction), so no amount is ever dropped.
EARNING_ROW = {
	"compensation": "FSC",
	"leave_vested_allowance": "FSF",
	"vacation_allowance": "FSF",
	"christmas_bonus": "FSN",
	"overtime": "FSH",
}
DEDUCTION_ROW = {
	"inss": "FSS",
	"irt": "FSI",
	"advance": "FSA",
}
EARNING_DEFAULT, DEDUCTION_DEFAULT = "FSB", "FSD"
#: Row order on the slip and the receipt.
ROW_ORDER = ("FSB", "FSF", "FSN", "FSH", "FSC", "FSS", "FSI", "FSA", "FSD")

#: Salary slip field ← key of :func:`block`.
SLIP_FIELDS = (("fs_gross", "gross"), ("fs_inss", "inss"), ("fs_irt", "irt"),
               ("fs_other_deductions", "other_deductions"), ("fs_net", "net"),
               ("fs_employer_inss", "employer_inss"), ("fs_taxable", "taxable"),
               ("fs_ss_base", "ss_base"), ("fs_termination_date", "termination_date"))


class SettlementNotPayable(frappe.ValidationError):
	pass


# --------------------------------------------------------------------------- #
# Which settlements a payroll pays
# --------------------------------------------------------------------------- #
def approved_for(employee, company, period_end=None):
	"""Approved settlements of the employee, waiting for the next salary payroll — every
	one, whatever its termination date (``period_end`` is kept for the callers)."""
	return frappe.get_all(
		DOCTYPE, filters={"employee": employee, "company": company, "docstatus": 0,
		                  "workflow_status": APPROVED},
		pluck="name", order_by="termination_date asc, name asc")


def employees_due(company, period_end=None):
	"""Employees with an approved settlement the next salary payroll pays — kept on the
	payroll even when HR has already marked them Left."""
	filters = {"docstatus": 0, "workflow_status": APPROVED}
	if company:
		filters["company"] = company
	return set(frappe.get_all(DOCTYPE, filters=filters, pluck="employee"))


def _salary_days(doc):
	"""First and last day whose salary the settlement pays. One without salary days pays
	none: they start the day after the termination."""
	term = getdate(doc.termination_date)
	return (getdate(doc.salary_period_start) if doc.salary_period_start else add_days(term, 1)), term


def pay_mode(name, period_start, period_end):
	"""How a salary slip for ``period_start``–``period_end`` pays settlement ``name``.

	:data:`REPLACE` — its salary days start on or before the period: the settlement pays
	the month (the salary of the final days included), the slip's salary is zero.
	:data:`ADD` — they start after the period: the employee still worked the whole period,
	so the slip pays the salary as usual and the settlement on top of it.
	A settlement whose salary days start inside the period would leave the days before them
	unpaid, or paid twice: refused, to be corrected on the settlement."""
	doc = frappe.db.get_value(DOCTYPE, name, ["name", "employee_name", "employee",
	                                          "salary_period_start", "termination_date"], as_dict=True)
	first, _last = _salary_days(doc)
	ps, pe = getdate(period_start), getdate(period_end)
	if first <= ps:
		return REPLACE
	if first > pe:
		return ADD
	_refuse(_("Final settlement {0} of {1} pays the salary from {2}, but this payroll pays the "
	          "period {3} to {4}. Set the settlement's salary period to start on {3} (the "
	          "settlement then pays the whole month) or on {5} (the payroll pays the month and "
	          "the settlement the days after it), and approve it again.").format(
		name, frappe.bold(doc.employee_name or doc.employee), frappe.utils.formatdate(first),
		frappe.utils.formatdate(ps), frappe.utils.formatdate(pe),
		frappe.utils.formatdate(add_days(pe, 1))))


def settled_employees(company, period_start, period_end):
	"""Employees a payroll for this period must not pay: a final settlement already being
	paid (In Payroll / Paid) holds the salary of days inside the period. The slip paying
	the settlement — a slip of this very period — is not affected."""
	cond, values = "", {"start": getdate(period_start), "end": getdate(period_end),
	                    "paying": PAYING}
	if company:
		cond, values["company"] = " and fs.company = %(company)s", company
	rows = frappe.db.sql(
		"""select fs.employee, fs.name from `tabIsoft Final Settlement` fs
		left join `tabIsoft Salary Slip` s on s.name = fs.salary_slip
		where fs.workflow_status in %(paying)s and fs.termination_date >= %(start)s
		  and ifnull(fs.salary_period_start, fs.termination_date) <= %(end)s
		  and (s.start_date is null or s.start_date != %(start)s)""" + cond,
		values, as_dict=True)
	return {r.employee: r.name for r in rows}


def assert_not_settled(slip):
	"""A salary slip refused for days a final settlement already pays."""
	if slip.get("run_type") not in (None, "", "Salary") or not slip.employee:
		return
	name = settled_employees(slip.company, slip.start_date, slip.end_date).get(slip.employee)
	if name and frappe.db.get_value(DOCTYPE, name, "salary_slip") != slip.name:
		frappe.throw(_("{0} was paid up to the termination date by final settlement {1} (salary "
		               "slip {2}). This payroll has nothing left to pay them.").format(
			frappe.bold(slip.employee_name or slip.employee), name,
			frappe.db.get_value(DOCTYPE, name, "salary_slip")),
			title=_("Paid by Final Settlement"))


def for_slip(slip):
	"""The settlement a salary slip pays, or None: the one it already took, else the
	employee's approved one. Two approved settlements for one employee are refused."""
	if not slip.employee or not slip.company or slip.get("run_type") not in (None, "", "Salary"):
		return None
	if slip.name and not slip.is_new():
		taken = frappe.get_all(DOCTYPE, filters={"salary_slip": slip.name,
		                                         "workflow_status": ("in", PAYING)}, pluck="name")
		if taken:
			return taken[0]
	names = approved_for(slip.employee, slip.company, slip.end_date)
	if len(names) > 1:
		frappe.throw(_("{0} has {1} approved final settlements ({2}). Cancel the wrong one "
		               "before running the payroll.").format(
			frappe.bold(slip.employee_name or slip.employee), len(names), ", ".join(names)),
			title=_("Two Final Settlements"))
	return names[0] if names else None


def preview_block(employee, company, period_start, period_end):
	"""For the payroll preview: the block of the employee's approved settlement (with how
	the slip pays it, ``mode``), or None."""
	names = approved_for(employee, company, period_end)
	if len(names) > 1:
		frappe.throw(_("{0} approved final settlements ({1}). Cancel the wrong one before "
		               "running the payroll.").format(len(names), ", ".join(names)),
		             title=_("Two Final Settlements"))
	if not names:
		return None
	mode = pay_mode(names[0], period_start, period_end)
	return dict(block(names[0]), mode=mode)


# --------------------------------------------------------------------------- #
# What the slip pays
# --------------------------------------------------------------------------- #
def block(name, exclude_slip=None):
	"""The amounts the payroll pays for an approved settlement, split into slip rows.

	Recomputed from the settlement's own inputs (payroll/settlement.py) and refused —
	:class:`SettlementNotPayable` — unless the result is still the approved figure."""
	from isoft_angola_hr.isoft_angola_hr.payroll import settlement as fs
	from isoft_angola_hr.isoft_angola_hr.services import advances

	doc = frappe.get_doc(DOCTYPE, name)
	who = frappe.bold(doc.employee_name or doc.employee)
	if cint(doc.calc_version or 0) < fs.CALC_VERSION:
		_refuse(_("Final settlement {0} of {1} was calculated before the Lei n.º 12/23 audit. "
		          "Recalculate it and approve it again before the payroll can pay it.").format(name, who))
	res = fs.compute(doc.inputs())
	if res["blocking"]:
		_refuse(_("Final settlement {0} of {1} is incomplete: {2}").format(
			name, who, " ".join(f["message"] for f in res["blocking"])))
	if flt(res["shortfall"]):
		_refuse(_("The deductions of final settlement {0} of {1} exceed what it pays by {2}. "
		          "It cannot be paid through the payroll.").format(name, who, flt(res["shortfall"], 2)))
	if abs(flt(res["net"]) - flt(doc.net_payable)) > 0.01 or abs(flt(res["gross"]) - flt(doc.total_gross)) > 0.01:
		_refuse(_("Final settlement {0} of {1} was approved at a net of {2}, but it now calculates "
		          "{3} (for example a Christmas bonus, overtime or an advance changed since). Edit "
		          "it, save it and approve it again.").format(
			name, who, frappe.utils.fmt_money(doc.net_payable, 2), frappe.utils.fmt_money(res["net"], 2)))
	if flt(res["advance_recovered"]) > flt(advances.outstanding_for(doc.employee)) + 0.01:
		_refuse(_("Final settlement {0} of {1} recovers an advance of {2}, but only {3} is still "
		          "outstanding. Edit it, save it and approve it again.").format(
			name, who, frappe.utils.fmt_money(res["advance_recovered"], 2),
			frappe.utils.fmt_money(advances.outstanding_for(doc.employee), 2)))
	# The settlement pays the salary of its final days; a salary slip that already paid
	# any of them would pay them twice.
	if doc.salary_period_start:
		paid = frappe.db.sql(
			"""select name from `tabIsoft Salary Slip`
			where employee=%s and docstatus=1 and ifnull(run_type, 'Salary')='Salary'
			  and start_date<=%s and end_date>=%s and name!=%s limit 1""",
			(doc.employee, getdate(doc.termination_date), getdate(doc.salary_period_start),
			 exclude_slip or ""))
		if paid:
			_refuse(_("Final settlement {0} of {1} pays the salary from {2} to {3}, but salary "
			          "slip {4} already paid that period. Correct the settlement's salary period "
			          "and approve it again.").format(
				name, who, frappe.utils.formatdate(doc.salary_period_start),
				frappe.utils.formatdate(doc.termination_date), paid[0][0]))

	rows = {}
	for ln in res["lines"]:
		amount = flt(ln["amount"], 2)
		if not amount:
			continue
		if ln["sign"] > 0:
			abbr = EARNING_ROW.get(ln["key"], EARNING_DEFAULT)
		else:
			abbr = DEDUCTION_ROW.get(ln["key"], DEDUCTION_DEFAULT)
		rows[abbr] = flt(rows.get(abbr, 0.0) + amount, 2)
	return _totals(name, doc.termination_date, rows, employer_inss=res["inss_employer"],
	               taxable=res["irt_base"], ss_base=res["inss_base"],
	               advance=res["advance_recovered"])


def from_slip(slip, name):
	"""The block a slip already paying ``name`` holds — a slip the payroll is paying from
	is never re-derived (the settlement's inputs now include that slip itself)."""
	from isoft_angola_hr.isoft_angola_hr.payroll import engine

	rows = {}
	for row in list(slip.get("earnings") or []) + list(slip.get("deductions") or []):
		if row.abbr in engine.FS_ABBRS and flt(row.amount):
			rows[row.abbr] = flt(rows.get(row.abbr, 0.0) + flt(row.amount), 2)
	return _totals(name, slip.get("fs_termination_date"), rows,
	               employer_inss=slip.get("fs_employer_inss"), taxable=slip.get("fs_taxable"),
	               ss_base=slip.get("fs_ss_base"), advance=rows.get("FSA"))


def _totals(name, termination_date, rows, employer_inss, taxable, ss_base, advance):
	from isoft_angola_hr.isoft_angola_hr.payroll import engine

	earn = {a: v for a, v in rows.items() if engine.COMPONENTS[a]["kind"] == "earning"}
	ded = {a: v for a, v in rows.items() if engine.COMPONENTS[a]["kind"] == "deduction"}
	gross = flt(sum(earn.values()), 2)
	inss, irt = flt(ded.get("FSS"), 2), flt(ded.get("FSI"), 2)
	total_ded = flt(sum(ded.values()), 2)
	return {
		"name": name,
		"termination_date": getdate(termination_date) if termination_date else None,
		"earnings": [(a, earn[a]) for a in ROW_ORDER if a in earn],
		"deductions": [(a, ded[a]) for a in ROW_ORDER if a in ded],
		"gross": gross, "inss": inss, "irt": irt,
		"other_deductions": flt(total_ded - inss - irt, 2),
		"total_deductions": total_ded,
		"net": flt(gross - total_ded, 2),
		"employer_inss": flt(employer_inss, 2),
		"taxable": flt(taxable, 2),
		"ss_base": flt(ss_base, 2),
		"advance": flt(advance, 2),
	}


def _refuse(message):
	frappe.throw(message, exc=SettlementNotPayable, title=_("Final Settlement Not Payable"))


def write_to_slip(slip, fs_block):
	slip.final_settlement = fs_block["name"] if fs_block else None
	for field, key in SLIP_FIELDS:
		slip.set(field, (fs_block or {}).get(key) if fs_block else (None if key.endswith("date") else 0))


# --------------------------------------------------------------------------- #
# Lifecycle, driven by the salary slip
# --------------------------------------------------------------------------- #
def attach(slip):
	"""On submit: the payroll now pays the settlement, and the employee has left.

	It must still be the approved settlement the slip was calculated with; if HR cancelled
	or changed it, or another slip took it, the payroll is refused."""
	name = slip.get("final_settlement")
	if not name:
		return
	row = frappe.db.sql(
		"""select name, workflow_status, salary_slip, net_payable, employee, termination_date
		from `tabIsoft Final Settlement` where name=%s for update""", name, as_dict=True)
	row = row[0] if row else None
	if not row:
		frappe.throw(_("Final settlement {0} on salary slip {1} no longer exists. Recalculate "
		               "the payroll.").format(name, slip.name), title=_("Final Settlement Changed"))
	if row.workflow_status != APPROVED and row.salary_slip != slip.name:
		frappe.throw(_("Final settlement {0} on salary slip {1} is {2}. Recalculate the "
		               "payroll.").format(name, slip.name, _(row.workflow_status or "Draft")),
		             title=_("Final Settlement Changed"))
	if abs(flt(row.net_payable) - flt(slip.get("fs_net"))) > 0.01:
		frappe.throw(_("Final settlement {0} was changed after salary slip {1} was calculated. "
		               "Recalculate the payroll.").format(name, slip.name),
		             title=_("Final Settlement Changed"))
	frappe.db.set_value(DOCTYPE, name, {"workflow_status": IN_PAYROLL, "salary_slip": slip.name,
	                                    "payroll_entry": slip.payroll_entry, "paid_on": None,
	                                    "payment_entry": None})
	_close_employee(row.employee, row.termination_date)


def release(slip):
	"""On cancel: the settlement is approved and waiting again, the employee reopened."""
	for r in frappe.get_all(DOCTYPE, filters={"salary_slip": slip.name},
	                        fields=["name", "employee", "termination_date"]):
		frappe.db.set_value(DOCTYPE, r.name, {"workflow_status": APPROVED, "salary_slip": None,
		                                      "payroll_entry": None, "paid_on": None,
		                                      "payment_entry": None})
		_reopen_employee(r.employee, r.termination_date)


def refresh(names=None, slips=None):
	"""Bring In Payroll / Paid in line with the slip paying each settlement: Paid once its
	payment entry is submitted, In Payroll while not, Approved again if the slip is gone."""
	filters = {"workflow_status": ("in", PAYING)}
	if names:
		filters["name"] = ("in", list(names))
	if slips:
		filters["salary_slip"] = ("in", list(slips))
	for r in frappe.get_all(DOCTYPE, filters=filters,
	                        fields=["name", "workflow_status", "salary_slip", "employee",
	                                "termination_date"]):
		slip = frappe.db.get_value("Isoft Salary Slip", r.salary_slip,
		                           ["docstatus", "payment_entry"], as_dict=True) if r.salary_slip else None
		if not slip or cint(slip.docstatus) != 1:
			frappe.db.set_value(DOCTYPE, r.name, {"workflow_status": APPROVED, "salary_slip": None,
			                                      "payroll_entry": None, "paid_on": None,
			                                      "payment_entry": None}, update_modified=False)
			_reopen_employee(r.employee, r.termination_date)
			continue
		je = frappe.db.get_value("Journal Entry", slip.payment_entry,
		                         ["docstatus", "posting_date"], as_dict=True) if slip.payment_entry else None
		if je and cint(je.docstatus) == 1:
			values = {"workflow_status": PAID, "paid_on": je.posting_date,
			          "payment_entry": slip.payment_entry}
		else:
			values = {"workflow_status": IN_PAYROLL, "paid_on": None, "payment_entry": None}
		if values["workflow_status"] != r.workflow_status:
			frappe.db.set_value(DOCTYPE, r.name, values, update_modified=False)


def close_departed():
	"""Daily: an employee whose settlement a payroll is paying becomes Left once the
	termination date has passed (:func:`_close_employee` left them Active until then)."""
	for r in frappe.get_all(DOCTYPE, filters={"workflow_status": ("in", PAYING),
	                                          "termination_date": ("<", getdate(nowdate()))},
	                        fields=["employee", "termination_date"]):
		if frappe.db.get_value("Employee", r.employee, "status") == "Active":
			_close_employee(r.employee, r.termination_date)
	frappe.db.commit()


def _close_employee(employee, termination_date):
	"""The employee leaves on the termination date, as a finalised settlement does.

	Before that date only the relieving date is recorded: ERPNext refuses attendance for an
	employee who is not Active, and the final days are still worked. :func:`close_departed`
	marks them Left the day after."""
	if not employee or not frappe.db.exists("Employee", employee):
		return
	emp = frappe.get_doc("Employee", employee)
	term = getdate(termination_date)
	left = term < getdate(nowdate())            # the termination date has passed
	recorded = emp.relieving_date and getdate(emp.relieving_date) == term
	if recorded and (emp.status == "Left" or not left):
		return
	if not left:
		frappe.db.set_value("Employee", employee, "relieving_date", term)
		return
	emp.relieving_date = term
	emp.status = "Left"
	emp.flags.ignore_permissions = True
	frappe.db.savepoint("fs_close_employee")
	try:
		emp.save()
	except frappe.ValidationError as exc:
		frappe.db.rollback(save_point="fs_close_employee")
		# ERPNext refuses Left while other employees still report to this one. The
		# employment HAS ended and the payroll must not stop on it: record the dates and
		# say on the employee why the usual checks were not applied.
		frappe.db.set_value("Employee", employee, {"status": "Left",
		                                           "relieving_date": getdate(termination_date)})
		frappe.get_doc({"doctype": "Comment", "comment_type": "Comment",
		                "reference_doctype": "Employee", "reference_name": employee,
		                "content": _("Marked Left on {0} by the salary slip paying the final "
		                             "settlement. ERPNext reported: {1}").format(
			                frappe.utils.formatdate(termination_date),
			                frappe.utils.strip_html(str(exc)))}).insert(ignore_permissions=True)


def _reopen_employee(employee, termination_date):
	if not employee or not frappe.db.exists("Employee", employee):
		return
	emp = frappe.get_doc("Employee", employee)
	if emp.relieving_date and getdate(emp.relieving_date) == getdate(termination_date):
		if emp.status != "Left":
			frappe.db.set_value("Employee", employee, "relieving_date", None)
			return
		emp.status = "Active"
		emp.relieving_date = None
		emp.flags.ignore_permissions = True
		emp.save()


def assert_not_in_approved_payroll(name):
	"""An approved settlement on the draft slip of a payroll sent for approval (or approved)
	is what that approver signed: it cannot change until the payroll goes back."""
	rows = frappe.db.sql(
		"""select s.name slip, s.payroll_entry, e.status
		from `tabIsoft Salary Slip` s join `tabIsoft Payroll Entry` e on e.name = s.payroll_entry
		where s.docstatus = 0 and s.final_settlement = %s and e.status in %s limit 1""",
		(name, ("Pending Approval", "Approved")), as_dict=True)
	if rows:
		frappe.throw(
			_("Final settlement {0} is on salary slip {1} of payroll {2}, which is {3}. Reject or "
			  "cancel that payroll first, then change the settlement.").format(
				name, rows[0].slip, rows[0].payroll_entry, _(rows[0].status)),
			title=_("Settlement Locked"))


def payroll_info(name):
	"""The salary slip and payroll paying a settlement, for the settlement screen."""
	return frappe.db.get_value(DOCTYPE, name, ["salary_slip", "payroll_entry", "paid_on",
	                                           "payment_entry"], as_dict=True) or {}
