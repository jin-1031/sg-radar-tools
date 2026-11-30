"""Translate the C++ PCR frame map into the ElevSafe v1 evaluation contract."""

import copy
import csv
import hashlib
import io
import json
import statistics
from collections import defaultdict
from pathlib import Path


def digest(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def read_json(path):
    with Path(path).open(encoding="utf-8-sig") as stream:
        return json.load(stream)


def write_json(path, payload):
    with Path(path).open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")


def read_mapping(text):
    result = defaultdict(list)
    for row in csv.DictReader(io.StringIO(text)):
        values = {key: int(value) if value else None for key, value in row.items()}
        result[values.pop("session_id")].append(values)
    return result


def verify_mapping(recording, mapping):
    # Empty sessions produce no rows. Validate every recorded session and every output frame.
    if set(mapping) - {session.id for session in recording.sessions}:
        raise ValueError("mapping references an unexpected output session")
    if recording.header.total_frame_count != sum(len(s.frames) for s in recording.sessions):
        raise ValueError("PCR header frame count differs from the reader result")
    for session in recording.sessions:
        selected = [row for row in mapping.get(session.id, []) if row["output_index"] is not None]
        if len(selected) != len(session.frames):
            raise ValueError(f"frame count differs from map in session {session.id}")
        elapsed = 0
        for index, (frame, row) in enumerate(zip(session.frames, selected, strict=True)):
            if index:
                elapsed += frame.delta_us
            if (row["output_index"], row["output_us"], row["frame_count"], row["points_after"]) != (
                    index, elapsed, frame.frame_count, len(frame.points)):
                raise ValueError(f"frame {index} differs from map in session {session.id}")


def parent_context(path, source_hash, manifest_path, label_path, asset_root):
    if label_path and not manifest_path:
        raise ValueError("--parent-annotations requires --parent-manifest")
    if not manifest_path:
        return {}, {}, Path.cwd()
    manifest = read_json(manifest_path)
    if manifest["schema_version"] != 1:
        raise ValueError("unsupported parent manifest")
    data_root = Path(manifest["data_root"])
    if not data_root.is_absolute():
        data_root = manifest_path.parent / data_root
    entries = {}
    for row in manifest["entries"]:
        if (data_root / row["pcr"]).resolve() != path:
            continue
        if row["pcr_sha256"] != source_hash:
            raise ValueError("input differs from the hash in the parent manifest")
        if row["session_id"] in entries:
            raise ValueError("duplicate input session in parent manifest")
        entries[row["session_id"]] = row
    if not entries:
        raise ValueError("input was not found in the parent manifest")
    labels = {}
    if label_path:
        document = read_json(label_path)
        if document["schema_version"] != 1:
            raise ValueError("unsupported parent annotation collection")
        by_scenario = {row["scenario_id"]: row for row in entries.values()}
        for label in document["annotations"]:
            row = by_scenario.get(label["scenario_id"])
            if row is None:
                continue
            reference = {"path": row["pcr"], "sha256": source_hash, "session_id": row["session_id"]}
            if (label["schema_version"] != 1 or label["pcr"] != reference
                    or any(label[key] != row[key] for key in
                           ("source_session_id", "source_type", "config", "background"))
                    or row["session_id"] in labels):
                raise ValueError("parent annotation does not match parent manifest")
            labels[row["session_id"]] = label
    return entries, labels, (asset_root or manifest_path.parent).resolve()


def time_mapper(steps):
    factors = [step["parameters"] for step in steps if step["type"] == "time_scale"]

    def map_us(value):
        for params in factors:
            num, den = params["numerator"], params["denominator"]
            value = (value * num + den // 2) // den
        return value

    return map_us


def map_interval(interval, map_us):
    result = copy.deepcopy(interval)
    if "start_us" in interval:
        start = interval["start_us"]
        origin = map_us(start)
        for key in ("delay_min_us", "delay_max_us"):
            if key in interval:
                result[key] = map_us(start + interval[key]) - origin
        if "uncertainty_us" in interval:
            window = interval["uncertainty_us"]
            result["uncertainty_us"] = max(origin - map_us(start - window), map_us(start + window) - origin)
    for key in ("start_us", "end_us", "recovery_us"):
        if key in interval:
            result[key] = map_us(interval[key])
    return result


def evidence(parent, frame_rows):
    results = []
    for event in (parent or {}).get("expected", []):
        if "start_us" not in event or "end_us" not in event:
            results.append({"type": event["type"], "status": "unlocalized"})
            continue
        source = [row for row in frame_rows if event["start_us"] <= row["source_us"] <= event["end_us"]]
        kept = [row for row in source if row["output_index"] is not None]
        nonempty = sum(row["points_after"] > 0 for row in kept)
        status = "has_nonempty_frames" if nonempty else "all_retained_frames_empty" if kept else "no_retained_frames"
        results.append({"type": event["type"], "person_id": event.get("person_id"), "status": status,
                        "source_frames": len(source), "retained_frames": len(kept), "nonempty_frames": nonempty})
    return results


def asset(base, reference):
    if reference is None:
        return None
    path = (base / reference["path"]).resolve(strict=True)
    if digest(path) != reference["sha256"]:
        raise ValueError(f"asset does not match parent manifest SHA256: {path}")
    return {"path": str(path), "sha256": reference["sha256"]}


def derive(output_path, output_hash, source_hash, recording, mapping, plan, context):
    parents, labels, asset_root = context
    rows, annotations, stats = [], [], []
    steps = plan["steps"]
    spatial_review = any(step["type"] in {"geometry", "roi_sensitivity"} for step in steps)
    map_us = time_mapper(steps)
    retimed = any(step["parameters"]["numerator"] != step["parameters"]["denominator"]
                  for step in steps if step["type"] == "time_scale")
    for index, session in enumerate(recording.sessions):
        parent = parents.get(session.id, {})
        if plan["parent_manifest"] and not parent:
            raise ValueError(f"session {session.id} is not in the parent manifest")
        parent_label = labels.get(session.id)
        links = mapping.get(session.id, [])
        kept = [row for row in links if row["output_index"] is not None]
        gaps = [f.delta_us for f in session.frames[1:]]
        end_us = sum(gaps) if kept else None
        source_id = parent.get("source_session_id", f"{source_hash}:{session.id}")
        association = "confirmed" if parent or plan["source_is_raw"] else "unverified"
        source_evaluable = bool(parent_label and parent_label["review_status"] == "reviewed" and parent_label["evaluable"])
        meaning = "unreviewed_spatial_change" if spatial_review else (
            "unreviewed_time_scale" if retimed else "original_action_unchanged")
        provenance = {
            "parent_pcr_sha256": source_hash, "source_session_id": source_id,
            "parent_annotation": str(plan["parent_annotations"]) if parent_label else None,
            "steps": steps, "output_pcr_sha256": output_hash,
            "frame_mapping": "frame-time-map.csv", "time_mapping": "frame-time-map.csv",
            "transformed_annotation": "annotations.json",
            "labels_preserved": True if source_evaluable and not retimed and not spatial_review else None,
            "needs_review": True,
        }
        reason = ("transformed annotation requires independent review" if parent_label else
                  "no parent annotation was provided")
        config = asset(asset_root, parent.get("config"))
        background = asset(asset_root, parent.get("background"))
        scenario = f"{plan['name']}-{output_hash[:12]}-{session.id}"
        rows.append({
            "scenario_id": scenario, "pcr": output_path.as_posix(), "pcr_sha256": output_hash,
            "session_id": session.id, "session_index": index, "source_session_id": source_id,
            "source_type": "augmented", "source_relation": association, "source_candidate": None,
            "capture_date": parent.get("capture_date"), "capture_group": parent.get("capture_group"),
            "split": parent.get("split", "unassigned"), "frame_count": len(kept),
            "empty_frames": sum(row["points_after"] == 0 for row in kept),
            "point_count": sum(row["points_after"] for row in kept),
            "first_us": 0 if kept else None, "last_us": end_us, "duration_us": end_us,
            "mean_fps": len(gaps) * 1_000_000 / end_us if end_us else None,
            "median_delta_us": statistics.median(gaps) if gaps else None,
            "min_delta_us": min(gaps, default=None), "max_delta_us": max(gaps, default=None),
            "config": config, "background": background, "annotation": "annotations.json",
            "environment_status": parent.get("environment_status", "unreviewed"),
            "metadata_status": "pcr_verified", "evaluable": False, "excluded_reason": reason,
            "duplicate_of": None, "augmentation": provenance,
        })
        label = copy.deepcopy(parent_label) if parent_label else {
            "schema_version": 1, "annotation_level": "scenario", "person_scope": "unknown",
            "sources": [], "expected": [], "forbidden": [], "negative_windows": [],
        }
        label.pop("identity_bindings", None)
        label.update(scenario_id=scenario, source_session_id=source_id, source_type="augmented", config=config,
                     background=background, review_status="unreviewed", evaluable=False, reason=reason,
                     pcr={"path": output_path.as_posix(), "sha256": output_hash, "session_id": session.id},
                     augmentation=provenance)
        for key in ("expected", "negative_windows", "control_expectations"):
            if key in label:
                label[key] = [map_interval(interval, map_us) for interval in label[key]]
        if spatial_review:
            # The old action timing can aid review without creating derived scoring rules.
            label.pop("spatial_reference", None)
            label.pop("control_expectations", None)
            for key in ("expected", "forbidden", "negative_windows"):
                label[key] = []
        annotations.append(label)

        before = sum(row["points_before"] for row in links)
        after = sum(row["points_after"] for row in kept)
        stats.append({
            "session_id": session.id, "source_session_id": source_id,
            "before_frames": len(links), "after_frames": len(kept),
            "before_points": before, "after_points": after,
            "removed_fraction": (before - after) / before if before else None,
            "before_duration_us": links[-1]["source_us"] if links else None, "after_duration_us": end_us,
            "parent_label_status": parent_label["review_status"] if parent_label else None,
            "label_meaning": meaning, "needs_review": True, "observability": evidence(parent_label, links),
        })
        if spatial_review:
            stats[-1]["source_temporal_reference_unreviewed"] = [
                map_interval(event, map_us) for event in (parent_label or {}).get("expected", [])
                if event["type"] in {"FALL", "IMMOBILE"} and "start_us" in event and "end_us" in event]
    return rows, annotations, stats
