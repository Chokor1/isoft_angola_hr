# Copyright (c) 2026, ISOFT LDA
# For license information, please see license.txt
"""Leave that crosses the year end (HR, December 2026).

Férias from 28-12-2026 to 05-01-2027 was refused with "Application period cannot be across
two allocation records". Allocations are yearly (01-01 → 31-12, no carry-forward). The
request is now accepted when both years' allocations exist and each part fits its own
year's balance. On approval ERPNext books one ledger entry per year.

28-12-2026 is a Monday. With no holidays, the request is 4 weekdays in 2026 (28-31 Dec) and
3 in 2027 (1, 4 and 5 Jan): 7 days, where ERPNext's calendar count would give 9.

SAFETY. Same contract as test_p47_leave_days. Every record is prefixed ``_TEST AHR`` and
deleted in tearDownClass. Allocations and requests are created inside a per-test savepoint
with the leave endpoints' commit suppressed, so they are rolled back.
"""

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt

from isoft_angola_hr.isoft_angola_hr import api
from isoft_angola_hr.isoft_angola_hr.payroll.test_p0_integration import PREFIX, _company
from isoft_angola_hr.isoft_angola_hr.payroll.testing_guard import (  # noqa: F401
	require_isolated_site as setUpModule)  # database-writing tests: isolated sites only

LA_MODULE = "erpnext.hr.doctype.leave_application.leave_application"
FROM, TO = "2026-12-28", "2027-01-05"


