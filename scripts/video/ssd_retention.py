"""Delete old files from the SSD so it never fills up.

The recorder already prunes the continuous video ring (oldest first, under
``min_free_gb``). Nothing else on the drive was ever deleted, so clips, event
folders and metrics grew until the drive was full and recording stopped. This
removes, by age:

    clips/<camera>/<date>/*.mp4                 older than --clip-days     (14)
    events/<camera>/<folder>/   with .uploaded  older than --event-days    (14)
    events/<camera>_rejected/<folder>/          older than --rejected-days (30)
    metrics/metrics-<date>.jsonl                older than --metrics-days  (30)

Never deleted: event folders still waiting to upload (no ``.uploaded`` marker),
anything under ``*_failed/`` (the uploader's set-aside folders, kept for a person
to look at), the video ring, the index, logs and state.

14 days matches the cloud's plate-photo retention (plan doc 08 §4), so a plate
crop doesn't outlive its cloud copy by much on the pole.

Age comes from the UTC timestamp every name here starts with
(``20261024T200001123456Z_plate_track7``, ``2026-10-24``), falling back to the
file's mtime for anything unexpected.

Usage
    python3 -m scripts.video.ssd_retention                 # loop, once an hour
    python3 -m scripts.video.ssd_retention --once --dry-run
    python3 -m scripts.video.ssd_retention --test-drive-root /tmp/fakedrive --once
"""

from __future__ import annotations

import argparse
import logging
import re
import shutil
import signal
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config as config_mod
from . import drive as drive_mod

log = logging.getLogger("ssd_retention")

UPLOADED_MARKER = ".uploaded"   # same marker as scripts/contract_v2.py
FAILED_SUFFIX = "_failed"       # same as scripts/spool_uploader.py
REJECTED_SUFFIX = "_rejected"

_STAMP_RE = re.compile(r"^(\d{8}T\d{6})(\d{0,6})Z")
_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def stamp_of(path: Path) -> datetime:
    """UTC time a file or folder stands for: from its name when it carries one,
    else its mtime."""
    m = _STAMP_RE.match(path.name)
    if m:
        return datetime.strptime(m.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
    m = _DATE_RE.search(path.name)
    if m:
        # a whole day: it is "older than N days" only once its last moment is
        return datetime.strptime(m.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1)
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)


def _remove(path: Path, dry_run: bool) -> int:
    """Delete a file or folder; returns the bytes freed (or that would be)."""
    try:
        if path.is_dir():
            size = sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
            if not dry_run:
                shutil.rmtree(path)
        else:
            size = path.stat().st_size
            if not dry_run:
                path.unlink()
    except FileNotFoundError:   # removed meanwhile (another pass, a person)
        return 0
    return size


def _prune_empty_dirs(root: Path, dry_run: bool) -> None:
    if dry_run or not root.is_dir():
        return
    for d in sorted((p for p in root.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        try:
            d.rmdir()   # only succeeds when empty
        except OSError:
            pass


def prune(gatf: Path, *, clip_days: float = 14, event_days: float = 14, rejected_days: float = 30,
          metrics_days: float = 30, dry_run: bool = False, now: datetime | None = None) -> dict:
    """One pass. Returns {category: {"count": n, "bytes": b}}."""
    now = now or datetime.now(timezone.utc)
    out = {k: {"count": 0, "bytes": 0} for k in ("clips", "events", "rejected", "metrics")}

    def take(kind: str, path: Path) -> None:
        freed = _remove(path, dry_run)
        out[kind]["count"] += 1
        out[kind]["bytes"] += freed
        log.debug("%s %s (%s)", "would delete" if dry_run else "deleted", path, kind)

    # clips/<camera>/<date>/<event_folder>.mp4
    clips = gatf / "clips"
    if clips.is_dir():
        cutoff = now - timedelta(days=clip_days)
        for clip in clips.glob("*/*/*.mp4"):
            if stamp_of(clip) < cutoff:
                take("clips", clip)
        _prune_empty_dirs(clips, dry_run)

    # events/<camera>/<folder> (uploaded only) and events/<camera>_rejected/<folder>
    events = gatf / "events"
    if events.is_dir():
        for camera_dir in (p for p in events.iterdir() if p.is_dir()):
            if camera_dir.name.endswith(FAILED_SUFFIX):
                continue   # set aside by the uploader for a person to look at
            rejected = camera_dir.name.endswith(REJECTED_SUFFIX)
            cutoff = now - timedelta(days=rejected_days if rejected else event_days)
            for event_dir in (p for p in camera_dir.iterdir() if p.is_dir()):
                if not rejected and not (event_dir / UPLOADED_MARKER).exists():
                    continue   # never delete what hasn't reached the cloud
                if stamp_of(event_dir) < cutoff:
                    take("rejected" if rejected else "events", event_dir)

    # metrics/metrics-YYYY-MM-DD.jsonl
    metrics = gatf / "metrics"
    if metrics.is_dir():
        cutoff = now - timedelta(days=metrics_days)
        for f in metrics.glob("metrics-*.jsonl"):
            if stamp_of(f) < cutoff:
                take("metrics", f)
    return out


def _summary(result: dict, dry_run: bool) -> str:
    verb = "would free" if dry_run else "freed"
    parts = [f"{k} {v['count']}" for k, v in result.items() if v["count"]]
    total = sum(v["bytes"] for v in result.values())
    return f"{', '.join(parts) or 'nothing old enough'}; {verb} {total / 1e9:.2f} GB"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--test-drive-root", help="use this directory instead of resolving the UUID")
    parser.add_argument("--clip-days", type=float, default=14)
    parser.add_argument("--event-days", type=float, default=14,
                        help="uploaded event folders (plate.jpg + event.json)")
    parser.add_argument("--rejected-days", type=float, default=30)
    parser.add_argument("--metrics-days", type=float, default=30)
    parser.add_argument("--interval", type=float, default=3600, help="seconds between passes")
    parser.add_argument("--once", action="store_true", help="one pass, then exit")
    parser.add_argument("--dry-run", action="store_true", help="report what would go, delete nothing")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    if args.test_drive_root:
        gatf = drive_mod.gatf_root(Path(args.test_drive_root))
    else:
        cfg = config_mod.load(args.config, credentials=False)
        _, gatf = drive_mod.resolve(cfg.drive_uuid)
    days = dict(clip_days=args.clip_days, event_days=args.event_days,
                rejected_days=args.rejected_days, metrics_days=args.metrics_days)

    def one_pass() -> None:
        try:
            log.info(_summary(prune(gatf, dry_run=args.dry_run, **days), args.dry_run))
        except OSError as exc:   # drive gone mid-pass, permissions: try again next time
            log.error("pass failed: %s", exc)

    if args.once:
        one_pass()
        return 0
    stop = {"flag": False}
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.update(flag=True))
    log.info("pruning %s every %.0f s (clips %gd, uploaded events %gd, rejected %gd, metrics %gd)",
             gatf, args.interval, args.clip_days, args.event_days, args.rejected_days, args.metrics_days)
    while not stop["flag"]:
        one_pass()
        deadline = time.monotonic() + args.interval
        while not stop["flag"] and time.monotonic() < deadline:
            time.sleep(1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
