"""Spatial fixtures for advanced augmentation; no real labels are synthesized."""

import gzip
import hashlib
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
from test_pcr_augmentation import TOOLS, SHA, build_pcr, reader

from spatial_profile import common_to_sensor, compare_environments, pose, preview_translation, sensor_to_common


class SpatialTests(unittest.TestCase):
    def test_environment_change_rejects_background_reuse(self):
        source = {"config":{"path":"source.cfg"}, "regions":{}, "coordinate_transform":"pose",
                  "physical_cabin":{"box_m":[-1,1,0,2,0,2]}, "background":{"sha256":"old"}}
        proposal = {**source, "coordinate_transform":"new_pose"}
        result = compare_environments(source,proposal)
        self.assertTrue(result["changes"]["pose"])
        self.assertTrue(result["needs_new_or_reviewed_annotation"])
        self.assertTrue(result["blockers"])
        result = compare_environments(source,{**proposal,"background":{"sha256":"new"}})
        self.assertEqual(result["blockers"],[])

    def test_b_axes_and_inverse(self):
        cfg = dict(zip(("sensor.tx", "sensor.ty", "sensor.tz", "sensor.roll_deg",
                        "sensor.pitch_deg", "sensor.yaw_deg"), (1, 2, 3, 0, 0, 90)))
        transform = pose(cfg)
        rotated = sensor_to_common((0, 2, 3), transform)
        for a, b in zip(rotated, (-1, 2, 6)):
            self.assertAlmostEqual(a, b, places=12)
        for a, b in zip(common_to_sensor(rotated, transform), (0, 2, 3)):
            self.assertAlmostEqual(a, b, places=12)
        with self.assertRaises(ValueError):
            pose({**cfg, "sensor.roll_deg": "nan"})
        with self.assertRaises(ValueError):
            pose({})

    def test_reviewed_mask_requires_contiguous_original_indexes_and_cabin(self):
        with tempfile.TemporaryDirectory() as temporary:
            sample = Path(temporary)/"raw.pcr"
            build_pcr(sample)
            doc = {"schema_version":1,"pcr_sha256":"a","session_id":4,"review_status":"reviewed",
                   "reviewer":"synthetic test reviewer","source":"hand selected fixture","person_id":"person",
                   "frames":[{"frame_index":1,"point_indices":[0]},{"frame_index":2,"point_indices":[0]}]}
            rec = reader.load(sample)
            transform = (((1,0,0),(0,1,0),(0,0,1)),(0,0,0))
            native = [10,2,2,-3,3]
            cabin = [-1,1,0.5,2.5,-1,1]
            def preview(mask=doc, dx=.2, physical=cabin, regions=None):
                return preview_translation(rec,"a",mask,native,transform,physical,regions or {},dx,0)
            self.assertTrue(preview()["needs_location_label_review"])
            self.assertEqual(preview()["points"],2)
            with self.assertRaisesRegex(ValueError,"cabin"):
                preview(dx=2)
            with self.assertRaisesRegex(ValueError,"reviewed"):
                preview(mask={**doc,"review_status":"unreviewed"})
            with self.assertRaisesRegex(ValueError,"region"):
                preview(regions={"door":[-1,.1,0,3,-1,1]})
            with self.assertRaisesRegex(ValueError,"region"):
                preview(dx=.5, regions={"door":[.2,.3,0,3,-1,1]})
            with self.assertRaisesRegex(ValueError,"consecutive"):
                preview(mask={**doc,"frames":[doc["frames"][0],{"frame_index":3,"point_indices":[0]}]})
            with self.assertRaisesRegex(ValueError,"point index"):
                preview(mask={**doc,"frames":[{"frame_index":1,"point_indices":[100]}]})


