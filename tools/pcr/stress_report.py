"""Group existing ElevSafe results by source, recipe and seed without rescoring."""

import argparse
import csv
import html
import json
from collections import defaultdict
from pathlib import Path

from augmentation_manifest import read_json, write_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evaluation_run", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    rows = read_json(args.evaluation_run/"scenario-results.json")
    detections = read_json(args.evaluation_run/"detected-events.json")
    summary = read_json(args.evaluation_run/"evaluation-summary.json")
    groups, originals, cases = defaultdict(list), {}, []
    for row in rows:
        source = row["source_session_id"]
        events = detections.get(row["scenario_id"], [])
        first = {kind: min((e["start_us"] for e in events if e["type"] == kind), default=None)
                 for kind in ("FALL", "IMMOBILE")}
        if row["source_type"] == "real_raw":
            originals.setdefault(source, first if row["frames"] else None)
        if row["source_type"] != "augmented":
            continue
        steps = row.get("augmentation", {}).get("steps", [])
        recipe = json.dumps([{"type": step["type"], "parameters": step["parameters"]} for step in steps],
                            sort_keys=True, separators=(",", ":"))
        item = {"scenario_id":row["scenario_id"],"source_session_id":source,"recipe":recipe,
                "seeds":[step["seed"] for step in steps], "first_fall_us":first["FALL"],
                "first_immobile_us":first["IMMOBILE"],"frames":row["frames"],"status":row["status"],
                "reason":row["reason"]}
        groups[source, recipe].append(item)
        cases.append(item)
    all_groups = []
    for (source, recipe), items in groups.items():
        baseline = originals.get(source)
        for row in items:
            for kind in ("fall", "immobile"):
                old = baseline[kind.upper()] if baseline else None
                new = row[f"first_{kind}_us"]
                row[f"{kind}_transition_observation_us"] = new-old if old is not None and new is not None else None
                row[f"{kind}_presence_changed"] = (old is None) != (new is None) if baseline and row["frames"] else None
        valid = [r for r in items if r["frames"]]
        all_groups.append({"source_session_id":source,"recipe":json.loads(recipe),"cases":len(items),
            "seed_count":len({tuple(r["seeds"]) for r in items}),"runs_with_frames":len(valid),
            "fall_observed_runs":sum(r["first_fall_us"] is not None for r in valid),
            "immobile_observed_runs":sum(r["first_immobile_us"] is not None for r in valid)})

    args.output.mkdir(parents=True,exist_ok=False)
    cohorts = {name:summary[name]["statuses"] for name in ("real_only","augmented_only","combined")}
    write_json(args.output/"stress-summary.json",{"schema_version":1,"cohorts":cohorts,
        "groups":all_groups,"cases":cases,"original_observations":originals})
    if cases:
        with (args.output/"stress-cases.csv").open("w",encoding="utf-8-sig",newline="") as stream:
            writer=csv.DictWriter(stream,fieldnames=cases[0].keys())
            writer.writeheader()
            writer.writerows(cases)

    page = ["<!doctype html><html lang='ko'><meta charset='utf-8'><title>ElevSafe 증강 조건별 관측</title>",
            "<style>body{font:16px system-ui;margin:2em}td,th{border:1px solid #bbc;padding:.4em;text-align:left}"
            "table{border-collapse:collapse}code{overflow-wrap:anywhere}</style>",
            "<h1>ElevSafe 증강 조건별 관측</h1><p>원본 세션·변형 순서·강도별 Seed 비교. "
            "아래 관측 횟수는 독립 실제 실험 횟수나 정확도가 아닙니다.</p>",
            "<p>" + html.escape(str(cohorts)) + "</p>",
            "<table><thead><tr><th>원본</th><th>순서와 파라미터</th><th>Seed 수</th>"
            "<th>실행 / 관측 FALL / 관측 IMMOBILE</th></tr></thead><tbody>"]
    for group in all_groups:
        page.append("<tr><td><code>"+html.escape(group["source_session_id"])+
                    "</code></td><td><code>"+html.escape(json.dumps(group["recipe"],ensure_ascii=False))+
                    "</code></td><td>"+str(group["seed_count"])+"</td><td>"+
                    " / ".join(str(group[key]) for key in ("runs_with_frames","fall_observed_runs","immobile_observed_runs"))+
                    "</td></tr>")
    page.append("</tbody></table></html>")
    (args.output/"stress-report.html").write_text("\n".join(page),encoding="utf-8")


if __name__ == "__main__":
    main()
