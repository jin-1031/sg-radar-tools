"""Command-line interface for reproducible PCR 1.0 augmentation."""

import argparse
import gzip
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from fractions import Fraction
from pathlib import Path

import pcr_loader
from augmentation_manifest import derive, digest, parent_context, read_json, read_mapping, verify_mapping, write_json
from spatial_augmentation import point_edits, write_edits
from spatial_assets import cfg_assets, package_cfg
from spatial_profile import bounds, load_profile

TOOL_VERSION = "1.0.0"
ADVANCED_VERSION = "1.1.0"
SPATIAL_VERSION = "1.2.0"
KINDS = {"point": "point_dropout", "burst": "burst_point_dropout", "frame": "frame_dropout_random",
         "frame-window": "frame_dropout_window", "empty": "empty_frame", "time": "time_scale"}


def integer(text, limit):
    if not re.fullmatch(r"[0-9]{1,20}", str(text)) or not 0 <= int(text) <= limit:
        raise ValueError(f"integer outside 0–{limit}: {text}")
    return int(text)


def fraction(text):
    if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,6})?", text):
        raise ValueError(f"invalid decimal: {text}")
    return Fraction(text)


def parse_step(value, seed):
    command, *fields = value.split(":")
    if value == "geometry":
        return ({"type": "geometry", "parameters": {}, "seed": seed, "tool_version": SPATIAL_VERSION},
                ["--op", "geometry", "all", 0, 0, 0, ""])
    shapes = {"point": 1, "burst": 4, "frame": 1, "frame-window": 3, "empty": 3, "time": 1}
    if command in {"xyz", "doppler", "outliers", "background", "space-drop"}:
        return parse_advanced(command, fields, seed)
    if command not in shapes or len(fields) != shapes[command]:
        raise ValueError(f"invalid step syntax: {value}")
    start, end, rate, ratio, axis = 0, 0, 0, Fraction(1), "all"
    params = {}
    if command in {"point", "burst", "frame"}:
        percent = fraction(fields.pop(0))
        basis_points = percent * 100
        if basis_points.denominator != 1 or not 0 <= basis_points <= 10000:
            raise ValueError("dropout must be 0 to 100 percent with at most two decimal places")
        rate = int(basis_points)
        params["rate_basis_points"] = rate
    if command in {"burst", "frame-window", "empty"}:
        axis, lo, hi = fields
        if axis not in {"time", "index"}:
            raise ValueError("range axis must be time or index")
        start = integer(lo, 2**63)
        end = integer(hi, 2**63)
        if start >= end:
            raise ValueError("range must satisfy start < end")
        params.update(axis=axis, start_inclusive=start, end_exclusive=end)
    if command == "empty":
        rate = 10000
    if command == "time":
        ratio = fraction(fields[0])
        if ratio <= 0 or max(ratio.numerator, ratio.denominator) > 1_000_000:
            raise ValueError("time factor must be positive with reduced numerator and denominator <= 1,000,000")
        params.update(numerator=ratio.numerator, denominator=ratio.denominator)

    return ({"type": KINDS[command], "parameters": params, "seed": seed, "tool_version": TOOL_VERSION},
            [KINDS[command], axis, start, end, rate, ratio.numerator, ratio.denominator])


