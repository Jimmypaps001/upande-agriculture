"""Peak planner: when to knock heads so a variety's flush lands in a sales window (Valentine's).

Three runs of the same forecast over the window, per variety:
- now: what is already in the ground, plus heads knocked (Done);
- yours: plus the knocks the farm has Planned;
- ours: yours plus the knocks we recommend on top to reach each variety's target (accepting them makes yours = ours).
Each knock costs stems now (heads lost from the coming cuts) and gives them back about knock_days later, so the
page shows both: stems in the window against the target, and stems given up before it.
"""
import json

import frappe
from frappe.utils import add_days, cint, flt, getdate, nowdate

from upande_agriculture.forecast import data, service

BUCKET_DAYS = 3  # knocks are suggested on one day per 3, not every day
PASSES = 4
CLOSE_ENOUGH = 0.02  # a plan within 2% of the window target gets no more suggestions
BASE_TTL = 1800  # the baseline (no planned knocks) is the slow part: ~0.3 s per unit


def _units(farm):
	return [u for u in data.sections(farm=farm) if u.variety]


def _baseline(plan, units, start, days):
	"""{(greenhouse, variety): forecast_section(...) with Done knocks}, kept BASE_TTL; a Done knock clears it."""
	key = f"peak_plan:base:{plan.name}:{start}:{days}"
	hit = frappe.cache.get_value(key)
	if hit is None:
		hit = {}
		for u in units:
			try:
				hit[f"{u.greenhouse}|{u.variety}"] = service.forecast_section(u, start, days)
			except Exception:
				frappe.log_error(f"Peak plan: forecast failed for {u.greenhouse} {u.variety}", frappe.get_traceback())
		frappe.cache.set_value(key, hit, expires_in_sec=BASE_TTL)
	return hit


def clear_baseline(doc=None, method=None):
	frappe.cache.delete_keys("peak_plan:base:")


def _effect(base, knocks, start, days):
	"""Per-day stems of a unit after adding extra knocks {date: stems} on top of its baseline."""
	c = base["_ctx"]
	lost, back = service.knock_effect(knocks, start, days, c["prm"], c["k"], c["first"], c["visible_after"])
	return [max(0.0, d["stems"] - lost[i]) + back[i] for i, d in enumerate(base["daily"])]


