"""Stage calibration from tagged stems (Production Labels).

A stem is tagged at one stage (or the day it is cut, to time the regrowth) and
scanned on later walks with the stage it is at now. When it is cut, every stage
it was seen at gives one measurement: days from first seen at that stage to the
cut. The median per variety is what the forecast's stage timings can be set to.
"""
import json
import statistics

import frappe
from frappe.utils import cint, date_diff, getdate, nowdate

from upande_agriculture.forecast import data

CUT = "Cut"
BASE_STAGES = ["Eye pop-up", "Maroon shoot", "Pea", "Bud"]  # youngest first, as the forecast names them
COLOUR_BREAK = "Colour break"
MAX_CB_LEVELS = 4
MIN_STEMS = 3  # measurements before "use measured days" is offered for a stage
WRITE_ROLES = ("System Manager", "Agriculture Manager", "Farm Manager")


def cb_levels(variety):
	protocol = data.default_protocol(variety)
	return min(MAX_CB_LEVELS, max(0, cint(protocol and frappe.db.get_value("Crop Protocol", protocol, "colour_break_levels"))))


def stage_list(levels):
	"""Stages a stem can be tagged or scanned at, youngest first, then Cut."""
	cb = [COLOUR_BREAK] if not levels else [f"{COLOUR_BREAK} {i}" for i in range(1, levels + 1)]
	return BASE_STAGES + cb + [CUT]


def forecast_stage(stage):
	"""The forecast stage a scanned stage times: every colour-break level counts as
	"Colour break", measured from level 1 (the first colour)."""
	if stage.startswith(COLOUR_BREAK):
		return COLOUR_BREAK if stage in (COLOUR_BREAK, f"{COLOUR_BREAK} 1") else None
	return stage if stage in BASE_STAGES else None


def create_labels(qty, label_print_doc=None):
	"""N unassigned labels; the first scan says where they are and at what stage."""
	qty = cint(qty)
	if not 0 < qty <= 2000:
		frappe.throw("Make between 1 and 2000 production labels at a time.")
	names = []
	for _ in range(qty):
		doc = frappe.get_doc({"doctype": "Production Label", "status": "Unassigned", "label_print_doc": label_print_doc})
		doc.insert(ignore_permissions=True)
		names.append(doc.name)
	return names


def _label_name(code):
	code = (code or "").strip()
	if code.startswith("{"):
		try:
			code = str(json.loads(code).get("production_label") or code)
		except ValueError:
			pass
	return code.upper()


def _out(doc):
	levels = cb_levels(doc.variety) if doc.variety else 0
	return {"label": doc.name, "status": doc.status, "greenhouse": doc.greenhouse,
		"greenhouse_name": doc.greenhouse and frappe.db.get_value("Warehouse", doc.greenhouse, "warehouse_name"),
		"variety": doc.variety, "tagged_on": str(doc.tagged_on) if doc.tagged_on else None, "start_stage": doc.start_stage,
		"current_stage": doc.current_stage, "last_scanned": str(doc.last_scanned) if doc.last_scanned else None,
		"colour_break_levels": levels, "stages": stage_list(levels),
		"scans": [{"date": str(s.scan_date), "stage": s.stage} for s in doc.scans]}


@frappe.whitelist()
def get_production_label(label):
	frappe.has_permission("Production Label", "read", throw=True)
	name = _label_name(label)
	if not frappe.db.exists("Production Label", name):
		frappe.throw(f"{name} is not a production label. Print production labels from Label Print.")
	return _out(frappe.get_doc("Production Label", name))


@frappe.whitelist()
def variety_stages(variety):
	"""The stages offered when tagging a stem of this variety (and its colour-break levels)."""
	levels = cb_levels(variety)
	return {"variety": variety, "colour_break_levels": levels, "stages": stage_list(levels)}


@frappe.whitelist(methods=["POST"])
def scan_production_label(label, stage, greenhouse=None, variety=None, colour_break_levels=None, scan_date=None,
		client_uuid=None):
	"""First scan of a label: where it is and the stage it was tagged at. Every later
	scan: the stage the stem is at now, or Cut. Repeating a queued scan is harmless."""
	frappe.has_permission("Production Label", "write", throw=True)
	name = _label_name(label)
	if not frappe.db.exists("Production Label", name):
		frappe.throw(f"{name} is not a production label.")
	doc = frappe.get_doc("Production Label", name)
	day = getdate(scan_date or nowdate())
	if client_uuid and any(s.client_uuid == client_uuid for s in doc.scans):
		return _out(doc)
	if doc.status == "Unassigned" or not doc.greenhouse:
		if not greenhouse or not variety:
			frappe.throw(f"{name} is new: choose the greenhouse and the variety it is tagged on.")
		if not frappe.db.exists("Warehouse", greenhouse):
			frappe.throw(f"No greenhouse {greenhouse}.")
		if colour_break_levels not in (None, ""):
			_set_cb_levels(variety, colour_break_levels)
		doc.update({"greenhouse": greenhouse, "variety": variety, "tagged_on": day, "start_stage": stage, "status": "Active"})
	allowed = stage_list(cb_levels(doc.variety))
	if stage not in allowed:
		frappe.throw(f"{stage} is not a stage for {doc.variety}. Use one of: {', '.join(allowed)}.")
	doc.append("scans", {"scan_date": day, "stage": stage, "scanned_by": frappe.session.user, "client_uuid": client_uuid})
	doc.current_stage = stage
	doc.last_scanned = day
	# A cut stem regrows from the same plant: the label keeps going and times the next round.
	doc.status = "Cut" if stage == CUT else "Active"
	doc.save(ignore_permissions=True)
	return _out(doc)