def parse_advanced(command, fields, seed):
    count = {"xyz": 3, "doppler": 1, "outliers": 10, "background": 1, "space-drop": 8}[command]
    if len(fields) not in (count, count + 3):
        raise ValueError(f"invalid {command} parameters")
    axis, start, end = "all", 0, 0
    if len(fields) > count:
        axis, begin, stop = fields[count:]
        start, end = integer(begin, 2**63), integer(stop, 2**63)
        if axis not in {"index", "time"} or start >= end:
            raise ValueError("advanced window must be index or time and satisfy start < end")
    data = fields[:count]
    rate, params = 0, {}
    if command in {"outliers", "background", "space-drop"}:
        basis_points = fraction(data.pop(0))*100
        if basis_points.denominator != 1 or not 0 <= basis_points <= 10000:
            raise ValueError("advanced point rate must be 0–100% with two decimal places at most")
        rate = int(basis_points)
        params["rate_basis_points"] = rate
    coordinate = data.pop(0) if command == "space-drop" else "sensor"
    if coordinate not in {"sensor", "common"}:
        raise ValueError("box coordinate must be sensor or common")
    values = [float(item) for item in data]
    if any(not math.isfinite(value) for value in values):
        raise ValueError("non-finite advanced step")
    kind = {"xyz": "xyz_noise", "doppler": "doppler_noise", "outliers": "outlier_insert",
            "background": "background_insert", "space-drop": "space_dropout_"+coordinate}[command]
    if command in {"outliers", "space-drop"}:
        params.update(box_m=bounds(values[:6]), coordinate=coordinate)
    if command == "xyz":
        params.update(max_axis_m=values, distribution="uniform")
    elif command == "doppler":
        params.update(max_delta_mps=values[0], distribution="uniform")
    elif command == "outliers":
        params.update(power_raw=values[6], doppler_mps=values[7], minimum_separation_m=values[8])
    if axis != "all":
        params.update(axis=axis, start_inclusive=start, end_exclusive=end)
    return ({"type": kind, "parameters": params, "seed": seed, "tool_version": ADVANCED_VERSION},
            ["--op", kind, axis, start, end, rate, ",".join(map(repr, values))])


def invoke(core, *args):
    process = subprocess.run([str(core), *map(str, args)], capture_output=True, encoding="utf-8", errors="replace")
    if process.returncode:
        raise ValueError(process.stderr.strip() or f"PCR core exited {process.returncode}")
    return process.stdout


def resolve_pcr(value):
    path = Path(value).resolve(strict=True)
    if path.suffix.lower() != ".pcr" or not path.is_file():
        raise ValueError(f"expected a PCR file: {path}")
    return path


def determine_sha(supplied):
    if supplied is None:
        process = subprocess.run(["git", "-C", str(Path(__file__).resolve().parent), "rev-parse", "HEAD"],
                                 capture_output=True, text=True)
        supplied = process.stdout.strip()
    if not re.fullmatch(r"[a-f0-9]{40}", supplied):
        raise ValueError("provide the verified full Radar tools base SHA with --source-sha")
    return supplied


def build_plan(args, case, root):
    path = resolve_pcr(root / case["input"])
    output = (root / case["output"]).resolve()
    if output == path or output.is_relative_to(path.parent) or any(
            part.lower() in {"raw", "processed"} for part in output.parts):
        raise ValueError("choose a dedicated output outside the raw/processed input directory")
    if output.exists():
        raise FileExistsError(f"output already exists: {output}")
    name = case.get("name") or path.stem
    if not name or name in {".", ".."} or re.search(r'[\\/:*?"<>|\x00-\x1f]', name) or name.endswith((" ", ".")):
        raise ValueError("invalid output name")
    seed = integer(case.get("seed", args.seed), 2**32 - 1)
    session = case.get("session")
    selected = str(integer(session, 2**32 - 1)) if session is not None else "all"
    specification = case.get("steps", [])
    if not isinstance(specification, list):
        raise ValueError("steps must be an ordered list")
    parsed = [parse_step(item, seed) for item in specification]
    copy_bytes = bool(case.get("copy_bytes", False))
    if copy_bytes and (session is not None or parsed):
        raise ValueError("byte copy allows neither session selection nor transformation")
    profile = case.get("space_profile", args.space_profile)
    donor = case.get("background_donor", args.background_donor)
    spatial_options = {key: ((root / value).resolve(strict=True) if
                       (value := case.get(key, getattr(args, key))) else None)
                       for key in ("spatial_plan", "target_profile", "roi_overrides", "config_runner",
                                   "background_builder")}
    geometry_count = specification.count("geometry")
    if geometry_count != int(bool(spatial_options["spatial_plan"])):
        raise ValueError("use exactly one geometry step with a reviewed --spatial-plan")
    if spatial_options["target_profile"] and not geometry_count:
        raise ValueError("--target-profile requires a geometry step")
    if spatial_options["roi_overrides"] and (parsed or session is not None or donor):
        raise ValueError("ROI sensitivity reuses the complete original PCR byte for byte; omit session and steps")
    if (geometry_count or spatial_options["roi_overrides"]) and not spatial_options["config_runner"]:
        raise ValueError("spatial output requires --config-runner from the ElevSafe evaluation build")
    if geometry_count and any(step["type"] == "xyz_noise" for step, _ in parsed):
        raise ValueError("geometry cannot be combined with XYZ noise because its coordinates are reviewed")
    return {
        "input": path, "output": output, "name": name, "seed": seed, "selected": selected,
        "source_is_raw": path.parent.name.lower() == "raw", "copy_bytes": copy_bytes or bool(spatial_options["roi_overrides"]),
        "steps": [step for step, _ in parsed], "core_args": [value for _, step in parsed for value in step],
        "parent_manifest": args.parent_manifest, "parent_annotations": args.parent_annotations,
        "space_profile": (root / profile).resolve(strict=True) if profile else None,
        "background_donor": (root / donor).resolve(strict=True) if donor else None,
        **spatial_options,
    }


