from frappe.model.document import Document


class HeadKnock(Document):
	"""A Done knock changes the forecast every planner run starts from (its kept baseline)."""

	def on_update(self):
		before = self.get_doc_before_save()
		if self.status == "Done" or (before and before.status == "Done"):
			self._clear()

	def on_trash(self):
		if self.status == "Done":
			self._clear()

	def _clear(self):
		from upande_agriculture.forecast.peak import clear_baseline

		clear_baseline()
