# Copyright (c) 2026, ISOFT LDA
# For license information, please see license.txt
"""Final settlement paid by the payroll (HR request "FINAL SETTLEMENT", December 2026).

1. The vested leave not taken carries its vacation allowance: base × vacation allowance %,
   less any vacation allowance a salary slip already paid that year.
2. An APPROVED settlement is fetched by the salary payroll whose period ends on or after
   its termination date. It replaces that month's salary (HR/Finance): the slip pays the
   settlement alone, in rows of its own booked on the existing accounts.
3. The receipt prints it in its own block; total to receive = net salary + net settlement.
Submitting the slip makes it In Payroll and the employee Left, paying it makes it Paid,
cancelling gives both back.
"""

from unittest import mock

import frappe
from frappe.utils import add_days, add_months, flt, get_first_day, get_last_day, getdate, nowdate

from isoft_angola_hr.isoft_angola_hr import api
from isoft_angola_hr.isoft_angola_hr.payroll import engine, recibo
from isoft_angola_hr.isoft_angola_hr.payroll import settlement as fs
from isoft_angola_hr.isoft_angola_hr.payroll.test_p0_integration import PREFIX
from isoft_angola_hr.isoft_angola_hr.payroll.test_p46_final_readiness import ReadinessFixture
from isoft_angola_hr.isoft_angola_hr.services import payroll_reconciliation as recon
from isoft_angola_hr.isoft_angola_hr.services import payroll_workflow as wf
from isoft_angola_hr.isoft_angola_hr.services import settlement_pay
from isoft_angola_hr.isoft_angola_hr.payroll.testing_guard import (  # noqa: F401
	require_isolated_site as setUpModule)  # database-writing tests: isolated sites only

#: HR's example (the PDF): Nadia, base 120 000, 22 vested days not taken.
NADIA = {
	"base": 120000, "food_allowance": 0, "transport_allowance": 0,
	"joining_date": "2020-03-01", "termination_date": "2027-01-02",
	"period_start": "2026-12-23", "period_end": "2027-01-02",
	"period_days": 26, "days_worked": 9, "salary_method": "company_divisor", "salary_divisor": 26,
	"vested_untaken_days": 22, "leave_divisor": 22, "leave_vested": True,
	"ferias_rate": 50, "natal_rate": 50, "reason_key": "resignation_with_notice",
	"notice_given_days": 30, "notice_required_days": 30,
}


class SettlementPayrollFixture(ReadinessFixture):
	def new_settlement(self, approve=True, **values):
		term = values.pop("termination_date", add_days(self.end, -10))
		data = {
			"doctype": settlement_pay.DOCTYPE, "employee": self.employee.name,
			"company": self.company, "date_of_joining": "2020-01-01",
			"termination_date": term, "reason_key": "resignation_with_notice",
			"notice_required_days": 30, "notice_given_days": 30,
			"base": 200000, "food_allowance": 30000, "transport_allowance": 30000,
			"salary_period_start": self.start, "salary_period_end": term,
			"salary_days_worked": 10, "period_days": 22, "salary_method": "company_divisor",
			"salary_days": 26, "leave_days": 22, "vested_untaken_days": 10,
			"ferias_rate": 50, "natal_rate": 50, "recover_advance": 1,
			"calc_version": fs.CALC_VERSION, "workflow_status": "Draft", "notes": PREFIX,
		}
		data.update(values)
		doc = frappe.get_doc(data).insert(ignore_permissions=True)
		if approve:
			frappe.db.set_value(settlement_pay.DOCTYPE, doc.name, {
				"workflow_status": "Approved", "approved_by": "Administrator"})
			doc.reload()
		return doc

	def slip_of(self, entry):
		return frappe.get_doc("Isoft Salary Slip", wf.slip_rows(entry)[0]["name"])

	def state(self, doc):
		return frappe.db.get_value(settlement_pay.DOCTYPE, doc.name, ["workflow_status", "salary_slip"])

	def employee_state(self):
		return frappe.db.get_value("Employee", self.employee.name, ["status", "relieving_date"])