def advanced_context(plan, context):
    if not any(step["tool_version"] != TOOL_VERSION for step in plan["steps"]):
        return None, []
    native, _, _, profile = load_profile(plan["space_profile"])
    parents, _, _ = context
    expected = profile["config"]["sha256"] if profile["config"] else None
    if expected and any((row["config"] or {}).get("sha256") != expected for row in parents.values()
                        if plan["selected"] in ("all", str(row["session_id"]))):
        raise ValueError("space cfg differs from parent manifest")
    profile["profile_sha256"] = digest(plan["space_profile"])
    opts = ["--space", ",".join(map(repr, native))]
    if any(step["type"] == "background_insert" for step in plan["steps"]):
        reference = plan["background_donor"]
        if not reference:
            raise ValueError("background insertion requires --background-donor")
        donor = read_json(reference)
        if (donor.get("schema_version") != 1 or donor.get("review_status") != "reviewed" or
                donor.get("empty_scene") is not True or not donor.get("source")
                or not expected or donor.get("config_sha256") != expected or not parents):
            raise ValueError("background donor requires reviewed empty scene and cfg matching the parent")
        file = resolve_pcr(reference.parent / donor["pcr"])
        if file == plan["input"] or digest(file) != donor["pcr_sha256"]:
            raise ValueError("invalid background donor PCR identity")
        profile["donor"] = {**donor, "pcr": str(file), "descriptor_sha256": digest(reference)}
        opts += ["--donor", file]
    return profile, opts


def collect_audit(raw, bundle, steps, mapping, stats):
    measurements, originals, inserted = [], {}, {}
    kept = {(sid, row["source_index"]): row for sid in mapping for row in mapping[sid]
            if row["output_index"] is not None}
    finished = set()
    output = bundle / "point-lineage.csv.gz"
    with raw.open(encoding="ascii") as source, output.open("wb") as target:
        with gzip.GzipFile(fileobj=target, filename="", mode="wb", mtime=0) as compressed:
            compressed.write(b"session_id,source_frame,output_frame,stage_and_origin_by_output_point\n")
            for line in source:
                item, *columns = line.rstrip().split(",")
                if item == "S":
                    sid, stage, attempted, changed, rejected, added, removed = map(int, columns[:7])
                    total, squares, maximum = map(float, columns[7:])
                    result = {"session_id": sid, "step_index": stage, "type": steps[stage]["type"],
                              "attempted": attempted, "changed": changed, "rejected": rejected,
                              "added": added, "removed": removed}
                    if result["type"] in {"xyz_noise", "doppler_noise"}:
                        result.update(mean_abs=total/changed if changed else 0,
                                      rms=math.sqrt(squares/changed) if changed else 0, max_abs=maximum,
                                      unit="m" if result["type"] == "xyz_noise" else "m/s")
                    measurements.append(result)
                    continue
                if item != "P":
                    raise ValueError("unexpected point audit record")
                sid, source_frame, target_frame = map(int, columns[:3])
                key = sid, source_frame
                points = columns[3:]
                row = kept[key]
                if (key in finished or target_frame != row["output_index"] or len(points) != row["points_after"]):
                    raise ValueError("point audit disagrees with frame mapping")
                finished.add(key)
                preserved = sum(origin.startswith("-1:") for origin in points)
                originals[sid] = originals.get(sid, 0) + preserved
                inserted[sid] = inserted.get(sid, 0) + len(points) - preserved
                compressed.write((",".join(columns) + "\n").encode("ascii"))
    if finished != kept.keys():
        raise ValueError("point audit is incomplete")
    for record in stats:
        sid = record["session_id"]
        record["inserted_points_retained"] = inserted.get(sid, 0)
        record["original_points_retained"] = originals.get(sid, 0)
        before = record["before_points"]
        record["removed_fraction"] = (before - originals.get(sid, 0))/before if before else None
    raw.unlink()
    return {"point_lineage": output.name, "point_lineage_sha256": digest(output), "step_statistics": measurements}


