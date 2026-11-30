"""Reviewed, geometric-only spatial plans for the PCR augmentation CLI."""

import math
import statistics
import struct

import pcr_loader
from augmentation_manifest import digest, read_json
from spatial_profile import (bounds, common_to_sensor, finite, inside, intersects_segment,
                             load_profile, sensor_contains, sensor_to_common)


def reviewed(document, name):
    if (document.get("review_status") != "reviewed"
            or not all(isinstance(document.get(key), str) and document[key].strip()
                       for key in ("source", "reviewer"))):
        raise ValueError(f"{name} requires an explicit reviewed source and reviewer")


def vector(values, length):
    if not isinstance(values, list) or len(values) != length:
        raise ValueError(f"expected a coordinate with {length} components")
    return tuple(map(finite, values))


def geometry(profile_path):
    native, pose, cabin, context = load_profile(profile_path)
    document = read_json(profile_path)
    if pose is None or cabin is None:
        raise ValueError("spatial output requires explicit sensor pose and reviewed physical cabin")
    navigation = document.get("navigation")
    if not isinstance(navigation, dict):
        raise ValueError("spatial output requires reviewed traversable volumes")
    reviewed(navigation, "navigation")
    allowed = [bounds(box) for box in navigation["allowed_boxes_m"]]
    blocked = [bounds(box) for box in navigation.get("blocked_boxes_m", [])]
    if not allowed:
        raise ValueError("at least one traversable volume is required")
    context.update(profile_sha256=digest(profile_path), navigation=navigation)
    return native, pose, cabin, context, allowed, blocked


def segment_interval(begin, end, box, margin):
    low, high = 0., 1.
    for a, b, lo, hi in zip(begin, end, box[::2], box[1::2], strict=True):
        lo, hi = lo + margin, hi - margin
        if lo >= hi:
            return None
        if a == b:
            if not lo <= a < hi:
                return None
            continue
        # Keep the physical traversal inside the open upper edge.
        left, right = sorted(((lo-a)/(b-a), (math.nextafter(hi, lo)-a)/(b-a)))
        low, high = max(low, left), min(high, right)
        if low > high:
            return None
    return low, high


def check_path(path, allowed, blocked, margin=0):
    for begin, end in zip(path, path[1:]):
        if not all(any(inside(point, box) for box in allowed) for point in (begin, end)):
            raise ValueError("path leaves reviewed traversable volumes")
        spans = sorted(span for box in allowed
                       if (span := segment_interval(begin, end, box, margin)) is not None)
        covered = 0.
        for low, high in spans:
            if low > covered:
                break
            covered = max(covered, high)
        if covered < 1.:
            raise ValueError("path leaves reviewed traversable volumes")
        for box in blocked:
            expanded = [value + margin*(-1 if i % 2 == 0 else 1)
                        for i, value in enumerate(box)]
            if intersects_segment(begin, end, expanded):
                raise ValueError("path crosses a reviewed wall or restricted volume")


def horizontal_transform(operation, point, frame_index):
    x, y, z = point
    kind = operation["type"]
    if kind == "translate":
        dx, dy = vector(operation["offset_m"], 2)
        return [(x, y, z), (x+dx, y+dy, z)], 0.
    if kind == "mirror":
        return [(x, y, z), (2*finite(operation["axis_x_m"])-x, y, z)], 0.
    if kind != "rotate":
        raise ValueError("passenger operation must be translate, rotate or mirror")
    angle = finite(operation["angle_deg"])
    if abs(angle) > 180:
        raise ValueError("rotation angle must be within ±180 degrees")
    center = operation["center"]
    if center["mode"] == "fixed":
        cx, cy = vector(center["xy_m"], 2)
    elif center["mode"] == "trajectory":
        reviewed(center, "trajectory center")
        cx, cy = vector(center["frames_xy_m"][str(frame_index)], 2)
    else:
        raise ValueError("rotation center must be fixed or an explicitly reviewed trajectory")
    if not angle:
        return [point, point], 0.
    count = max(1, math.ceil(abs(angle)/5))
    increment = math.radians(angle)/count
    dx, dy = x-cx, y-cy
    path = [point]
    for index in range(1, count+1):
        c, s = math.cos(index*increment), math.sin(index*increment)
        path.append((cx+c*dx-s*dy, cy+s*dx+c*dy, z))
    return path, math.hypot(dx, dy)*(1-math.cos(increment/2))


