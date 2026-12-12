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