def _set_cb_levels(variety, levels):
	from upande_agriculture.setup_api import ensure_default_protocol

	levels = cint(levels)
	if not 0 <= levels <= MAX_CB_LEVELS:
		frappe.throw(f"Colour-break levels are 0 to {MAX_CB_LEVELS}.")
	frappe.db.set_value("Crop Protocol", ensure_default_protocol(variety), "colour_break_levels", levels)


@frappe.whitelist(methods=["POST"])
def set_colour_break_levels(variety, levels):
	frappe.has_permission("Production Label", "write", throw=True)
	_set_cb_levels(variety, levels)
	return variety_stages(variety)


def measure(scans):
	"""One label's scans [(date, stage)] -> ({forecast stage: [days to cut]}, [days cut -> eye pop-up], [days cut -> cut]).
	Each Cut ends a round; a stage counts from the first day it was seen in that round."""
	to_cut, regrow, cut_to_cut = {}, [], []
	first, last_cut = {}, None
	for d, stage in sorted(scans, key=lambda s: s[0]):
		if stage == CUT:
			for s, seen in first.items():
				to_cut.setdefault(s, []).append(date_diff(d, seen))
			if last_cut is not None and first:  # a full round seen from one cut to the next
				cut_to_cut.append(date_diff(d, last_cut))
			first, last_cut = {}, d
			continue
		s = forecast_stage(stage)
		if s and s not in first:
			first[s] = d
			if s == "Eye pop-up" and last_cut is not None:
				regrow.append(date_diff(d, last_cut))
	return to_cut, regrow, cut_to_cut


def _median(xs):
	return round(statistics.median(xs), 1) if xs else None


@frappe.whitelist()
def get_calibration(variety=None, greenhouse=None):
	"""Per variety: measured days to cut per stage (median, how many stems) next to the
	days the forecast uses now, plus regrowth (cut -> eye pop-up, cut -> cut)."""
	frappe.has_permission("Production Label", "read", throw=True)
	filters = {"status": ["!=", "Unassigned"]}
	if variety:
		filters["variety"] = variety
	if greenhouse:
		filters["greenhouse"] = greenhouse
	labels = frappe.get_all("Production Label", filters=filters, fields=["name", "variety", "status"])
	scans = {}
	for r in frappe.get_all("Production Label Scan", filters={"parenttype": "Production Label",
			"parent": ["in", [l.name for l in labels] or [""]]}, fields=["parent", "scan_date", "stage"]):
		scans.setdefault(r.parent, []).append((getdate(r.scan_date), r.stage))
	out = {}
	for l in labels:
		v = out.setdefault(l.variety, {"variety": l.variety, "labels": 0, "active": 0, "cut": 0, "to_cut": {}, "regrow": [], "cut_to_cut": []})
		v["labels"] += 1
		v["active"] += l.status == "Active"
		v["cut"] += l.status == "Cut"
		to_cut, regrow, c2c = measure(scans.get(l.name, []))
		for s, xs in to_cut.items():
			v["to_cut"].setdefault(s, []).extend(xs)
		v["regrow"] += regrow
		v["cut_to_cut"] += c2c
	result = []
	for v in sorted(out.values(), key=lambda v: v["variety"] or ""):
		current = {n: round(p[0], 1) for n, p in data.stages(v["variety"]).items()}
		rows = []
		for s in BASE_STAGES + [COLOUR_BREAK]:
			xs = v["to_cut"].get(s, [])
			rows.append({"stage": s, "measured": _median(xs), "stems": len(xs), "current": current.get(s),
				"usable": len(xs) >= MIN_STEMS})
		result.append({"variety": v["variety"], "labels": v["labels"], "active": v["active"], "cut": v["cut"],
			"colour_break_levels": cb_levels(v["variety"]), "stages": rows,
			"regrow_to_eye": _median(v["regrow"]), "regrow_stems": len(v["regrow"]),
			"cut_to_cut": _median(v["cut_to_cut"]), "cut_to_cut_stems": len(v["cut_to_cut"])})
	return {"min_stems": MIN_STEMS, "varieties": result}


@frappe.whitelist(methods=["POST"])
def apply_measured_days(variety):
	"""Set the variety's own protocol stage days to the measured medians, for stages with
	at least MIN_STEMS measurements. Other stages, spreads and survival stay as they are."""
	frappe.only_for(WRITE_ROLES)
	from upande_agriculture.setup_api import ensure_default_protocol, save_stages

	cal = next((v for v in get_calibration(variety)["varieties"] if v["variety"] == variety), None)
	use = {r["stage"]: r["measured"] for r in (cal or {}).get("stages", []) if r["usable"] and r["measured"]}
	if not use:
		frappe.throw(f"No stage of {variety} has {MIN_STEMS} cut stems measured yet.")
	protocol = ensure_default_protocol(variety)
	rows = frappe.get_all("Crop Protocol Growth Stage", filters={"parent": protocol, "parenttype": "Crop Protocol"},
		fields=["stage_name", "days_to_harvest", "spread_days", "survival"], order_by="idx") or []
	have = {r.stage_name for r in rows}
	stages = [dict(r, days_to_harvest=use.get(r.stage_name, r.days_to_harvest)) for r in rows]
	stages += [{"stage_name": s, "days_to_harvest": d} for s, d in use.items() if s not in have]
	stages.sort(key=lambda r: -float(r["days_to_harvest"]))
	save_stages(variety, json.dumps(stages, default=str))
	return {"variety": variety, "applied": use}
