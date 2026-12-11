"""
Unit tests for the on-device pieces around the plate reader: the clipper
(event -> verification clip), the spool uploader and sysmetrics' parsers.

No camera, GStreamer or Supabase needed; the one real-ffmpeg test skips itself
when ffmpeg isn't installed. Run from the repo root:
    .venv/bin/python -m pytest scripts/tests -q
"""

import json
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone

import pytest

from scripts import spool_uploader as su
from scripts import sysmetrics
from scripts.contract_v2 import UPLOADED_MARKER
from scripts.video import clipper, index_db

T0 = datetime(2026, 10, 24, 20, 0, 0, tzinfo=timezone.utc)
CAM = "inbound_cam_01"


def make_event(root, camera_dir, name, first, last, camera_id=CAM):
    d = root / camera_dir / name
    d.mkdir(parents=True)
    (d / "event.json").write_text(json.dumps({
        "camera_id": camera_id, "event_id": name,
        "captured_at_utc": first.isoformat(),
        "first_seen_utc": first.isoformat(), "last_seen_utc": last.isoformat(),
        "image_filename": "plate.jpg",
    }))
    (d / "plate.jpg").write_bytes(b"\xff\xd8jpeg")
    return d


def add_segments(gatf, start, count, seconds=10, camera_id=CAM):
    conn = index_db.connect(gatf / "index" / "segments.db")
    for i in range(count):
        s = start + timedelta(seconds=i * seconds)
        index_db.insert_segment(conn, {
            "filename": f"video/{camera_id}/seg{i:03d}.mp4", "camera_id": camera_id,
            "session_id": "s1", "drive_uuid": "u", "start_utc": s.isoformat(),
            "end_utc": (s + timedelta(seconds=seconds)).isoformat(), "duration_s": seconds,
            "start_running_ns": 0, "end_running_ns": 0, "size_bytes": 1_000_000,
            "fragment_id": i, "complete": 1,
        })
    conn.close()


# --- clipper ------------------------------------------------------------------

def test_event_window_pads_first_and_last_sighting():
    start, end = clipper.event_window(
        {"first_seen_utc": T0.isoformat(), "last_seen_utc": (T0 + timedelta(seconds=4)).isoformat()},
        10, 10)
    assert start == T0 - timedelta(seconds=10)
    assert end == T0 + timedelta(seconds=14)


def test_event_window_falls_back_to_capture_time():
    start, end = clipper.event_window({"captured_at_utc": "2026-10-24T20:00:00Z"}, 5, 5)
    assert (end - start).total_seconds() == 10


def test_pending_events_skips_clipped(tmp_path):
    root = tmp_path / "events"
    a = make_event(root, CAM, "a", T0, T0)
    b = make_event(root, f"{CAM}_rejected", "b", T0, T0)
    (a / clipper.CLIP_MARKER).write_text("{}")
    assert clipper.pending_events(root) == [b]


def test_overlap_and_coverage(tmp_path):
    gatf = tmp_path / "gatf"
    add_segments(gatf, T0, 6)  # T0 .. T0+60 s
    conn = clipper.connect_ro(gatf / "index" / "segments.db")
    segs = clipper.overlapping_segments(conn, CAM, T0 + timedelta(seconds=15), T0 + timedelta(seconds=35))
    assert [s["filename"][-10:] for s in segs] == ["seg001.mp4", "seg002.mp4", "seg003.mp4"]
    assert clipper.covered_seconds(segs, T0 + timedelta(seconds=15), T0 + timedelta(seconds=35)) == 20
    assert clipper.overlapping_segments(conn, "outbound_cam_01", T0, T0 + timedelta(seconds=60)) == []
    conn.close()


def test_process_event_waits_for_post_roll(tmp_path):
    gatf = tmp_path / "gatf"
    add_segments(gatf, T0, 2)  # footage ends at T0+20, window ends at T0+40
    ev = make_event(gatf / "events", CAM, "e1", T0 + timedelta(seconds=25), T0 + timedelta(seconds=30))
    conn = clipper.connect_ro(gatf / "index" / "segments.db")
    now = T0 + timedelta(seconds=45)
    assert clipper.process_event(gatf, conn, ev, 10, 10, 90, now=now) == "waiting"
    assert not (ev / clipper.CLIP_MARKER).exists()
    conn.close()


