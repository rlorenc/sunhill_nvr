#!/usr/bin/env python3
"""Run actual MariaDB integration tests on a disposable, isolated VM.

Does not install packages, stop services, use production data, or select a
backend. Creates isolated schemas and one restricted account. Feature regression uses
fresh per-test schemas, never application data.
Per-test schemas are cleaned after each test. The runner retains its base schemas
and restricted account for diagnosis on failure.
"""
from __future__ import annotations
import argparse
import contextlib
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import unittest

ROOT=Path(__file__).resolve().parents[1]
MANDATORY=('test_fresh_schema_setup_and_snapshot_roundtrip','test_native_archive_queue_backup_concurrency',
           'test_real_connector_outage_and_innodb_replay',
           'test_durable_queue_upload_manifest_notifications_and_retention',
           'test_production_coverage_five_jobs_and_notifications',
           'test_actual_ftp_alias_and_relative_absolute_destination',
           'test_edges_duration_dedup_and_filter',
           'test_native_only_same_stamp_merged_history_and_diagnostics',
           'test_delivery_retries_without_leaking_token',
           'test_real_upgrade_and_rollback_preserves_all_feature_rows',
           'test_backup_transition_uses_current_ha_configuration',
           'test_real_ha_http_delivery_retry_and_incoming_event_api',
           'test_corrupt_native_snapshot_rolls_back_all_rows',
           'test_concurrent_fault_reports_queue_only_one_transition',
           'test_publication_contention_enqueues_only_sustained_failure_and_recovery',
           'test_http_retry_and_redirect_does_not_forward_token',
           'test_native_indexed_rotation_and_durable_metadata_retry',
           'test_native_range_cleanup_preserves_overlapping_recording_and_ha',
           'test_native_index_checkpoint_survives_reconnect_and_busy_camera',
           'test_native_priority_rotation_empty_index_preserves_pending_backup',
           'test_native_rotation_reconnect_after_killed_session',
           'test_native_history_retention_and_checkpoint',
           'test_native_malformed_duration_does_not_hide_stale_recording',
           'test_native_index_verification_compares_identity_and_missing_paths',
           'test_native_parallel_export_claim_and_defer',
           'test_native_adaptive_backup_limit_and_pressure_deferral',
           'test_native_export_reservation_survives_defer_and_reconnect',
           'test_native_durable_backup_queue_reconnect_and_retry',
           'test_native_scoped_metadata_without_full_index',
           'test_native_independent_export_row_operations',
           'test_native_parallel_camera_publication_and_sequence_reservation',
           'test_native_publication_feeds_backup_queue_after_index_commit',
           'test_native_heartbeat_independent_of_global_export_lock',
           'test_native_scoped_historical_commit_while_other_camera_locked',
           'test_native_parallel_index_checkpoint_busy_camera',
           'test_native_distinct_backup_incidents_and_total_budget',
           'test_ha_outage_reconnect_and_fair_fifo_delivery',
           'test_native_alarm_beats_rotation_across_processes',
           'test_native_exact_hold_release_and_failed_backup',
           'test_native_alarm_pause_reboot_and_critical_recovery',
           'test_native_reservation_cleanup_keeps_queued_and_running',
           'test_native_system_audit_readonly_schema_size_and_status',
           'test_native_ha_distinct_segment_group_retry_and_recovery','test_native_ha_maintenance_legacy_and_persistent_fault',
           'test_native_qualified_object_events_preserve_history','test_native_indexed_event_pages_match_legacy_and_scale',
           'test_native_metadata_dense_playhead','test_native_restored_video_deferred_then_indexed_without_metadata_loss')


def require_isolated():
    if os.geteuid()!=0:raise RuntimeError('run as root on an isolated laboratory VM')
    for binary in ('ffmpeg','ffprobe','systemctl'):
        if shutil.which(binary) is None:raise RuntimeError('missing '+binary)
    result=subprocess.run(['systemctl','list-units','--all','--type=service','--state=active,activating,reloading,deactivating','--no-legend','--plain','sunhill-*'],capture_output=True,text=True,check=True)
    if result.stdout.strip():raise RuntimeError('active Sunhill service detected; use an isolated VM without running NVR')


