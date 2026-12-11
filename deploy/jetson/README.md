# Running the Jetson unattended

`gatf-pipeline.service` runs `scripts/run_pipeline.sh` (both cameras) at boot and keeps it running:

- **Startup.** It waits for the SSD mount and up to 2 min for NTP.
- **Retries.** It retries every 30 s until preflight passes. After a power cut the PoE cameras boot slower than the Jetson.
- **Shutdown.** It stops in the pipeline's own order: readers, post-roll, recorders, clips, upload drain.

Crashed child processes are restarted by `run_pipeline.sh` itself.

## Install (once)

```bash
cd ~/gatf-pilot                       # the repo on the Jetson
scripts/run_pipeline.sh --check       # fix any FAIL first
sudo deploy/jetson/install.sh --headless
```

What `install.sh` does. It is safe to re-run.

| Writes | Why |
|---|---|
| `/etc/systemd/system/gatf-pipeline.service` | The service, enabled at boot |
| `/etc/logrotate.d/gatf-pipeline` | Daily rotation of `/mnt/validation/gatf/logs/*.log`, keeping 14 days |
| `/etc/systemd/journald.conf.d/gatf.conf` | Journal kept across reboots, capped at 500 MB |
| `/etc/systemd/system.conf.d/gatf-watchdog.conf` | Hardware watchdog: the board reboots itself if the kernel hangs for 60 s |
| default target `multi-user` (`--headless` only) | No desktop at boot, which frees about 1 GB of RAM for the two readers |

The installer never edits `/etc/fstab`. If the SSD has no entry with `nofail`, the installer prints the line to add and stops. `nofail` keeps a dead SSD from hanging the boot.

## Everyday commands

```bash
systemctl status gatf-pipeline                # running? since when? last log lines
journalctl -u gatf-pipeline -f                # supervisor log: preflight, restarts, shutdown summary
tail -f /mnt/validation/gatf/logs/reader-inbound_cam_01.log    # one process
.venv/bin/python scripts/sysmetrics.py --watch                 # CPU/GPU/temp/backlog live
sudo systemctl restart gatf-pipeline          # after a config change or git pull
sudo systemctl stop gatf-pipeline             # graceful, can take up to 5 min
```

Update the code:

```bash
git pull --ff-only && sudo systemctl restart gatf-pipeline
```

Before removing the SSD, run `scripts/video/eject.sh <drive_uuid>`. It stops the service first and prints `SAFE TO UNPLUG`. Start the service again with `sudo systemctl start gatf-pipeline` once a drive is back. A reboot also starts it.

## Checks that can't be scripted

- **Auto power-on.** Pull the Jetson's power for 10 s and plug it back in. It must boot without a button press. If it doesn't, remove the "disable auto power-on" jumper on the carrier board.
- **Keep JetPack stable.** Unattended Ubuntu upgrades can replace the NVIDIA/TensorRT packages under the pipeline. Run `sudo apt-mark hold 'nvidia-l4t-*'`, and upgrade JetPack deliberately, not by accident.
- **Clock.** `timedatectl` should show `System clock synchronized: yes` once LTE is up. Event times and clip windows depend on it.

## Remote access (Tailscale)

The router sits behind AT&T's NAT, so nothing can be reached from outside without a tunnel.

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up --ssh --hostname gatf-jetson --advertise-tags=tag:gatf
```

- In the Tailscale admin console, add an ACL that lets the owners' group SSH to `tag:gatf`. Then turn off password SSH on the Jetson (`PasswordAuthentication no` in `/etc/ssh/sshd_config`).
- Handing over means inviting the new owner to the tailnet. No keys or passwords change hands.

## Lane check: is each camera labelled correctly?

Direction comes **only** from `camera_id`. If the cameras are swapped, every arrival becomes an orphan exit, and every departure opens an entry that never closes. After any camera work, save one frame from each camera and look at it:

```bash
for cam in inbound_cam_01 outbound_cam_01; do
  ffmpeg -loglevel error -rtsp_transport tcp -i "$(python3 -m scripts.video.config --print-url "$cam")" \
         -frames:v 1 -y "/tmp/$cam.jpg"
done
```

`/tmp/inbound_cam_01.jpg` must show the **entry** lane.

## Fixing swapped cameras (done once, 2026-11)

1. **Confirm it in the data first** (Supabase SQL editor). For plates seen by both cameras, which camera saw them first?

   ```sql
   select count(*) filter (where first_dir = 'out') out_first,
          count(*) filter (where first_dir = 'in')  in_first
   from (select plate_norm, (array_agg(direction order by event_at))[1] first_dir
           from public.plate_reads where lot_id = 'gatf_main'
          group by plate_norm having count(distinct direction) = 2) t;
   ```

   If `out_first` is much larger than `in_first`, the cameras are swapped. If the two are similar, the problem is something else, so stop here.
2. **Stop the service:** `sudo systemctl stop gatf-pipeline`.
3. **Fix the labels.** In `scripts/video/recorder.config.json`, swap the two key names `inbound_cam_01` and `outbound_cam_01` and leave their blocks as they are. Each label then points at the right IP and credentials. Run the lane check above.
4. **Keep the mislabelled queue from uploading:**

   ```bash
   mv /mnt/validation/gatf/events /mnt/validation/gatf/events_swapped_$(date +%F)
   ```

   Video and clips recorded before the fix stay under the wrong camera folder. Treat them as swapped.
5. **Wipe the lot's data.** Take a backup (`occupancy_analyzer/tools/backup.sh`), then run `occupancy_analyzer/tools/reset_lot_data.sql` in the SQL editor. Then empty the `event-snapshots` bucket under Storage.
6. **Start and anchor:** `sudo systemctl start gatf-pipeline`. The estimate restarts at 0 while the lot is not empty. As soon as reads come in, count the cars and submit **Reconcile** on the dashboard.
7. **Check after an hour.** Entries show on IN, exits match them, there are few orphan exits, and step 1's query now shows `in_first` much larger than `out_first`.
