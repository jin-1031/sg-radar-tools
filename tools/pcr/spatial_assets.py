"""Package cfg and map evidence for geometry and B ROI sensitivity experiments."""

import json
import shutil
import subprocess
from pathlib import Path

from augmentation_manifest import digest, read_json
from spatial_augmentation import reviewed
from spatial_profile import AXES, bounds, finite, load_profile, read_cfg

ROI_FIELDS = {f"{zone}.{axis}_{side}" for zone in ("cabin", "door", "hall")
              for axis in AXES for side in ("min", "max")}


def cfg_assets(plan, geometry_info):
    _, _, _, source = load_profile(plan["space_profile"])
    source_cfg = source["config"]
    if not source_cfg:
        raise ValueError("an explicit signal cfg is required")
    source_map = source["background"]
    if source_map and not source_map["sha256"]:
        raise ValueError("source cfg refers to a missing background map")
    cfg, background = Path(source_cfg["path"]), source_map
    overrides, evidence, empty = {}, None, None
    if plan["roi_overrides"]:
        overrides = read_json(plan["roi_overrides"])
        if not isinstance(overrides, dict) or not overrides or overrides.keys() - ROI_FIELDS:
            raise ValueError("sensitivity supports only existing B cabin/door/hall box bounds")
        original = read_cfg(cfg)
        if overrides.keys() - original.keys():
            raise ValueError("each overridden ROI key must exist in the source cfg")
        overrides = {key: repr(finite(value)) for key, value in overrides.items()}
        proposed = {**original, **overrides}
        for zone in ("cabin", "door", "hall"):
            keys = [f"{zone}.{axis}_{side}" for axis in AXES for side in ("min", "max")]
            if any(key in overrides for key in keys):
                bounds([float(proposed[key]) for key in keys])
    if geometry_info and geometry_info["kind"] == "synthetic_environment":
        target = geometry_info["target_profile"]
        cfg = Path(target["config"]["path"])
        background = target["background"]
        evidence = read_json(plan["target_profile"]).get("background_review")
        if not isinstance(evidence, dict):
            raise ValueError("target environment requires reviewed rebuilt background map evidence")
        reviewed(evidence, "target background")
        if (not source_map or not background or not background["sha256"]
                or background["sha256"] == source_map["sha256"]
                or evidence.get("map_sha256") != background["sha256"]
                or evidence.get("cfg_sha256") != target["config"]["sha256"]
                or evidence.get("empty_scene") is not True
                or evidence.get("method") != "build_background"
                or not isinstance(evidence.get("empty_csv"), str)):
            raise ValueError("target background must be distinct and built for this cfg from a reviewed empty scene")
        empty = (plan["target_profile"].parent / evidence["empty_csv"]).resolve(strict=True)
        if digest(empty) != evidence.get("empty_csv_sha256"):
            raise ValueError("target empty-scene CSV SHA256 mismatch")
    return cfg, background, overrides, evidence, empty


def rewrite_cfg(source, target, overrides):
    lines = []
    for line in source.read_text(encoding="utf-8-sig").splitlines():
        body, comment_marker, comment = line.partition("#")
        key, equal, _ = body.partition("=")
        key = key.strip()
        if equal and key in overrides:
            line = f"{key} = {overrides[key]}" + (f" {comment_marker}{comment}" if comment_marker else "")
        lines.append(line)
    target.write_text("\n".join(lines)+"\n", encoding="utf-8", newline="\n")


def package_cfg(folder, assets, runner, builder):
    cfg, background, overrides, evidence, empty = assets
    # Only the synthetic environment requires map reconstruction; same-placement/ROI experiments reuse it verbatim.
    cfg_hash = digest(cfg)
    folder.mkdir()
    config = folder / "signal.cfg"
    replacements = dict(overrides)
    map_ref = None
    if background:
        map_path = folder / "background.csv"
        if digest(background["path"]) != background["sha256"]:
            raise ValueError("background map hash changed during preparation")
        shutil.copyfile(background["path"], map_path)
        if digest(map_path) != background["sha256"]:
            raise ValueError("copied background map mismatches the reviewed asset")
        replacements["background.map_path"] = map_path.name
        map_ref = {"path": "environment/background.csv", "sha256": digest(map_path)}
    rewrite_cfg(cfg, config, replacements)
    if digest(cfg) != cfg_hash:
        raise ValueError("signal cfg changed during preparation")
    if evidence:
        if not builder:
            raise ValueError("synthetic environment requires the B --background-builder executable")
        rebuilt = folder.parent / "rebuilt.csv"
        result = subprocess.run([str(builder), str(config), str(empty), str(rebuilt)],
                                capture_output=True, timeout=30)
        if result.returncode or not rebuilt.is_file():
            raise ValueError("B build_background failed: " + result.stderr.decode("utf-8", "replace"))
        expected, actual = (file.read_text(encoding="ascii") for file in (map_path, rebuilt))
        if actual != expected or len(actual.splitlines()) < 2 or digest(empty) != evidence["empty_csv_sha256"]:
            raise ValueError("B build_background did not reproduce the reviewed target map")
        evidence = {**evidence, "builder_sha256": digest(builder), "reproduced": True}

    result = subprocess.run([str(runner), str(config)], input=b"", capture_output=True, timeout=30)
    if result.returncode:
        raise ValueError("B rejected the generated cfg: " + result.stderr.decode("utf-8", "replace"))
    loaded = json.loads(result.stdout.splitlines()[0])
    if loaded.get("kind") != "run" or loaded.get("background_enabled") is not bool(background):
        raise ValueError("configuration runner did not confirm the expected background state")
    return {"config": {"path": "environment/signal.cfg", "sha256": digest(config)},
            "background": map_ref, "configuration_source_sha256": cfg_hash,
            "overrides": overrides, "background_review": evidence,
            "configuration_validation": {"product_git_sha": loaded.get("product_git_sha"),
                                         "runner_sha256": digest(runner), "background_enabled": bool(background)}}
