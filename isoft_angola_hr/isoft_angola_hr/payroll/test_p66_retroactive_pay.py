# Copyright (c) 2026, ISOFT LDA
# For license information, please see license.txt
"""Retroactive pay (HR request "NEW FEATURE REQUEST IN THE HR MODULE", December 2026).

The calculation is HR's: difference × months, INSS on the total, IRT on (total − INSS) as
one lump sum, net = total − INSS − IRT. A retroactive is Pending until the employee's
next salary slip pays it in a block of its own (accounts: the salary's own); the slip's
submission makes it In Payroll, the slip's payment makes it Paid, cancelling gives it back.
"""

import frappe
from frappe.utils import flt

from isoft_angola_hr.isoft_angola_hr import api
from isoft_angola_hr.isoft_angola_hr.payroll import engine, recibo
from isoft_angola_hr.isoft_angola_hr.payroll.test_p0_integration import PREFIX
from isoft_angola_hr.isoft_angola_hr.payroll.test_p46_final_readiness import ReadinessFixture
from isoft_angola_hr.isoft_angola_hr.services import payroll_reconciliation as recon
from isoft_angola_hr.isoft_angola_hr.services import payroll_workflow as wf
from isoft_angola_hr.isoft_angola_hr.services import retroactive
from isoft_angola_hr.isoft_angola_hr.payroll.testing_guard import (  # noqa: F401
	require_isolated_site as setUpModule)  # database-writing tests: isolated sites only

#: HR's worked example (the PDF): Mbala, 105 000 → 110 000 + 5 000 + 5 000, Jan–Nov 2026.
PDF_EXAMPLE = {"old_base": 105000, "new_base": 110000, "new_food_allowance": 5000,
               "new_transport_allowance": 5000, "from_date": "2026-01-01", "to_date": "2026-11-30"}

#: The fixture's own rise: 180 000 / 25 000 / 25 000 → its profile 200 000 / 30 000 / 30 000.
RISE = {"old_base": 180000, "old_food_allowance": 25000, "old_transport_allowance": 25000,
        "new_base": 200000, "new_food_allowance": 30000, "new_transport_allowance": 30000,
        "from_date": "2025-01-01", "to_date": "2025-06-30"}


class RetroFixture(ReadinessFixture):
	def new_retro(self, **values):
		data = dict(RISE, employee=self.employee.name, notes=PREFIX)
		data.update(values)
		doc = frappe.get_doc(dict(data, doctype=retroactive.DOCTYPE))
		doc.insert(ignore_permissions=True)
		return doc

	def slip_of(self, entry):
		return frappe.get_doc("Isoft Salary Slip", wf.slip_rows(entry)[0]["name"])

	def status(self, retro):
		return frappe.db.get_value(retroactive.DOCTYPE, retro.name, ["status", "salary_slip"])


