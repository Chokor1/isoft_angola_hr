# Copyright (c) 2026, ISOFT LDA
# For license information, please see license.txt
"""Vacation per calendar year, unused days usable until 31 March (HR, December 2026).

HR asked for Férias allocations running 01-01 → 31-03 of the next year and was stretching
them by hand. ERPNext refuses overlapping allocations of one Leave Type, so that range would
block every following year. The same rule is kept the ERPNext way: yearly allocations, the
vacation type carries unused days forward, and the carried days expire after 90 days.

Covered here: the console defaults (vacation type, year, 22 days or the employee's own), Bulk
Allocate with each employee's days, and the one-off move (patch adopt_vacation_year) that
puts stretched allocations back to 31-12 and rebooks requests crossing the year end.

SAFETY. Same contract as test_p63_leave_across_years: records prefixed ``_TEST AHR``, deleted
in tearDownClass; every test runs in a savepoint with commits suppressed and is rolled back.
"""

import json
from unittest import mock

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt, getdate

from isoft_angola_hr.isoft_angola_hr import api
from isoft_angola_hr.isoft_angola_hr.payroll.test_p0_integration import PREFIX, _company
from isoft_angola_hr.isoft_angola_hr.payroll.testing_guard import (  # noqa: F401
	require_isolated_site as setUpModule)  # database-writing tests: isolated sites only
from isoft_angola_hr.isoft_angola_hr.services import leave_year

LA_MODULE = "erpnext.hr.doctype.leave_application.leave_application"
#: the real lookup, kept before setUp swaps it for the test's own type
_VACATION_LEAVE_TYPE = leave_year.vacation_leave_type