# --------------------------------------------------------------------------- #
# 1. The vested leave allowance
# --------------------------------------------------------------------------- #
class TestVestedLeaveAllowance(SettlementPayrollFixture):
	def compute(self, **values):
		return fs.compute(dict(NADIA, company=self.company, **values))

	def line(self, res, key):
		return [ln for ln in res["lines"] if ln["key"] == key]

	def test_hr_example_is_half_the_base(self):
		res = self.compute()
		allowance = self.line(res, "leave_vested_allowance")[0]
		self.assertEqual(allowance["amount"], 60000)
		self.assertEqual(allowance["section"], fs.SEC_LEAVE)
		self.assertEqual(allowance["formula"], "120,000.00 × 50.00%")
		self.assertIn("238.º", allowance["article"])
		# taxed like Férias: in IRT, outside the INSS base
		self.assertTrue(allowance["irt_taxable"])
		self.assertFalse(allowance["inss_base"])
		self.assertEqual(self.line(res, "leave_vested")[0]["amount"], 120000)
		self.assertEqual(res["inss_base"], flt(41538.46 + 120000, 2))

	def test_an_allowance_already_paid_this_year_is_deducted(self):
		res = self.compute(vacation_allowance_paid=45000)
		allowance = self.line(res, "leave_vested_allowance")[0]
		self.assertEqual(allowance["amount"], 15000)
		self.assertIn("already paid", allowance["formula"])
		res = self.compute(vacation_allowance_paid=80000)
		self.assertEqual(self.line(res, "leave_vested_allowance")[0]["amount"], 0)

	def test_no_vested_leave_no_allowance(self):
		self.assertFalse(self.line(self.compute(vested_untaken_days=0), "leave_vested_allowance"))
		self.assertFalse(self.line(self.compute(leave_vested=False), "leave_vested_allowance"))

	def test_the_saved_settlement_stores_it(self):
		doc = self.new_settlement(approve=False)
		self.assertEqual(flt(doc.vested_leave_allowance), 100000)   # 200 000 × 50 %


