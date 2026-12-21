# Copyright (c) 2026, ISOFT LDA
# Author: Abbass Chokor
# For license information, please see license.txt
"""The payroll control document.

Phase 2 turned this from an operational batch helper into the document that governs the
whole payroll lifecycle. It owns the state (``status``), the audit trail, the approved
snapshot and the duplicate-run controls; the transitions themselves live in
``services/payroll_workflow.py`` so that every rule is defined once.
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt, getdate

from isoft_angola_hr.isoft_angola_hr.doctype.isoft_salary_profile.isoft_salary_profile import (
	get_active_profile,
)
from isoft_angola_hr.isoft_angola_hr.payroll import christmas
from isoft_angola_hr.isoft_angola_hr.services import payroll_workflow as wf
from isoft_angola_hr.isoft_angola_hr.services import permissions as perms


class IsoftPayrollEntry(Document):
	def validate(self):
		# First, before defaults are filled in: the state, the audit stamps and the
		# approval snapshot may only change through payroll_workflow.perform(). Every
		# other save — Desk, REST, frappe.client.* — is refused here, Administrator
		# included. See payroll_workflow.assert_lifecycle_untouched.
		wf.assert_lifecycle_untouched(self)
		self.set_defaults()
		self.validate_period()
		self.validate_no_duplicate_run()

	def set_defaults(self):
		if not self.status:
			self.status = wf.DRAFT
		if not self.prepared_by:
			self.prepared_by = self.owner or frappe.session.user

	def validate_period(self):
		if getdate(self.end_date) < getdate(self.start_date):
			frappe.throw(_("The payroll End Date cannot be before the Start Date."))

	def validate_no_duplicate_run(self):
		"""One live payroll run per company + period + group.

		Two entries covering the same period could each generate and submit slips, and the
		second run would pay everybody a second time. The group field is the escape hatch
		for a company that genuinely runs separate payrolls (e.g. expatriates) in one period.

		The Christmas bonus run shares the December salary run's period, so the rule is per
		run type: one salary run per period, one Christmas bonus run per year.
		"""
		self.run_type = self.run_type or christmas.RUN_SALARY
		if self.run_type == christmas.RUN_CHRISTMAS:
			year = getdate(self.end_date).year
			clash = frappe.db.sql(
				"""select name, status from `tabIsoft Payroll Entry`
				where company=%s and run_type=%s and year(end_date)=%s
				  and ifnull(payroll_group,'')=%s and ifnull(status,'Draft')!='Cancelled'
				  and name!=%s limit 1""",
				(self.company, self.run_type, year, self.payroll_group or "", self.name or ""),
				as_dict=True)
			if clash:
				frappe.throw(
					_("Christmas bonus run {0} ({1}) already exists for {2} in {3}. Cancel it "
					  "before creating another.").format(
						frappe.bold(clash[0].name), _(clash[0].status or wf.DRAFT), year, self.company),
					title=_("Duplicate Payroll Run"))
			return
		clash = frappe.db.sql(
			"""select name, status from `tabIsoft Payroll Entry`
			where company=%s and start_date=%s and end_date=%s
			  and ifnull(run_type,'Salary')='Salary'
			  and ifnull(payroll_group,'')=%s and ifnull(status,'Draft')!='Cancelled'
			  and name!=%s limit 1""",
			(self.company, getdate(self.start_date), getdate(self.end_date),
			 self.payroll_group or "", self.name or ""),
			as_dict=True,
		)
		if clash:
			frappe.throw(
				_("Payroll Entry {0} ({1}) already covers {2} to {3} for {4}. Cancel it, or set a "
				  "different Payroll Group, before creating a second run for the same period.").format(
					frappe.bold(clash[0].name), _(clash[0].status or wf.DRAFT),
					getdate(self.start_date), getdate(self.end_date), self.company),
				title=_("Duplicate Payroll Run"),
			)

	def on_trash(self):
		if wf.state_of(self) not in (wf.DRAFT, wf.CALCULATED, wf.REJECTED, wf.CANCELLED):
			frappe.throw(
				_("A payroll that has been {0} cannot be deleted — cancel it instead so the "
				  "audit trail survives.").format(_(wf.state_of(self))))

	# ------------------------------------------------------------------ #
	# Preparation
	# ------------------------------------------------------------------ #
	@frappe.whitelist()
	def fill_employees(self):
		"""Populate the employees table with active employees (filtered) that have a
		Salary Profile effective in the period."""
		perms.require_action_and_company(perms.PAYROLL_PREPARE, self.company)
		wf.assert_transition(self, wf.CALCULATE)

		bonus = self.run_type == christmas.RUN_CHRISTMAS
		# Suspended employees are kept on the bonus run: the app records no suspension
		# dates, so HR adjusts them by hand (the preview flags them).
		filters = {"status": ("in", ("Active", "Suspended")) if bonus else "Active",
		           "company": self.company}
		for f in ("branch", "department", "designation"):
			if self.get(f):
				filters[f] = self.get(f)

		employees = frappe.get_all("Employee", filters=filters,
		                           fields=["name", "employee_name", "date_of_joining"])
		if not bonus:
			# an approved final settlement keeps its employee on the salary run, even when
			# already marked Left (services/settlement_pay.py)
			from isoft_angola_hr.isoft_angola_hr.services import settlement_pay
			due = settlement_pay.employees_due(self.company, self.end_date) - {e.name for e in employees}
			if due:
				extra = dict(filters, name=("in", list(due)))
				extra.pop("status", None)
				employees += frappe.get_all("Employee", filters=extra,
				                            fields=["name", "employee_name", "date_of_joining"])
			# ...and one whose final days a settlement already paid is not paid again
			settled = settlement_pay.settled_employees(self.company, self.start_date, self.end_date)
			employees = [e for e in employees if e.name not in settled]
		self.set("employees", [])
		count = 0
		skipped = []
		year = getdate(self.end_date).year
		for emp in employees:
			if bonus:
				reason = christmas.exclusion_reason(emp, year)
				if reason:
					skipped.append("{0}: {1}".format(emp.employee_name or emp.name, reason))
					continue
			# Resolved through get_active_profile so an ambiguous salary is reported here
			# rather than silently resolved by arbitrary row order.
			try:
				profile = get_active_profile(emp.name, getdate(self.end_date),
				                             company=self.company, employee_name=emp.employee_name)
			except frappe.ValidationError as exc:
				skipped.append("{0}: {1}".format(emp.employee_name or emp.name,
				                                 frappe.utils.strip_html(str(exc))))
				continue
			if not profile:
				continue
			self.append("employees", {
				"employee": emp.name,
				"employee_name": emp.employee_name,
				"salary_profile": profile.name,
			})
			count += 1
		self.number_of_employees = count
		if skipped:
			frappe.msgprint(
				_("{0} employee(s) were excluded:<br>{1}").format(len(skipped), "<br>".join(skipped)),
				title=_("Employees Excluded"), indicator="orange",
			)
		return count

	@frappe.whitelist()
	def create_salary_slips(self):
		"""Generate the salary slips and move the payroll to Calculated.

		Recalculating is allowed while the payroll is Draft, Calculated or Rejected — and
		refused once anybody has approved it, because the approved numbers must not change
		underneath the approval.
		"""
		perms.require_action_and_company(perms.PAYROLL_CALCULATE, self.company)
		wf.assert_transition(self, wf.CALCULATE)

		created = 0
		for row in self.employees:
			existing = frappe.db.exists(
				"Isoft Salary Slip",
				{"employee": row.employee, "start_date": self.start_date, "end_date": self.end_date,
				 "run_type": self.run_type or christmas.RUN_SALARY, "docstatus": ("<", 2)},
			)
			if existing:
				row.salary_slip = existing
				continue
			slip = frappe.get_doc({
				"doctype": "Isoft Salary Slip",
				"employee": row.employee,
				"company": self.company,
				"posting_date": self.posting_date,
				"start_date": self.start_date,
				"end_date": self.end_date,
				"payroll_entry": self.name,
				"run_type": self.run_type or christmas.RUN_SALARY,
				"salary_profile": row.salary_profile,
				"productivity_bonus": flt(row.productivity_bonus),
				"overtime_hours": row.overtime_hours,
				"adiantamento": flt(row.adiantamento),
				"subsidio_ferias": flt(row.subsidio_ferias),
				"subsidio_natal": flt(row.subsidio_natal),
				"natal_override_reason": row.get("natal_override_reason"),
				"validate_attendance": self.validate_attendance,
				"based_on_timesheet": self.based_on_timesheet,
			})
			slip.insert(ignore_permissions=True)
			row.salary_slip = slip.name
			row.overtime_amount = slip.overtime_amount   # calculated from the hours
			created += 1
		self.salary_slips_created = 1
		self.update_totals()
		wf.perform(self, wf.CALCULATE)
		frappe.msgprint(_("{0} salary slip(s) created.").format(created))
		return created

	@frappe.whitelist()
	def submit_salary_slips(self):
		"""Submit the calculated slips. Allowed once the payroll has been approved —
		submission is the act of turning the approved calculation into payroll documents."""
		perms.require_company(self.company)
		state = wf.state_of(self)
		if state not in (wf.APPROVED, wf.POSTED, wf.PAYMENT_READY):
			frappe.throw(
				_("The payroll has not been approved yet. Salary slips may only be submitted "
				  "after approval — current state: {0}.").format(_(state)),
				title=_("Not Approved"))
		perms.require(perms.PAYROLL_POST)
		# Submitting the slips is the first act of posting: Finance, never the preparer.
		wf.check_actor(self, wf.POST)

		submitted = 0
		with wf.unlocked():
			for row in self.employees:
				if not row.salary_slip:
					continue
				slip = frappe.get_doc("Isoft Salary Slip", row.salary_slip)
				if slip.docstatus == 0:
					# Submitted by the application on behalf of an action the capability
					# layer has already authorised (payroll.post, the Finance rule, the
					# preparer rule, the approved state). Requiring the raw DocType
					# `submit` right on top would force every Finance user to hold HR-side
					# document permissions — the same reasoning as the Journal Entries.
					slip.flags.ignore_permissions = True
					slip.submit()
					submitted += 1
			self.salary_slips_submitted = 1
			self.update_totals()
			self.save(ignore_permissions=True)
		frappe.msgprint(_("{0} salary slip(s) submitted.").format(submitted))
		return submitted

	def update_totals(self):
		total = 0.0
		for row in self.employees:
			if row.salary_slip:
				row.net_pay = flt(frappe.db.get_value("Isoft Salary Slip", row.salary_slip, "net_pay"))
				total += row.net_pay
		self.total_net_pay = total
		self.number_of_employees = len(self.employees)

	# ------------------------------------------------------------------ #
	# Review
	# ------------------------------------------------------------------ #
	def approval_summary(self):
		"""Everything an approver must see on one screen (section 22 of the brief)."""
		rows = wf.slip_rows(self)
		totals = wf.compute_totals(self, rows=rows)
		previous = self.previous_entry_totals()
		return {
			"name": self.name,
			"company": self.company,
			"status": wf.state_of(self),
			"start_date": str(getdate(self.start_date)),
			"end_date": str(getdate(self.end_date)),
			"totals": totals,
			"previous": previous,
			"difference": {
				k: flt(totals.get(k, 0) - (previous or {}).get(k, 0), 2)
				for k in ("gross", "employee_inss", "employer_inss", "irt", "net", "employer_cost")
			} if previous else None,
			"draft_slips": len([r for r in rows if cint(r["docstatus"]) == 0]),
			"submitted_slips": len([r for r in rows if cint(r["docstatus"]) == 1]),
			"negative_net": len([r for r in rows if flt(r["net_pay"]) < 0]),
			"run_type": self.run_type or christmas.RUN_SALARY,
			# a Christmas bonus HR changed by hand, with the reason, for the approver
			"christmas_overrides": [
				{"employee": r.employee, "employee_name": r.employee_name,
				 "amount": flt(r.subsidio_natal), "reason": r.natal_override_reason}
				for r in frappe.get_all("Isoft Salary Slip",
				                        filters={"payroll_entry": self.name, "docstatus": ("<", 2),
				                                 "natal_override_reason": ("is", "set")},
				                        fields=["employee", "employee_name", "subsidio_natal",
				                                "natal_override_reason"])
			] if self.run_type == christmas.RUN_CHRISTMAS else [],
			"approved": {
				"employees": cint(self.approved_employees),
				"gross": flt(self.approved_gross), "net": flt(self.approved_net),
				"irt": flt(self.approved_irt),
				"employee_inss": flt(self.approved_employee_inss),
				"employer_inss": flt(self.approved_employer_inss),
				"employer_cost": flt(self.approved_employer_cost),
				"fingerprint": self.approval_fingerprint,
			} if self.approval_fingerprint else None,
			"audit": {f: self.get(f) for f in (
				"prepared_by", "prepared_at", "submitted_by", "submitted_at", "approved_by",
				"approved_at", "rejected_by", "rejected_at", "rejection_reason", "posted_by",
				"posted_at", "payment_authorized_by", "payment_authorized_at", "paid_at",
				"closed_by", "closed_at", "cancelled_by", "cancelled_at",
				"exported_by", "exported_at", "export_count")},
			"allowed_actions": wf.allowed_actions(self),
			"next_step": wf.next_step(self),
			# Finance buttons (post, submit slips, pay, bank file) are rendered from these,
			# not from the state alone, so an HR user never sees an action the server
			# would refuse. Every endpoint re-checks.
			"finance": wf.finance_flags(self),
		}

	def previous_entry(self):
		"""The previous payroll run of the same company and run type: a salary run is
		compared with the last salary run, never with a Christmas bonus."""
		prev = frappe.db.sql(
			"""select name from `tabIsoft Payroll Entry`
			where company=%s and end_date < %s and ifnull(status,'Draft') not in ('Cancelled','Draft')
			  and ifnull(run_type,'Salary') = %s and name != %s
			order by end_date desc limit 1""",
			(self.company, getdate(self.start_date), self.run_type or christmas.RUN_SALARY,
			 self.name or ""), as_dict=True)
		return prev[0].name if prev else None

	def previous_entry_totals(self):
		"""Totals of the previous payroll run of the same company, for the difference line."""
		prev = self.previous_entry()
		if not prev:
			return None
		return wf.compute_totals(frappe.get_doc("Isoft Payroll Entry", prev))
