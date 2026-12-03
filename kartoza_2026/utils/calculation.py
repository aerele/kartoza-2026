from frappe.utils import flt

from kartoza_2026.utils.classification_groups import ClassificationGroups
from kartoza_2026.utils.history import SalesHistory
from kartoza_2026.utils.line_fields import (
	clear_line,
	set_line_amounts,
	unrounded_commission,
)
from kartoza_2026.utils.order_links import OrderLinks
from kartoza_2026.utils.rates import RateResolver
from kartoza_2026.utils.target_estimate import TargetMultipliers

CLASSIFICATIONS = ("New", "Renewal")


class LineCalculator:
	"""Classification, %, factor and amount of the lines of an order or invoice."""

	# keep_stored: lines that already have a classification keep it and their %, only amounts follow.
	# plain: lines of a credit note without an original, worked out like any invoice line.

	def __init__(self, doc, rows=None, keep_stored=False, plain=False, multipliers=None):
		self.doc = doc
		self.rows = doc.items if rows is None else rows
		self.keep_stored = keep_stored
		self.plain = plain
		self.rates = RateResolver(doc.get("sales_team"))
		self.history = SalesHistory(doc)
		self.groups = ClassificationGroups()
		self.links = OrderLinks(doc)
		self.multipliers = multipliers or TargetMultipliers(doc, enabled=not plain)
		self.kept = []

	def apply(self):
		self.classify_lines()
		for row in self.rows:
			factor = self.multipliers.for_line(row)
			if any(row is kept for kept in self.kept):
				self.follow_net_amount(row, factor)
			else:
				set_line_amounts(row, factor)
			row.target_multiplier = self.multipliers.describe(row)

	def classify_lines(self):
		pending = []
		self.groups.load({r.item_group for r in self.rows})
		for row in self.rows:
			by_user = bool(row.get("classification_by_user"))
			stored = row.commission_classification or by_user or row.get("classification_not_applicable")
			if self.keep_stored and stored:
				self.kept.append(row)
				continue
			# only what the user picked is kept (also a blank pick); the rest is worked out on every save
			chosen = row.commission_classification
			clear_line(row)
			if self.is_excluded(row):
				continue
			from_order = self.copy_from_order(row)
			if self.skip_unclassified(row, from_order):
				continue
			if by_user and chosen not in CLASSIFICATIONS:
				clear_line(row)
			elif by_user:
				row.commission_classification = chosen
				if not from_order:
					row.commission_percent = self.rates.get_percent(row.item_code)
				row.commission_factor = self.rates.get_factor(chosen)
			elif not from_order:
				pending.append(row)
		earlier = self.history.earlier_groups({r.item_group for r in pending})
		for row in pending:
			row.commission_classification = "Renewal" if row.item_group in earlier else "New"
			self.set_rate(row)

	def skip_unclassified(self, row, from_order):
		"""A line of a group that is not classified earns at factor 1 with no classification, a user pick is dropped."""
		if not from_order and self.groups.is_applicable(row.item_group):
			return False
		if not from_order:
			row.classification_not_applicable = 1
			row.commission_percent = self.rates.get_percent(row.item_code)
			row.commission_factor = 1
		if row.get("classification_not_applicable"):
			row.classification_by_user = 0
		return bool(row.get("classification_not_applicable"))

	def set_rate(self, row):
		row.commission_percent = self.rates.get_percent(row.item_code)
		row.commission_factor = self.rates.get_factor(row.commission_classification)

	def follow_net_amount(self, row, factor):
		"""A stored line keeps its amount when only a cent fix separates it from the new value."""
		for field, base in (("commission_amount", False), ("base_commission_amount", True)):
			tolerance = 10 ** -row.precision(field) * max(len(self.rows), 1)
			estimate = unrounded_commission(row, base) * factor
			if abs(estimate - flt(row.get(field))) > tolerance:
				row.set(field, flt(estimate, row.precision(field)))

	def is_excluded(self, row):
		"""Lines without Grant Commission and Shopping Cart lines earn nothing."""
		if not row.get("grant_commission"):
			return True
		return not self.plain and (self.links.is_cart_doc() or self.links.is_cart_line(row))

	def copy_from_order(self, row):
		"""An invoice line keeps the classification, % and factor of its order line, a blank one too."""
		line = None if self.plain else self.links.order_line(row)
		if not line:
			return False
		row.commission_classification = line.commission_classification
		row.commission_percent = line.commission_percent
		row.commission_factor = line.commission_factor
		row.classification_not_applicable = line.classification_not_applicable or 0
		return True
