"""Independent, small geometry fixtures. No recording or reviewed real labels required."""

import copy
import gzip
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

import zstandard
from test_pcr_augmentation import TOOLS, SHA, reader, string
from augmentation_manifest import digest
from spatial_augmentation import check_path, point_edits


def dump(path, document):
    path.write_text(json.dumps(document, indent=2)+"\n", encoding="utf-8")
    return path


def build_fixture(root):
    root.mkdir(parents=True, exist_ok=True)
    source = root / "manual.pcr"
    frames = bytearray()
    for index in range(16):
        points = [(-.2, 2.+.01*index, .30), (.2, 2.+.01*index, .75),
                  (.7, 2.4, .8), (-.8, 2.6, .2)]
        target = reader.TARGET_STRUCT.pack(1, 2, 4, 2, 0, 9, 0, 2, .3, .75)
        points_bytes = b"".join(reader.POINT_STRUCT.pack(*p, -.2, 300., 2) for p in points)
        frames.extend(struct.pack("<IIQQ", 60+len(points_bytes), 100+index, 50_000, len(points)))
        frames.extend(points_bytes + struct.pack("<Q", 1) + target + struct.pack("<Q",80+len(points_bytes)))
    payload = (struct.pack("<QIQQQ", reader.PAYLOAD_MAGIC, 4, 23, 16*50_000, 16*(80+24*4))
               + string("fixture") + string("handwritten geometry") + string("synthetic")
               + struct.pack("<Q", 16) + frames + struct.pack("<Q", 0))
    compressed = zstandard.ZstdCompressor().compress(payload)
    source.write_bytes(reader.HEADER_STRUCT.pack(b"PCR1", b"1000", 12345, *([0.]*16), 1,
        16, bytes(32), len(payload), len(compressed)) + compressed)
    provenance = {"source": "independent hand-authored geometry fixture", "reviewer": "fixture author",
                  "review_status": "reviewed"}

    for name, cabin, shift in (("source", [-1,1,1,3,0,2], 0.), ("target", [-1.3,1.3,1,3.5,0,2], .1)):
        cfg = root / (name+".cfg")
        roi = {"door": [-.5,.5,.9,1.2,0,2], "cabin": cabin, "hall": [-1,1,.5,1,0,2]}
        cfg.write_text(f"sensor.tx={shift}\nsensor.ty=0\nsensor.tz=0\nsensor.roll_deg=0\n"
                       "sensor.pitch_deg=0\nsensor.yaw_deg=0\nroi.hall_enable=1\n"
                       "polar.range_res=.07\npolar.uv_res=.02\n"
                       + "".join(f"{region}.{axis}_{side}={value}\n" for region, box in roi.items()
                                 for (axis,side), value in zip([(ax,s) for ax in "xyz" for s in ("min","max")],box))
                       + f"background.map_path={name}.csv\n", encoding="utf-8")
        doc = {"schema_version": 1, "source": "synthetic fixture", "synthetic_fixture": True,
               "config": cfg.name, "sensor": {"max_range_m": 5, "hfov_deg": 90, "vfov_deg": 90,
                   "doppler_min_mps": -3, "doppler_max_mps": 3},
               "physical_cabin": {**provenance, "box_m": cabin},
               "navigation": {**provenance, "allowed_boxes_m": [cabin, [-.5,.5,.6,1.3,0,2]]}}
        if builder := os.getenv("PCR_BACKGROUND_BUILDER"):
            empty = root / f"{name}-empty.csv"
            x, y = ((-.8, 2.6) if name == "source" else (-1.14, 3.0))
            empty.write_text("frame,x,y,z,doppler,power,target_id\n" + "".join(
                f"{i},{x},{y},.2,0,100,-1\n" for i in range(16)), encoding="ascii")
            background = root / (name+".csv")
            subprocess.run([builder, str(cfg), str(empty), str(background)], check=True, capture_output=True)
            doc["background_review"] = {**provenance, "method": "build_background", "empty_scene": True,
                "map_sha256": digest(background), "cfg_sha256": digest(cfg), "empty_csv": empty.name,
                "empty_csv_sha256": digest(empty)}
        else:
            # A minimal reader fixture for movement and cfg packaging tests.
            (root/(name+".csv")).write_text("range_bin,u_bin,v_bin\n3,4,5\n", encoding="ascii")
        dump(root / (name+".json"), doc)

    def group(identity, role, indices):
        return {**provenance, "id": identity, "role": role, "independent_review": True,
                "method":"manual fixture indices", "reviewed_time_us":[0,750000],
                "frames":[{"frame_index":frame, "point_indices":indices} for frame in range(16)]}

    person = group("person", "person", [0,1])
    person["operation"] = {"type":"translate", "offset_m":[.15,.04]}
    plan = {"schema_version": 1, "pcr_sha256": digest(source), "session_id": 4,
            "kind": "passenger", "groups": [person]}
    dump(root/"passenger.json", plan)
    dump(root/"environment.json", {**copy.deepcopy(plan), **provenance, "kind":"synthetic_environment",
        "synthetic_input": True, "groups":[person, group("wall", "structure", [3]),
                                           group("static", "static_background", [2])]})
    return source, plan


class PlanTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path, self.plan = build_fixture(self.root)

    def edits(self, plan=None):
        return point_edits(self.path, digest(self.path), "4", dump(self.root/"check.json", plan or self.plan),
                           self.root/"source.json", None)

    def test_translate_rotate_reflect_rigid_and_centers(self):
        points = reader.load(self.path).sessions[0].frames[0].points
        operations = [({"type":"translate", "offset_m":[.15,.04]}, (-.05,2.04,.3)),
                      ({"type":"rotate", "angle_deg":90,"center":{"mode":"fixed","xy_m":[0,2]}}, (0,1.8,.3)),
                      ({"type":"mirror","axis_x_m":0}, (.2,2,.3)),
                      ({"type":"rotate","angle_deg":90,"center":{"mode":"trajectory","source":"manual",
                       "reviewer":"fixture author","review_status":"reviewed","frames_xy_m":
                       {str(i):[0,2+i*.01] for i in range(16)}}}, (0,1.8,.3))]
        for operation, expected in operations:
            self.plan["groups"][0]["operation"] = operation
            edits, info, observations = self.edits()
            for actual, value in zip(edits[(0,0)], expected):
                self.assertAlmostEqual(actual, value, places=6)
            self.assertAlmostEqual(math.dist(edits[(0,0)],edits[(0,1)]),
                                   math.dist(tuple(vars(points[0]).values())[:3],
                                             tuple(vars(points[1]).values())[:3]), places=6)
            self.assertEqual(info["point_indices_matched"],32)
            self.assertEqual(len(observations),16)
            self.assertNotIn((0,2),edits)

    def test_mask_identity_coverage_and_collision(self):
        with self.assertRaisesRegex(ValueError,"exact input PCR"):
            self.edits({**self.plan,"pcr_sha256":"bad"})
        with self.assertRaisesRegex(ValueError,"selected session"):
            self.edits({**self.plan,"session_id":9})
        candidate = copy.deepcopy(self.plan)
        candidate["groups"][0]["frames"][0]["point_indices"] = [9]
        with self.assertRaisesRegex(ValueError,"point index"):
            self.edits(candidate)
        candidate = copy.deepcopy(self.plan)
        candidate["groups"].append({**candidate["groups"][0],"id":"second"})
        with self.assertRaisesRegex(ValueError,"conflicting"):
            self.edits(candidate)
        candidate = copy.deepcopy(self.plan)
        candidate["groups"][0]["independent_review"] = False
        with self.assertRaisesRegex(ValueError,"independent review"):
            self.edits(candidate)

    def test_wall_opening_and_sensor_envelope(self):
        self.plan["groups"][0]["operation"]["offset_m"] = [2,0]
        with self.assertRaisesRegex(ValueError,"traversable"):
            self.edits()
        # Crossing a cabin–hall passage is permitted by its reviewed volume.
        check_path([(0,2,.5),(0,.8,.5)], [[-1,1,1,3,0,2],[-.5,.5,.6,1.3,0,2]], [])
        with self.assertRaisesRegex(ValueError,"wall"):
            check_path([(0,2,.5),(0,.8,.5)], [[-1,1,.5,3,0,2]], [[-.1,.1,1,1.1,0,2]])
        self.plan["groups"][0]["operation"]["offset_m"] = [.15,.04]
        profile_path = self.root/"source.json"
        profile = json.loads(profile_path.read_text())
        dump(profile_path, {**profile,"sensor":{**profile["sensor"],"max_range_m":1}})
        with self.assertRaisesRegex(ValueError,"sensor envelope"):
            self.edits()


@unittest.skipUnless(os.getenv("PCR_AUGMENT_CORE") and os.getenv("PCR_CONFIG_RUNNER"),
                     "set native PCR_AUGMENT_CORE and PCR_CONFIG_RUNNER")
class SpatialCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)/"fixture"
        self.outputs = Path(temporary.name)/"results"
        self.path, self.plan = build_fixture(self.root)

    def cli(self, *args, ok=True):
        result = subprocess.run([sys.executable,"-B",str(TOOLS/"pcr_augment.py"),*map(str,args)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, ok, result.stdout+result.stderr)
        return json.loads(result.stdout) if ok else result.stderr

    def augment(self, name, *args, ok=True):
        out = self.outputs/name
        self.cli("augment",self.path,"--output",out,"--source-sha",SHA,
                 "--space-profile",self.root/"source.json","--config-runner",os.environ["PCR_CONFIG_RUNNER"],*args,ok=ok)
        self.assertEqual(out.exists(), ok and "--dry-run" not in args)
        return out

    def test_lineage_after_drop_time_and_preserved_metadata(self):
        setup = ("--session",4,"--spatial-plan",self.root/"passenger.json")
        full = self.augment("full",*setup,"--step","geometry")
        self.augment("dry",*setup,"--step","geometry","--dry-run")
        a = self.augment("first",*setup,"--step","point:25","--step","geometry")
        b = self.augment("repeat",*setup,"--step","point:25","--step","geometry")
        pcr = lambda bundle: bundle/"augmented/manual.pcr"
        self.assertEqual(digest(pcr(a)),digest(pcr(b)))
        original, derived, all_points = [reader.load(file).sessions[0].frames for file in (self.path,pcr(a),pcr(full))]
        with gzip.open(a/"point-lineage.csv.gz","rt") as stream:
            next(stream)
            for line in stream:
                _, origin, out, *points = line.strip().split(",")
                i, j = int(origin), int(out)
                self.assertEqual(derived[j].delta_us,original[i].delta_us)
                self.assertEqual(derived[j].targets,original[i].targets)
                for final, reference in zip(derived[j].points,points,strict=True):
                    k = int(reference.split(":")[1])
                    self.assertEqual(final,all_points[i].points[k])
                    if k >= 2:
                        self.assertEqual(final,original[i].points[k])
        self.cli("verify",a,"--input",self.path)
        self.augment("empty-mask",*setup,"--step","point:100","--step","geometry",ok=False)

    def test_roi_sensitivity_and_b_validation(self):
        cfg = (self.root/"source.cfg").read_bytes()
        overrides = dump(self.root/"overrides.json",{"door.x_min":-.6})
        out = self.augment("roi","--roi-overrides",overrides)
        self.assertEqual(digest(self.path),digest(out/"augmented/manual.pcr"))
        self.assertEqual((self.root/"source.cfg").read_bytes(),cfg)
        self.assertIn("door.x_min = -0.6",(out/"environment/signal.cfg").read_text())
        self.assertEqual(digest(self.root/"source.csv"),digest(out/"environment/background.csv"))
        manifest = json.loads((out/"dataset-manifest.json").read_text())
        self.assertEqual(manifest["data_root"], ".")
        self.assertEqual(manifest["entries"][0]["config"]["path"], "environment/signal.cfg")
        self.cli("verify",out)
        (out/"environment/signal.cfg").write_text("bad cfg")
        self.assertIn("SHA256",self.cli("verify",out,ok=False))
        dump(overrides,{"sensor.tx":1})
        self.augment("wrong-override","--roi-overrides",overrides,ok=False)

    def test_verify_does_not_read_a_path_outside_the_bundle(self):
        out = self.augment("contained", "--session", 4, "--spatial-plan", self.root/"passenger.json",
                           "--step", "geometry")
        meta = out/"augmentation-metadata.json"
        document = json.loads(meta.read_text())
        dump(meta, {**document, "point_lineage": str(self.path)})
        self.assertIn("invalid bundle file path", self.cli("verify",out,ok=False))

    @unittest.skipUnless(os.getenv("PCR_BACKGROUND_BUILDER"), "requires B build_background")
    def test_environment_rigid_person_scaled_wall_reprojection_and_map(self):
        options = ("--session",4,"--spatial-plan",self.root/"environment.json",
                   "--target-profile",self.root/"target.json","--background-builder",os.environ["PCR_BACKGROUND_BUILDER"],
                   "--step","geometry")
        out = self.augment("environment-result",*options)
        before = reader.load(self.path).sessions[0].frames[0].points
        after = reader.load(out/"augmented/manual.pcr").sessions[0].frames[0].points
        self.assertAlmostEqual(after[3].x, -1.14, places=6)
        self.assertAlmostEqual(after[3].y, 3, places=6)
        self.assertAlmostEqual(after[2].x,.6,places=6)
        distance = lambda points: math.dist((points[0].x,points[0].y,points[0].z),
                                           (points[1].x,points[1].y,points[1].z))
        self.assertAlmostEqual(distance(before),distance(after),places=6)
        self.cli("verify",out)
        labels = json.loads((out/"annotations.json").read_text())["annotations"]
        self.assertFalse(labels[0]["evaluable"])
        self.assertEqual(labels[0]["expected"],[])
        self.assertEqual(digest(self.root/"target.csv"),digest(out/"environment/background.csv"))
        target = self.root/"target.json"
        document = json.loads(target.read_text())
        dump(target,{**document,"background_review":{**document["background_review"],"map_sha256":"bad"}})
        self.augment("wrong-map",*options,ok=False)
