from kartoza_2026.utils.calculation import LineCalculator
from kartoza_2026.utils.credit_note import CreditNoteLines
from kartoza_2026.utils.line_fields import has_stored_commission, set_totals
from kartoza_2026.utils.sales_team import set_incentives, stamp_team
from kartoza_2026.utils.target_estimate import TargetMultipliers


def calculate_commission(doc, method=None, throw=True):
	"""Sales Order / Sales Invoice validate: fill the commission of every line and the header totals.

	throw=False (the form preview) never stops for an exchange rate and leaves the employee stamps out."""
	multipliers = TargetMultipliers(doc, throw=throw)
	if doc.get("is_return"):
		CreditNoteLines(doc).apply()
	else:
		LineCalculator(doc, multipliers=multipliers).apply()
		if not has_sales_person(doc):
			# classification, % and factor show at once; the amount waits for the salesperson and their target
			for row in doc.items:
				row.commission_amount = row.base_commission_amount = 0
				row.target_multiplier = ""
	set_totals(doc)
	set_incentives(doc, multipliers)
	if throw:
		stamp_team(doc)


def update_commission_after_submit(doc, method=None):
	"""Update Items: stored lines keep classification and %, new lines are worked out, totals follow."""
	# documents made before the app existed never earn and stay editable
	if doc.get("is_return") or not has_stored_commission(doc):
		return
	multipliers = TargetMultipliers(doc)
	LineCalculator(doc, keep_stored=True, multipliers=multipliers).apply()
	set_totals(doc)
	set_incentives(doc, multipliers)
	stamp_team(doc, after_submit=True)


def has_sales_person(doc):
	return any(row.sales_person for row in doc.get("sales_team") or [])
