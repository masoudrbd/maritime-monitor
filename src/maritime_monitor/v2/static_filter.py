#!/usr/bin/env python3
"""Maritime Environmental Monitor - post-detection hook: split one pass's vessel detections into kept / removed
(static-structure matches), using the final static list built by the first-run stage.

Import use (from the per-pass ship pipeline):
    from static_filter_hook import StaticFilter
    sf = StaticFilter.from_config("config/study_area.json")       # loads final_static_list.geojson once
    kept_fc, removed_fc, report = sf.split(vessels_fc, pass_id="20261123_S1D_R130_ASC")
CLI use:
    ./venv/bin/python scripts/static_filter_hook.py --vessels path/vessels_v3b.geojson --out-dir DIR [--pass-id ID]
Writes nothing unless --out-dir is given; never edits the input. Local only (no network).

Rule (config ship_static_filter.filter): a detection within distance_m of a final-list entry with used_for_ship_filter=true
is removed. Class static_structure_confirmed if the nearest such entry within distance_m with ship_filter_class 'confirmed'
exists, else static_structure_candidate. Flagged objects (possible moored or anchored vessel) are used only if GFW-confirmed
and flagged_but_gfw_confirmed_remove_ships=true (decided when the final list is built); those removals carry
matched_note='flagged object, GFW-confirmed'.
"""
import argparse, collections, json
from pathlib import Path
import numpy as np
from pyproj import Transformer
import shapely
from shapely.geometry import shape, Point
from shapely.strtree import STRtree

BASE = Path(__file__).resolve().parent.parent
FLAG_NOTE = "flagged object, GFW-confirmed"


class StaticFilter:
    def __init__(self, final_list_fc, crs, distance_m, classes, version="ship_static_filter_v1"):
        self.D = float(distance_m); self.classes = classes; self.version = version
        tu = Transformer.from_crs("EPSG:4326", crs, always_xy=True); self._tu = tu
        self.use, gu, self.other, go = [], [], [], []
        for f in final_list_fc["features"]:
            p = f["properties"]
            gm = shapely.transform(shape(f["geometry"]), lambda c: np.column_stack(tu.transform(c[:, 0], c[:, 1])))
            if p["used_for_ship_filter"]: self.use.append(p); gu.append(gm)
            else: self.other.append(p); go.append(gm)
        self.gu, self.go = gu, go
        self.tu_tree, self.to_tree = STRtree(gu), STRtree(go)
        self.final_list_counts = dict(collections.Counter(f["properties"]["list_class"] for f in final_list_fc["features"]))

    @classmethod
    def from_config(cls, config="config/study_area.json"):
        cfg = json.loads((BASE / config).read_text()); sf = cfg["ship_static_filter"]; ff = sf["filter"]
        fl = json.load(open(BASE / (sf["final_list"]["output_prefix"] + ".geojson")))
        return cls(fl, cfg["crs"], ff["distance_m"], ff["classes"], sf["version"])

    def _nearest(self, tree, geoms, props, pt, cls=None):
        best = None
        for j in tree.query(pt.buffer(self.D), predicate="intersects"):
            p = props[int(j)]
            if cls and p["ship_filter_class"] != cls: continue
            d = float(geoms[int(j)].distance(pt))
            if d <= self.D and (best is None or d < best[0]): best = (d, p)
        return best

    def split(self, vessels_fc, pass_id=None):
        kept, removed = [], []
        for f in vessels_fc["features"]:
            p = f["properties"]
            lon, lat = (p["lon"], p["lat"]) if p.get("lon") is not None else f["geometry"]["coordinates"][:2]
            pt = Point(*self._tu.transform(lon, lat))
            hit = self._nearest(self.tu_tree, self.gu, self.use, pt, "confirmed"); cls = "confirmed" if hit else None
            if not hit:
                hit = self._nearest(self.tu_tree, self.gu, self.use, pt, "candidate"); cls = "candidate" if hit else None
            if hit:
                d, o = hit
                r = dict(p); r.update(removed_class=self.classes[cls], matched_object=o["final_id"], matched_entry_type=o["entry_type"],
                                      matched_list_class=o["list_class"], matched_note=(FLAG_NOTE if o["list_class"] == "flagged_possible_moored" else None),
                                      matched_distance_m=round(d, 1), matched_gfw_label=o["gfw_label"], matched_gfw_structure_id=o["gfw_structure_id"],
                                      matched_gfw_months=o["gfw_months_present"], filter_rule=self.version, filter_distance_m=self.D)
                removed.append({"type": "Feature", "geometry": f["geometry"], "properties": r})
            else:
                q = dict(p); fo = self._nearest(self.to_tree, self.go, self.other, pt)
                q["near_flagged_object"] = fo[1]["final_id"] if fo else None
                q["near_flagged_object_gfw_confirmed"] = bool(fo and fo[1]["gfw_confirmed"])
                kept.append({"type": "Feature", "geometry": f["geometry"], "properties": q})
        rp = [r["properties"] for r in removed]
        byc = collections.Counter(r["removed_class"] for r in rp)
        report = dict(pass_id=pass_id, before=len(vessels_fc["features"]), after=len(kept), removed=len(removed), removed_by_class=dict(byc),
                      removed_flagged_gfw_confirmed=sum(1 for r in rp if r["matched_note"] == FLAG_NOTE),
                      removed_by_entry_type=dict(collections.Counter(r["matched_entry_type"] for r in rp)),
                      removed_by_gfw_label=dict(collections.Counter(str(r["matched_gfw_label"]) for r in rp)),
                      removed_distance_m=dict(median=float(np.median([r["matched_distance_m"] for r in rp])) if rp else None, max=max([r["matched_distance_m"] for r in rp], default=None)),
                      kept_within_distance_of_flagged_object=sum(1 for k in kept if k["properties"]["near_flagged_object"]),
                      kept_within_distance_of_flagged_gfw_confirmed_object=sum(1 for k in kept if k["properties"]["near_flagged_object_gfw_confirmed"]),
                      distance_m=self.D, rule=self.version)
        return ({"type": "FeatureCollection", "features": kept}, {"type": "FeatureCollection", "features": removed}, report)


CSV_COLS = ["id", "lon", "lat", "length_m", "width_m", "peak_sigma0_db_vv", "removed_class", "matched_object", "matched_entry_type", "matched_list_class",
            "matched_note", "matched_distance_m", "matched_gfw_label", "matched_gfw_structure_id", "matched_gfw_months"]


def write_outputs(out_dir, kept_fc, removed_fc, report, stem="vessels_v3b"):
    import csv
    out_dir = Path(out_dir); out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{stem}_filtered.geojson").write_text(json.dumps(kept_fc))
    (out_dir / f"{stem}_removed_static.geojson").write_text(json.dumps(removed_fc))
    with open(out_dir / "removed_static.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_COLS, extrasaction="ignore"); w.writeheader(); [w.writerow(r["properties"]) for r in removed_fc["features"]]
    (out_dir / "filter_report.json").write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("--config", default="config/study_area.json")
    ap.add_argument("--vessels", required=True); ap.add_argument("--out-dir", default=None); ap.add_argument("--pass-id", default=None)
    a = ap.parse_args()
    sf = StaticFilter.from_config(a.config)
    k, r, rep = sf.split(json.load(open(a.vessels)), a.pass_id)
    rep["input_file"] = a.vessels
    if a.out_dir: write_outputs(a.out_dir, k, r, rep)
    print(json.dumps(rep, indent=1))