def materialize(args, plan):
    if not (plan["spatial_plan"] or plan["roi_overrides"]):
        return write_bundle(args, plan)
    with tempfile.TemporaryDirectory(prefix="pcr-spatial-") as temp:
        scratch = Path(temp)
        source_hash = digest(plan["input"])
        info, edits_file, trajectories = None, None, []
        if plan["spatial_plan"]:
            edits, info, trajectories = point_edits(plan["input"], source_hash, plan["selected"],
                plan["spatial_plan"], plan["space_profile"], plan["target_profile"])
            if info["kind"] == "synthetic_environment" and any(
                    step["type"] in {"outlier_insert", "background_insert", "space_dropout_sensor",
                                     "space_dropout_common"} for step in plan["steps"]):
                raise ValueError("synthetic environment disallows insertion and coordinate-dependent dropout")
            edits_file = scratch / "point-edits.txt"
            write_edits(edits_file, plan["selected"], edits)
            next(step for step in plan["steps"] if step["type"] == "geometry")["parameters"].update(
                kind=info["kind"], plan_sha256=info["plan_sha256"],
                source_profile_sha256=info["source_profile"]["profile_sha256"],
                target_profile_sha256=info["target_profile"]["profile_sha256"])
        assets = cfg_assets(plan, info)
        if plan["roi_overrides"]:
            plan["steps"].append({"type": "roi_sensitivity", "seed": plan["seed"], "tool_version": SPATIAL_VERSION,
                                  "parameters": {"overrides_sha256": digest(plan["roi_overrides"]),
                                                 "changes": assets[2]}})
        prepared = scratch / "environment"
        environment = package_cfg(prepared, assets, plan["config_runner"],
                                  plan["background_builder"])
        return write_bundle(args, plan, source_hash, edits_file, info, trajectories, (prepared, environment))


