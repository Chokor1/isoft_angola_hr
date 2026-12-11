// Cancelling a payroll Journal Entry must not cascade into its salary slips.
//
// The desk's Cancel first lists submitted documents that link to the entry and offers
// "Cancel All Documents". For a payroll accrual or payment those are the run's salary
// slips, which refuse to cancel while their payroll is approved ("Payroll Locked"), so
// the Journal Entry could never be cancelled from the form (ITEC IPE-08784, Dec 2026).
// The slips do not need cancelling here: the app's Journal Entry on_cancel hook
// (api.unlink_cancelled_payroll_entry) unlinks them, and the payroll itself is then
// cancelled from the Angola HR console.
//
// ERPNext ASSIGNS this list in its own onload, which on a first page load runs after
// refresh, so the slip doctype is appended in both refresh and onload_post_render.
(function () {
	const EXEMPT = ["Isoft Salary Slip"];
	function exempt(frm) {
		const list = frm.ignore_doctypes_on_cancel_all || [];
		EXEMPT.forEach((d) => { if (!list.includes(d)) list.push(d); });
		frm.ignore_doctypes_on_cancel_all = list;
	}
	frappe.ui.form.on("Journal Entry", {
		refresh: exempt,
		onload_post_render: exempt,
	});
})();