def run(socket, *, sync_browser=False):
    require_isolated()
    import mariadb
    suffix=secrets.token_hex(6);base='sunhill_test_'+suffix
    names={key:base+'_'+key.lower() for key in ('SCHEMA','RUNTIME','OUTAGE','FEATURES')}
    user='sunhill_lab_'+suffix;password=secrets.token_hex(32)
    def root():return mariadb.connect(unix_socket=socket,user='root',autocommit=True,connect_timeout=3)
    # Randomly chosen names, no IF NOT EXISTS and no cleanup of pre-existing objects.
    created=[];user_created=False
    with contextlib.closing(root()) as conn,contextlib.closing(conn.cursor()) as cur:
        cur.execute('SELECT VERSION()');version=cur.fetchone()[0]
        if 'MariaDB' not in version:raise RuntimeError('requires actual MariaDB')
        for name in names.values():
            cur.execute('CREATE DATABASE `'+name+'`');created.append(name)
        cur.execute("CREATE USER '"+user+"'@'localhost' IDENTIFIED BY '"+password+"'");user_created=True
        for key in ('SCHEMA','RUNTIME','OUTAGE','FEATURES'):
            cur.execute('GRANT SELECT, INSERT, UPDATE, DELETE ON `'+names[key]+"`.* TO '"+user+"'@'localhost'")
    print('MariaDB',version,'isolated schemas:',', '.join(created),flush=True)
    env={'SUNHILL_TEST_MARIADB_SOCKET':socket,'SUNHILL_TEST_MARIADB_USER':'root','SUNHILL_TEST_MARIADB_PASSWORD':'',
         'SUNHILL_TEST_MARIADB_DATABASE':names['SCHEMA']}
    for key in ('SCHEMA','RUNTIME','OUTAGE','FEATURES'):env['SUNHILL_TEST_MARIADB_'+key+'_DATABASE']=names[key]
    for key in ('SCHEMA','RUNTIME','OUTAGE','FEATURES'):
        env['SUNHILL_TEST_MARIADB_'+key+'_APP_USER']=user
        env['SUNHILL_TEST_MARIADB_'+key+'_APP_PASSWORD']=password
    os.environ.update(env);sys.path.insert(0,str(ROOT/'src'))
    suite=unittest.defaultTestLoader.discover(str(ROOT/'tests'),pattern='test_mariadb*.py')
    def test_ids(s):
        for item in s:
            if isinstance(item,unittest.TestSuite):yield from test_ids(item)
            else:yield item.id().rsplit('.',1)[-1]
    ids=set(test_ids(suite))
    if not set(MANDATORY)<=ids:raise RuntimeError('mandatory real tests missing; disposable schemas retained')
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful() or result.skipped:
        print('FAILED or skipped tests: disposable schemas retained for diagnosis',file=sys.stderr)
        return 1
    if sync_browser:
        # The HTTP playback gate needs a real credential and isolated schema.
        # Fail on missing browser, skipped setup or any scenario failure.
        os.environ.pop('SUNHILL_TEST_BLOB_ONLY',None)
        subprocess.run([sys.executable,str(ROOT/'tests/sync_layout_browser.py')],check=True)
    with contextlib.closing(root()) as conn,contextlib.closing(conn.cursor()) as cur:
        if user_created:cur.execute("DROP USER '"+user+"'@'localhost'")
        for name in created:cur.execute('DROP DATABASE `'+name+'`')
    print('PASS: all laboratory tests executed, none skipped. Not production acceptance.',flush=True)
    return 0


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--confirm-isolated-vm',action='store_true',required=True);p.add_argument('--socket',default='/run/mysqld/mysqld.sock')
    p.add_argument('--sync-browser',action='store_true');args=p.parse_args()
    if not Path(args.socket).is_absolute():p.error('socket must be absolute')
    raise SystemExit(run(args.socket,sync_browser=args.sync_browser))
