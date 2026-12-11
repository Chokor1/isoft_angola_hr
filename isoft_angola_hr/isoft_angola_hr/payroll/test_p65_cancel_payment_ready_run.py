# Copyright (c) 2026, ISOFT LDA
# For license information, please see license.txt
"""Cancelling a posted, Payment Ready run (ITEC IPE-08784, December 2026).

Employees who had left were in the run. Finance cancelled the accrual Journal Entry from
its form and got "Payroll Locked": the desk's "Cancel All Documents" tried to cancel the
run's salary slips first, and a slip of an approved run refuses. The Journal Entry alone
cancels fine (its on_cancel hook unlinks the slips); the form now leaves the slips out
of that cascade (public/js/journal_entry_payroll.js).
"""

import frappe
from frappe.desk.form.linked_with import get_submitted_linked_docs

from isoft_angola_hr.isoft_angola_hr import api
from isoft_angola_hr.isoft_angola_hr.payroll.test_p46_final_readiness import ReadinessFixture
from isoft_angola_hr.isoft_angola_hr.services import payroll_workflow as wf
from isoft_angola_hr.isoft_angola_hr.payroll.testing_guard import (  # noqa: F401
	require_isolated_site as setUpModule)  # database-writing tests: isolated sites only


class TestCancelPaymentReadyRun(ReadinessFixture):
	def payment_ready(self):
		entry = self.posted_entry()
		frappe.set_user(self.users["finance"])
		api.payroll_action(entry.name, wf.RELEASE_FOR_PAYMENT)
		frappe.set_user("Administrator")
		entry.reload()
		self.assertEqual(entry.status, wf.PAYMENT_READY)
		return entry

	def accrual(self, entry):
		return wf.slip_rows(entry)[0]["journal_entry"]

	def test_the_desk_cascade_would_cancel_the_locked_slips(self):
		# why the form must exempt them: the slips are what "Cancel All" would cancel
		entry = self.payment_ready()
		linked = get_submitted_linked_docs("Journal Entry", self.accrual(entry))
		doctypes = {d["doctype"] for d in linked.get("docs", [])}
		self.assertIn("Isoft Salary Slip", doctypes)
		slip = frappe.get_doc("Isoft Salary Slip", wf.slip_rows(entry)[0]["name"])
		with self.assertRaises(frappe.ValidationError) as cm:
			slip.cancel()
		self.assertIn("cannot be changed", str(cm.exception))

	def test_the_accrual_cancels_alone_and_then_the_payroll(self):
		entry = self.payment_ready()
		je = self.accrual(entry)
		frappe.get_doc("Journal Entry", je).cancel()
		self.assertEqual(frappe.db.get_value("Journal Entry", je, "docstatus"), 2)
		rows = wf.slip_rows(entry)
		self.assertFalse([r for r in rows if r.get("journal_entry")], "slips unlinked by on_cancel")
		self.assertTrue(all(int(r["docstatus"]) == 1 for r in rows), "slips untouched")
		self.assertFalse(frappe.db.sql("""select 1 from `tabGL Entry` where voucher_no=%s
			and is_cancelled=0""", je))
		frappe.set_user(self.users["finance"])
		api.cancel_payroll_entry(entry.name)
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("Isoft Payroll Entry", entry.name, "status"), wf.CANCELLED)
		self.assertTrue(all(int(frappe.db.get_value("Isoft Salary Slip", r["name"], "docstatus")) == 2
		                    for r in rows))

	def test_the_payroll_cannot_be_cancelled_while_the_accrual_is_live(self):
		entry = self.payment_ready()
		frappe.set_user(self.users["finance"])
		with self.assertRaises(frappe.ValidationError) as cm:
			api.cancel_payroll_entry(entry.name)
		frappe.set_user("Administrator")
		self.assertIn("live accounting", str(cm.exception))

	def test_the_consoles_cancel_button_cancels_the_slips_too(self):
		# IPE-08784: "Cancelar Processamento" (payroll_action cancel) marked the run
		# Cancelled and left its 82 bonus slips submitted.
		entry = self.payment_ready()
		frappe.get_doc("Journal Entry", self.accrual(entry)).cancel()
		rows = wf.slip_rows(entry)
		frappe.set_user(self.users["finance"])
		result = api.payroll_action(entry.name, wf.CANCEL, reason="Employees who left were included")
		frappe.set_user("Administrator")
		self.assertEqual(result["status"], wf.CANCELLED)
		self.assertEqual({int(frappe.db.get_value("Isoft Salary Slip", r["name"], "docstatus")) for r in rows}, {2})
		self.assertEqual(frappe.db.get_value("Isoft Payroll Entry", entry.name, "cancelled_by"),
		                 self.users["finance"])

	def test_a_run_cancelled_with_live_slips_is_repaired_by_cancel_payroll_entry(self):
		entry = self.payment_ready()
		frappe.get_doc("Journal Entry", self.accrual(entry)).cancel()
		rows = wf.slip_rows(entry)
		# the state IPE-08784 was left in: Cancelled, slips still submitted
		frappe.db.set_value("Isoft Payroll Entry", entry.name, "status", wf.CANCELLED, update_modified=False)
		frappe.set_user(self.users["finance"])
		self.assertEqual(api.cancel_payroll_entry(entry.name), len(rows))
		frappe.set_user("Administrator")
		self.assertEqual({int(frappe.db.get_value("Isoft Salary Slip", r["name"], "docstatus")) for r in rows}, {2})
		self.assertEqual(frappe.db.get_value("Isoft Payroll Entry", entry.name, "status"), wf.CANCELLED)
