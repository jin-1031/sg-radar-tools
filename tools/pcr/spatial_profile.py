"""Spatial inputs for offline stress experiments; installation is supplied explicitly."""

import argparse
import json
import math
from pathlib import Path

import pcr_loader
from augmentation_manifest import digest, read_json

AXES = "xyz"


def finite(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"expected a finite number: {value!r}")
    return float(value)


def bounds(values):
    if not isinstance(values, (list, tuple)) or len(values) != 6:
        raise ValueError("box must have six entries: x0,x1,y0,y1,z0,z1")
    checked = [finite(v) for v in values]
    if any(lo >= hi for lo, hi in zip(checked[::2], checked[1::2])):
        raise ValueError("box bounds must increase on all axes")
    return checked


def inside(point, box):
    return all(lo <= val < hi for val, lo, hi in zip(point, box[::2], box[1::2], strict=True))


def intersects_segment(begin, end, box):
    start, stop = 0.0, 1.0
    for a, b, lo, hi in zip(begin, end, box[::2], box[1::2], strict=True):
        if a == b:
            if not lo <= a < hi:
                return False
            continue
        near, far = sorted(((lo-a)/(b-a), (hi-a)/(b-a)))
        start, stop = max(start, near), min(stop, far)
        if start > stop:
            return False
    return True


def read_cfg(path):
    values = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        pair = line.split("#", 1)[0].partition("=")
        if pair[1]:
            values[pair[0].strip()] = pair[2].strip()
    return values


def pose(cfg):
    keys = [f"sensor.{key}" for key in ("tx", "ty", "tz", "roll_deg", "pitch_deg", "yaw_deg")]
    if not all(key in cfg for key in keys):
        raise ValueError("cfg must specify all six sensor pose fields")
    vals = [finite(float(cfg[key])) for key in keys]
    if any(abs(v) > 360 for v in vals[3:]):
        raise ValueError("sensor angles must be within ±360 degrees")
    r, p, y = (math.radians(angle) for angle in vals[3:])
    cr, cp, cy = math.cos(r), math.cos(p), math.cos(y)
    sr, sp, sy = math.sin(r), math.sin(p), math.sin(y)
    # B CoordinateTransform uses Rz(yaw) Ry(pitch) Rx(roll), then adds translation.
    rotation = ((cy*cp, cy*sp*sr-sy*cr, cy*sp*cr+sy*sr),
                (sy*cp, sy*sp*sr+cy*cr, sy*sp*cr-cy*sr),
                (-sp, cp*sr, cp*cr))
    return rotation, vals[:3]


def sensor_to_common(point, transform):
    matrix, shift = transform
    return tuple(sum(a*b for a, b in zip(row, point, strict=True))+offset
                 for row, offset in zip(matrix, shift, strict=True))


def common_to_sensor(point, transform):
    matrix, shift = transform
    relative = [a-b for a, b in zip(point, shift, strict=True)]
    return tuple(sum(a*b for a, b in zip(column, relative, strict=True)) for column in zip(*matrix))


def load_profile(path):
    if path is None:
        raise ValueError("advanced steps require --space-profile")
    doc = read_json(path)
    if doc.get("schema_version") != 1 or not isinstance(doc.get("source"), str) or not doc["source"].strip():
        raise ValueError("space profile requires schema version and explicit bounds source")
    raw = doc["sensor"]
    distance, hfov, vfov, low, high = (finite(raw[k]) for k in
        ("max_range_m", "hfov_deg", "vfov_deg", "doppler_min_mps", "doppler_max_mps"))
    if not 0 < distance <= 1000 or not 0 < hfov < 180 or not 0 < vfov < 180 or not -10000 <= low < high <= 10000:
        raise ValueError("invalid sensor stress envelope")
    native = [distance, math.tan(math.radians(hfov/2)), math.tan(math.radians(vfov/2)), low, high]
    transform, context = None, {"config": None, "regions": {}, "background": None}
    if doc.get("config"):
        configuration = (path.parent / doc["config"]).resolve(strict=True)
        cfg = read_cfg(configuration)
        transform = pose(cfg)
        context["config"] = {"path": str(configuration), "sha256": digest(configuration)}
        for zone in ("cabin", "door", "hall"):
            fields = [f"{zone}.{axis}_{direction}" for axis in AXES for direction in ("min", "max")]
            if all(key in cfg for key in fields):
                context["regions"][zone] = bounds([float(cfg[k]) for k in fields])
        if cfg.get("background.map_path"):
            map_path = (configuration.parent / cfg["background.map_path"]).resolve()
            context["background"] = {"path": str(map_path), "sha256": digest(map_path) if map_path.is_file() else None}
    if transform:
        native.extend([item for row in transform[0] for item in row] + transform[1])
    physical = None
    if "physical_cabin" in doc:
        region = doc["physical_cabin"]
        if region.get("review_status") != "reviewed" or not str(region.get("source", "")).strip():
            raise ValueError("physical cabin bounds require a reviewed source; ROI is not a wall survey")
        physical = bounds(region["box_m"])
    context.update(source=doc["source"], review_status=doc.get("review_status", "exploratory"),
                   sensor=raw, physical_cabin=doc.get("physical_cabin"),
                   coordinate_transform=transform)
    return native, transform, physical, context