def frame_masks(groups, session):
    time_us, clock = 0, []
    for index, frame in enumerate(session.frames):
        if index:
            time_us += frame.delta_us
        clock.append(time_us)
    used, normalized, records = {}, set(), []
    for group in groups:
        reviewed(group, "point mask")
        identity = group["id"]
        if not isinstance(identity, str) or not identity.strip() or identity in normalized:
            raise ValueError("group IDs must be nonempty and unique")
        normalized.add(identity)
        if (group.get("independent_review") is not True or not isinstance(group.get("method"), str)
                or not group["method"].strip()
                or group.get("role") not in {"person", "structure", "static_background"}):
            raise ValueError("point mask requires role, method and independent review")
        frames = group["frames"]
        first, last = group["reviewed_time_us"]
        if (type(first) is not int or type(last) is not int or not clock
                or not 0 <= first <= last <= clock[-1] or not isinstance(frames, list) or not frames):
            raise ValueError("invalid reviewed mask time or frames")
        previous = None
        for entry in frames:
            index, ids = entry["frame_index"], entry["point_indices"]
            if (type(index) is not int or not 0 <= index < len(clock) or not first <= clock[index] <= last
                    or previous is not None and index != previous+1):
                raise ValueError("mask frame indices must be consecutive and within the reviewed session interval")
            previous = index
            if (not isinstance(ids, list) or not ids
                    or any(type(i) is not int or not 0 <= i < len(session.frames[index].points) for i in ids)
                    or len(ids) != len(set(ids))):
                raise ValueError("invalid or duplicate original point index")
            frame_used = used.setdefault(index, set())
            if frame_used.intersection(ids):
                raise ValueError("conflicting group masks for an original point")
            frame_used.update(ids)
            records.append((index, group, ids))
    return used, sorted(records, key=lambda row: row[0])


def write_point(value, transform, native, allowed=None, blocked=None):
    sensor = common_to_sensor(value, transform)
    quantized = struct.unpack("<3f", struct.pack("<3f", *sensor))
    if not sensor_contains(quantized, native):
        raise ValueError("transformed point leaves the target sensor envelope")
    if allowed is not None:
        world = sensor_to_common(quantized, transform)
        check_path([value, world], allowed, blocked)
    return quantized


def bounding(points):
    return tuple(value for axis in range(3) for value in
                 (min(p[axis] for p in points), max(p[axis] for p in points)))


def overlap(left, right):
    # Collocation is invalid; equal zero-width extents are permitted for planar returns.
    return all(max(a, c) <= min(b, d) for a, b, c, d in zip(
        left[::2], left[1::2], right[::2], right[1::2], strict=True))


