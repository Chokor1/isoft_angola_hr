# Copyright (c) 2026, ISOFT LDA
# For license information, please see license.txt
"""An empty Settings payable when every employee has their own (December 2026).

Unicom and Goldenlink book net pay on each employee's own 361 account
(Employee.custom_payroll_payable_account) and cleared the Settings "Payroll Payable
Account" on 2026-11-27. The October runs had posted and been paid on the employees'
own accounts, yet the Christmas bonus run was refused: "Payroll payable account (net
salaries) is not configured. Please contact Finance." The Settings account is only the
fallback for an employee without their own; it is required only when such an employee
is in the run.
"""

from unittest import mock

import frappe
from frappe.utils import flt

from isoft_angola_hr.isoft_angola_hr.payroll.test_p0_integration import PREFIX, _account
from isoft_angola_hr.isoft_angola_hr.payroll.test_p46_final_readiness import ReadinessFixture
from isoft_angola_hr.isoft_angola_hr.services import payroll_accounts as pa
from isoft_angola_hr.isoft_angola_hr.services import payroll_approval as approval
from isoft_angola_hr.isoft_angola_hr.services import payroll_readiness as readiness
from isoft_angola_hr.isoft_angola_hr.services import payroll_reconciliation as recon
from isoft_angola_hr.isoft_angola_hr.services import production_readiness as pr
from isoft_angola_hr.isoft_angola_hr.payroll.testing_guard import (  # noqa: F401
	require_isolated_site as setUpModule)  # database-writing tests: isolated sites only

NOT_CONFIGURED = "Payroll payable account (net salaries) is not configured. Please contact Finance."


class TestPerEmployeePayable(ReadinessFixture):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.own_payable = _account(cls.company, PREFIX + " Salarios a Pagar Pessoal", "Liability")
		cls._created.append(("Account", cls.own_payable))

	def setUp(self):
		super().setUp()
		frappe.db.set_value("Employee", self.employee.name, "custom_payroll_payable_account", None)

	# ------------------------------------------------------------------ #
	def own_account(self):
		frappe.db.set_value("Employee", self.employee.name, "custom_payroll_payable_account",
		                    self.own_payable)

	def clear_settings_payable(self):
		"""What Unicom and Goldenlink did on 2026-11-27, then Finance confirming the mapping
		so the fixture's earlier confirmation does not read as stale (rolled back)."""
		frappe.db.sql("""update `tabSingles` set `value` = NULL
			where doctype = 'Isoft HR Settings' and field = 'payroll_payable_account'""")
		frappe.clear_cache(doctype="Isoft HR Settings")
		frappe.get_doc({
			"doctype": "Isoft Payroll Account Change", "company": self.company,
			"account_key": pa.MAPPING_CONFIRMED, "label": PREFIX + " confirmation without payable",
			"changed_by": "Administrator", "changed_on": frappe.utils.now(),
			"note": pa.mapping_snapshot(),
		}).insert(ignore_permissions=True)

	def checklist(self, entry=None):
		return {i["key"]: i for i in pa.finance_checklist(self.company, entry=entry, include_readiness=False)}

	def assert_no_payable_message(self, gate):
		text = frappe.as_json(gate)
		self.assertNotIn("Payroll payable account", text)
		self.assertNotIn("Payroll Payable", text)

	# ------------------------------------------------------------------ #
	def test_an_empty_settings_payable_does_not_block_when_every_employee_has_their_own(self):
		self.own_account()
		self.clear_settings_payable()
		entry = self.calculated_entry()
		items = self.checklist(entry)
		self.assertTrue(items["payable"]["ok"], items["payable"])
		self.assertEqual(items["payable"]["detail"], "each employee's own account")
		self.assertNotIn("payable", items["mapping_complete"]["detail"].lower())
		slips = [frappe.get_doc("Isoft Salary Slip", r.salary_slip) for r in entry.employees]
		self.assertFalse([p for p in pa.accrual_problems(slips) if p["key"] == "payroll_payable_account"])
		gate = approval.approval_gate(entry)
		self.assert_no_payable_message(gate)
		self.assertEqual(gate["status"], "READY", gate)
		self.assertTrue(readiness.assert_ready_to_submit(entry))

	def test_an_employee_without_their_own_account_still_needs_the_settings_one(self):
		self.clear_settings_payable()
		entry = self.calculated_entry()
		items = self.checklist(entry)
		self.assertFalse(items["payable"]["ok"])
		self.assertIn(NOT_CONFIGURED, items["payable"]["reasons"])
		self.assertTrue(any(self.employee.name in r for r in items["payable"]["reasons"]),
		                items["payable"]["reasons"])
		slips = [frappe.get_doc("Isoft Salary Slip", r.salary_slip) for r in entry.employees]
		problems = [p for p in pa.accrual_problems(slips) if p["key"] == "payroll_payable_account"]
		self.assertEqual([p["account"] for p in problems], [None])
		self.assertEqual(approval.approval_gate(entry)["status"], "BLOCKED")

	def test_net_pay_is_posted_and_paid_on_the_employees_own_account(self):
		self.own_account()
		self.clear_settings_payable()
		entry = self.paid_entry()
		accrual = frappe.db.get_value("Isoft Salary Slip", entry.employees[0].salary_slip, "journal_entry")
		credited = {l.account for l in self.je_lines(accrual) if l.credit}
		self.assertIn(self.own_payable, credited)
		result = recon.reconcile(frappe.get_doc("Isoft Payroll Entry", entry.name))
		drift = result["mapping_drift"]
		self.assertNotIn(self.own_payable, [d["account"] for d in drift["posted_to_unmapped_accounts"]])
		self.assertFalse(drift["drifted"], drift)

	def test_drift_reads_the_employees_own_payable_not_the_settings_one(self):
		# Unicom/Goldenlink in October: Settings 36126000 set, net pay on the employee's
		# 36126001. Today's configuration books the same way, so that is not drift.
		self.own_account()
		entry = self.posted_entry()
		drift = recon.reconcile(frappe.get_doc("Isoft Payroll Entry", entry.name))["mapping_drift"]
		self.assertNotIn(self.own_payable, [d["account"] for d in drift["posted_to_unmapped_accounts"]])
		self.assertNotIn(self.payable, [d["account"] for d in drift["mapped_accounts_without_postings"]])

	def test_configuration_status_says_per_employee_when_nobody_needs_the_settings_one(self):
		self.clear_settings_payable()
		with mock.patch.object(pa, "employees_without_own_payable", return_value=[]):
			item = next(i for i in readiness.configuration_status(self.company)
			            if i["key"] == "payroll_payable_account")
			self.assertTrue(item["ok"])
			self.assertEqual(item["status"], "Per employee")
			row = next(c for c in pr.account_checks(self.company) if c["key"] == "payroll_payable_account")
			self.assertEqual(row["status"], pr.READY)
		with mock.patch.object(pa, "employees_without_own_payable", return_value=["HR-EMP-X"]):
			item = next(i for i in readiness.configuration_status(self.company)
			            if i["key"] == "payroll_payable_account")
			self.assertFalse(item["ok"])
			self.assertEqual(item["severity"], readiness.BLOCKING)
			self.assertIn("HR-EMP-X", item["hint"])

	def test_the_settings_payable_still_counts_when_it_is_set(self):
		entry = self.calculated_entry()
		items = self.checklist(entry)
		self.assertTrue(items["payable"]["ok"])
		self.assertEqual(items["payable"]["detail"], "configured")

	def test_who_lacks_their_own_payable(self):
		self.assertEqual(pa.employees_without_own_payable(self.company, [self.employee.name]),
		                 [self.employee.name])
		self.own_account()
		self.assertEqual(pa.employees_without_own_payable(self.company, [self.employee.name]), [])
		self.assertEqual(pa.employees_without_own_payable(self.company, []), [])
		self.assertEqual(pa.payable_account(self.employee.name, frappe.get_single("Isoft HR Settings")),
		                 self.own_payable)