def test_process_event_no_footage_after_timeout(tmp_path):
    gatf = tmp_path / "gatf"
    add_segments(gatf, T0, 2)
    ev = make_event(gatf / "events", CAM, "e1", T0 + timedelta(hours=1), T0 + timedelta(hours=1))
    conn = clipper.connect_ro(gatf / "index" / "segments.db")
    now = T0 + timedelta(hours=2)
    assert clipper.process_event(gatf, conn, ev, 10, 10, 90, now=now) == "no_footage"
    marker = json.loads((ev / clipper.CLIP_MARKER).read_text())
    assert marker["status"] == "no_footage" and marker["clip_path"] is None
    conn.close()


def _gst_ok(*elements):
    if shutil.which("gst-launch-1.0") is None:
        return False
    return all(subprocess.run(["gst-inspect-1.0", e], capture_output=True).returncode == 0
               for e in elements)


def _probe_h264(path):
    """(frames, starts_on_keyframe, span_s) by demuxing only - no decoder, since
    JetPack's ffprobe can't read stream info without its (absent) CUDA decoder."""
    gi = pytest.importorskip("gi")
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    Gst.init(None)
    pipe = Gst.parse_launch(f'filesrc location="{path}" ! qtdemux ! h264parse ! '
                            "appsink name=s sync=false")
    sink = pipe.get_by_name("s")
    pipe.set_state(Gst.State.PLAYING)
    pts, first_key = [], None
    while (sample := sink.emit("pull-sample")) is not None:
        buf = sample.get_buffer()
        if first_key is None:
            first_key = not buf.has_flags(Gst.BufferFlags.DELTA_UNIT)
        pts.append(buf.pts)
    pipe.set_state(Gst.State.NULL)
    return len(pts), first_key, (pts[-1] - pts[0]) / 1e9


@pytest.mark.skipif(shutil.which("ffmpeg") is None or not _gst_ok("x264enc", "concat", "qtdemux"),
                    reason="needs ffmpeg + GStreamer x264enc/concat/qtdemux")
def test_process_event_cuts_real_clip(tmp_path):
    gatf = tmp_path / "gatf"
    seg_dir = gatf / "video" / CAM
    seg_dir.mkdir(parents=True)
    # three 4 s H.264 segments (4:2:0 like the Axis stream), keyframe every second
    for i in range(3):
        subprocess.run(["gst-launch-1.0", "-q", "videotestsrc", "num-buffers=40", "!",
                        "video/x-raw,format=I420,width=320,height=240,framerate=10/1", "!",
                        "x264enc", "key-int-max=10", "speed-preset=ultrafast", "!",
                        "h264parse", "!", "mp4mux", "!", "filesink",
                        f"location={seg_dir / f'seg{i:03d}.mp4'}"], check=True)
    add_segments(gatf, T0, 3, seconds=4)
    ev = make_event(gatf / "events", CAM, "e1", T0 + timedelta(seconds=5), T0 + timedelta(seconds=6))
    conn = clipper.connect_ro(gatf / "index" / "segments.db")
    result = clipper.process_event(gatf, conn, ev, 2, 2, 90, now=T0 + timedelta(seconds=60))
    conn.close()
    assert result == "clipped"
    marker = json.loads((ev / clipper.CLIP_MARKER).read_text())
    clip = gatf / marker["clip_path"]
    # window T0+3 .. T0+8 spans the first two 4 s segments
    assert clip.exists() and marker["segments"] == ["video/inbound_cam_01/seg000.mp4",
                                                     "video/inbound_cam_01/seg001.mp4"]
    assert not list(clip.parent.glob("*.part.mp4")) and not list(clip.parent.glob("*.join.mp4"))
    frames, starts_on_key, span = _probe_h264(clip)
    assert starts_on_key
    assert 45 <= frames <= 51 and 4.4 <= span <= 5.0   # 5 s window at 10 fps, keyframe-snapped