class TestVacationYear(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls._created = []
		cls.company = _company()
		cls.holiday_list = cls._track(frappe.get_doc({
			"doctype": "Holiday List", "holiday_list_name": PREFIX + " Vacation Year",
			"from_date": "2026-01-01", "to_date": "2027-12-31",
			"holidays": [{"holiday_date": "2027-06-01", "description": PREFIX + " far away"}],
		}).insert(ignore_permissions=True)).name
		cls.employee = cls._track(frappe.get_doc({
			"doctype": "Employee", "first_name": PREFIX, "last_name": "Ferias Ano Civil",
			"company": cls.company, "date_of_joining": "2020-01-01", "status": "Active",
			"gender": frappe.get_all("Gender", pluck="name")[0], "date_of_birth": "1990-01-01",
			"holiday_list": cls.holiday_list,
		}).insert(ignore_permissions=True)).name
		# As Férias on newerp before the move: no carry-forward, no maximum, no negative.
		cls.leave_type = cls._track(frappe.get_doc({
			"doctype": "Leave Type", "leave_type_name": PREFIX + " Ferias Ano Civil",
			"max_leaves_allowed": 0, "is_carry_forward": 0, "allow_negative": 0,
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
				frappe.db.sql("delete from `tabLeave Ledger Entry` where transaction_name=%s", name)
				frappe.db.sql("delete from `tab{0}` where name=%s".format(doctype), name)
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
		frappe.db.savepoint("ahr_vacation_year")
		original = frappe.db.commit
		frappe.db.commit = lambda *a, **k: None
		self.addCleanup(setattr, frappe.db, "commit", original)
		# the vacation type is the test's own, never the site's Férias
		patcher = mock.patch.object(leave_year, "vacation_leave_type", return_value=self.leave_type)
		patcher.start()
		self.addCleanup(patcher.stop)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point="ahr_vacation_year")
		frappe.clear_cache(doctype="Leave Type")

	# ------------------------------------------------------------------ #
	def allocate(self, from_date, to_date, days=22, submit=True, carry_forward=0):
		doc = frappe.get_doc({
			"doctype": "Leave Allocation", "employee": self.employee, "leave_type": self.leave_type,
			"from_date": from_date, "to_date": to_date, "new_leaves_allocated": days,
			"carry_forward": carry_forward,
		}).insert(ignore_permissions=True)
		if submit:
			doc.submit()
		return doc

	def approved(self, from_date, to_date):
		name = api.create_leave({"employee": self.employee, "leave_type": self.leave_type,
		                         "from_date": from_date, "to_date": to_date})
		api.approve_leave(name)
		return name

	def ledger(self, name):
		return [(str(e.from_date), str(e.to_date), flt(e.leaves)) for e in frappe.db.sql(
			"""select from_date, to_date, leaves from `tabLeave Ledger Entry`
			where transaction_name=%s and docstatus=1 and is_expired=0
			order by from_date, creation""", name, as_dict=True)]

	def balance(self, on_date):
		count = frappe.get_attr(LA_MODULE + ".get_leave_balance_on")
		return flt(count(self.employee, self.leave_type, on_date,
		                 consider_all_leaves_in_the_allocation_period=True))

	def row(self, from_date, to_date):
		rows = leave_year.bulk_rows(self.leave_type, from_date, to_date, self.company)
		return next(r for r in rows if r["name"] == self.employee)

	# ------------------------------------------------------------------ #
	# Console defaults
	def test_the_year_is_next_years_in_december_and_this_years_otherwise(self):
		self.assertEqual(leave_year.default_period("2026-12-31"),
		                 (getdate("2027-01-01"), getdate("2027-12-31")))
		self.assertEqual(leave_year.default_period("2027-05-10"),
		                 (getdate("2027-01-01"), getdate("2027-12-31")))

	def test_the_vacation_type_is_found_by_name_with_or_without_accents(self):
		find = _VACATION_LEAVE_TYPE
		with mock.patch.object(frappe, "get_all", return_value=["Baixa", "GUIA DE FERIAS"]):
			self.assertEqual(find(), "GUIA DE FERIAS")
		with mock.patch.object(frappe, "get_all", return_value=["Baixa"]):
			self.assertIsNone(find())

	def test_with_two_vacation_types_the_one_in_use_wins(self):
		find = _VACATION_LEAVE_TYPE
		names = ["Baixa", "GUIA DE FÉRIAS", "Férias"]
		with mock.patch.object(frappe, "get_all", return_value=names), \
				mock.patch.object(frappe.db, "sql", return_value=[("GUIA DE FÉRIAS", 59), ("Férias", 3)]):
			self.assertEqual(find(), "GUIA DE FÉRIAS", "dev: allocations use GUIA DE FÉRIAS")
		with mock.patch.object(frappe, "get_all", return_value=names), \
				mock.patch.object(frappe.db, "sql", return_value=[]):
			self.assertEqual(find(), "Férias", "nothing allocated yet: the plain name")

	def test_defaults_open_on_vacation_with_22_days_and_carry_forward_only_when_allowed(self):
		d = api.allocation_defaults()
		self.assertEqual((d["leave_type"], d["days"], d["is_carry_forward"]), (self.leave_type, 22, 0))
		leave_year.enable_carry_forward(self.leave_type)
		d = api.allocation_defaults()
		self.assertEqual((d["is_carry_forward"], d["expire_days"]), (1, 90))

	def test_each_employee_keeps_their_own_days_and_existing_allocations_are_flagged(self):
		self.assertEqual(self.row("2027-01-01", "2027-12-31")["days"], 22, "newcomer: the default")
		alloc = self.allocate("2026-01-01", "2026-12-31", days=23)
		row = self.row("2026-01-01", "2026-12-31")
		self.assertEqual((row["days"], row["existing"]), (23, alloc.name))
		row = self.row("2027-01-01", "2027-12-31")
		self.assertEqual((row["days"], row["existing"]), (23, None))

	def test_bulk_allocate_gives_each_row_its_own_days_and_carries_last_year_forward(self):
		self.allocate("2026-01-01", "2026-12-31", days=22)
		self.approved("2026-03-02", "2026-03-06")  # 5 days used in 2026
		leave_year.enable_carry_forward(self.leave_type)
		res = api.bulk_allocate_leave(self.leave_type, "2027-01-01", "2027-12-31", carry_forward=1,
		                              employees=json.dumps([{"employee": self.employee, "days": 23}]))
		self.assertEqual((res["created"], res["errors"]), (1, []))
		new = frappe.get_all("Leave Allocation", fields=["new_leaves_allocated", "unused_leaves",
		                     "total_leaves_allocated"], filters={"employee": self.employee,
		                     "from_date": "2027-01-01", "docstatus": 1})[0]
		self.assertEqual((flt(new.new_leaves_allocated), flt(new.unused_leaves),
		                  flt(new.total_leaves_allocated)), (23, 17, 40))

	def test_a_row_without_days_is_reported_not_allocated(self):
		res = api.bulk_allocate_leave(self.leave_type, "2027-01-01", "2027-12-31",
		                              employees=json.dumps([{"employee": self.employee, "days": 0}]))
		self.assertEqual(res["created"], 0)
		self.assertEqual(len(res["errors"]), 1)

	def test_plain_employee_ids_still_use_the_common_days(self):
		res = api.bulk_allocate_leave(self.leave_type, "2027-01-01", "2027-12-31", 21,
		                              employees=json.dumps([self.employee]))
		self.assertEqual(res["created"], 1)
		self.assertEqual(flt(frappe.db.get_value("Leave Allocation", {
			"employee": self.employee, "from_date": "2027-01-01", "docstatus": 1},
			"new_leaves_allocated")), 21)

	# ------------------------------------------------------------------ #
	# The one-off move (patch adopt_vacation_year)
	def test_a_stretched_allocation_goes_back_to_31_december_and_crossing_leave_is_split(self):
		alloc = self.allocate("2026-01-01", "2027-03-31")
		crossing = self.approved("2026-12-28", "2027-01-05")  # 4 weekdays in 2026, 3 in 2027
		january = self.approved("2027-01-11", "2027-01-15")   # 5 weekdays, all 2027
		self.assertEqual(self.ledger(crossing), [("2026-12-28", "2027-01-05", -7.0)])

		res = leave_year.adopt_vacation_year()

		self.assertEqual(res["shortened"], [alloc.name])
		self.assertEqual(res["rebooked"], [crossing])
		self.assertTrue(res["carry_forward_enabled"])
		self.assertEqual(str(frappe.db.get_value("Leave Allocation", alloc.name, "to_date")), "2026-12-31")
		self.assertEqual(self.ledger(alloc.name), [("2026-01-01", "2026-12-31", 22.0)])
		self.assertEqual(self.ledger(crossing),
		                 [("2026-12-28", "2026-12-31", -4.0), ("2027-01-01", "2027-01-05", -3.0)])
		self.assertEqual(self.ledger(january), [("2027-01-11", "2027-01-15", -5.0)], "untouched")
		self.assertEqual(frappe.db.get_value("Leave Type", self.leave_type,
		                 ["is_carry_forward", "expire_carry_forwarded_leaves_after_days"]), (1, 90))
		self.assertTrue(frappe.db.exists("Comment", {"reference_doctype": "Leave Allocation",
		                "reference_name": alloc.name, "comment_type": "Info"}))
		self.assertEqual(self.balance("2026-06-01"), 18, "22 less the 4 days of December")

		# 2027: 22 new + the 18 not used in 2026; January's 3 + 5 days come off it
		new = self.allocate("2027-01-01", "2027-12-31", carry_forward=1)
		self.assertEqual((flt(new.unused_leaves), flt(new.total_leaves_allocated)), (18, 40))
		self.assertEqual(self.balance("2027-02-01"), 32)

	def test_the_move_runs_once(self):
		self.allocate("2026-01-01", "2027-03-31")
		leave_year.adopt_vacation_year()
		again = leave_year.adopt_vacation_year()
		self.assertEqual((again["shortened"], again["rebooked"], again["carry_forward_enabled"]),
		                 ([], [], False))

	def test_a_draft_stretched_allocation_only_has_its_date_moved(self):
		draft = self.allocate("2026-01-01", "2027-03-31", submit=False)
		leave_year.adopt_vacation_year()
		self.assertEqual(frappe.db.get_value("Leave Allocation", draft.name, ["docstatus", "to_date"]),
		                 (0, getdate("2026-12-31")))
		self.assertEqual(self.ledger(draft.name), [])

	def test_an_allocation_that_has_already_ended_is_left_alone(self):
		alloc = self.allocate("2026-01-01", "2027-03-31")
		res = leave_year.adopt_vacation_year(today="2027-04-01")
		self.assertEqual(res["shortened"], [])
		self.assertEqual(str(frappe.db.get_value("Leave Allocation", alloc.name, "to_date")), "2027-03-31")

	def test_a_yearly_allocation_is_not_touched(self):
		alloc = self.allocate("2026-01-01", "2026-12-31")
		self.assertEqual(leave_year.adopt_vacation_year()["shortened"], [])
		self.assertEqual(self.ledger(alloc.name), [("2026-01-01", "2026-12-31", 22.0)])

	def test_the_dry_run_changes_nothing(self):
		alloc = self.allocate("2026-01-01", "2027-03-31")
		crossing = self.approved("2026-12-28", "2027-01-05")
		res = leave_year.adopt_vacation_year(dry_run=True)
		self.assertEqual((res["shortened"], res["rebooked"], res["carry_forward_enabled"]),
		                 ([alloc.name], [crossing], True))
		self.assertEqual(str(frappe.db.get_value("Leave Allocation", alloc.name, "to_date")), "2027-03-31")
		self.assertEqual(frappe.db.get_value("Leave Type", self.leave_type, "is_carry_forward"), 0)

	def test_the_patch_is_registered(self):
		import os
		path = frappe.get_app_path("isoft_angola_hr", "patches.txt")
		self.assertIn("isoft_angola_hr.patches.adopt_vacation_year", open(path).read().split())
		self.assertTrue(os.path.exists(frappe.get_app_path("isoft_angola_hr", "patches",
		                                                   "adopt_vacation_year.py")))