class TestCalculation(RetroFixture):
	def calc(self, **values):
		return retroactive.calculate(dict(PDF_EXAMPLE, employee=self.employee.name, **values))

	def test_the_pdf_example(self):
		r = self.calc(difference=15000)
		self.assertEqual(r["months"], 11)
		self.assertEqual(r["difference"], 15000)
		self.assertEqual(r["total_retro"], 165000)
		self.assertEqual(r["inss_amount"], 4950)
		self.assertEqual(r["taxable_amount"], 160050)
		self.assertEqual(r["irt_amount"], 14108)          # 12 500 + (160 050 − 150 000) × 16 %
		self.assertEqual(r["net_amount"], 145942)
		self.assertEqual(r["employer_inss_amount"], 13200)  # 8 %, a company cost
		self.assertEqual((r["retro_base"], r["retro_food"], r["retro_transport"]), (55000, 55000, 55000))

	def test_a_typed_difference_must_match_the_salaries(self):
		with self.assertRaises(frappe.ValidationError) as cm:
			self.calc(difference=20000)
		self.assertIn("does not match", str(cm.exception))
		self.assertEqual(self.calc(difference="")["difference"], 15000)  # blank: calculated

	def test_a_cut_or_no_rise_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self.calc(new_food_allowance=0, new_transport_allowance=0, new_base=105000)
		with self.assertRaises(frappe.ValidationError):
			self.calc(old_food_allowance=10000)   # food went down 10 000 → 5 000

	def test_months(self):
		m = retroactive.months_between
		self.assertEqual(m("2026-01-01", "2026-11-30"), 11)
		self.assertEqual(m("2025-12-23", "2026-11-22"), 11)   # ITEC's 23rd–22nd cycle
		self.assertEqual(m("2026-01-01", "2026-01-15"), 0.5)
		self.assertEqual(m("2026-02-01", "2026-02-28"), 1)

	def test_a_foreign_national_pays_no_inss(self):
		orig = engine.inss_exempt
		engine.inss_exempt = lambda employee: 1
		self.addCleanup(setattr, engine, "inss_exempt", orig)
		r = self.calc()
		self.assertEqual((r["inss_amount"], r["employer_inss_amount"]), (0, 0))
		self.assertEqual(r["taxable_amount"], 165000)

	def test_overlapping_periods_are_refused(self):
		self.new_retro()
		with self.assertRaises(frappe.ValidationError) as cm:
			self.new_retro(from_date="2025-06-01", to_date="2025-08-31")
		self.assertIn("overlaps", str(cm.exception))
		self.new_retro(from_date="2025-07-01", to_date="2025-08-31")  # adjacent is fine

	def test_defaults_bring_the_allowances_of_the_same_situation(self):
		# not ticked: the profile still holds the previous salary
		d = retroactive.defaults(self.employee.name, 0)
		self.assertEqual((d["old_base"], d["old_food_allowance"], d["old_transport_allowance"]),
		                 (200000, 30000, 30000))
		self.assertIsNone(d["new_base"])
		# ticked: the profile holds the new salary; the previous one is the profile before it
		self._track(frappe.get_doc({
			"doctype": "Isoft Salary Profile", "employee": self.employee.name,
			"company": self.company, "from_date": "2019-01-01", "to_date": "2019-12-31",
			"base": 150000, "food_allowance": 20000, "transport_allowance": 15000,
		}).insert(ignore_permissions=True))
		d = retroactive.defaults(self.employee.name, 1)
		self.assertEqual((d["new_base"], d["new_food_allowance"], d["new_transport_allowance"]),
		                 (200000, 30000, 30000))
		self.assertEqual((d["old_base"], d["old_food_allowance"], d["old_transport_allowance"]),
		                 (150000, 20000, 15000))

	def test_the_api_saves_pending_and_cancels(self):
		frappe.set_user(self.users["officer"])
		doc = api.save_retroactive(frappe.as_json(dict(RISE, employee=self.employee.name)))
		self.assertEqual(doc["status"], retroactive.PENDING)
		self.assertEqual(doc["net_amount"], flt(doc["total_retro"] - doc["inss_amount"] - doc["irt_amount"], 2))
		rows = api.list_retroactives(company=self.company, employee=self.employee.name)
		self.assertEqual([r["name"] for r in rows], [doc["name"]])
		self.assertEqual(api.cancel_retroactive(doc["name"])["status"], retroactive.CANCELLED)
		frappe.set_user("Administrator")


