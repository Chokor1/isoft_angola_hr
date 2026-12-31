# Copyright (c) 2026, ISOFT LDA
# For license information, please see license.txt
"""Vacation per calendar year with carry-forward until 31 March (HR, December 2026).

Turns on carry-forward for the vacation Leave Type and puts the allocations HR had stretched
to 31 March of the next year back to 31 December. See services/leave_year.py.
"""

import frappe

from isoft_angola_hr.isoft_angola_hr.services import leave_year


def execute():
	if not frappe.db.table_exists("Leave Allocation"):
		return
	result = leave_year.adopt_vacation_year()
	if result["leave_type"]:
		print("adopt_vacation_year: {0}: carry-forward {1}, {2} allocation(s) moved to 31-12, "
		      "{3} request(s) rebooked".format(
		          result["leave_type"], "enabled" if result["carry_forward_enabled"] else "unchanged",
		          len(result["shortened"]), len(result["rebooked"])))