def write_bundle(args, plan, prepared_hash=None, edits_file=None, geometry_info=None, trajectories=(), prepared=None):
    source, target = plan["input"], plan["output"]
    environment = prepared[1] if prepared else None
    source_hash = digest(source)
    if prepared_hash and prepared_hash != source_hash:
        raise ValueError("input PCR changed during spatial validation")
    context = parent_context(source, source_hash, args.parent_manifest, args.parent_annotations, args.asset_root)
    spatial, advanced_args = advanced_context(plan, context) if not plan["roi_overrides"] else (None, [])
    if plan["roi_overrides"] and any((row["config"] or {}).get("sha256") != environment["configuration_source_sha256"]
                                   for row in context[0].values()):
        raise ValueError("sensitivity cfg differs from parent manifest")
    if environment:
        expected = load_profile(plan["space_profile"])[3]["background"]
        if any((row["background"] or {}).get("sha256") != (expected or {}).get("sha256")
               for row in context[0].values() if plan["selected"] in ("all", str(row["session_id"]))):
            raise ValueError("spatial background differs from parent manifest")
    if geometry_info:
        if spatial["profile_sha256"] != geometry_info["source_profile"]["profile_sha256"] or (
                spatial["config"]["sha256"] != geometry_info["source_profile"]["config"]["sha256"]):
            raise ValueError("source profile or cfg changed during spatial validation")
        if environment["configuration_source_sha256"] != geometry_info["target_profile"]["config"]["sha256"]:
            raise ValueError("target cfg changed during spatial validation")
        advanced_args += ["--edits", edits_file]
    core_args = [plan["selected"], plan["seed"], *advanced_args, *plan["core_args"]]
    if args.dry_run:
        if plan["copy_bytes"]:
            table = invoke(args.core, "inspect", source)
        else:
            table = invoke(args.core, "plan", source, "-", *core_args)
        rows = read_mapping(table)
        return {"input": str(source), "output": str(target), "source_sha256": source_hash,
                "selected": plan["selected"], "steps": plan["steps"], "geometry": geometry_info,
                "published": False,
                "sessions": {key: {"before": len(frames),
                                   "after": sum(f["output_index"] is not None for f in frames)}
                             for key, frames in rows.items()}}

    target.parent.mkdir(parents=True, exist_ok=True)
    lock = target.with_name(target.name + ".lock")
    lock.mkdir()
    try:
        if target.exists():
            raise FileExistsError(target)
        with tempfile.TemporaryDirectory(prefix=".pcr-", dir=target.parent) as scratch:
            bundle = Path(scratch) / "bundle"
            (bundle / "augmented").mkdir(parents=True)
            relative = Path("augmented") / (plan["name"] + ".pcr")
            output = bundle / relative
            audit_file = bundle / "point-audit.tmp"
            if plan["copy_bytes"]:
                table = invoke(args.core, "inspect", source)
                shutil.copyfile(source, output)
            else:
                table = invoke(args.core, "write", source, output, *core_args,
                               *(("--audit", audit_file) if spatial else ()))

            invoke(args.core, "inspect", output)
            recording = pcr_loader.load(output)
            mapping = read_mapping(table)
            verify_mapping(recording, mapping)
            with source.open("rb") as src, output.open("rb") as dst:
                if src.read(80) != dst.read(80):
                    raise ValueError("PCR identity, capture timestamp or sensor metadata changed")
                src.seek(96)
                dst.seek(96)
                if src.read(32) != dst.read(32):
                    raise ValueError("PCR reserved header bytes changed")
            output_hash = digest(output)
            if digest(source) != source_hash:
                raise ValueError("source PCR changed while processing")
            if plan["copy_bytes"] and output_hash != source_hash:
                raise ValueError("byte-copy does not match the input")
            rows, labels, stats = derive(relative, output_hash, source_hash, recording, mapping, plan, context)
            audit = collect_audit(audit_file, bundle, plan["steps"], mapping, stats) if spatial else {}
            if environment:
                shutil.copytree(prepared[0], bundle / "environment")
                for row, label in zip(rows, labels, strict=True):
                    for key in ("config", "background"):
                        row[key] = label[key] = environment[key]
                    row["environment_status"] = "unreviewed"
                if geometry_info:
                    counts = next(step for step in audit["step_statistics"] if step["type"] == "geometry")
                    geometry_info["matched_before_step"] = counts["attempted"]
                    geometry_info["removed_before_step"] = geometry_info["point_indices_matched"] - counts["attempted"]
                    links = {row["source_index"]: row for row in mapping[int(plan["selected"])]}
                    evidence_files = {"spatial-plan.json": (plan["spatial_plan"], geometry_info["plan_sha256"]),
                                      "source-profile.json": (plan["space_profile"],
                                          geometry_info["source_profile"]["profile_sha256"])}
                    if plan["target_profile"]:
                        evidence_files["target-profile.json"] = (
                            plan["target_profile"], geometry_info["target_profile"]["profile_sha256"])
                    environment["evidence_sha256"] = {}
                    for name, (original, expected) in evidence_files.items():
                        evidence = bundle / "environment" / name
                        shutil.copyfile(original, evidence)
                        if digest(evidence) != expected:
                            raise ValueError(f"spatial evidence changed before bundle publication: {name}")
                        environment["evidence_sha256"][name] = expected
                    location = bundle / "environment/spatial-review.json"
                    write_json(location, {"schema_version": 1, "review_status": "unreviewed", "geometry": geometry_info,
                        "planned_trajectory_evidence": [{**row, "output_frame": links[row["source_frame"]]["output_index"],
                                                "output_us": links[row["source_frame"]]["output_us"]}
                                                for row in trajectories]})
                    environment["spatial_review_sha256"] = digest(location)
                    for label in labels:
                        label["spatial_reference"] = "environment/spatial-review.json"
            if spatial and spatial.get("donor") and digest(spatial["donor"]["pcr"]) != spatial["donor"]["pcr_sha256"]:
                raise ValueError("background donor changed while processing")
            map_path = bundle / "frame-time-map.csv"
            map_path.write_text(table, encoding="ascii", newline="\n")
            manifest = {"schema_version": 1, "data_root": ".", "file_count": 1,
                        "unique_file_sha256": 1, "entries": rows, "errors": []}
            write_json(bundle / "dataset-manifest.json", manifest)
            write_json(bundle / "annotations.json", {"schema_version": 1, "annotations": labels})
            software = {"version": SPATIAL_VERSION if environment else ADVANCED_VERSION if spatial else TOOL_VERSION,
                        "git_sha": args.source_sha,
                        "core_sha256": digest(args.core),
                        "core_version": invoke(args.core, "--version").strip(),
                        "python_files_sha256": {name: digest(Path(__file__).with_name(name))
                                                for name in ("pcr_augment.py", "augmentation_manifest.py", "pcr_loader.py",
                                                             "spatial_profile.py", "spatial_augmentation.py",
                                                             "spatial_assets.py")}}
            metadata = {
                "schema_version": 1, "source_type": "augmented", "input_pcr": str(source),
                "input_pcr_sha256": source_hash, "output_pcr": relative.as_posix(), "output_pcr_sha256": output_hash,
                "parent_annotations": str(args.parent_annotations) if args.parent_annotations else None,
                "parent_annotations_sha256": digest(args.parent_annotations) if args.parent_annotations else None,
                "seed": plan["seed"], "steps": plan["steps"], "sessions": stats,
                "config_profiles": [{"session_id": row["session_id"], "config": row["config"],
                                     "background": row["background"]} for row in rows],
                "frame_time_map_sha256": digest(map_path), "software": software,
                "serialization": "byte_copy" if plan["copy_bytes"] else "pcr1_1000_reserialized",
                "target_policy": "preserve recorded target records; no synthetic reassociation",
            }
            if spatial:
                metadata.update(spatial_profile=spatial, **audit)
            if environment:
                metadata["environment"] = environment
            write_json(bundle / "augmentation-metadata.json", metadata)
            bundle.rename(target)
        return {"output": str(target), "input_sha256": source_hash, "output_sha256": output_hash,
                "sessions": stats}
    finally:
        lock.rmdir()