# --------------------------------------------------------------------------- #
# ITEC, December 2026: employee and employer INSS merged on one account (34921).
# The run could not be closed: "INSS do trabalhador vs passivo de INSS: 410321.18 vs
# 1504510.95" — each share was compared with the whole balance of the shared account.
# --------------------------------------------------------------------------- #
from isoft_angola_hr.isoft_angola_hr import api  # noqa: E402
from isoft_angola_hr.isoft_angola_hr.payroll.test_p45_payroll_accounts import AccountsFixture  # noqa: E402


class TestSharedInssAccount(AccountsFixture):
	def lines(self, slip):
		entry = frappe.get_doc("Isoft Payroll Entry", slip.payroll_entry)
		return {l["key"]: l for l in recon.reconcile(entry)["lines"]}

	def test_inss_on_one_account_reconciles_as_one_line(self):
		self.remap("CTSSP", self.acc["CTSS3"])
		slip = self.make_slip()
		api.make_journal_entry(slip.name)
		lines = self.lines(slip)
		self.assertNotIn("employee_inss", lines)
		self.assertNotIn("employer_inss", lines)
		shared = lines["employee_inss+employer_inss"]
		self.assertTrue(shared["reconciled"], shared)
		self.assertEqual(shared["expected"], flt(slip.ss_employee_amount + slip.ss_employer_amount, 2))
		self.assertIn(self.acc["CTSS3"], shared["label"])
		self.assertTrue(all(l["reconciled"] for k, l in lines.items() if k != "payment"), lines)  # not paid

	def test_separate_accounts_still_reconcile_line_by_line(self):
		slip = self.make_slip()
		api.make_journal_entry(slip.name)
		lines = self.lines(slip)
		self.assertTrue(lines["employee_inss"]["reconciled"])
		self.assertTrue(lines["employer_inss"]["reconciled"])
		self.assertTrue(lines["irt"]["reconciled"])
		self.assertEqual(lines["employee_inss"]["expected"], flt(slip.ss_employee_amount, 2))

	def test_a_shortfall_on_the_shared_account_is_still_caught(self):
		self.remap("CTSSP", self.acc["CTSS3"])
		slip = self.make_slip()
		je = api.make_journal_entry(slip.name)
		frappe.db.sql("""update `tabGL Entry` set credit = credit - 100, credit_in_account_currency =
			credit_in_account_currency - 100 where voucher_no = %s and account = %s and credit > 0
			limit 1""", (je, self.acc["CTSS3"]))
		shared = self.lines(slip)["employee_inss+employer_inss"]
		self.assertFalse(shared["reconciled"])
		self.assertEqual(shared["difference"], -100.0)
