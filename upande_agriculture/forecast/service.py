"""A section's forecast: database reads -> engine -> error bands and flags."""
import frappe
from frappe.utils import add_days, getdate, nowdate

from upande_agriculture.forecast import curves, data, engine

HORIZON = 63  # 9 weeks: the counts see the whole regrowth cycle, eye pop-up ~56-59 days out
STALE_DAYS = 7
RATIO_WINDOW, RATIO_MIN_DAYS, RATIO_MIN_STEMS = 21, 10, 300
RATIO_CLAMP, RATIO_OK = (0.5, 2.0), (0.8, 1.25)
# A unit with no bed count in the last STALE_DAYS is forecast at its harvest
# rate, its average cut over the last RATE_DAYS, every day ahead: the curve
# from an old or missing count ran up to 60x the real cut (Bilashaka, Dec 2026:
# Red Torch forecast 134k stems a day against 15k cut).
# ponytail: flat run-rate, misses flush turns; a fresh bed count brings the curve back.
RATE_DAYS = 3
# A knocked head is lost from the cuts of the next KNOCK_LOSS_DAYS and flowers
# again about knock_days later (regrowth curve, same yield and spread as a cut).
# ponytail: flat loss over 3 weeks; a head's real cut date depends on its stage.
KNOCK_LOSS_DAYS = 21
# Counts that ran far from the cuts are not trusted either: over the last
# OFF_DAYS since the latest count, cut > OFF_FACTOR x forecast or < forecast /
# OFF_FACTOR sends the unit to its harvest rate until a new count comes in.
OFF_DAYS, OFF_FACTOR, OFF_MIN_DAYS, OFF_MIN_STEMS = 7, 2.0, 3, 200


def _shown(as_of):
	"""{(greenhouse, section): {day: stems}}: the bed-count forecast each unit
	showed 0-2 days ahead for the last OFF_DAYS, read once per run."""
	memo = getattr(frappe.local, "forecast_shown", None)
	if memo is None:
		memo = frappe.local.forecast_shown = {}
	if as_of not in memo:
		out = {}
		for r in frappe.db.sql(
			"""SELECT greenhouse, section, target_date AS d, AVG(stems) AS f FROM `tabHarvest Forecast Snapshot`
			   WHERE target_date BETWEEN %s AND %s AND DATEDIFF(target_date, made_on) BETWEEN 0 AND 2
			     AND IFNULL(basis, '') != 'harvest rate'
			   GROUP BY greenhouse, section, target_date""",
			(add_days(as_of, -OFF_DAYS), add_days(as_of, -1)), as_dict=True):
			out.setdefault((r.greenhouse, r.section), {})[getdate(r.d)] = float(r.f or 0)
		memo[as_of] = out
	return memo[as_of]


def counts_off(row, rnd, history, as_of):
	"""Whether the unit's bed-count forecast since its latest count ran more than
	OFF_FACTOR times above or below what was actually cut."""
	shown = _shown(as_of).get((row.greenhouse, row.section), {})
	days = [d for d in shown if d > rnd["date"]]
	f = sum(shown[d] for d in days)
	a = sum(history.get(d, 0) for d in days)
	if len(days) < OFF_MIN_DAYS or max(f, a) < OFF_MIN_STEMS:
		return False
	return a > f * OFF_FACTOR or a * OFF_FACTOR < f


def section_ratio(greenhouse, section, variety, as_of):
	"""(R, days): how far the section's picks ran from its forecast compared with
	the whole variety's, over the last RATIO_WINDOW days of snapshots made 0-2
	days ahead, clamped: (section actual ÷ forecast) ÷ (variety actual ÷ forecast).
	The variety-wide error is the weekly calibration's job; leaving it out keeps
	R from correcting it a second time after each refit, so R carries only how
	(un)representative the section's spots are. None until there are enough
	days and stems to trust it."""
	since, until = add_days(as_of, -RATIO_WINDOW), add_days(as_of, -1)
	hist = data.variety_history(variety, since, until) if variety else {}
	mine = hist.get((greenhouse, section), {})
	f = sum(x[0] for x in mine.values())
	if len(mine) < RATIO_MIN_DAYS or f < RATIO_MIN_STEMS:
		return None, len(mine)
	vf = sum(x[0] for days in hist.values() for x in days.values())
	va = sum(x[1] for days in hist.values() for x in days.values())
	if not va:
		return None, len(mine)
	r = (sum(x[1] for x in mine.values()) / f) / (va / vf)
	return min(max(r, RATIO_CLAMP[0]), RATIO_CLAMP[1]), len(mine)


