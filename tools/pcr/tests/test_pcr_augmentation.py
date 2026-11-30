"""Synthetic independent PCR fixtures for the production augmentation CLI."""

import csv
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

import zstandard

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
import pcr_loader as reader

SHA = "a197217e78bc113af34b1ad2141afbe33fde36ed"


def string(text):
    data = text.encode("utf-8")
    return struct.pack("<Q", len(data)) + data


def build_pcr(path, *, large_delta=None, empty=False):
    payload = bytearray(struct.pack("<Q", reader.PAYLOAD_MAGIC))
    count = 0
    for sid in (4, 9):
        gaps = [19, large_delta or 50, 50, 50, 50] if not (sid == 9 and empty) else []
        records = bytearray()
        total_bytes = 0
        for i, delta in enumerate(gaps):
            points = [reader.POINT_STRUCT.pack(j, i, -0.2, -0.5, 15, 2) for j in range(10)] if i != 3 else []
            target = reader.TARGET_STRUCT.pack(1, 2, 4, 2, 0, 9, i, i, -0.2, -0.2)
            size = 40 + len(points)*24 + 40
            records += struct.pack("<IIQQ", 16 + 24*len(points) + 16 + 28, 100 + i * 2, delta, len(points))
            records += b"".join(points) + struct.pack("<Q", 1) + target + struct.pack("<Q", size)
            total_bytes += size
        count += len(gaps)
        payload.extend(struct.pack("<IQQQ", sid, 777 + sid, sum(gaps), total_bytes))
        payload.extend(string("session") + string("capture description") + string("source-tag"))
        payload.extend(struct.pack("<Q", len(gaps)) + records)
        marks = [(0, "first"), (2, "inside"), (4, "last")] if gaps else []
        payload.extend(struct.pack("<Q", len(marks)))
        for index, title in marks:
            payload.extend(string(title) + struct.pack("<Q", index))
    compressed = zstandard.ZstdCompressor(level=7).compress(payload)
    fields = [float(i) for i in range(16)]
    fields[10] = -8.5
    header = reader.HEADER_STRUCT.pack(b"PCR1", b"1000", 12345, *fields, 2, count, bytes(range(32)),
                                      len(payload), len(compressed))
    path.write_bytes(header + compressed)


def logical_payload(path):
    data = path.read_bytes()
    return zstandard.ZstdDecompressor().decompress(data[144:])


