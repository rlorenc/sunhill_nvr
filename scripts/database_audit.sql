-- Sunhill NVR 3.0.8 - read-only diagnostics. Run with the selected NVR database.
-- InnoDB TABLE_ROWS and allocated bytes are estimates, not live row counts.
SELECT DATABASE() AS selected_database, VERSION() AS server_version;
SELECT TABLE_NAME, ENGINE, TABLE_ROWS AS estimated_rows,
       ROUND(DATA_LENGTH/1024/1024,2) AS data_mib,
       ROUND(INDEX_LENGTH/1024/1024,2) AS index_mib,
       ROUND((DATA_LENGTH+INDEX_LENGTH)/1024/1024,2) AS total_mib
FROM information_schema.TABLES
WHERE TABLE_SCHEMA=DATABASE()
ORDER BY DATA_LENGTH+INDEX_LENGTH DESC,TABLE_NAME;
SELECT COUNT(*) AS rotation_metadata_intents,
       SUM(CASE WHEN SUBSTRING(`key`,LENGTH('rotation-metadata:')+1,20)<=LPAD(UNIX_TIMESTAMP(),20,'0') THEN 1 ELSE 0 END) AS due_intents
FROM system_settings WHERE `key` LIKE 'rotation-metadata:%';
SELECT status,COUNT(*) AS jobs FROM backup_jobs GROUP BY status;
SELECT status,COUNT(*) AS jobs FROM export_jobs GROUP BY status;
SELECT state,COUNT(*) AS notifications FROM pending_notifications GROUP BY state;
SHOW GLOBAL STATUS WHERE Variable_name IN ('Uptime','Threads_connected','Threads_running','Innodb_row_lock_current_waits','Innodb_row_lock_waits','Innodb_row_lock_time','Innodb_deadlocks','Slow_queries','Com_select','Com_insert','Com_update','Com_delete','Innodb_buffer_pool_reads','Innodb_buffer_pool_read_requests');
-- Inspect optimizer plans for the indexed selection and coverage ranges.
SET @audit_camera=(SELECT camera FROM recordings ORDER BY camera LIMIT 1);
SET @audit_start=(SELECT utc_first FROM recordings WHERE camera=@audit_camera AND utc_first IS NOT NULL ORDER BY utc_first LIMIT 1);
SET @audit_end=DATE_FORMAT(DATE_ADD(STR_TO_DATE(LEFT(@audit_start,19),'%Y-%m-%dT%H:%i:%s'),INTERVAL 1 DAY),'%Y-%m-%dT%H:%i:%s+00:00');
EXPLAIN SELECT utc_first,id,relative_path FROM recordings WHERE camera=@audit_camera AND utc_second IS NULL AND utc_first IS NOT NULL ORDER BY utc_first,id LIMIT 64;
EXPLAIN SELECT utc_second,id,relative_path FROM recordings WHERE camera=@audit_camera AND utc_second IS NOT NULL AND utc_first IS NOT NULL ORDER BY utc_second,id LIMIT 64;
EXPLAIN SELECT utc_first,utc_second,duration FROM recordings WHERE camera=@audit_camera AND utc_first>=@audit_start AND utc_first<@audit_end;
EXPLAIN SELECT utc_first,utc_second,duration FROM recordings WHERE camera=@audit_camera AND utc_second>=@audit_start AND utc_second<@audit_end;
-- 3.0.10: bounded batch lookup and rotation diagnostics.
SET @audit_path=(SELECT relative_path FROM recordings ORDER BY id LIMIT 1);
EXPLAIN SELECT r.relative_path,r.file_size,r.mtime_ns,i.device,i.inode,i.ctime_ns
FROM recordings r JOIN recording_identity i ON r.relative_path=i.relative_path
WHERE r.relative_path IN (@audit_path);
EXPLAIN SELECT 1 FROM protected_files WHERE relative_path=@audit_path;
EXPLAIN SELECT r.utc_first,r.utc_second,r.duration,j.`start`,j.`end`
FROM backup_jobs j JOIN backup_cameras c ON c.job_id=j.id
JOIN recordings r ON r.camera=c.slug AND r.relative_path=@audit_path
WHERE j.status IN ('queued','running','retrying','waiting') AND j.expires>UNIX_TIMESTAMP()
AND NOT EXISTS(SELECT 1 FROM backup_files f WHERE f.job_id=j.id AND f.relative_path=r.relative_path);
SELECT value AS latest_rotation_cycle FROM system_settings WHERE `key`='rotation_last_cycle_3_0_10';
-- 3.0.11: optional retention policy, exact orphan counts for administrative use.
SELECT `key`,value FROM system_settings WHERE `key` LIKE 'history_retention_3_0_11:%' ORDER BY `key`;
SELECT COUNT(*) AS orphan_recording_identities FROM recording_identity i LEFT JOIN recordings r ON r.relative_path=i.relative_path WHERE r.id IS NULL;
SELECT COUNT(*) AS orphan_stream_info FROM recording_stream_info s LEFT JOIN recordings r ON r.relative_path=s.relative_path WHERE r.id IS NULL;
SELECT COUNT(*) AS inactive_failed_exports_eligible_for_age_policy FROM export_jobs WHERE status='failed' AND result_name IS NULL AND worker IS NULL AND lease_until IS NULL;
-- 3.0.16: allocated and reusable-space estimates, NOT reclaimable OS bytes.
-- DATA_FREE may refer to a shared tablespace; do not sum it across tables.
SELECT TABLE_NAME, ENGINE, TABLE_ROWS AS estimated_rows,
       ROUND((DATA_LENGTH+INDEX_LENGTH)/1048576,2) AS allocated_mib,
       ROUND(DATA_FREE/1048576,2) AS reported_free_mib,
       ROUND(100*DATA_FREE/NULLIF(DATA_LENGTH+INDEX_LENGTH+DATA_FREE,0),2) AS reported_free_pct
FROM information_schema.TABLES
WHERE TABLE_SCHEMA=DATABASE() AND ENGINE='InnoDB'
ORDER BY DATA_FREE DESC,TABLE_NAME;
SHOW VARIABLES WHERE Variable_name IN ('innodb_file_per_table','innodb_page_size','max_connections');
SHOW GLOBAL STATUS WHERE Variable_name IN ('Threads_connected','Max_used_connections','Threads_running','Innodb_buffer_pool_pages_free','Innodb_buffer_pool_pages_dirty');
