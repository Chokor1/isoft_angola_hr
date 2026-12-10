# Copyright (c) 2026, ISOFT LDA
# Author: Abbass Chokor
# For license information, please see license.txt
"""Does the payroll the company calculated equal the payroll it booked and paid?

Payroll can be perfectly calculated and still be wrong in the books: an entry cancelled
without the slip noticing, a payment posted for a different amount, a liability that
never made it to the ledger. This module compares the two sides for a payroll run:

    salary slips  ⟷  general ledger  ⟷  payments

Each line reconciles or it does not, and the difference is stated. Nothing is corrected
automatically — a reconciliation tool that adjusts the ledger to match its own
expectation is not a reconciliation tool.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt

from isoft_angola_hr.isoft_angola_hr.payroll import engine
from isoft_angola_hr.isoft_angola_hr.services import payroll_workflow as wf

TOLERANCE = 0.01


def _account_map(settings=None):
	s = settings or frappe.get_cached_doc("Isoft HR Settings")
	return {r.abbr: r.account for r in s.get("component_accounts") or [] if r.account}


def _gl_balance(vouchers, account, side):
	"""Net movement on one account across the payroll's own vouchers only.

	Scoped to the vouchers this payroll produced rather than to a date range, so an
	unrelated manual journal on the same account cannot make payroll look unbalanced.
	"""
	if not vouchers or not account:
		return 0.0
	rows = frappe.db.sql(
		"""select sum(debit) d, sum(credit) c from `tabGL Entry`
		where voucher_type = 'Journal Entry' and is_cancelled = 0
		  and account = %s and voucher_no in ({0})""".format(", ".join(["%s"] * len(vouchers))),
		[account] + list(vouchers), as_dict=True)
	row = rows[0] if rows else {}
	return flt(flt(row.get("c")) - flt(row.get("d")), 2) if side == "credit" \
		else flt(flt(row.get("d")) - flt(row.get("c")), 2)


def reconcile(entry):
	"""Reconcile one payroll run. Read-only.

	:returns: dict with a line per check, each carrying expected, actual, difference and
	          whether it reconciles.
	"""
	rows = wf.slip_rows(entry)
	live = [r for r in rows if cint(r["docstatus"]) == 1]
	totals = wf.compute_totals(entry, rows=live)

	accrual_vouchers = sorted({r["journal_entry"] for r in live
	                           if r.get("journal_entry") and _submitted(r["journal_entry"])})
	payment_vouchers = sorted({r["payment_entry"] for r in live
	                           if r.get("payment_entry") and _submitted(r["payment_entry"])})

	settings = frappe.get_cached_doc("Isoft HR Settings")
	accounts = _account_map(settings)
	payables = _payable_accounts(live, settings)

	lines = []

	def line(key, label, expected, actual, note=None):
		difference = flt(flt(actual) - flt(expected), 2)
		lines.append({
			"key": key, "label": label, "expected": flt(expected, 2), "actual": flt(actual, 2),
			"difference": difference, "reconciled": abs(difference) <= TOLERANCE, "note": note,
		})

	line("net_payable", _("Net payroll vs Payroll Payable credited"),
	     totals["net"], sum(_gl_balance(accrual_vouchers, a, "credit") for a in payables),
	     _("Every net salary must appear as a credit to the payable account."))

	# Liabilities. Finance may book several on one account (ITEC, November 2026: employee
	# and employer INSS both on 34921); the account then holds their sum, so they are
	# compared together, once, instead of each against the whole balance.
	liabilities = (
		("employee_inss", _("Employee INSS"), totals["employee_inss"], "CTSS3"),
		("employer_inss", _("Employer INSS"), totals["employer_inss"], "CTSSP"),
		("irt", _("IRT"), totals["irt"], "IRT"),
	)
	single_labels = {"employee_inss": _("Employee INSS vs INSS liability"),
	                 "employer_inss": _("Employer INSS vs employer INSS liability"),
	                 "irt": _("IRT vs IRT liability")}
	groups = {}
	for key, label, expected, abbr in liabilities:
		groups.setdefault(accounts.get(abbr) or ("unmapped:" + abbr), []).append((key, label, expected))
	for account, members in groups.items():
		mapped = account if not account.startswith("unmapped:") else None
		actual = _gl_balance(accrual_vouchers, mapped, "credit")
		if len(members) == 1:
			key, label, expected = members[0]
			line(key, single_labels[key], expected, actual)
		else:
			line("+".join(m[0] for m in members),
			     _("{0} vs their shared liability {1}").format(" + ".join(m[1] for m in members), mapped),
			     sum(flt(m[2]) for m in members), actual,
			     _("These amounts are booked on the same account, so they are compared together."))

	line("employer_inss_expense", _("Employer INSS vs employer INSS expense"),
	     totals["employer_inss"], _gl_balance(accrual_vouchers, accounts.get("CTSSE"), "debit"))

	line("payment", _("Net payroll vs Payroll Payable settled"),
	     totals["net"], sum(_gl_balance(payment_vouchers, a, "debit") for a in payables),
	     _("Payment must clear exactly the payable the accrual booked."))

	# The accrual must balance in its own right.
	debit, credit = _voucher_totals(accrual_vouchers)
	line("accrual_balance", _("Accrual debits vs credits"), debit, credit)

	# F-04: a run booked under an earlier mapping is reported as drift, not silently as a
	# shortfall. The vouchers are never rewritten.
	from isoft_angola_hr.isoft_angola_hr.services import payroll_accounts as pa
	drift = pa.mapping_drift(entry, accrual_vouchers, payment_vouchers, settings) \
		if accrual_vouchers else {"drifted": False, "posted_to_unmapped_accounts": [],
		                          "mapped_accounts_without_postings": [], "components_now_unmapped": []}
	if drift["drifted"]:
		for l in lines:
			if not l["reconciled"]:
				l["note"] = _("{0}The account mapping changed after this payroll was posted "
				              "(posted to: {1}). Compare against the accounts the vouchers hold.").format(
					(l["note"] + " ") if l.get("note") else "",
					", ".join(d["account"] for d in drift["posted_to_unmapped_accounts"]) or "—")

	unposted = [r["employee_name"] or r["employee"] for r in live
	            if not (r.get("journal_entry") and _submitted(r["journal_entry"]))]
	unpaid = [r["employee_name"] or r["employee"] for r in live
	          if flt(r["net_pay"]) > 0 and not (r.get("payment_entry") and _submitted(r["payment_entry"]))]
	drafts = [r["employee_name"] or r["employee"] for r in rows if cint(r["docstatus"]) == 0]

	return {
		"payroll_entry": entry.name,
		"status": wf.state_of(entry),
		"employees": len(live),
		"totals": totals,
		"lines": lines,
		"reconciled": all(l["reconciled"] for l in lines),
		"unposted": unposted,
		"unpaid": unpaid,
		"draft_slips": drafts,
		"accrual_vouchers": accrual_vouchers,
		"payment_vouchers": payment_vouchers,
		"mapping_drift": drift,
	}


def _payable_accounts(rows, settings):
	"""Every account the run's net pay is booked on: each employee's own payroll payable
	account (ITEC's personal 361 accounts), else the Settings one."""
	default = settings.get("payroll_payable_account")
	own = {}
	employees = [r["employee"] for r in rows if r.get("employee")]
	if employees and frappe.get_meta("Employee").has_field("custom_payroll_payable_account"):
		own = dict(frappe.get_all("Employee", filters={"name": ("in", employees)},
		                          fields=["name", "custom_payroll_payable_account"], as_list=True))
	return sorted({own.get(r.get("employee")) or default for r in rows} - {None, ""})


def _submitted(journal_entry):
	return cint(frappe.db.get_value("Journal Entry", journal_entry, "docstatus")) == 1


def _voucher_totals(vouchers):
	if not vouchers:
		return 0.0, 0.0
	row = frappe.db.sql(
		"""select sum(debit) d, sum(credit) c from `tabGL Entry`
		where is_cancelled = 0 and voucher_no in ({0})""".format(", ".join(["%s"] * len(vouchers))),
		list(vouchers), as_dict=True)[0]
	return flt(row.d, 2), flt(row.c, 2)


def assert_ready_to_close(entry):
	"""A payroll may only be closed when it is genuinely finished.

	Closing is what protects a period from further change, so closing an incomplete run
	would freeze exactly the problems that still needed fixing.
	"""
	report = reconcile(entry)

	if report["draft_slips"]:
		frappe.throw(
			_("The payroll cannot be closed: {0} payslip(s) are still drafts ({1}). Submit "
			  "or cancel them first.").format(
				len(report["draft_slips"]), ", ".join(report["draft_slips"][:8])),
			title=_("Payroll Incomplete"))

	if report["unposted"]:
		frappe.throw(
			_("The payroll cannot be closed: {0} payslip(s) have not been posted to the "
			  "ledger ({1}).").format(len(report["unposted"]), ", ".join(report["unposted"][:8])),
			title=_("Accounting Incomplete"))

	failed = [l for l in report["lines"] if not l["reconciled"]]
	if failed:
		frappe.throw(
			_("The payroll does not reconcile with the ledger and cannot be closed:"
			  "<br><br>{0}").format("<br>".join(
				_("• {0}: {1} vs {2} (difference {3})").format(
					l["label"], l["expected"], l["actual"], l["difference"]) for l in failed)),
			title=_("Payroll Does Not Reconcile"))

	# Unpaid employees are reported, not blocked: a company may legitimately close a
	# period while one transfer is still in the banking system.
	if report["unpaid"]:
		frappe.msgprint(
			_("{0} employee(s) have no submitted payment entry: {1}. The payroll is being "
			  "closed with those payments still outstanding.").format(
				len(report["unpaid"]), ", ".join(report["unpaid"][:8])),
			title=_("Payments Outstanding"), indicator="orange")
	return report


@frappe.whitelist()
def payroll_reconciliation(name):
	"""Month-end reconciliation for one payroll run."""
	from isoft_angola_hr.isoft_angola_hr.services import permissions as perms

	perms.require(perms.REPORT_PAYROLL)
	entry = frappe.get_doc("Isoft Payroll Entry", name)
	perms.require_company(entry.company)
	return reconcile(entry)