def knock_effect(knocks, start, days, prm, k, first, visible_after):
	"""(lost, regrown): per-day stems taken off the coming cuts and given back
	knock_days later by the heads knocked in `knocks` {date: stems}. A knock on or
	before the latest count is already missing from that count: no loss."""
	lost = [0.0] * days
	for d, stems in knocks.items():
		if visible_after and d <= visible_after:
			continue
		for j in range(KNOCK_LOSS_DAYS):
			i = (add_days(d, j) - start).days
			if 0 <= i < days:
				lost[i] += stems / KNOCK_LOSS_DAYS
	back = engine.regrowth_curve(knocks, prm["knock_days"], start, days, visible_after, k, first)
	return lost, [x * prm["regrowth_yield"] for x in back]


def forecast_section(row, start=None, days=HORIZON, as_of=None, knocks=None):
	start = getdate(start or nowdate())
	as_of = getdate(as_of or start)
	stages = data.stages(row.variety, row.greenhouse)
	prm = data.params(row.variety)
	rnd = data.latest_round(row.greenhouse, row.section, as_of)
	plants = int(row.plants or 0)
	tf = curves.temperature_factor(prm["ref_temp"], data.recent_temp(row.greenhouse, as_of))
	history = data.cuts(row.greenhouse, row.section, add_days(as_of, -(prm["regrowth_days"] + 45)), as_of)
	keep = 1 - (rnd or {}).get("blind_share", 0.0)  # a blind shoot regrows no flower
	prm = dict(prm, regrowth_yield=prm["regrowth_yield"] * keep)
	res = engine.section_forecast(start, days, plants, rnd, stages, history, prm, tf)
	if knocks is None:
		knocks = data.knocks(row.greenhouse, row.variety)
	k = prm["time_scale"] * tf
	first = max((v[0] for v in stages.values()), default=0.0)
	lost, regrown = knock_effect(knocks, start, days, prm, k, first, rnd["date"] if rnd else None)
	ratio, ratio_days = section_ratio(row.greenhouse, row.section, row.variety, as_of)
	m = ratio or 1.0
	stale = bool(rnd and (as_of - rnd["date"]).days > STALE_DAYS)
	rate = sum(history.get(add_days(as_of, -k), 0) for k in range(1, RATE_DAYS + 1)) / RATE_DAYS
	by_rate = rnd is None or stale or counts_off(row, rnd, history, as_of)
	daily = []
	for i, stems in enumerate(res["stems"]):
		lo, hi = curves.band((start - as_of).days + i, prm["error_bands"])
		stems = max(0.0, (rate if by_rate else stems * m) - lost[i]) + regrown[i]
		daily.append({"date": add_days(start, i), "stems": stems, "low": stems * lo, "high": stems * hi,
			"buds": res["buds"][i] * m, "regrowth": res["regrowth"][i] * m, "knock_lost": lost[i],
			"knock_regrown": regrown[i]})
	return {
		"greenhouse": row.greenhouse, "warehouse_name": row.warehouse_name, "section": row.section,
		"variety": row.variety, "employee": row.employee, "employee_name": row.employee_name,
		"plants": plants, "last_count": rnd["date"] if rnd else None, "knock_days": prm["knock_days"],
		"blind_share": 1 - keep, "model_version": prm["model_version"],
		"ratio": ratio, "ratio_days": ratio_days,
		"basis": "harvest rate" if by_rate else "bed counts",
		"flags": {"no_plants": not plants, "no_count": rnd is None, "stale_count": stale,
			"unrepresentative": bool(ratio and not RATIO_OK[0] <= ratio <= RATIO_OK[1])},
		"daily": daily,
		"_ctx": {"prm": prm, "k": k, "first": first, "visible_after": rnd["date"] if rnd else None},
	}


def forecast_all(farm=None, greenhouse=None, variety=None, start=None, days=HORIZON):
	out = []
	for r in data.sections(farm, greenhouse, variety):
		if not r.variety:
			continue
		try:
			out.append(forecast_section(r, start, days))
		except Exception:  # one bad section must not sink the rest
			frappe.log_error(title=f"Harvest forecast failed for {r.greenhouse} {r.section}",
				message=frappe.get_traceback())
	return out
