import frappe


class ClassificationGroups:
	"""Which Item Groups are classified (New / Renewal), read in one query per set of groups."""

	def __init__(self):
		self.applicable = {}

	def load(self, groups):
		"""Reads the groups not seen yet."""
		missing = {g for g in groups if g and g not in self.applicable}
		if not missing:
			return
		rows = frappe.get_all(
			"Item Group",
			filters={"name": ["in", list(missing)]},
			fields=["name", "classification_applicable"],
		)
		self.applicable.update({row.name: bool(row.classification_applicable) for row in rows})
		# a group that no longer exists is not classified
		self.applicable.update({g: False for g in missing if g not in self.applicable})

	def is_applicable(self, group):
		return self.applicable.get(group, False)
