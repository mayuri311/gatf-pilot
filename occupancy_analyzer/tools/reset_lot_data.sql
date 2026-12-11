-- Wipe every plate event and everything derived from it for ONE lot, so the lot
-- starts fresh. Used after the 2026-11 installation where the inbound and
-- outbound cameras were swapped (every arrival became an orphan exit); also the
-- reset to run before a re-pilot.
--
-- Run in the Supabase SQL editor (or: psql "$OA_DATABASE_URL" -f reset_lot_data.sql).
-- Change the lot id in the two places marked LOT if it is not gatf_main.
--
-- BEFORE running:
--   1. Stop the Jetson pipeline and move its upload spool aside
--      (mv <mount>/gatf/events <mount>/gatf/events_swapped_<date>), otherwise
--      queued events from before the fix upload straight back in.
--   2. Take a backup: occupancy_analyzer/tools/backup.sh
-- AFTER running:
--   3. Empty the event-snapshots bucket in the dashboard (Storage). Crops of the
--      deleted reads are no longer referenced, so crop_retention.py can't find them.
--   4. Start the pipeline, then reconcile from a visual count: the estimate
--      restarts at 0 while the lot is not empty.
--
-- Kept: lots, cameras, capacity history, users, device_heartbeats, alert_acks,
-- audit_log and private.app_secrets (the plate HMAC key - never drop it).
-- Only plate_reads references events (on delete cascade); every derived table
-- is keyed by lot_id, so the order below is just "inputs to derived state first".

begin;

create temp table _reset on commit drop as select 'gatf_main'::text as lot_id;   -- LOT

-- Same lock engine.rebuild_lot takes, so the 5-minute oa_rebuild_trailing cron
-- (or a late upload's ingest trigger) can't rebuild half-deleted state.
select pg_advisory_xact_lock(hashtext('lot:' || 'gatf_main'));                    -- LOT

create temp table _reset_counts (tbl text, n bigint) on commit drop;

with d as (
  delete from public.match_overrides o
   where o.exit_read_id in (select r.read_id from public.plate_reads r join _reset using (lot_id))
  returning 1)
insert into _reset_counts select 'match_overrides', count(*) from d;

with d as (delete from public.occupancy_calibrations c using _reset x where c.lot_id = x.lot_id returning 1)
insert into _reset_counts select 'occupancy_calibrations', count(*) from d;

with d as (delete from public.parking_sessions s using _reset x where s.lot_id = x.lot_id returning 1)
insert into _reset_counts select 'parking_sessions', count(*) from d;

with d as (delete from public.occupancy_timeline t using _reset x where t.lot_id = x.lot_id returning 1)
insert into _reset_counts select 'occupancy_timeline', count(*) from d;

with d as (
  delete from public.ingest_errors i
   where i.event_id in (select e.event_id from public.events e
                          join public.cameras c on c.camera_id = e.camera_id
                          join _reset x on x.lot_id = c.lot_id)
  returning 1)
insert into _reset_counts select 'ingest_errors', count(*) from d;

-- cascades to plate_reads
with d as (
  delete from public.events e
   using public.cameras c, _reset x
   where c.camera_id = e.camera_id and c.lot_id = x.lot_id
  returning 1)
insert into _reset_counts select 'events (+ plate_reads)', count(*) from d;

with d as (delete from public.passes p using _reset x where p.lot_id = x.lot_id returning 1)
insert into _reset_counts select 'passes', count(*) from d;

-- dwell priors learned from the bad sessions; refills from the built-in prior
with d as (delete from engine.dwell_survival s using _reset x where s.lot_id = x.lot_id returning 1)
insert into _reset_counts select 'engine.dwell_survival', count(*) from d;

insert into public.audit_log (actor_email, action, target, detail)
select 'sql:reset_lot_data', 'reset_lot_data', x.lot_id,
       (select jsonb_object_agg(tbl, n) from _reset_counts)
  from _reset x;

-- Per-table counts (also kept in the audit_log row's detail, in case the SQL editor
-- shows only the last statement's result):
--   select detail from public.audit_log where action = 'reset_lot_data' order by at desc limit 1;
select tbl as deleted_from, n as rows from _reset_counts;

commit;