# --- spool uploader -------------------------------------------------------------

def test_pending_folders_oldest_first_and_no_rejected(tmp_path):
    make_event(tmp_path, CAM, "20261024T200002Z_plate_track2", T0, T0)
    make_event(tmp_path, "outbound_cam_01", "20261024T200001Z_plate_track1", T0, T0)
    make_event(tmp_path, f"{CAM}_rejected", "20261024T200000Z_plate_track0", T0, T0)
    done = make_event(tmp_path, CAM, "20261024T195959Z_plate_track9", T0, T0)
    (done / UPLOADED_MARKER).touch()
    assert [d.name for d in su.pending_folders(tmp_path)] == [
        "20261024T200001Z_plate_track1", "20261024T200002Z_plate_track2"]


def _uploader(tmp_path, upload_fn, busy=False):
    return su.SpoolUploader(tmp_path / "events", tmp_path / "state", upload_fn=upload_fn,
                            busy_fn=lambda: (busy, 99.0 if busy else 10.0), sleep=lambda s: None)


def test_uploader_drains_and_marks(tmp_path):
    for i in range(3):
        make_event(tmp_path / "events", CAM, f"e{i}", T0, T0)
    seen = []

    def upload(d):
        seen.append(d.name)
        (d / UPLOADED_MARKER).touch()
        return True
    up = _uploader(tmp_path, upload)
    assert up.run_once() is True
    assert seen == ["e0", "e1", "e2"]
    state = json.loads((tmp_path / "state" / "uploader.json").read_text())
    assert state["backlog"] == 0 and state["uploaded"] == 3 and state["bytes_sent"] > 0


def test_uploader_yields_to_busy_cpu(tmp_path):
    make_event(tmp_path / "events", CAM, "e0", T0, T0)
    up = _uploader(tmp_path, lambda d: pytest.fail("must not upload while busy"), busy=True)
    assert up.run_once() is False
    state = json.loads((tmp_path / "state" / "uploader.json").read_text())
    assert state["gated"] is True and state["backlog"] == 1


def test_uploader_backs_off_on_network_error(tmp_path):
    make_event(tmp_path / "events", CAM, "e0", T0, T0)

    def boom(d):
        raise ConnectionError("no route to host")
    up = _uploader(tmp_path, boom)
    assert up.run_once() is False
    assert up.backoff_s == su.BACKOFF_MIN_S
    up.run_once()
    assert up.backoff_s == su.BACKOFF_MIN_S * 2
    state = json.loads((tmp_path / "state" / "uploader.json").read_text())
    assert "no route to host" in state["last_error"] and state["backlog"] == 1


def test_uploader_remembers_skipped_folders(tmp_path):
    make_event(tmp_path / "events", CAM, "legacy", T0, T0)
    calls = []
    up = _uploader(tmp_path, lambda d: calls.append(d) or False)  # declined, no marker
    up.run_once()
    up.run_once()
    assert len(calls) == 1


def test_pending_folders_skips_failed(tmp_path):
    make_event(tmp_path, f"{CAM}{su.FAILED_SUFFIX}", "20261024T200000Z_plate_track0", T0, T0)
    assert su.pending_folders(tmp_path) == []


def test_uploader_moves_unreadable_folder_aside_at_once(tmp_path):
    bad = make_event(tmp_path / "events", CAM, "e0", T0, T0)
    (bad / "event.json").write_text('{"camera_id": "inbound_ca')   # cut off by a power loss
    good = make_event(tmp_path / "events", CAM, "e1", T0, T0)
    seen = []
    up = _uploader(tmp_path, lambda d: seen.append(d.name) or (d / UPLOADED_MARKER).touch() or True)
    assert up.run_once() is True
    assert seen == ["e1"] and (good / UPLOADED_MARKER).exists()
    moved = tmp_path / "events" / f"{CAM}{su.FAILED_SUFFIX}" / "e0"
    assert moved.is_dir() and not bad.exists()
    assert "unreadable event.json" in json.loads((moved / su.ERROR_FILE).read_text())["reason"]
    assert json.loads((tmp_path / "state" / "uploader.json").read_text())["quarantined"] == 1