class TestLeaveAcrossYears(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls._created = []
		cls.company = _company()
		cls.holiday_list = cls._track(frappe.get_doc({
			"doctype": "Holiday List", "holiday_list_name": PREFIX + " Leave Across Years",
			"from_date": "2026-01-01", "to_date": "2027-12-31",
			"holidays": [{"holiday_date": "2027-06-01", "description": PREFIX + " far away"}],
		}).insert(ignore_permissions=True)).name
		cls.employee = cls._track(frappe.get_doc({
			"doctype": "Employee", "first_name": PREFIX, "last_name": "Ferias Ano Novo",
			"company": cls.company, "date_of_joining": "2020-01-01", "status": "Active",
			"gender": frappe.get_all("Gender", pluck="name")[0], "date_of_birth": "1990-01-01",
			"holiday_list": cls.holiday_list,
		}).insert(ignore_permissions=True)).name
		# As GUIA DE FÉRIAS on the site: no negative balance, no carry-forward, holidays excluded.
		cls.leave_type = cls._track(frappe.get_doc({
			"doctype": "Leave Type", "leave_type_name": PREFIX + " Ferias Ano Novo",
			"max_leaves_allowed": 22, "is_carry_forward": 0, "allow_negative": 0,
			"include_holiday": 0,
		}).insert(ignore_permissions=True)).name
		frappe.db.commit()

	@classmethod
	def _track(cls, doc):
		cls._created.append((doc.doctype, doc.name))
		return doc

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		for doctype in ("Leave Application", "Leave Allocation"):
			for name in frappe.get_all(doctype, pluck="name", filters={"employee": cls.employee}):
				doc = frappe.get_doc(doctype, name)
				if doc.docstatus == 1:
					doc.cancel()
				frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
		frappe.db.sql("delete from `tabLeave Ledger Entry` where employee=%s", cls.employee)
		frappe.db.sql("delete from `tabAttendance` where employee=%s", cls.employee)
		for doctype, name in reversed(cls._created):
			if frappe.db.exists(doctype, name):
				frappe.delete_doc(doctype, name, force=True, ignore_permissions=True,
				                  delete_permanently=True)
		frappe.db.commit()
		super().tearDownClass()

	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.savepoint("ahr_leave_years")
		original = frappe.db.commit
		frappe.db.commit = lambda *a, **k: None
		self.addCleanup(setattr, frappe.db, "commit", original)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point="ahr_leave_years")

	# ------------------------------------------------------------------ #
	def allocate(self, year, days, from_date=None, to_date=None):
		doc = frappe.get_doc({
			"doctype": "Leave Allocation", "employee": self.employee, "leave_type": self.leave_type,
			"from_date": from_date or "{0}-01-01".format(year),
			"to_date": to_date or "{0}-12-31".format(year), "new_leaves_allocated": days,
		})
		doc.insert(ignore_permissions=True)
		doc.submit()
		return doc

	def request(self, from_date=FROM, to_date=TO):
		return api.create_leave({"employee": self.employee, "leave_type": self.leave_type,
		                         "from_date": from_date, "to_date": to_date})

	def balance(self, on_date):
		count = frappe.get_attr(LA_MODULE + ".get_leave_balance_on")
		return flt(count(self.employee, self.leave_type, on_date,
		                 consider_all_leaves_in_the_allocation_period=True))

	def ledger(self, name):
		return frappe.db.sql(
			"""select from_date, to_date, leaves from `tabLeave Ledger Entry`
			where transaction_name=%s and docstatus=1 order by from_date, creation""",
			name, as_dict=True)

	# ------------------------------------------------------------------ #
	def test_a_request_across_the_year_end_is_approved_and_booked_per_year(self):
		self.allocate(2026, 22)
		self.allocate(2027, 22)
		name = self.request()
		self.assertEqual(frappe.db.get_value("Leave Application", name, "total_leave_days"), 7,
		                 "Monday to Friday only: 4 days in 2026 and 3 in 2027")
		api.approve_leave(name)
		self.assertEqual(frappe.db.get_value("Leave Application", name, ["docstatus", "status"]),
		                 (1, "Approved"))
		self.assertEqual([(str(e.from_date), str(e.to_date), flt(e.leaves)) for e in self.ledger(name)],
		                 [(FROM, "2026-12-31", -4.0), ("2027-01-01", TO, -3.0)])
		self.assertEqual(self.balance("2026-06-01"), 18)
		self.assertEqual(self.balance("2027-06-01"), 19)

	def test_cancelling_it_restores_both_years(self):
		self.allocate(2026, 22)
		self.allocate(2027, 22)
		name = self.request()
		api.approve_leave(name)
		api.cancel_leave(name)
		self.assertEqual(frappe.db.get_value("Leave Application", name, "docstatus"), 2)
		self.assertEqual((self.balance("2026-06-01"), self.balance("2027-06-01")), (22, 22))

	def test_refused_without_the_next_years_allocation(self):
		self.allocate(2026, 22)
		with self.assertRaises(frappe.ValidationError) as cm:
			self.request()
		message = str(cm.exception)
		self.assertIn("There is no {0} allocation for {1} covering".format(
			self.leave_type, self.employee), message)
		self.assertIn("Create the 2027 allocation first", message)

	def test_refused_when_the_first_years_part_does_not_fit(self):
		self.allocate(2026, 3)
		self.allocate(2027, 22)
		with self.assertRaises(frappe.ValidationError) as cm:
			self.request()
		self.assertIn("Only 3 {0} days left in the 2026 allocation; this request uses 4 of "
		              "them".format(self.leave_type), str(cm.exception))

	def test_refused_when_the_second_years_part_does_not_fit(self):
		self.allocate(2026, 22)
		self.allocate(2027, 2)
		with self.assertRaises(frappe.ValidationError) as cm:
			self.request()
		self.assertIn("Only 2 {0} days left in the 2027 allocation; this request uses 3 of "
		              "them".format(self.leave_type), str(cm.exception))

	def test_days_already_taken_count_against_the_year(self):
		self.allocate(2026, 20)
		self.allocate(2027, 22)
		earlier = self.request("2026-12-01", "2026-12-24")   # 18 weekdays: 2 left in 2026
		api.approve_leave(earlier)
		with self.assertRaises(frappe.ValidationError) as cm:
			self.request()
		self.assertIn("Only 2 {0} days left in the 2026 allocation; this request uses 4".format(
			self.leave_type), str(cm.exception))

	def test_allocations_that_are_not_consecutive_are_still_refused(self):
		self.allocate(2026, 22, to_date="2026-12-30")
		self.allocate(2027, 22)
		with self.assertRaises(frappe.ValidationError) as cm:
			self.request("2026-12-29", TO)
		self.assertIn("across two allocation records", str(cm.exception))

	def test_a_request_inside_one_year_is_unchanged(self):
		self.allocate(2026, 22)
		self.allocate(2027, 22)
		name = self.request("2026-12-07", "2026-12-11")
		api.approve_leave(name)
		self.assertEqual([(str(e.from_date), str(e.to_date), flt(e.leaves)) for e in self.ledger(name)],
		                 [("2026-12-07", "2026-12-11", -5.0)])
		self.assertEqual(self.balance("2026-06-01"), 17)
		self.assertEqual(self.balance("2027-06-01"), 22)

	def test_a_request_inside_one_year_keeps_erpnexts_balance_message(self):
		self.allocate(2026, 3)
		with self.assertRaises(frappe.ValidationError) as cm:
			self.request("2026-12-07", "2026-12-11")
		self.assertIn("Insufficient leave balance", str(cm.exception))

	def test_the_override_is_the_registered_controller(self):
		from isoft_angola_hr.isoft_angola_hr.leave_application_override import IsoftLeaveApplication

		self.assertIsInstance(frappe.new_doc("Leave Application"), IsoftLeaveApplication)

	# ------------------------------------------------------------------ #
	# A draft allocation (HR, December 2026: HR-LAL-2026-00024-1 was amended in the Desk
	# form to run to 31-03-2027 and only saved). It gives no balance, so the request was
	# refused with "Application period cannot be outside leave allocation period"; the
	# console now lists it as Draft and can submit it.
	def test_a_draft_allocation_is_listed_as_draft_and_submitted_from_the_console(self):
		draft = frappe.get_doc({
			"doctype": "Leave Allocation", "employee": self.employee, "leave_type": self.leave_type,
			"from_date": "2026-01-01", "to_date": "2027-03-31", "new_leaves_allocated": 22,
		}).insert(ignore_permissions=True)
		listed = {r.name: r for r in api.list_leave_allocations(employee=self.employee)}
		self.assertEqual(listed[draft.name].docstatus, 0, "the console sees it as a draft")

		frappe.db.savepoint("ahr_draft_alloc")
		with self.assertRaisesRegex(frappe.ValidationError, "outside leave allocation period"):
			self.request("2027-01-04", "2027-02-02")
		frappe.db.rollback(save_point="ahr_draft_alloc")
		frappe.clear_messages()

		api.submit_leave_allocation(draft.name)
		self.assertEqual(frappe.db.get_value("Leave Allocation", draft.name, "docstatus"), 1)
		name = self.request("2027-01-04", "2027-02-02")
		self.assertEqual(frappe.db.get_value("Leave Application", name, "total_leave_days"), 22)

		with self.assertRaisesRegex(frappe.ValidationError, "is not a draft"):
			api.submit_leave_allocation(draft.name)