def _recommend(variety, units, yours, base, target, start, window, days):
	"""[{greenhouse, variety, date, stems}] knocks on top of `yours` toward the target; days whose knock day is
	already past are left short."""
	if not units:
		return []
	prm = base[units[0]]["_ctx"]["prm"]
	kd, yld = prm["knock_days"], prm["regrowth_yield"] or 0.8
	have = [sum(yours[u][i] for u in units) for i in range(days)]
	need = {}
	for t in window:
		gap = target - have[(t - start).days]
		if gap <= 0:
			continue
		d = add_days(t, -kd)
		if d < start:
			continue
		d = add_days(start, ((d - start).days // BUCKET_DAYS) * BUCKET_DAYS)
		need[d] = need.get(d, 0) + gap / yld
	# A unit can knock each head due in the next KNOCK_LOSS_DAYS once: `yours` already lacks the heads knocked
	# before this pass; `used` takes off the ones this pass places.
	used, out = {u: 0.0 for u in units}, []
	for d in sorted(need):
		i0 = (d - start).days
		free = {u: max(0.0, sum(yours[u][i0:i0 + service.KNOCK_LOSS_DAYS]) - used[u]) for u in units}
		total = sum(free.values())
		want = min(need[d], total)
		if want < 1:
			continue
		for u in units:
			n = round(want * free[u] / total)
			if n >= 10:
				used[u] += n
				out.append({"greenhouse": base[u]["greenhouse"], "variety": variety, "date": str(d), "stems": n})
	return out


def _merge(rec):
	out = {}
	for r in rec:
		out[(r["greenhouse"], r["date"])] = out.get((r["greenhouse"], r["date"]), 0) + r["stems"]
	return out


def _knock_map(rows):
	m = {}
	for r in rows:
		k = f"{r['greenhouse']}|{r['variety']}"
		d = getdate(r["date"] if "date" in r else r["knock_date"])
		m.setdefault(k, {})[d] = m.setdefault(k, {}).get(d, 0) + flt(r["stems"])
	return m


@frappe.whitelist()
def view(plan=None):
	plans = frappe.get_all("Peak Plan", fields=["name", "window_start", "window_end"], order_by="window_start desc")
	all_varieties = sorted({u.variety for u in _units(None)})
	if not plans:
		return {"plans": [], "plan": None, "all_varieties": all_varieties,
			"can_edit": frappe.has_permission("Peak Plan", "write")}
	doc = frappe.get_doc("Peak Plan", plan or plans[0].name)
	start = getdate(nowdate())
	w0, w1 = getdate(doc.window_start), getdate(doc.window_end)
	days = max(1, (w1 - start).days + 1)
	window = [add_days(w0, i) for i in range((w1 - w0).days + 1) if add_days(w0, i) >= start]
	targets = {t.variety: cint(t.stems_per_day) for t in doc.targets}
	units = [u for u in _units(doc.farm) if u.variety in targets] if targets else []
	base = _baseline(doc, units, start, days)
	knocks = frappe.get_all("Head Knock", fields=["name", "greenhouse", "variety", "knock_date", "stems", "status", "source"],
		filters={"knock_date": [">=", add_days(start, -90)]}, order_by="knock_date")
	planned = _knock_map([k for k in knocks if k.status == "Planned" and k.knock_date >= start])

	varieties, recs = [], []
	for v, target in targets.items():
		vu = [k for k in base if k.endswith(f"|{v}")]
		now = {u: [d["stems"] for d in base[u]["daily"]] for u in vu}
		yours = {u: _effect(base[u], planned[u], start, days) if planned.get(u) else now[u] for u in vu}
		# The regrowth spreads each knock over ~2 weeks and gives back regrowth_yield of it, so one pass leaves part
		# of the gap: a few passes, each on top of the last, get one Accept close to the target.
		rec, ours = [], yours
		wi = [(t - start).days for t in window]
		have = sum(yours[u][i] for u in vu for i in wi)
		for _ in range(PASSES if have < target * len(wi) * (1 - CLOSE_ENOUGH) else 0):
			more = _recommend(v, vu, ours, base, target, start, window, days)
			if not more:
				break
			rec += more
			extra = _knock_map(rec)
			ours = {u: _effect(base[u], {d: planned.get(u, {}).get(d, 0) + extra.get(u, {}).get(d, 0)
				for d in {*planned.get(u, {}), *extra.get(u, {})}}, start, days) if extra.get(u) else yours[u] for u in vu}
		rec = [{"greenhouse": g, "variety": v, "date": d, "stems": n} for (g, d), n in _merge(rec).items()]
		recs += rec
		series = {n: [sum(m[u][i] for u in vu) for i in range(days)] for n, m in (("now", now), ("yours", yours), ("ours", ours))}
		pre = range(0, max(0, (w0 - start).days))
		varieties.append({
			"variety": v, "target": target, "knock_days": base[vu[0]]["_ctx"]["prm"]["knock_days"] if vu else None,
			"yield": base[vu[0]]["_ctx"]["prm"]["regrowth_yield"] if vu else None,
			"short": {n: max(0, target * len(wi) - round(sum(x[i] for i in wi))) for n, x in series.items()},
			"window": {n: round(sum(x[i] for i in wi)) for n, x in series.items()},
			"before": {n: round(sum(x[i] for i in pre)) for n, x in series.items()},
			"target_total": target * len(wi),
			"days": [{"date": str(add_days(start, i)), **{n: round(x[i]) for n, x in series.items()}} for i in range(days)],
		})
	return {
		"plans": plans, "plan": {"name": doc.name, "window_start": str(w0), "window_end": str(w1), "farm": doc.farm,
			"targets": [{"variety": t.variety, "stems_per_day": t.stems_per_day} for t in doc.targets]},
		"today": str(start),
		"units": [{"greenhouse": b["greenhouse"], "house": b.get("warehouse_name") or b["greenhouse"], "variety": b["variety"],
			"basis": b["basis"], "last_count": str(b["last_count"] or "")} for b in base.values()],
		"knocks": [dict(k, knock_date=str(k.knock_date)) for k in knocks],
		"recommended": recs, "varieties": varieties, "all_varieties": all_varieties,
		"can_edit": frappe.has_permission("Head Knock", "write"),
	}


@frappe.whitelist(methods=["POST"])
def save_plan(title, window_start, window_end, targets, farm=None, name=None):
	doc = frappe.get_doc("Peak Plan", name) if name else frappe.new_doc("Peak Plan")
	doc.update({"title": title, "window_start": window_start, "window_end": window_end, "farm": farm})
	doc.set("targets", [{"variety": t["variety"], "stems_per_day": cint(t["stems_per_day"])}
		for t in json.loads(targets) if t.get("variety") and cint(t.get("stems_per_day")) > 0])
	doc.save()
	clear_baseline()
	return doc.name


@frappe.whitelist(methods=["POST"])
def save_knock(greenhouse, variety, knock_date, stems, status="Planned", source="Own", name=None, peak_plan=None, notes=None):
	if cint(stems) <= 0:
		frappe.throw("Enter the number of heads knocked.")
	doc = frappe.get_doc("Head Knock", name) if name else frappe.new_doc("Head Knock")
	doc.update({"greenhouse": greenhouse, "variety": variety, "knock_date": knock_date, "stems": cint(stems),
		"status": status, "source": source, "peak_plan": peak_plan, "notes": notes})
	doc.save()
	return doc.name


@frappe.whitelist(methods=["POST"])
def delete_knock(name):
	frappe.delete_doc("Head Knock", name)


@frappe.whitelist(methods=["POST"])
def accept(plan, items):
	"""Recommended knocks -> Planned Head Knocks (Source Recommended)."""
	n = 0
	for r in json.loads(items):
		save_knock(r["greenhouse"], r["variety"], r["date"], r["stems"], "Planned", "Recommended", peak_plan=plan)
		n += 1
	return n