# --------------------------------------------------------------------------- #
# 2. Paid by the payroll, instead of the month's salary
# --------------------------------------------------------------------------- #
class TestPaidByThePayroll(SettlementPayrollFixture):
	def test_the_slip_pays_the_settlement_instead_of_the_salary(self):
		doc = self.new_settlement()
		slip = self.slip_of(self.calculated_entry())
		earn = {e.abbr: flt(e.amount) for e in slip.earnings if flt(e.amount)}
		ded = {d.abbr: flt(d.amount) for d in slip.deductions if flt(d.amount)}
		self.assertFalse({"SB", "SDA", "SDT", "HEX"} & set(earn), earn)
		self.assertFalse({"CTSS3", "IRT", "ADT"} & set(ded), ded)
		self.assertTrue(set(earn) <= engine.FS_ABBRS and set(ded) <= engine.FS_ABBRS)
		self.assertEqual(flt(sum(earn.values()), 2), flt(doc.total_gross, 2))
		self.assertEqual((ded["FSS"], ded["FSI"]), (flt(doc.inss_amount), flt(doc.irt_amount)))
		self.assertEqual(flt(slip.net_pay, 2), flt(doc.net_payable, 2))
		self.assertEqual(slip.final_settlement, doc.name)
		self.assertEqual(flt(slip.fs_net, 2), flt(doc.net_payable, 2))
		self.assertEqual(flt(slip.payment_days), 0)
		self.assertEqual(flt(slip.irt_amount, 2), flt(doc.irt_amount, 2))
		self.assertEqual(flt(slip.ss_employee_amount, 2), flt(doc.inss_amount, 2))
		# the vacation allowances on Férias, the rest of the earnings on the salary
		self.assertEqual(earn["FSF"], flt(doc.vested_leave_allowance + doc.vacation_allowance, 2))
		self.assertEqual(earn["FSN"], flt(doc.christmas_bonus, 2))
		# a draft does not take it yet
		self.assertEqual(self.state(doc), ("Approved", None))

	def add_mode_settlement(self):
		"""HR's case: leaves on the 2nd of next month, paid with this month's payroll."""
		term = add_days(self.end, 2)
		return self.new_settlement(termination_date=term, salary_period_start=add_days(self.end, 1),
		                           salary_period_end=term, salary_days_worked=2)

	def test_every_approved_settlement_is_fetched_whatever_its_termination_date(self):
		# HR: "the system has to fetch all with approved status". The salary days come
		# after this period, so the month's salary is paid as usual AND the settlement.
		doc = self.add_mode_settlement()
		slip = self.slip_of(self.calculated_entry())
		self.assertEqual(slip.final_settlement, doc.name)
		earn = {e.abbr: flt(e.amount) for e in slip.earnings if flt(e.amount)}
		self.assertEqual(earn["SB"], 200000)                      # the full month's salary
		self.assertTrue({"FSB", "FSF"} <= set(earn))
		self.assertEqual(flt(slip.fs_net, 2), flt(doc.net_payable, 2))
		self.assertGreater(flt(slip.payment_days), 0)
		# the salary part is exactly what the employee is paid without a settlement
		frappe.db.set_value(settlement_pay.DOCTYPE, doc.name, "workflow_status", "Draft")
		rows = api.payroll_preview(self.company, self.start, self.end)
		mine = [r for r in rows if r["employee"] == self.employee.name][0]
		self.assertFalse(mine.get("settlement"))
		self.assertEqual(flt(mine["net_pay"], 2), flt(slip.net_pay - doc.net_payable, 2))

	def test_the_add_mode_preview_receipt_and_next_payroll(self):
		doc = self.add_mode_settlement()
		rows = api.payroll_preview(self.company, self.start, self.end)
		mine = [r for r in rows if r["employee"] == self.employee.name][0]
		self.assertEqual(mine["settlement"]["mode"], settlement_pay.ADD)
		self.assertEqual(mine["base"], 200000)
		self.assertEqual(mine["settlement_net"], flt(doc.net_payable, 2))
		entry = self.posted_entry()
		slip = self.slip_of(entry)
		self.assertEqual(flt(mine["net_pay"], 2), flt(slip.net_pay, 2))
		s = recibo.get_context(slip)["summary"]
		self.assertGreater(s["net"], 0)
		self.assertEqual(flt(s["net"] + s["fs_net"], 2), s["to_receive"])
		self.assertEqual(s["to_receive"], flt(slip.net_pay, 2))
		self.assertEqual(self.state(doc), ("In Payroll", slip.name))
		# still working until the termination date: Active, the relieving date recorded
		self.assertEqual(self.employee_state(), ("Active", getdate(doc.termination_date)))
		# the next payroll has nothing left to pay: the settlement paid those days
		nstart = get_first_day(add_months(self.start, 1))
		nend = get_last_day(nstart)
		rows = api.payroll_preview(self.company, nstart, nend)
		self.assertFalse([r for r in rows if r["employee"] == self.employee.name])
		from isoft_angola_hr.isoft_angola_hr.services import payroll_readiness as readiness
		self.assertNotIn(self.employee.name,
		                 {e.name for e in readiness._eligible_employees(self.company, nstart, nend)})
		nxt = frappe.get_doc({"doctype": "Isoft Payroll Entry", "company": self.company,
		                      "posting_date": nend, "start_date": nstart, "end_date": nend,
		                      "payroll_group": PREFIX})
		nxt.insert(ignore_permissions=True)
		frappe.set_user(self.users["officer"])
		nxt.fill_employees()
		frappe.set_user("Administrator")
		self.assertNotIn(self.employee.name, [r.employee for r in nxt.employees])
		with self.assertRaises(frappe.ValidationError) as cm:   # and the slip itself refuses
			settlement_pay.assert_not_settled(frappe.get_doc({
				"doctype": "Isoft Salary Slip", "employee": self.employee.name, "run_type": "Salary",
				"company": self.company, "start_date": nstart, "end_date": nend}))
		self.assertIn(doc.name, str(cm.exception))
		# Left the day after the termination date
		with mock.patch.object(settlement_pay, "nowdate", return_value=str(add_days(doc.termination_date, 1))):
			settlement_pay.close_departed()
		self.assertEqual(self.employee_state(), ("Left", getdate(doc.termination_date)))

	def test_an_advance_is_deducted_from_the_salary_when_the_settlement_is_paid_on_top(self):
		"""HR, December 2026: an advance could not be entered for an employee with a final
		settlement. Paid on top of a normal month's salary (ADD), the advance comes off
		that salary; the settlement's own net is unchanged."""
		doc = self.add_mode_settlement()
		without = [r for r in api.payroll_preview(self.company, self.start, self.end)
		           if r["employee"] == self.employee.name][0]
		inputs = frappe.as_json({self.employee.name: {"overtime_hours": 0, "adiantamento": 15000}})
		mine = [r for r in api.payroll_preview(self.company, self.start, self.end, inputs=inputs)
		        if r["employee"] == self.employee.name][0]
		self.assertEqual(mine["settlement"]["mode"], settlement_pay.ADD)
		self.assertEqual(mine["adiantamento"], 15000)
		self.assertEqual(flt(without["net_pay"] - mine["net_pay"], 2), 15000)
		self.assertEqual(mine["settlement_net"], flt(doc.net_payable, 2))

		entry = self.make_entry(employees=[{
			"employee": self.employee.name, "employee_name": self.employee.employee_name,
			"salary_profile": self.profile.name, "adiantamento": 15000}])
		frappe.set_user(self.users["officer"])
		entry.create_salary_slips()
		frappe.set_user("Administrator")
		slip = self.slip_of(entry)
		ded = {d.abbr: flt(d.amount) for d in slip.deductions if flt(d.amount)}
		self.assertEqual(ded.get("ADT"), 15000)
		self.assertEqual(flt(slip.fs_net, 2), flt(doc.net_payable, 2))
		self.assertEqual(flt(slip.net_pay, 2), flt(mine["net_pay"], 2))

	def test_an_advance_is_still_refused_when_the_settlement_replaces_the_month(self):
		self.new_settlement()
		inputs = frappe.as_json({self.employee.name: {"overtime_hours": 0, "adiantamento": 15000}})
		mine = [r for r in api.payroll_preview(self.company, self.start, self.end, inputs=inputs)
		        if r["employee"] == self.employee.name][0]
		self.assertEqual(mine["settlement"]["mode"], settlement_pay.REPLACE)
		self.assertEqual(flt(mine["adiantamento"]), 0, "nothing typed counts in REPLACE mode")
		entry = self.make_entry(employees=[{
			"employee": self.employee.name, "employee_name": self.employee.employee_name,
			"salary_profile": self.profile.name, "adiantamento": 15000}])
		frappe.set_user(self.users["officer"])
		try:
			with self.assertRaisesRegex(frappe.ValidationError, "Clear"):
				entry.create_salary_slips()
		finally:
			frappe.set_user("Administrator")
		frappe.clear_messages()

	def test_salary_days_starting_inside_the_period_are_refused(self):
		self.new_settlement(salary_period_start=add_days(self.start, 5))
		with self.assertRaises(settlement_pay.SettlementNotPayable):
			settlement_pay.pay_mode(frappe.get_all(settlement_pay.DOCTYPE,
			                                       filters={"employee": self.employee.name,
			                                                "workflow_status": "Approved"},
			                                       pluck="name")[0], self.start, self.end)
		rows = api.payroll_preview(self.company, self.start, self.end)
		mine = [r for r in rows if r["employee"] == self.employee.name][0]
		self.assertTrue(mine.get("blocked"))

	def test_a_draft_or_cancelled_settlement_is_not_paid(self):
		self.new_settlement(approve=False)
		slip = self.slip_of(self.calculated_entry())
		self.assertFalse(slip.final_settlement)

	def test_the_receipt_prints_it_in_its_own_block(self):
		doc = self.new_settlement()
		slip = self.slip_of(self.calculated_entry())
		ctx = recibo.get_context(slip)
		self.assertTrue(ctx["reconciles"])
		block = ctx["settlement"]
		self.assertTrue(block["show"])
		self.assertEqual(block["gross"], flt(doc.total_gross, 2))
		self.assertEqual(block["net"], flt(doc.net_payable, 2))
		labels = [ln["label"] for ln in block["lines"]]
		self.assertTrue(labels[0].startswith("Gross settlement"))
		self.assertEqual(labels[1:3], ["INSS", "IRT"])
		self.assertFalse(ctx["earnings"])       # no salary lines that month
		s = ctx["summary"]
		self.assertEqual(s["fs_net"], flt(doc.net_payable, 2))
		self.assertEqual(flt(s["net"] + s["retro_net"] + s["fs_net"], 2), flt(slip.net_pay, 2))
		self.assertEqual(s["to_receive"], flt(slip.net_pay, 2))
		from isoft_angola_hr.isoft_angola_hr.install import payslip_template
		html = frappe.render_template(payslip_template()[0], {"doc": slip})
		self.assertIn("Final Settlement", html)
		self.assertIn("Net Final Settlement", html)
		self.assertIn(frappe.utils.fmt_money(slip.net_pay, 2), html)

	def test_approved_then_in_payroll_then_paid_then_back(self):
		doc = self.new_settlement()
		entry = self.posted_entry()
		slip = self.slip_of(entry)
		self.assertEqual(self.state(doc), ("In Payroll", slip.name))
		# the employee has left on the termination date (until it has passed, the relieving
		# date is recorded and they stay Active so their attendance can still be recorded)
		left = getdate(doc.termination_date) < getdate(nowdate())
		self.assertEqual(self.employee_state(),
		                 ("Left" if left else "Active", getdate(doc.termination_date)))
		# booked on the existing accounts
		je = slip.journal_entry
		earn = {e.abbr: flt(e.amount) for e in slip.earnings}

		mapped = {r.abbr: r.account for r in frappe.get_single("Isoft HR Settings").component_accounts}

		def debit(abbr):
			return flt(frappe.db.sql("""select sum(debit) from `tabJournal Entry Account`
				where parent=%s and account=%s""", (je, mapped[abbr]))[0][0], 2)
		self.assertEqual(debit("SB"), flt(earn.get("FSB", 0) + earn.get("FSC", 0), 2))
		self.assertEqual(debit("SFE"), flt(earn["FSF"], 2))
		self.assertEqual(debit("SNA"), flt(earn["FSN"], 2))
		lines = [l for l in recon.reconcile(entry)["lines"] if l["key"] != "payment"]
		for l in lines:
			self.assertTrue(l["reconciled"], l)
		# frozen while the payroll pays it
		doc.reload()
		doc.notes = "changed"
		with self.assertRaises(frappe.ValidationError):
			doc.save(ignore_permissions=True)
		with self.assertRaises(frappe.ValidationError):
			api.cancel_settlement(doc.name)
		with self.assertRaises(frappe.ValidationError):
			api.update_settlement(doc.name, {"notes": "x"})
		# paid with the payroll
		frappe.set_user(self.users["finance"])
		api.payroll_action(entry.name, wf.RELEASE_FOR_PAYMENT)
		api.make_bulk_payment_entry(entry.name)
		frappe.set_user("Administrator")
		slip.reload()
		self.assertEqual(self.state(doc)[0], "Paid")
		self.assertEqual(frappe.db.get_value(settlement_pay.DOCTYPE, doc.name, "payment_entry"),
		                 slip.payment_entry)
		# the payment cancelled: In Payroll; the payroll cancelled: Approved, employee back
		frappe.get_doc("Journal Entry", slip.payment_entry).cancel()
		self.assertEqual(self.state(doc)[0], "In Payroll")
		frappe.get_doc("Journal Entry", je).cancel()
		frappe.set_user(self.users["finance"])
		api.cancel_payroll_entry(entry.name)
		frappe.set_user("Administrator")
		self.assertEqual(self.state(doc), ("Approved", None))
		self.assertEqual(self.employee_state(), ("Active", None))

	def test_locked_while_on_a_payroll_sent_for_approval(self):
		doc = self.new_settlement()
		entry = self.approved_entry()
		with self.assertRaises(frappe.ValidationError) as cm:
			api.cancel_settlement(doc.name)
		self.assertIn(entry.name, str(cm.exception))
		with self.assertRaises(frappe.ValidationError):
			api.update_settlement(doc.name, {"notes": "x"})

	def test_a_settlement_that_now_calculates_differently_is_refused(self):
		doc = self.new_settlement()
		# behind the controller's back: the approved net no longer matches the figures
		frappe.db.set_value(settlement_pay.DOCTYPE, doc.name, "vested_untaken_days", 20)
		with self.assertRaises(settlement_pay.SettlementNotPayable):
			settlement_pay.block(doc.name)
		frappe.clear_messages()
		rows = api.payroll_preview(self.company, self.start, self.end)
		mine = [r for r in rows if r["employee"] == self.employee.name][0]
		self.assertTrue(mine.get("blocked"))
		self.assertIn("approve it again", mine.get("exception") or "")
		# and the screen says so before the payroll is run
		flags = api.get_settlement(doc.name)["flags"]
		self.assertEqual(flags[0]["code"], "FS-PAYROLL")
		# in the row and the flag only: the caught refusals queue no pop-up
		self.assertFalse(frappe.message_log)

	def test_an_employee_already_marked_left_is_still_paid(self):
		doc = self.new_settlement()
		frappe.db.set_value("Employee", self.employee.name, {
			"status": "Left", "relieving_date": doc.termination_date})
		rows = api.payroll_preview(self.company, self.start, self.end)
		mine = [r for r in rows if r["employee"] == self.employee.name]
		self.assertTrue(mine)
		self.assertEqual(mine[0]["settlement_net"], flt(doc.net_payable, 2))
		self.assertEqual(flt(mine[0]["net_pay"], 2), flt(doc.net_payable, 2))
		from isoft_angola_hr.isoft_angola_hr.services import payroll_readiness as readiness
		self.assertIn(self.employee.name,
		              {e.name for e in readiness._eligible_employees(self.company, self.start, self.end)})

	def test_the_preview_column_and_the_slip_agree(self):
		doc = self.new_settlement()
		rows = api.payroll_preview(self.company, self.start, self.end)
		mine = [r for r in rows if r["employee"] == self.employee.name][0]
		self.assertEqual(mine["settlement"]["name"], doc.name)
		self.assertEqual(mine["settlement_net"], flt(doc.net_payable, 2))
		self.assertEqual((mine["base"], mine["food"], mine["transport"]), (0, 0, 0))
		slip = self.slip_of(self.calculated_entry())
		self.assertEqual(flt(mine["net_pay"], 2), flt(slip.net_pay, 2))
		keys = [c["key"] for c in api.get_preview_columns()]
		self.assertEqual(keys.index("settlement_net"), keys.index("gross_pay") + 1)

	def test_editing_an_approved_settlement_sends_it_back_to_draft(self):
		doc = self.new_settlement()
		self.assertIn("edit", api.get_settlement(doc.name)["actions"])
		api.update_settlement(doc.name, {"notes": "corrected"})
		self.assertEqual(frappe.db.get_value(settlement_pay.DOCTYPE, doc.name,
		                                     ["workflow_status", "approved_by"]), ("Draft", None))
		slip = self.slip_of(self.calculated_entry())
		self.assertFalse(slip.final_settlement)