def test_uploader_moves_folder_with_missing_image_aside(tmp_path):
    bad = make_event(tmp_path / "events", CAM, "e0", T0, T0)
    (bad / "plate.jpg").unlink()
    up = _uploader(tmp_path, lambda d: pytest.fail("must not try to upload"))
    assert up.run_once() is True
    assert (tmp_path / "events" / f"{CAM}{su.FAILED_SUFFIX}" / "e0").is_dir()


def test_uploader_skips_a_bad_folder_then_gives_up_on_it(tmp_path):
    """A folder the server keeps rejecting must not hold back newer events, and is
    moved aside after MAX_FOLDER_STRIKES failures that a later success proves are its own."""
    make_event(tmp_path / "events", CAM, "e00", T0, T0)

    def upload(d):
        if d.name == "e00":
            raise ValueError("PGRST204 bad row")
        (d / UPLOADED_MARKER).touch()
        return True
    up = _uploader(tmp_path, upload)
    for i in range(1, su.MAX_FOLDER_STRIKES + 1):
        make_event(tmp_path / "events", CAM, f"e{i:02d}", T0, T0)   # a newer event each pass
        up.run_once()
        newer = tmp_path / "events" / CAM / f"e{i:02d}"
        assert (newer / UPLOADED_MARKER).exists()   # never blocked behind e00
    moved = tmp_path / "events" / f"{CAM}{su.FAILED_SUFFIX}" / "e00"
    assert moved.is_dir()
    err = json.loads((moved / su.ERROR_FILE).read_text())
    assert err["strikes"] == su.MAX_FOLDER_STRIKES and "PGRST204" in err["reason"]


def test_uploader_outage_strikes_nothing(tmp_path):
    for i in range(3):
        make_event(tmp_path / "events", CAM, f"e{i}", T0, T0)

    def down(d):
        raise ConnectionError("no route to host")
    up = _uploader(tmp_path, down)
    for _ in range(su.MAX_FOLDER_STRIKES * 3):
        assert up.run_once() is False
    assert up.strikes == {} and up.backoff_s == su.BACKOFF_MAX_S
    assert not (tmp_path / "events" / f"{CAM}{su.FAILED_SUFFIX}").exists()
    assert len(su.pending_folders(tmp_path / "events")) == 3


# --- sysmetrics -------------------------------------------------------------------

TEGRA_LINE = ("10-24-2026 16:03:33 RAM 6028/7485MB (lfb 4x4MB) CPU [10%@729,3%@729] "
              "GR3D_FREQ 48% cpu@48.375C/48.375C gpu@49.937C/49.937C tj@49.937C/49.937C "
              "VDD_IN 4999mW/4999mW/4999mW VDD_CPU_GPU_CV 713mW/713mW/713mW")


def test_parse_tegrastats():
    out = sysmetrics.parse_tegrastats(TEGRA_LINE)
    assert out["gpu_pct"] == 48.0
    assert out["power_w"] == 5.0
    assert out["temps"] == {"cpu": 48.375, "gpu": 49.937, "tj": 49.937}
    assert sysmetrics.parse_tegrastats("garbage") == {}


def test_camera_bitrates(tmp_path):
    gatf = tmp_path / "gatf"
    add_segments(gatf, T0, 6)                      # 1 MB per 10 s = 0.8 Mbps
    add_segments(gatf, T0 - timedelta(hours=1), 1, camera_id="outbound_cam_01")
    rates = sysmetrics.camera_bitrates(gatf / "index" / "segments.db",
                                       now=T0 + timedelta(seconds=60))
    assert rates[CAM]["mbps"] == 0.8
    assert rates["outbound_cam_01"]["mbps"] is None   # nothing closed recently
    assert sysmetrics.camera_bitrates(tmp_path / "missing.db") == {}


# --- plate reader: newest-frame grabber ---------------------------------------------