def verify(args):
    bundle = args.bundle.resolve(strict=True)
    def bundle_file(reference):
        relative = Path(reference)
        path = (bundle / relative).resolve(strict=True)
        if relative.is_absolute() or not path.is_relative_to(bundle) or not path.is_file():
            raise ValueError(f"invalid bundle file path: {reference}")
        return path

    meta = read_json(bundle_file("augmentation-metadata.json"))
    file = bundle_file(meta["output_pcr"])
    table = bundle_file("frame-time-map.csv")
    if digest(file) != meta["output_pcr_sha256"] or digest(table) != meta["frame_time_map_sha256"]:
        raise ValueError("bundle hash check failed")
    if "point_lineage" in meta and digest(bundle_file(meta["point_lineage"])) != meta["point_lineage_sha256"]:
        raise ValueError("point lineage hash check failed")
    if environment := meta.get("environment"):
        checks = {"signal.cfg": environment["config"]["sha256"]}
        if environment["background"]:
            checks["background.csv"] = environment["background"]["sha256"]
        if "spatial_review_sha256" in environment:
            checks["spatial-review.json"] = environment["spatial_review_sha256"]
        for name in ("spatial-plan.json", "source-profile.json", "target-profile.json"):
            if name in environment.get("evidence_sha256", {}):
                checks[name] = environment["evidence_sha256"][name]
        for name, expected in checks.items():
            if digest(bundle_file(f"environment/{name}")) != expected:
                raise ValueError(f"spatial bundle SHA256 mismatch: {name}")
    invoke(args.core, "inspect", file)
    verify_mapping(pcr_loader.load(file), read_mapping(table.read_text(encoding="ascii")))
    if args.input and digest(resolve_pcr(args.input)) != meta["input_pcr_sha256"]:
        raise ValueError("original input hash check failed")
    return {"bundle": str(bundle), "verified_sha256": meta["output_pcr_sha256"]}


