import datetime
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_agriculture.mobile import api

# A forecast week broken down per day: the days add up to the week exactly; a week nobody broke down is split by the
# greenhouse's recent harvest pattern, or evenly; a locked week cannot be saved.


class UnitTestForecastDays(UnitTestCase):
	def test_the_days_add_up_to_the_week(self):
		days = api._split(1000, [1 / 7.0] * 7)
		self.assertEqual(sum(days), 1000)
		self.assertEqual(sorted(days), [142, 143, 143, 143, 143, 143, 143])

	def test_a_harvest_pattern_is_followed(self):
		self.assertEqual(api._split(1000, [0, 0, 0.752, 0.248, 0, 0, 0]), [0, 0, 752, 248, 0, 0, 0])

	def test_no_harvest_history_splits_evenly(self):
		with patch.object(api.frappe.db, "sql", return_value=[]):
			shares, source = api._weekday_shares("GH 1", "Athena", datetime.date(2027, 1, 4))
		self.assertEqual((source, round(sum(shares), 6)), ("even", 1.0))

	def test_the_harvest_pattern_by_weekday(self):
		rows = [frappe._dict(wd=2, stems=300), frappe._dict(wd=3, stems=100)]
		with patch.object(api.frappe.db, "sql", return_value=rows):
			shares, source = api._weekday_shares("GH 1", "Athena", datetime.date(2027, 1, 4))
		self.assertEqual((source, shares[2], shares[3], shares[0]), ("last 4 weeks", 0.75, 0.25, 0.0))

	def test_a_week_is_monday_to_sunday(self):
		dates = api._week_dates(2027, 1)
		self.assertEqual((str(dates[0]), str(dates[-1])), ("2027-01-04", "2027-01-10"))

	def test_a_locked_week_is_refused(self):
		doc = frappe._dict(forecast_year=2026, get=lambda k: [], weeks=[])
		frappe.form_dict.update(
			{"projection_name": "PF-1", "week_no": 1, "days": [{"date": "2026-01-01", "stems": 5}]}
		)
		with (
			patch.object(api.frappe, "get_doc", return_value=doc),
			patch.object(api, "forecast_week_editable", return_value=False),
			# Production Settings comes from another app, not installed on every site
			patch.object(api, "forecast_lock_weeks", return_value=5),
		):
			out = api.saveForecastDays()
		self.assertEqual(out["status"], "error")
		self.assertIn("locked", out["message"])