def sensor_contains(point, native):
    x, y, z = point
    return (all(math.isfinite(v) for v in point) and y > 0 and math.hypot(x, y, z) <= native[0]
            and abs(x) <= y*native[1] and abs(z) <= math.hypot(x, y)*native[2])


def preview_translation(recording, input_sha, mask, native, transform, physical, regions, dx, dy):
    if transform is None or physical is None:
        raise ValueError("translation preview requires explicit cfg and reviewed physical cabin bounds")
    if (mask.get("schema_version") != 1 or mask.get("pcr_sha256") != input_sha
            or mask.get("review_status") != "reviewed" or not mask.get("reviewer")
            or not mask.get("source") or not mask.get("person_id")):
        raise ValueError("mask needs reviewed independent point provenance and an exact PCR hash")
    session = next((s for s in recording.sessions if s.id == mask.get("session_id")), None)
    entries = mask.get("frames")
    if session is None or not isinstance(entries, list) or not entries:
        raise ValueError("mask requires an existing session and nonempty frames")
    dx, dy = finite(dx), finite(dy)
    previous = None
    point_count = 0
    label_change = bool(dx or dy)
    for entry in entries:
        index = entry["frame_index"]
        if type(index) is not int or index < 0 or index >= len(session.frames) or (
                previous is not None and index != previous + 1):
            raise ValueError("mask frame indices must be consecutive and within the session")
        previous = index
        points = session.frames[index].points
        ids = entry["point_indices"]
        if (not isinstance(ids, list) or not ids or
                any(type(i) is not int or i < 0 or i >= len(points) for i in ids) or len(set(ids)) != len(ids)):
            raise ValueError("invalid or duplicate original point index")
        for i in ids:
            point = points[i]
            begin = sensor_to_common((point.x, point.y, point.z), transform)
            end = (begin[0]+dx, begin[1]+dy, begin[2])
            if not inside(begin, physical) or not inside(end, physical):
                raise ValueError("translation crosses reviewed cabin boundaries")
            if not sensor_contains(common_to_sensor(end, transform), native):
                raise ValueError("translation leaves sensor envelope")
            for region in regions.values():
                was_inside, will_be_inside = inside(begin, region), inside(end, region)
                if (was_inside != will_be_inside or
                        (not was_inside and intersects_segment(begin, end, region))):
                    raise ValueError("translation changes labelled region; review the scenario first")
        point_count += len(ids)
    return {"mode": "preview_only", "frames": len(entries), "points": point_count,
            "needs_location_label_review": label_change, "needs_doppler_power_review": label_change}


def compare_environments(source, proposed):
    changes = {"pose": source["coordinate_transform"] != proposed["coordinate_transform"],
               "roi": source["regions"] != proposed["regions"],
               "physical_cabin": source["physical_cabin"] != proposed["physical_cabin"]}
    old_map = (source["background"] or {}).get("sha256")
    new_map = (proposed["background"] or {}).get("sha256")
    blockers = []
    if not source["config"] or not proposed["config"]:
        blockers.append("both environment profiles require an explicit cfg")
    if not proposed["physical_cabin"]:
        blockers.append("proposed environment needs independently reviewed physical bounds")
    if any(changes.values()) and (not new_map or new_map == old_map):
        blockers.append("changed space requires a calibrated background map for that space")
    return {"changes": changes, "blockers": blockers, "needs_new_or_reviewed_annotation": any(changes.values()),
            "background_map_reused": bool(new_map and old_map == new_map), "mode": "preview_only"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    parser.add_argument("--pcr", type=Path)
    parser.add_argument("--mask", type=Path)
    parser.add_argument("--dx", type=float, default=0)
    parser.add_argument("--dy", type=float, default=0)
    parser.add_argument("--proposed-profile", type=Path)
    args = parser.parse_args()
    native, transform, physical, context = load_profile(args.profile.resolve(strict=True))
    if args.mask:
        if not args.pcr:
            parser.error("--mask requires --pcr")
        context["translation"] = preview_translation(pcr_loader.load(args.pcr), digest(args.pcr),
            read_json(args.mask), native, transform, physical, context["regions"], args.dx, args.dy)
    else:
        context["environment_change_requires"] = ["new PCR evidence", "new cfg", "calibrated background map", "reviewed annotations"]
    if args.proposed_profile:
        _, _, _, proposed = load_profile(args.proposed_profile.resolve(strict=True))
        context["environment_comparison"] = compare_environments(context, proposed)
    print(json.dumps(context, indent=2, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        raise SystemExit(f"space profile: {error}")