class FakeCapture:
    """A 'stream' delivering one frame (its sequence number) every `period` s."""

    def __init__(self, period=0.01, fail_after=None, stall=False):
        import threading as _t
        self.period, self.fail_after, self.stall = period, fail_after, stall
        self.seq, self.retrieved = 0, 0
        self._block = _t.Event()

    def grab(self):
        if self.stall:
            self._block.wait(2)
            return False
        time.sleep(self.period)
        self.seq += 1
        return self.fail_after is None or self.seq <= self.fail_after

    def retrieve(self):
        self.retrieved += 1
        return True, self.seq


def _reader_module():
    pytest.importorskip("cv2")
    pytest.importorskip("fast_alpr")
    from scripts import plate_ocr_reader
    return plate_ocr_reader


def test_grabber_hands_out_fresh_frames_and_skips_stale():
    por = _reader_module()
    cap = FakeCapture(period=0.01)
    grabber = por.LatestFrameGrabber(cap)
    seen = []
    for _ in range(5):
        ok, frame, grabbed_at = grabber.read(timeout=2)
        assert ok and grabbed_at is not None
        seen.append(frame)
        time.sleep(0.1)          # a slow detector: ~10 frames arrive meanwhile
    assert grabber.stop()
    assert seen == sorted(seen) and seen[-1] - seen[0] >= 30   # kept up with the stream
    assert grabber.skipped >= 30                                 # stale frames dropped...
    assert cap.retrieved <= 6                                    # ...without decoding them


def test_grabber_reports_failure_and_stall():
    por = _reader_module()
    grabber = por.LatestFrameGrabber(FakeCapture(period=0.001, fail_after=0))
    assert grabber.read(timeout=2)[0] is False
    grabber.stop()
    stalled = por.LatestFrameGrabber(FakeCapture(stall=True))
    t0 = time.time()
    assert stalled.read(timeout=0.3)[0] is False
    assert time.time() - t0 < 1.5


# --- TensorRT detector backend ------------------------------------------------------

def test_tensorrt_detector_matches_cpu():
    """GPU (TensorRT FP16) detections must match the CPU ones on real footage.
    Needs TensorRT, a prebuilt engine (scripts/trt_backend.py --build) and a
    recorded segment on the SSD - skipped otherwise (never builds in a test)."""
    pytest.importorskip("tensorrt")
    cv2 = pytest.importorskip("cv2")
    pytest.importorskip("fast_alpr")
    import glob
    from scripts import trt_backend
    from scripts.plate_ocr_reader import ort_session_options
    from fast_alpr import ALPR
    segs = sorted(glob.glob("/mnt/validation/gatf/video/*/*/*.mp4"))
    if not segs:
        pytest.skip("no recorded footage on the SSD")
    alpr = ALPR(detector_model="yolo-v9-t-384-license-plate-end2end", ocr_model="cct-xs-v2-global-model",
                detector_providers=["CPUExecutionProvider"], detector_sess_options=ort_session_options(2),
                ocr_providers=["CPUExecutionProvider"])
    det_onnx, _ = trt_backend.model_paths(alpr)
    engine = trt_backend.engine_path(det_onnx)
    if not engine.exists():
        pytest.skip("TensorRT engine not built (scripts/trt_backend.py --build)")
    frames = []
    for seg in segs[-6:]:
        cap = cv2.VideoCapture(seg)
        ok, frame = cap.read()
        if ok:
            frames.append(frame)
    det = alpr.detector.detector
    cpu = [det.predict(f) for f in frames]
    det.model = trt_backend.TrtSession(engine)
    gpu = [det.predict(f) for f in frames]
    for a, b in zip(cpu, gpu):
        assert len(a) == len(b)
        for x, y in zip(a, b):
            bx, by = x.bounding_box, y.bounding_box
            assert max(abs(bx.x1 - by.x1), abs(bx.y1 - by.y1), abs(bx.x2 - by.x2), abs(bx.y2 - by.y2)) <= 2


# --- ssd retention ------------------------------------------------------------------