class TestPaidWithTheSalary(RetroFixture):
	def test_the_slip_carries_the_retroactive_in_its_own_rows(self):
		retro = self.new_retro()
		entry = self.calculated_entry()
		slip = self.slip_of(entry)
		earn = {e.abbr: e.amount for e in slip.earnings}
		ded = {d.abbr: d.amount for d in slip.deductions}
		self.assertEqual((earn["RSB"], earn["RSA"], earn["RST"]),
		                 (retro.retro_base, retro.retro_food, retro.retro_transport))
		self.assertEqual((ded["RSS"], ded["RIRT"]), (retro.inss_amount, retro.irt_amount))
		self.assertEqual(slip.retroactive_pays, retro.name)
		self.assertEqual(slip.retro_net, retro.net_amount)
		# the salary itself is calculated exactly as without the retroactive
		salary_net = flt(slip.net_pay - retro.net_amount, 2)
		salary_irt = flt(ded["IRT"])
		self.assertEqual(flt(slip.irt_amount, 2), flt(salary_irt + retro.irt_amount, 2))
		self.assertEqual(flt(slip.ss_employee_amount, 2), flt(ded["CTSS3"] + retro.inss_amount, 2))
		self.assertEqual(flt(slip.gross_pay - slip.total_deduction, 2), flt(slip.net_pay, 2))
		self.assertGreater(salary_net, 0)
		# drafts do not take it yet
		self.assertEqual(self.status(retro)[0], retroactive.PENDING)

	def test_the_receipt_prints_net_salary_plus_net_retroactive(self):
		retro = self.new_retro()
		slip = self.slip_of(self.calculated_entry())
		ctx = recibo.get_context(slip)
		self.assertTrue(ctx["reconciles"])
		self.assertTrue(ctx["retro"]["show"])
		self.assertEqual(len(ctx["retro"]["lines"]), 5)
		# the earnings table is the salary alone
		self.assertEqual(flt(ctx["total_earnings"], 2), flt(slip.gross_pay - retro.total_retro, 2))
		s = ctx["summary"]
		self.assertEqual(s["retro_net"], retro.net_amount)
		self.assertEqual(flt(s["net"] + s["retro_net"], 2), flt(slip.net_pay, 2))
		self.assertEqual(s["to_receive"], flt(slip.net_pay, 2))
		self.assertEqual(flt(s["irt"] + retro.irt_amount, 2), flt(slip.irt_amount, 2))
		from isoft_angola_hr.isoft_angola_hr.install import payslip_template
		html = frappe.render_template(payslip_template()[0], {"doc": slip})
		self.assertIn("Total retroactive base", html)
		self.assertIn(frappe.utils.fmt_money(slip.net_pay, 2), html)

	def test_pending_then_in_payroll_then_paid_then_back(self):
		retro = self.new_retro()
		entry = self.posted_entry()
		slip = self.slip_of(entry)
		self.assertEqual(self.status(retro), (retroactive.IN_PAYROLL, slip.name))
		# booked on the salary's own accounts: SB carries base + retroactive base
		je = slip.journal_entry
		sb = frappe.db.sql("""select sum(debit) from `tabJournal Entry Account`
			where parent=%s and account=%s""", (je, self.acc["SB"]))[0][0]
		earn = {e.abbr: e.amount for e in slip.earnings}
		self.assertEqual(flt(sb, 2), flt(earn["SB"] + earn["RSB"], 2))
		# the reconciliation of the run still balances
		lines = [l for l in recon.reconcile(entry)["lines"] if l["key"] != "payment"]
		self.assertTrue(lines)
		for l in lines:
			self.assertTrue(l["reconciled"], l)
		# a retroactive in a payroll is locked
		retro.reload()
		retro.notes = "changed"
		with self.assertRaises(frappe.ValidationError):
			retro.save(ignore_permissions=True)
		with self.assertRaises(frappe.ValidationError):
			api.cancel_retroactive(retro.name)
		# paid with the salary
		frappe.set_user(self.users["finance"])
		api.payroll_action(entry.name, wf.RELEASE_FOR_PAYMENT)
		api.make_bulk_payment_entry(entry.name)
		frappe.set_user("Administrator")
		self.assertEqual(self.status(retro)[0], retroactive.PAID)
		# the payment cancelled: back to In Payroll; the payroll cancelled: Pending again
		slip.reload()
		frappe.get_doc("Journal Entry", slip.payment_entry).cancel()
		self.assertEqual(self.status(retro)[0], retroactive.IN_PAYROLL)
		frappe.get_doc("Journal Entry", je).cancel()
		frappe.set_user(self.users["finance"])
		api.cancel_payroll_entry(entry.name)
		frappe.set_user("Administrator")
		self.assertEqual(self.status(retro), (retroactive.PENDING, None))

	def test_a_retroactive_in_a_payroll_sent_for_approval_is_locked(self):
		retro = self.new_retro()
		entry = self.approved_entry()
		retro.reload()
		retro.notes = "changed after approval"
		with self.assertRaises(frappe.ValidationError) as cm:
			retro.save(ignore_permissions=True)
		self.assertIn(entry.name, str(cm.exception))
		with self.assertRaises(frappe.ValidationError):
			api.cancel_retroactive(retro.name)

	def test_a_retroactive_changed_under_a_draft_slip_stops_the_submission(self):
		# changed behind the controller's back: the submission still refuses it
		retro = self.new_retro()
		entry = self.approved_entry()
		frappe.db.set_value(retroactive.DOCTYPE, retro.name, "status", retroactive.CANCELLED)
		frappe.set_user(self.users["finance"])
		with self.assertRaises(frappe.ValidationError) as cm:
			entry.submit_salary_slips()
			api.make_bulk_journal_entry(entry.name)   # the approved figure no longer holds
		frappe.set_user("Administrator")
		self.assertIn("approved", str(cm.exception))

	def test_a_cancelled_retroactive_is_not_paid(self):
		retro = self.new_retro()
		api.cancel_retroactive(retro.name)
		slip = self.slip_of(self.calculated_entry())
		self.assertFalse(slip.retroactive_pays)
		self.assertFalse([e for e in slip.earnings if e.abbr in engine.RETRO_ABBRS])

	def test_the_preview_shows_it(self):
		retro = self.new_retro()
		rows = api.payroll_preview(self.company, self.start, self.end)
		mine = [r for r in rows if r["employee"] == self.employee.name][0]
		self.assertEqual(mine["retro_net"], retro.net_amount)
		slip = self.slip_of(self.calculated_entry())
		self.assertEqual(flt(mine["net_pay"], 2), flt(slip.net_pay, 2))
