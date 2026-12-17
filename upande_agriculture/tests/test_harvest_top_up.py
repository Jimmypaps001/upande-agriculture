from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_agriculture.mobile import api

TODAY = "2026-12-17"


def _entry(item="Wham", kind="Harvesting", day=TODAY, farm="Torongo", gh="Torongo GH 04 - KR", received=""):
	return frappe._dict(
		name="MAT-STE-1",
		stock_entry_type=kind,
		posting_date=day,
		farm=farm,
		custom_greenhouse=gh,
		received=received,
		item_code=item,
	)


class TestOpenJourneyTakesMore(UnitTestCase):
	"""A standard bucket harvested today and not received yet fills up with more varieties and lengths."""

	def _takes(self, entries, item="Amina", status="In Use", limit=200, spray=(), open_harvest=True):
		real_get_all = frappe.get_all
		bucket = frappe._dict(name="QWDS2F", status=status, current_journey_start="MAT-STE-1")
		bucket.get = lambda k, d=None: bucket[k] if k in bucket else d
		with (
			patch.object(api.frappe.db, "exists", return_value=True),
			patch.object(api.frappe.db, "get_value", return_value="2026-12-17 08:00:00"),
			patch.object(type(api.frappe.local.db), "has_column", return_value=True),
			patch.object(api.frappe.db, "sql", return_value=entries),
			patch.object(
				api.frappe,
				"get_all",
				side_effect=lambda dt, **kw: [e.name for e in entries if e.received]
				if dt == "Stock Entry"
				else real_get_all(dt, **kw),
			),
			patch.object(api.frappe.utils, "today", return_value=TODAY),
			patch.object(
				api,
				"unreceived_harvest",
				return_value=frappe._dict(name="MAT-STE-1") if open_harvest else None,
			),
			patch.object(api, "item_group_is_under", side_effect=lambda code, root: code in spray),
			patch.object(api, "resolve_item_group_stem_limit", return_value=(limit, "Standard Roses")),
		):
			return api.open_journey_takes_more(bucket, "Torongo", "Torongo GH 04 - KR", item)

	def test_another_variety_and_length_go_in_until_full(self):
		self.assertTrue(self._takes([_entry("Wham"), _entry("Amina")]))

	def test_a_bucket_not_in_use_starts_a_new_journey(self):
		self.assertFalse(self._takes([_entry()], status="Available"))

	def test_not_on_top_of_a_received_fill(self):
		self.assertFalse(self._takes([_entry(received="MAT-STE-RECV")]))

	def test_not_on_top_of_an_earlier_days_harvest(self):
		self.assertFalse(self._takes([_entry(day="2026-12-16")]))

	def test_not_from_another_greenhouse_or_farm(self):
		self.assertFalse(self._takes([_entry(gh="Torongo GH 01 - KR")]))
		self.assertFalse(self._takes([_entry(farm="Simotwo")]))

	def test_not_after_anything_else_was_done_to_the_bucket(self):
		self.assertFalse(self._takes([_entry(), _entry(kind="Remote Transfers")]))
		self.assertFalse(self._takes([_entry()], open_harvest=False))

	def test_never_with_sprays(self):
		self.assertFalse(self._takes([_entry("Fireworks")], spray=("Fireworks",)))

	def test_a_crop_without_a_stem_limit_has_no_full_to_fill_to(self):
		self.assertFalse(self._takes([_entry()], limit=0))


class TestStemLimitCountsWhatIsInTheBucket(UnitTestCase):
	def test_a_fill_received_today_is_not_counted(self):
		with (
			patch.object(api, "resolve_item_group_stem_limit", return_value=(200, "Standard Roses")),
			patch.object(type(api.frappe.local.db), "has_column", return_value=True),
			patch.object(api.frappe, "get_all", return_value=[]) as ga,
		):
			self.assertIsNone(api.validate_bucket_stem_limit("Wham", "QWDS2F", 200))
		harvests = [c for c in ga.call_args_list if c.args and c.args[0] == "Stock Entry"]
		self.assertEqual(harvests[0].kwargs["filters"]["custom_receiving_entry"], ["is", "not set"])

	def test_a_full_bucket_takes_no_more(self):
		rows = [frappe._dict(qty=120.0)]
		with (
			patch.object(api, "resolve_item_group_stem_limit", return_value=(200, "Standard Roses")),
			patch.object(type(api.frappe.local.db), "has_column", return_value=True),
			patch.object(
				api.frappe,
				"get_all",
				side_effect=lambda doctype, **kw: {
					"Stock Entry": [frappe._dict(name="MAT-STE-1")],
					"Stock Entry Detail": rows,
				}.get(doctype, []),
			),
		):
			self.assertEqual(
				api.validate_bucket_stem_limit("Amina", "QWDS2F", 100),
				"Maximum 200 Standard Roses stems per bucket.",
			)