@unittest.skipUnless(os.getenv("PCR_AUGMENT_CORE"), "set PCR_AUGMENT_CORE to a compiled native core")
class AugmenterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "data" / "raw" / "sample.pcr"
        self.source.parent.mkdir(parents=True)
        build_pcr(self.source)
        self.original = self.source.read_bytes()

    def command(self, *args, ok=True):
        result = subprocess.run([sys.executable, "-B", str(TOOLS/"pcr_augment.py"), *map(str,args)],
                                capture_output=True, encoding="utf-8")
        self.assertEqual(result.returncode == 0, ok, result.stderr + result.stdout)
        return json.loads(result.stdout) if result.stdout else result.stderr

    def augment(self, name, *steps, extra=(), ok=True):
        target = self.root / name
        args = [value for step in steps for value in ("--step", step)]
        self.command("augment", self.source, "--output", target, "--source-sha", SHA, *args, *extra, ok=ok)
        self.assertEqual(self.source.read_bytes(), self.original)
        return target / "augmented/sample.pcr"

    def test_multi_session_header_and_logical_roundtrip(self):
        output = self.augment("rewrite")
        self.assertEqual(logical_payload(output), logical_payload(self.source))
        self.assertEqual(output.read_bytes()[:128], self.original[:128])
        self.assertEqual(reader.load(output).header.sensor_spec.range_min_y, -8.5)
        raw = self.augment("copy", extra=("--copy-bytes",))
        self.assertEqual(raw.read_bytes(), self.original)
        self.command("verify", self.root/"rewrite", "--input", self.source)

    def test_random_points_rates_order_seed_and_targets(self):
        zero = self.augment("zero", "point:0", "time:1.0")
        self.assertEqual(logical_payload(zero), logical_payload(self.source))
        first = self.augment("first", "point:30")
        repeat = self.augment("repeat", "point:30")
        changed_seed = self.augment("second-seed", "point:30", extra=("--seed","2"))
        self.assertEqual(first.read_bytes(), repeat.read_bytes())
        self.assertNotEqual(first.read_bytes(), changed_seed.read_bytes())
        source, result = reader.load(self.source).sessions[0], reader.load(first).sessions[0]
        for before, after in zip(source.frames, result.frames, strict=True):
            self.assertEqual(after.targets, before.targets)
            self.assertEqual(after.points, sorted(after.points, key=lambda p: p.x))
            self.assertTrue(all(point in before.points and point.target_id == 2 for point in after.points))
            self.assertEqual(len(after.points), 7 if before.points else 0)
            self.assertEqual(after.packet_size, 60 + len(after.points)*24)
            self.assertEqual(after.bytes, 80 + len(after.points)*24)
        self.assertEqual(result.bytes, sum(frame.bytes for frame in result.frames))
        empty = reader.load(self.augment("all-points", "point:100")).sessions[0]
        self.assertEqual(len(empty.frames), 5)
        self.assertTrue(all(not frame.points and frame.targets for frame in empty.frames))

    def test_burst_window_and_empty(self):
        output = self.augment("burst", "burst:100:time:50:150", "empty:index:4:5", extra=("--session","9"))
        recording = reader.load(output)
        self.assertEqual([session.id for session in recording.sessions], [9])
        self.assertEqual([len(frame.points) for frame in recording.sessions[0].frames], [10,0,0,0,0])
        self.assertEqual([frame.delta_us for frame in recording.sessions[0].frames], [19,50,50,50,50])
        self.augment("invalid-range", "burst:30:time:250:300", ok=False)
        self.augment("no-frame-in-range", "empty:time:1:49", ok=False)
        self.assertFalse((self.root/"invalid-range").exists())

    def test_frame_dropout_keeps_clock_ids_and_remaps_bookmarks(self):
        output = self.augment("cut", "frame-window:index:1:3", extra=("--session","4"))
        actual = reader.load(output).sessions[0]
        self.assertEqual([f.frame_count for f in actual.frames], [100,106,108])
        self.assertEqual([f.delta_us for f in actual.frames], [19,150,50])
        self.assertEqual([(b.description,b.frame_index) for b in actual.bookmarks], [("first",0),("last",2)])
        self.assertEqual(actual.length_us, 219)
        with (self.root/"cut/frame-time-map.csv").open() as stream:
            mapping = list(csv.DictReader(stream))
        self.assertEqual([row["output_index"] for row in mapping], ["0","","","1","2"])
        self.assertEqual([row["output_us"] for row in mapping], ["0","","","150","200"])
        clipped = self.augment("max-drop", "frame:100")
        self.assertEqual([f.frame_count for f in reader.load(clipped).sessions[0].frames], [100,108])

    def test_time_scaling_reproducible_cumulative_rounding(self):
        output = self.augment("time", "frame-window:index:1:2", "time:1.25")
        actual = reader.load(output).sessions[0]
        self.assertEqual([f.delta_us for f in actual.frames], [19,125,63,62])
        self.assertEqual(actual.length_us, 269)
        self.assertEqual(actual.frames[-1].points, reader.load(self.source).sessions[0].frames[-1].points)
        original = reader.load(self.source).sessions[0]
        down = reader.load(self.augment("down", "time:0.8")).sessions[0]
        self.assertEqual([f.delta_us for f in down.frames], [19,40,40,40,40])
        self.assertEqual([f.targets for f in down.frames], [f.targets for f in original.frames])
        self.augment("zero-time", "time:0", ok=False)
        huge = self.root / "huge.pcr"
        build_pcr(huge, large_delta=2**62)
        self.command("augment", huge, "--output", self.root/"overflow", "--step", "time:3", "--source-sha", SHA, ok=False)

    def test_malformed_inputs_and_empty_sessions(self):
        good = self.source
        defects = {
            "truncated": self.original[:-1],
            "magic": b"MISS"+self.original[4:],
            "version": self.original[:4]+b"9999"+self.original[8:],
            "compressed-header": self.original[:136]+struct.pack("<Q",100_000)+self.original[144:],
            "wrong-frame-count": self.original[:88]+struct.pack("<Q",11)+self.original[96:],
            "damaged-zstd": self.original[:144]+bytes(len(self.original)-144),
            "trailing": self.original+b"x",
        }
        for name, data in defects.items():
            path = good.with_name(name+".pcr")
            path.write_bytes(data)
            self.command("inspect", path, ok=False)
        empty = good.with_name("empty.pcr")
        build_pcr(empty, empty=True)
        self.assertEqual(self.command("inspect", empty)["session_count"], 2)
        self.command("augment", empty, "--session", 9, "--step","point:30", "--output",
                     self.root/"no-frames", "--source-sha", SHA, ok=False)
        self.assertFalse((self.root/"no-frames").exists())

    def test_annotation_mapping_and_coverage_do_not_promote(self):
        h = hashlib.sha256(self.original).hexdigest()
        entry = {"scenario_id":"fixture","source_session_id":"original", "source_type":"real_raw",
                 "pcr":"raw/sample.pcr","pcr_sha256":h,"session_id":4,"config":None,"background":None,
                 "split":"regression"}
        data = {"schema_version":1,"data_root":str(self.source.parent.parent),"entries":[entry]}
        label = {"schema_version":1,"scenario_id":"fixture","source_session_id":"original","source_type":"real_raw",
                 "pcr":{"path":"raw/sample.pcr","sha256":h,"session_id":4},"config":None,"background":None,
                 "review_status":"unreviewed","evaluable":False,"reason":"not reviewed","annotation_level":"event",
                 "sources":["fixture"],"expected":[{"type":"FALL","start_us":50,"end_us":100,
                 "delay_max_us":40,"uncertainty_us":5}],"forbidden":[],"negative_windows":[],
                 "identity_bindings":[{"person_id":"p","track_id":1}]}
        manifest = self.root/"manifest.json"
        annotation = self.root/"source-labels.json"
        manifest.write_text(json.dumps(data))
        annotation.write_text(json.dumps({"schema_version":1,"annotations":[label]}))
        self.augment("labeled", "frame-window:index:1:3", "time:1.25", extra=(
            "--session","4","--parent-manifest",manifest,"--parent-annotations",annotation))
        case = self.root/"labeled"
        result = json.loads((case/"annotations.json").read_text())["annotations"][0]
        self.assertEqual(result["review_status"], "unreviewed")
        self.assertFalse(result["evaluable"])
        self.assertNotIn("identity_bindings", result)
        event, = result["expected"]
        self.assertEqual((event["start_us"],event["end_us"],event["delay_max_us"]), (63,125,50))
        meta = json.loads((case/"augmentation-metadata.json").read_text())
        self.assertEqual(meta["sessions"][0]["observability"][0]["status"], "no_retained_frames")
        self.assertEqual(result["source_session_id"], "original")
        self.assertEqual(meta["parent_annotations_sha256"], hashlib.sha256(annotation.read_bytes()).hexdigest())

    def test_dryrun_batch_no_clobber_and_verification(self):
        dry = self.root/"dry"
        plan = self.command("augment", self.source, "--output", dry, "--step", "frame:100", "--dry-run")
        self.assertEqual(plan["sessions"]["4"]["after"], 2)
        self.assertFalse(dry.exists())
        self.augment("reserved", "point:50")
        self.augment("reserved", "point:30", ok=False)
        recipe = self.root/"recipe.json"
        recipe.write_text(json.dumps({"schema_version":1,"cases":[
            {"input":str(self.source),"name":"bad","steps":["time:0"]},
            {"input":str(self.source),"name":"good","steps":["point:10"]}]}))
        target = self.root/"batch"
        outcome = self.command("batch", recipe, "--output", target, "--source-sha", SHA, ok=False)
        self.assertIn("error", outcome["cases"][0])
        self.assertTrue((target/"good/augmented/good.pcr").exists())
        self.assertFalse((target/"bad").exists())
        self.assertTrue((target/"batch-result.json").exists())
        self.command("verify", target/"good", "--input", self.source)
        (target/"good/frame-time-map.csv").write_text("tampered")
        self.command("verify", target/"good", ok=False)