def parse_arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", default=os.getenv("PCR_AUGMENT_CORE"), type=Path,
                        help="compiled pcr_augment_core executable")
    sub = parser.add_subparsers(dest="command", required=True)
    inspect = sub.add_parser("inspect")
    inspect.add_argument("input", type=Path)
    check = sub.add_parser("verify")
    check.add_argument("bundle", type=Path)
    check.add_argument("--input", type=Path)
    for name in ("augment", "batch"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--seed", type=int, default=1127)
        cmd.add_argument("--source-sha")
        cmd.add_argument("--dry-run", action="store_true")
        cmd.add_argument("--parent-manifest", type=Path)
        cmd.add_argument("--parent-annotations", type=Path)
        cmd.add_argument("--asset-root", type=Path)
        cmd.add_argument("--space-profile", type=Path)
        cmd.add_argument("--background-donor", type=Path)
        cmd.add_argument("--spatial-plan", type=Path)
        cmd.add_argument("--target-profile", type=Path)
        cmd.add_argument("--roi-overrides", type=Path)
        cmd.add_argument("--config-runner", type=Path)
        cmd.add_argument("--background-builder", type=Path)
        if name == "augment":
            cmd.add_argument("input", type=Path)
            cmd.add_argument("--output", type=Path, required=True)
            cmd.add_argument("--name")
            cmd.add_argument("--session", type=int)
            cmd.add_argument("--step", action="append", default=[])
            cmd.add_argument("--copy-bytes", action="store_true")
        else:
            cmd.add_argument("recipe", type=Path)
            cmd.add_argument("--output", type=Path, required=True, help="new root for bundles and batch-result.json")
    args = parser.parse_args()
    if args.core is None:
        parser.error("--core or PCR_AUGMENT_CORE is required")
    return args


def main(args):
    args.core = args.core.resolve(strict=True)
    if args.command == "verify":
        return verify(args), 0
    if args.command == "inspect":
        path = resolve_pcr(args.input)
        table = read_mapping(invoke(args.core, "inspect", path))
        recording = pcr_loader.load(path)
        return {"sha256": digest(path), "session_count": recording.header.session_count,
                "frame_count": recording.header.total_frame_count,
                "sessions": [{"id": s.id, "frames": len(s.frames),
                              "points": sum(f["points_before"] for f in table[s.id])} for s in recording.sessions]}, 0
    args.source_sha = determine_sha(args.source_sha) if not args.dry_run else args.source_sha
    for name in ("parent_manifest", "parent_annotations", "asset_root"):
        value = getattr(args, name)
        if value is not None:
            setattr(args, name, value.resolve(strict=True))
    if args.command == "augment":
        case = {"input": args.input, "output": args.output, "name": args.name, "session": args.session,
                "copy_bytes": args.copy_bytes, "steps": args.step}
        return materialize(args, build_plan(args, case, Path.cwd())), 0

    cases = read_json(args.recipe)
    if cases.get("schema_version") != 1 or not isinstance(cases.get("cases"), list) or not cases["cases"]:
        raise ValueError("expected a nonempty version 1 batch case list")
    root = args.output.resolve()
    if root.exists() or any(part.lower() in {"raw", "processed"} for part in root.parts):
        raise ValueError("choose a new batch output outside the raw/processed directory")
    recipe_root = args.recipe.resolve().parent
    results, destinations = [], set()
    plans = []
    for entry in cases["cases"]:
        try:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", entry["name"]):
                raise ValueError("invalid batch case name")
            if entry["name"].casefold() in destinations:
                raise ValueError("duplicate batch case name")
            destinations.add(entry["name"].casefold())
            plans.append(build_plan(args, {**entry, "output": root / entry["name"]}, recipe_root))
        except (OSError, ValueError, KeyError, TypeError) as error:
            results.append({"case": entry.get("name") if isinstance(entry, dict) else None, "error": str(error)})
    if not args.dry_run:
        root.mkdir(parents=True, exist_ok=False)
    for plan in plans:
        try:
            results.append({"case": plan["name"], **materialize(args, plan)})
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
            results.append({"case": plan["name"], "error": str(error)})
    result = {"schema_version": 1, "cases": results}
    if not args.dry_run:
        write_json(root / "batch-result.json", result)
    return result, int(any("error" in item for item in results))


if __name__ == "__main__":
    try:
        result, status = main(parse_arguments())
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(status)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, OverflowError, subprocess.TimeoutExpired) as error:
        print(f"pcr augmentation: {error}", file=sys.stderr)
        sys.exit(1)