def point_edits(source_pcr, input_sha, selected, plan_path, source_path, target_path):
    plan_hash = digest(plan_path)
    plan = read_json(plan_path)
    if (type(plan.get("schema_version")) is not int or plan["schema_version"] != 1
            or plan.get("pcr_sha256") != input_sha or type(plan.get("session_id")) is not int
            or str(plan["session_id"]) != selected):
        raise ValueError("plan must match the exact input PCR SHA and one explicitly selected session")
    recording = pcr_loader.load(source_pcr)
    session = next((s for s in recording.sessions if s.id == plan["session_id"]), None)
    if session is None:
        raise ValueError("spatial mask session not found")
    source = geometry(source_path)
    target = geometry(target_path) if target_path else source
    native, pose, target_cabin, target_context, allowed, blocked = target
    _, source_pose, source_cabin, source_context, original_allowed, original_blocked = source
    kind = plan["kind"]
    groups = plan["groups"]
    if kind not in {"passenger", "synthetic_environment"} or not isinstance(groups, list) or not groups:
        raise ValueError("spatial plan requires a supported kind and nonempty groups")
    if kind == "passenger" and target_path:
        raise ValueError("passenger-only changes keep the original spatial profile")
    if kind == "synthetic_environment":
        reviewed(plan, "synthetic environment plan")
        if (not target_path or plan.get("synthetic_input") is not True
                or not all(row.get("synthetic_fixture") is True for row in (read_json(source_path), read_json(target_path)))):
            raise ValueError("environment transformation requires explicitly identified synthetic fixture profiles")
        if source_cabin[4:] != target_cabin[4:]:
            raise ValueError("synthetic environment supports cabin XY bounds only; height must match")
    masked, records = frame_masks(groups, session)
    if kind == "synthetic_environment" and any(len(masked.get(i, ())) != len(frame.points)
                                                 for i, frame in enumerate(session.frames)):
        raise ValueError("synthetic environment requires complete point classification")
    if kind == "passenger" and any(group["role"] != "person" for group in groups):
        raise ValueError("passenger-only plans must contain only person groups")

    edits, trajectories, people, prior = {}, [], {}, {}
    for frame_index, group, indices in records:
        world_begin, world_end = [], []
        for index in indices:
            point = session.frames[frame_index].points[index]
            xyz = (point.x, point.y, point.z)
            begin = sensor_to_common(xyz, source_pose)
            if group["role"] == "person":
                check_path([begin, begin], original_allowed, original_blocked)
                path, margin = horizontal_transform(group["operation"], begin, frame_index)
                end = path[-1]
                if kind == "synthetic_environment":
                    # Installations are distinct. Only the target placement and trajectory are walked.
                    check_path([end, end], allowed, blocked)
                else:
                    check_path(path, allowed, blocked, margin)
                output = write_point(end, pose, native, allowed, blocked)
                world_begin.append(begin)
                world_end.append(sensor_to_common(output, pose))
            else:
                end = begin
                if group["role"] == "structure":
                    if not all(lo <= value <= hi for value, lo, hi in
                               zip(begin, source_cabin[::2], source_cabin[1::2], strict=True)):
                        raise ValueError("structural point is outside the source cabin bounds")
                    end = tuple(target_cabin[j] + (begin[j//2]-source_cabin[j])
                                * (target_cabin[j+1]-target_cabin[j])/(source_cabin[j+1]-source_cabin[j])
                                for j in (0, 2)) + (begin[2],)
                output = write_point(end, pose, native)
            edits[(frame_index, index)] = output if end != begin or source_pose != pose else xyz
        if world_end:
            identity = group["id"]
            before, after = (tuple(map(statistics.fmean, zip(*points))) for points in (world_begin, world_end))
            if identity in prior:
                old_before, old_after = prior[identity]
                check_path([old_before, before], original_allowed, original_blocked)
                check_path([old_after, after], allowed, blocked)
            prior[identity] = before, after
            extent = bounding(world_end)
            neighbors = people.setdefault(frame_index, [])
            if any(overlap(extent, other) for other in neighbors):
                raise ValueError("transformed person bounding boxes overlap")
            neighbors.append(extent)
            zone = lambda value, context: [name for name, box in context["regions"].items() if inside(value, box)]
            trajectories.append({"group_id": identity, "source_frame": frame_index,
                                 "source_mask_centroid_m": before, "target_mask_centroid_m": after,
                                 "source_b_roi": zone(before, source_context), "target_b_roi": zone(after, target_context)})
    if digest(plan_path) != plan_hash:
        raise ValueError("point mask or spatial plan changed during validation")
    info = {"kind": kind, "plan_sha256": plan_hash, "source_profile": source_context,
            "target_profile": target_context, "point_indices_matched": len(edits),
            "physical_status": "geometric_review_required",
            "label_status": "unreviewed",
            "metadata_policy": "preserve recorded power, signed Doppler, target IDs and Target array",
            "limitations": ["no newly visible points, occlusion, multipath or calibrated power/Doppler",
                            "recorded Target coordinates and PCR header remain archival",
                            "mask centroids and ROI memberships are review evidence, not ground truth"],
            "groups": [{key: value for key, value in group.items() if key != "frames"} for group in groups]}
    return edits, info, trajectories


def write_edits(path, session_id, edits):
    with path.open("x", encoding="ascii", newline="\n") as file:
        for (frame, index), point in sorted(edits.items()):
            file.write(" ".join(map(str, (session_id, frame, index, *point))) + "\n")