def test_ssd_retention_deletes_only_what_is_old_and_safe(tmp_path):
    from scripts.video import ssd_retention as ret
    gatf = tmp_path / "gatf"
    ev = gatf / "events"
    now = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)
    old, new = "20261101T120000000000Z_plate_track1", "20261120T120000000000Z_plate_track2"

    old_up = make_event(ev, CAM, old, T0, T0)
    (old_up / UPLOADED_MARKER).touch()
    old_waiting = make_event(ev, "outbound_cam_01", old, T0, T0)          # never uploaded
    new_up = make_event(ev, CAM, new, T0, T0)
    (new_up / UPLOADED_MARKER).touch()
    old_rej = make_event(ev, f"{CAM}_rejected", "20261001T120000000000Z_plate_track3", T0, T0)
    new_rej = make_event(ev, f"{CAM}_rejected", old, T0, T0)              # 21 days < 30
    failed = make_event(ev, f"{CAM}_failed", "20260901T120000000000Z_plate_track4", T0, T0)

    for day, name in (("2026-11-01", old), ("2026-11-20", new)):
        clip = gatf / "clips" / CAM / day / f"{name}.mp4"
        clip.parent.mkdir(parents=True)
        clip.write_bytes(b"x" * 100)
    (gatf / "metrics").mkdir(parents=True)
    (gatf / "metrics" / "metrics-2026-10-01.jsonl").write_text("{}\n")
    (gatf / "metrics" / "metrics-2026-11-21.jsonl").write_text("{}\n")

    dry = ret.prune(gatf, dry_run=True, now=now)
    assert dry["clips"]["count"] == 1 and old_up.exists()                 # dry run deletes nothing

    res = ret.prune(gatf, now=now)
    assert {k: v["count"] for k, v in res.items()} == {"clips": 1, "events": 1, "rejected": 1, "metrics": 1}
    assert not old_up.exists() and new_up.exists()
    assert old_waiting.exists()          # not uploaded: kept however old
    assert not old_rej.exists() and new_rej.exists()
    assert failed.exists()               # set aside for a person: never auto-deleted
    assert not (gatf / "clips" / CAM / "2026-11-01").exists()             # emptied day dir removed
    assert (gatf / "clips" / CAM / "2026-11-20" / f"{new}.mp4").exists()
    assert [f.name for f in (gatf / "metrics").iterdir()] == ["metrics-2026-11-21.jsonl"]


# --- plate reader: per-track crop buffer ---------------------------------------------

def _fake_reading(rng, i):
    text = rng.choice(["ABC1234", "A8C1234", "ABC123", "ABC1Z34", "", "AB_1234", "8BC1234", "abc1234"])
    conf = rng.choice([None, round(rng.random(), 2), 0.5, 0.5])   # repeats exercise ties
    return {"frame_index": i, "text": text, "confidence": conf, "confidence_per_char": None,
            "detection_confidence": rng.choice([0.4, 0.6, 0.6, round(rng.random(), 2)]),
            "bounding_box": {}, "captured_at_utc": None, "crop": object()}


def test_track_buffer_keeps_the_same_event_image_with_few_crops():
    import copy
    import random
    por = _reader_module()
    rng = random.Random(1234)
    for trial in range(3000):
        full = [_fake_reading(rng, i) for i in range(rng.randint(1, 60))]
        buf = por.TrackBuffer()
        for r in copy.copy(full):
            buf.append(dict(r))
        want = por.best_reading(full)
        got = por.best_reading(buf.readings)
        assert got["representative"]["frame_index"] == want["representative"]["frame_index"], trial
        assert got["representative"]["crop"] is not None, trial
        assert {k: v for k, v in got.items() if k != "representative"} == \
               {k: v for k, v in want.items() if k != "representative"}, trial


def test_track_buffer_crops_stay_bounded_for_a_plate_that_never_leaves():
    import random
    por = _reader_module()
    rng = random.Random(7)
    buf = por.TrackBuffer()
    for i in range(20_000):   # ~50 min at 6.5 fps
        buf.append(_fake_reading(rng, i))
    held = sum(r["crop"] is not None for r in buf.readings)
    clean_texts = {"ABC1234", "A8C1234", "ABC123", "ABC1Z34", "8BC1234"}
    assert len(buf) == 20_000 and held <= len(clean_texts) + 1