@unittest.skipUnless(os.getenv("PCR_AUGMENT_CORE"), "set PCR_AUGMENT_CORE")
class AdvancedCoreTests(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root=Path(folder.name)
        self.pcr=self.root/"raw"/"fixture.pcr"
        self.pcr.parent.mkdir()
        build_pcr(self.pcr)
        self.cfg=self.root/"pose.cfg"
        self.cfg.write_text("sensor.tx=0\nsensor.ty=0\nsensor.tz=0\nsensor.roll_deg=0\nsensor.pitch_deg=0\nsensor.yaw_deg=90\n")
        self.profile=self.root/"profile.json"
        self.profile.write_text(json.dumps({"schema_version":1,"source":"synthetic limits", "config":"pose.cfg",
            "sensor":{"max_range_m":6,"hfov_deg":90,"vfov_deg":90,"doppler_min_mps":-.55,"doppler_max_mps":.55}}))
        self.original=reader.load(self.pcr).sessions[0]

    def execute(self, name, *steps, extra=(), ok=True, input_path=None):
        out=self.root/name
        cmd=[sys.executable,"-B",str(TOOLS/"pcr_augment.py"),"augment",str(input_path or self.pcr),
             "--output",str(out),"--session","4","--space-profile",str(self.profile),"--source-sha",SHA]
        for step in steps:
            cmd.extend(("--step",step))
        proc=subprocess.run([*cmd,*map(str,extra)],capture_output=True,text=True)
        self.assertEqual(proc.returncode == 0,ok,proc.stdout+proc.stderr)
        if not ok:
            self.assertFalse(out.exists())
            return proc.stderr
        return out

    def output(self, where):
        return reader.load(next((where/"augmented").glob("*.pcr"))).sessions[0]

    def statistics(self, where):
        return json.loads((where/"augmentation-metadata.json").read_text())["step_statistics"]

    def test_xyz_zero_seed_axis_caps_and_range(self):
        zero=self.execute("zero","xyz:0:0:0")
        self.assertEqual(self.output(zero),self.original)
        first=self.execute("actual","xyz:.05:.03:0:index:1:3")
        repeat=self.execute("repeat","xyz:.05:.03:0:index:1:3")
        self.assertEqual(next((first/"augmented").glob("*.pcr")).read_bytes(),
                         next((repeat/"augmented").glob("*.pcr")).read_bytes())
        a=self.output(first)
        for i,(before,after) in enumerate(zip(self.original.frames,a.frames)):
            self.assertEqual(after.targets,before.targets)
            for b,q in zip(before.points,after.points):
                self.assertLessEqual(abs(q.x-b.x),.05+1e-6)
                self.assertLessEqual(abs(q.y-b.y),.03+1e-6)
                self.assertEqual((q.z,q.doppler,q.power,q.target_id),(b.z,b.doppler,b.power,b.target_id))
                if i not in (1,2):
                    self.assertEqual(b,q)
        audit=self.statistics(first)[0]
        self.assertGreater(audit["changed"],0)
        self.assertGreater(audit["rejected"],0)
        self.execute("invalid","xyz:nan:0:0",ok=False)

    def test_nonfinite_source_and_doppler_range(self):
        out=self.execute("dop","doppler:.1")
        for before,after in zip(self.original.frames,self.output(out).frames):
            for b,q in zip(before.points,after.points):
                self.assertEqual((b.x,b.y,b.z,b.power,b.target_id),(q.x,q.y,q.z,q.power,q.target_id))
                self.assertTrue(-.55-1e-6 <= q.doppler <= .55)
                self.assertLessEqual(abs(q.doppler-b.doppler),.1+1e-6)
        self.assertGreater(self.statistics(out)[0]["rejected"],0)
        raw=self.pcr.read_bytes()
        payload=zstandard.ZstdDecompressor().decompress(raw[144:])
        pattern=reader.POINT_STRUCT.pack(0,0,-.2,-.5,15,2)
        self.assertIn(pattern,payload)
        modified=payload.replace(pattern,struct.pack("<f",float("nan"))+pattern[4:],1)
        compressed=zstandard.ZstdCompressor().compress(modified)
        bad=self.pcr.with_name("nonfinite.pcr")
        bad.write_bytes(raw[:136]+struct.pack("<Q",len(compressed))+compressed)
        self.assertIn("non-finite",self.execute("bad","xyz:.01:0:0",ok=False,input_path=bad))

    def test_outlier_count_metadata_lineage_and_time(self):
        out=self.execute("outliers","outliers:20:-.5:.5:2:3:-.5:.1:15:0:.03:index:1:2","time:1.25")
        frames=self.output(out).frames
        frame=frames[1]
        self.assertEqual(len(frame.points),12)
        self.assertEqual(frame.points[:10],self.original.frames[1].points)
        self.assertEqual(frame.targets,self.original.frames[1].targets)
        self.assertEqual(frame.packet_size,60+12*24)
        self.assertEqual(frame.bytes,80+12*24)
        self.assertEqual(frame.delta_us,63)
        for pt in frame.points[-2:]:
            self.assertEqual(pt.target_id,-1)
            self.assertTrue(abs(pt.x) < .5 and 2 <= pt.y < 3 and math.hypot(pt.x,pt.y,pt.z) <= 6)
        with gzip.open(out/"point-lineage.csv.gz","rt") as stream:
            self.assertIn("4,1,1,"+",".join([f"-1:{j}" for j in range(10)]+["0:0","0:1"]),stream.read())
        self.assertIn("constraints", self.execute("bad-box","outliers:20:-.5:.5:-3:-2:0:1:15:0:.03",
                      "time:1.0",ok=False))

    def test_sensor_and_common_roi_and_composition(self):
        a=self.execute("sensor","space-drop:100:sensor:1:3:1:2:-1:1:index:1:2","doppler:0")
        b=self.execute("common","space-drop:100:common:-1.5:-.5:.5:2.5:-1:1:index:1:2")
        self.assertEqual(self.output(a),self.output(b))
        self.assertEqual([int(p.x) for p in self.output(a).frames[1].points],[0,3,4,5,6,7,8,9])
        self.assertEqual(self.output(a).frames[2],self.original.frames[2])
        out=self.execute("empty","point:50","space-drop:100:sensor:-1:10:.5:1.5:-1:1:index:1:2")
        self.assertFalse(self.output(out).frames[1].points)
        self.assertEqual(len(self.output(out).frames),len(self.original.frames))
        self.assertEqual(self.statistics(a)[0]["removed"],2)

    def test_background_requires_explicit_match_and_keeps_donor_trace(self):
        donor=self.pcr.with_name("fixture-donor.pcr")
        build_pcr(donor)
        hashed=lambda path:hashlib.sha256(path.read_bytes()).hexdigest()
        cfg_hash=hashed(self.cfg)
        manifest=self.root/"manifest.json"
        manifest.write_text(json.dumps({"schema_version":1,"data_root":str(self.root),"entries":[{
            "scenario_id":"toy","source_session_id":"origin","source_type":"real_raw","pcr":"raw/fixture.pcr",
            "pcr_sha256":hashed(self.pcr),"session_id":4,"config":{"path":str(self.cfg),"sha256":cfg_hash},"background":None
        }]}))
        desc=self.root/"donor.json"
        info={"schema_version":1,"review_status":"reviewed","source":"synthetic empty fixture","empty_scene":True,
              "pcr":str(donor),"pcr_sha256":hashed(donor),"config_sha256":cfg_hash}
        desc.write_text(json.dumps(info))
        options=("--parent-manifest",manifest,"--background-donor",desc)
        out=self.execute("ok","background:10:index:1:2",extra=options)
        self.assertEqual(len(self.output(out).frames[1].points),11)
        self.assertEqual(self.output(out).frames[1].points[-1].target_id,-1)
        desc.write_text(json.dumps({**info,"config_sha256":"wrong"}))
        self.assertIn("matching",self.execute("bad","background:10",extra=options,ok=False))
