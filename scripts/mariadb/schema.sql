-- Candidate MariaDB schema; NOT a runtime release.
-- Explicit InnoDB DDL, reviewed against SQLite schema 19.
-- Run only against an empty isolated database using schema provisioning tool.
-- Legacy FTP tables are optional and preserved during imports.

CREATE TABLE `archive_recording_sequence` (
  `id` BIGINT PRIMARY KEY CHECK(id=1),
  `highwater` BIGINT NOT NULL CHECK(highwater>=0)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `archive_scan_state` (
  `id` BIGINT PRIMARY KEY CHECK(id=1),
  `generation` BIGINT NOT NULL
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `auth_attempts` (
  `key_hash` VARCHAR(64) PRIMARY KEY,
  `failures` BIGINT NOT NULL,
  `next_allowed` BIGINT NOT NULL,
  `last_attempt` BIGINT NOT NULL,
  KEY `idx_auth_attempts_last_attempt` (`last_attempt`)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `backup_incidents` (
  `incident_id` VARCHAR(96) PRIMARY KEY,
  `layout_version` BIGINT NOT NULL CHECK(layout_version IN (1,2)),
  `created` BIGINT NOT NULL
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `backup_jobs` (
  `id` VARCHAR(64) PRIMARY KEY,
  `event_id` VARCHAR(96) NOT NULL UNIQUE,
  `request_hash` LONGTEXT NOT NULL,
  `start` LONGTEXT NOT NULL,
  `end` LONGTEXT NOT NULL,
  `created` BIGINT NOT NULL,
  `updated` BIGINT NOT NULL,
  `expires` BIGINT NOT NULL,
  `next_attempt` BIGINT NOT NULL,
  `status` VARCHAR(32) NOT NULL,
  `credentials` LONGBLOB,
  `protocol` LONGTEXT NOT NULL,
  `attempts` BIGINT NOT NULL DEFAULT 0,
  `error` LONGTEXT,
  `manifest_json` LONGTEXT,
  `incident_id` VARCHAR(96),
  `destination_key` VARCHAR(64),
  KEY `idx_backup_incident` (`incident_id`,`destination_key`,`status`),
  KEY `idx_backup_ready` (`status`,`next_attempt`,`created`)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `backup_segments` (
  `incident_id` VARCHAR(96) NOT NULL,
  `destination_key` VARCHAR(64) NOT NULL,
  `segment_id` VARCHAR(64) NOT NULL,
  `camera_id` BIGINT NOT NULL,
  `slug` LONGTEXT NOT NULL,
  `recording_id` BIGINT NOT NULL,
  `relative_path` LONGTEXT NOT NULL,
  `start` VARCHAR(40) NOT NULL,
  `end` LONGTEXT NOT NULL,
  `size` BIGINT NOT NULL,
  `mtime_ns` BIGINT NOT NULL,
  `identity` LONGTEXT,
  `remote_path` LONGTEXT NOT NULL,
  `state` VARCHAR(40) NOT NULL CHECK(state IN ('pending','uploading','completed')),
  `owner` LONGTEXT,
  `attempts` BIGINT NOT NULL DEFAULT 0,
  `sha256` LONGTEXT,
  `path_finalized` BIGINT NOT NULL DEFAULT 1 CHECK(path_finalized IN (0,1)),
  `expected_sha256` LONGTEXT,
  PRIMARY KEY(incident_id,destination_key,segment_id),
  CHECK((state='uploading')=(owner IS NOT NULL)),
  CHECK((state='completed')=(sha256 IS NOT NULL)),
  `final_remote_sha256` BINARY(32) GENERATED ALWAYS AS (CASE WHEN `path_finalized`=1 THEN UNHEX(SHA2(`remote_path`,256)) ELSE NULL END) PERSISTENT,
  UNIQUE KEY `idx_backup_segment_remote` (`incident_id`,`destination_key`,`final_remote_sha256`),
  KEY `idx_backup_segment_alias` (`incident_id`,`segment_id`,`state`),
  KEY `idx_backup_segments_coverage` (`incident_id`,`destination_key`,`state`,`camera_id`,`start`)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `cameras` (
  `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  `slug` VARCHAR(64) NOT NULL UNIQUE,
  `name` LONGTEXT NOT NULL,
  `enabled` BIGINT NOT NULL DEFAULT 1 CHECK(enabled IN (0,1))
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `export_jobs` (
  `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  `user_id` BIGINT NOT NULL,
  `camera_id` BIGINT NOT NULL,
  `request_json` LONGTEXT NOT NULL,
  `status` VARCHAR(32) NOT NULL CHECK(status IN ('queued','running','done','failed')),
  `created` BIGINT NOT NULL,
  `updated` BIGINT NOT NULL,
  `worker` LONGTEXT,
  `lease_until` BIGINT,
  `progress` DOUBLE NOT NULL DEFAULT 0,
  `result_name` LONGTEXT,
  `error` LONGTEXT,
  KEY `idx_export_jobs_status` (`status`,`created`,`id`)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `face_profiles` (
  `id` VARCHAR(128) PRIMARY KEY,
  `label` LONGTEXT NOT NULL,
  `model_sha256` LONGTEXT NOT NULL
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `recordings` (
  `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  `relative_path` VARCHAR(340) NOT NULL UNIQUE,
  `camera` VARCHAR(64) NOT NULL,
  `local_time` VARCHAR(40) NOT NULL,
  `utc_first` VARCHAR(40),
  `utc_second` VARCHAR(40),
  `duration` DOUBLE NOT NULL,
  `file_size` BIGINT NOT NULL,
  `mtime_ns` BIGINT NOT NULL,
  `generation` BIGINT NOT NULL,
  KEY `idx_recordings_local_time` (`local_time`),
  KEY `idx_recordings_camera_mtime` (`camera`,`mtime_ns` DESC,`id` DESC),
  KEY `idx_recordings_camera_utc_second` (`camera`,`utc_second`),
  KEY `idx_recordings_camera_utc_first` (`camera`,`utc_first`),
  KEY `idx_recordings_camera_local` (`camera`,`local_time`)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `rotation_history` (
  `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  `created` BIGINT NOT NULL,
  `state` LONGTEXT NOT NULL,
  `before_bytes` BIGINT,
  `after_bytes` BIGINT,
  `files_count` BIGINT NOT NULL,
  `protected_count` BIGINT NOT NULL,
  `protected_bytes` BIGINT NOT NULL
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `schema_migrations` (
  `version` BIGINT PRIMARY KEY
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `service_health` (
  `name` VARCHAR(128) PRIMARY KEY,
  `state` LONGTEXT NOT NULL CHECK(state IN ('unknown','active','inactive')),
  `failures` BIGINT NOT NULL DEFAULT 0,
  `checked_at` BIGINT NOT NULL,
  `changed_at` BIGINT NOT NULL
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `system_health` (
  `name` VARCHAR(128) PRIMARY KEY,
  `state` LONGTEXT NOT NULL,
  `changed_at` BIGINT NOT NULL
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `system_settings` (
  `key` VARCHAR(128) PRIMARY KEY,
  `value` LONGTEXT NOT NULL
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `users` (
  `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  `username` VARCHAR(64) CHARACTER SET ascii COLLATE ascii_general_ci NOT NULL UNIQUE,
  `password_hash` LONGTEXT NOT NULL,
  `role` LONGTEXT NOT NULL CHECK(role IN ('admin','viewer')),
  `enabled` BIGINT NOT NULL DEFAULT 1 CHECK(enabled IN (0,1))
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `audit_log` (
  `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  `created_at` BIGINT NOT NULL,
  `user_id` BIGINT,
  `action` LONGTEXT NOT NULL,
  `object_type` LONGTEXT NOT NULL,
  `object_id` LONGTEXT NOT NULL,
  FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE SET NULL
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `backup_attempts` (
  `job_id` VARCHAR(64) NOT NULL,
  `relative_path` VARCHAR(340) NOT NULL,
  `next_attempt` BIGINT NOT NULL,
  `attempts` BIGINT NOT NULL,
  PRIMARY KEY(job_id,relative_path),
  FOREIGN KEY (`job_id`) REFERENCES `backup_jobs` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `backup_cameras` (
  `job_id` VARCHAR(64) NOT NULL,
  `camera_id` BIGINT NOT NULL,
  `slug` VARCHAR(64) NOT NULL,
  PRIMARY KEY(job_id,camera_id),
  KEY `idx_backup_camera_slug` (`slug`,`job_id`),
  FOREIGN KEY (`job_id`) REFERENCES `backup_jobs` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `backup_files` (
  `job_id` VARCHAR(64) NOT NULL,
  `camera_id` BIGINT NOT NULL,
  `relative_path` VARCHAR(340) NOT NULL,
  `start` LONGTEXT NOT NULL,
  `end` LONGTEXT NOT NULL,
  `size` BIGINT NOT NULL,
  `sha256` LONGTEXT NOT NULL,
  `remote_path` LONGTEXT NOT NULL,
  `segment_id` LONGTEXT,
  `reused` BIGINT NOT NULL DEFAULT 0,
  PRIMARY KEY(job_id,relative_path),
  FOREIGN KEY (`job_id`) REFERENCES `backup_jobs` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `backup_incident_cameras` (
  `incident_id` VARCHAR(96) NOT NULL,
  `camera_id` BIGINT NOT NULL,
  `directory_name` LONGTEXT NOT NULL,
  PRIMARY KEY(incident_id,camera_id),
  FOREIGN KEY (`incident_id`) REFERENCES `backup_incidents` (`incident_id`)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `backup_progress` (
  `job_id` VARCHAR(64) NOT NULL,
  `relative_path` VARCHAR(340) NOT NULL,
  `bytes_read` BIGINT NOT NULL,
  `total` BIGINT NOT NULL,
  `read_bps` BIGINT NOT NULL,
  `updated` BIGINT NOT NULL,
  PRIMARY KEY(job_id,relative_path),
  FOREIGN KEY (`job_id`) REFERENCES `backup_jobs` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `camera_details` (
  `camera_id` BIGINT PRIMARY KEY,
  `main_url` LONGTEXT NOT NULL,
  `sub_url` LONGTEXT,
  `record_mode` LONGTEXT NOT NULL CHECK(record_mode IN ('rtsp','none')),
  `last_file_at` BIGINT,
  `last_error` LONGTEXT,
  `recording_since` BIGINT NOT NULL DEFAULT 0,
  `onvif_url` LONGTEXT,
  `onvif_username` LONGTEXT,
  `onvif_password` LONGTEXT,
  `clock_offset` DOUBLE,
  `clock_checked` BIGINT,
  `clock_error` LONGTEXT,
  `onvif_auth` LONGTEXT NOT NULL DEFAULT 'digest' CHECK(onvif_auth IN ('digest','wsse')),
  FOREIGN KEY (`camera_id`) REFERENCES `cameras` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `camera_diagnosis` (
  `camera_id` BIGINT PRIMARY KEY,
  `fingerprint` LONGTEXT NOT NULL,
  `checked` BIGINT NOT NULL,
  `result_json` LONGTEXT NOT NULL,
  FOREIGN KEY (`camera_id`) REFERENCES `cameras` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `camera_event_options` (
  `camera_id` BIGINT PRIMARY KEY,
  `enabled` BIGINT NOT NULL CHECK(enabled IN (0,1)),
  `mask` BIGINT NOT NULL CHECK(mask BETWEEN 0 AND 255),
  `retention_days` BIGINT NOT NULL CHECK(retention_days BETWEEN 1 AND 3650),
  FOREIGN KEY (`camera_id`) REFERENCES `cameras` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `camera_event_status` (
  `camera_id` BIGINT PRIMARY KEY,
  `transport` LONGTEXT NOT NULL,
  `state` LONGTEXT NOT NULL,
  `checked_at` BIGINT NOT NULL,
  `supported` LONGTEXT NOT NULL,
  FOREIGN KEY (`camera_id`) REFERENCES `cameras` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `camera_health` (
  `camera_id` BIGINT PRIMARY KEY,
  `state` LONGTEXT NOT NULL,
  `changed_at` BIGINT NOT NULL,
  `last_checked` BIGINT NOT NULL,
  FOREIGN KEY (`camera_id`) REFERENCES `cameras` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `camera_metadata_history` (
  `camera_id` BIGINT NOT NULL,
  `stamp_ms` BIGINT NOT NULL,
  `objects_json` LONGTEXT NOT NULL,
  `session` LONGTEXT NOT NULL,
  PRIMARY KEY(camera_id,stamp_ms),
  FOREIGN KEY (`camera_id`) REFERENCES `cameras` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `camera_metadata_latest` (
  `camera_id` BIGINT PRIMARY KEY,
  `stamp_ms` BIGINT NOT NULL,
  `received_ms` BIGINT NOT NULL,
  `objects_json` LONGTEXT NOT NULL,
  `session` LONGTEXT NOT NULL,
  FOREIGN KEY (`camera_id`) REFERENCES `cameras` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `camera_metadata_options` (
  `camera_id` BIGINT PRIMARY KEY,
  `enabled` BIGINT NOT NULL CHECK(enabled IN (0,1)),
  `retention_days` BIGINT NOT NULL CHECK(retention_days BETWEEN 1 AND 30),
  `rules_json` LONGTEXT NOT NULL,
  `source_mode` LONGTEXT NOT NULL DEFAULT 'auto' CHECK(source_mode IN ('auto','local')),
  FOREIGN KEY (`camera_id`) REFERENCES `cameras` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `camera_metadata_status` (
  `camera_id` BIGINT PRIMARY KEY,
  `state` LONGTEXT NOT NULL,
  `checked_ms` BIGINT NOT NULL,
  FOREIGN KEY (`camera_id`) REFERENCES `cameras` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `camera_motion_history` (
  `camera_id` BIGINT NOT NULL,
  `stamp_ms` BIGINT NOT NULL,
  `objects_json` LONGTEXT NOT NULL,
  `session` LONGTEXT NOT NULL,
  PRIMARY KEY(camera_id,stamp_ms),
  FOREIGN KEY (`camera_id`) REFERENCES `cameras` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `camera_motion_latest` (
  `camera_id` BIGINT PRIMARY KEY,
  `stamp_ms` BIGINT NOT NULL,
  `objects_json` LONGTEXT NOT NULL,
  `session` LONGTEXT NOT NULL,
  FOREIGN KEY (`camera_id`) REFERENCES `cameras` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `camera_native_capabilities` (
  `camera_id` BIGINT NOT NULL,
  `fingerprint` VARCHAR(128) NOT NULL,
  `kind` VARCHAR(64) NOT NULL,
  PRIMARY KEY(camera_id,fingerprint,kind),
  FOREIGN KEY (`camera_id`) REFERENCES `cameras` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `camera_permissions` (
  `user_id` BIGINT NOT NULL,
  `camera_id` BIGINT NOT NULL,
  `may_download` BIGINT NOT NULL DEFAULT 0 CHECK(may_download IN (0,1)),
  PRIMARY KEY(user_id,camera_id),
  FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE,
  FOREIGN KEY (`camera_id`) REFERENCES `cameras` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `event_markers` (
  `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  `camera_id` BIGINT NOT NULL,
  `started_at` BIGINT NOT NULL,
  `ended_at` BIGINT,
  `event_type` VARCHAR(64) NOT NULL,
  `source` VARCHAR(256) NOT NULL,
  `last_seen` BIGINT,
  `zone` LONGTEXT,
  `box_json` LONGTEXT,
  UNIQUE(camera_id,started_at,event_type,source),
  `interval_end` BIGINT GENERATED ALWAYS AS (COALESCE(`ended_at`,`last_seen`,`started_at`)) PERSISTENT,
  KEY `idx_event_object_recent` (`camera_id`,`event_type`,`started_at` DESC,`source`),
  KEY `idx_event_interval_end` (`interval_end`,`started_at`,`camera_id`),
  KEY `idx_event_retention` (`camera_id`,`source`,`ended_at`),
  KEY `idx_event_open` (`camera_id`,`source`,`event_type`,`ended_at`),
  KEY `idx_event_time` (`started_at`,`id`),
  KEY `idx_event_camera_time` (`camera_id`,`started_at`,`id`),
  FOREIGN KEY (`camera_id`) REFERENCES `cameras` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `export_cancel_requests` (
  `job_id` BIGINT PRIMARY KEY,
  `requested_at` BIGINT NOT NULL,
  FOREIGN KEY (`job_id`) REFERENCES `export_jobs` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `face_templates` (
  `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  `profile_id` VARCHAR(128) NOT NULL,
  `feature_json` LONGTEXT NOT NULL,
  KEY `idx_face_templates_profile` (`profile_id`),
  FOREIGN KEY (`profile_id`) REFERENCES `face_profiles` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `ftp_accounts` (
  `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  `username` VARCHAR(64) CHARACTER SET ascii COLLATE ascii_general_ci NOT NULL UNIQUE,
  `password_hash` LONGTEXT NOT NULL,
  `enabled` BIGINT NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
  `home_camera_id` BIGINT,
  FOREIGN KEY (`home_camera_id`) REFERENCES `cameras` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `live_workspaces` (
  `user_id` BIGINT PRIMARY KEY,
  `state_json` LONGTEXT NOT NULL,
  FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `pending_notifications` (
  `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  `camera_id` BIGINT,
  `source` VARCHAR(256) NOT NULL,
  `state` LONGTEXT NOT NULL,
  `created_at` BIGINT NOT NULL,
  `attempts` BIGINT NOT NULL DEFAULT 0,
  `origin` LONGTEXT NOT NULL DEFAULT '' CHECK(origin IN ('','onvif')),
  `details_json` LONGTEXT,
  KEY `idx_pending_notifications_source_id` (`source`,`id`),
  FOREIGN KEY (`camera_id`) REFERENCES `cameras` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `protected_files` (
  `relative_path` VARCHAR(340) PRIMARY KEY,
  `reason` LONGTEXT NOT NULL DEFAULT '',
  `created_by` BIGINT NOT NULL,
  `created_at` BIGINT NOT NULL,
  FOREIGN KEY (`created_by`) REFERENCES `users` (`id`)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `recording_identity` (
  `relative_path` VARCHAR(340) PRIMARY KEY,
  `device` LONGTEXT NOT NULL,
  `inode` LONGTEXT NOT NULL,
  `ctime_ns` LONGTEXT NOT NULL,
  FOREIGN KEY (`relative_path`) REFERENCES `recordings` (`relative_path`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `recording_stream_info` (
  `relative_path` VARCHAR(340) PRIMARY KEY,
  `has_audio` BIGINT NOT NULL CHECK(has_audio IN (0,1)),
  FOREIGN KEY (`relative_path`) REFERENCES `recordings` (`relative_path`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `rotation_preview_jobs` (
  `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  `user_id` BIGINT NOT NULL,
  `status` VARCHAR(32) NOT NULL CHECK(status IN ('queued','running','done','failed')),
  `created` BIGINT NOT NULL,
  `updated` BIGINT NOT NULL,
  `result_json` LONGTEXT,
  `error` LONGTEXT,
  KEY `idx_rotation_preview_status` (`status`,`created`,`id`),
  FOREIGN KEY (`user_id`) REFERENCES `users` (`id`)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `saved_layouts` (
  `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  `user_id` BIGINT NOT NULL,
  `name` VARCHAR(128) NOT NULL,
  `camera_ids` LONGTEXT NOT NULL,
  UNIQUE(user_id,name),
  FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `sessions` (
  `token_hash` VARCHAR(64) PRIMARY KEY,
  `user_id` BIGINT NOT NULL,
  `csrf_hash` LONGTEXT NOT NULL,
  `expires` BIGINT NOT NULL,
  FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `stream_health` (
  `camera_id` BIGINT PRIMARY KEY,
  `state` LONGTEXT NOT NULL CHECK(state IN ('unknown','available','unavailable')),
  `failures` BIGINT NOT NULL DEFAULT 0,
  `checked_at` BIGINT NOT NULL,
  `changed_at` BIGINT NOT NULL,
  FOREIGN KEY (`camera_id`) REFERENCES `cameras` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE `camera_ftp_accounts` (
  `camera_id` BIGINT NOT NULL,
  `ftp_account_id` BIGINT NOT NULL,
  PRIMARY KEY(camera_id,ftp_account_id),
  FOREIGN KEY (`camera_id`) REFERENCES `cameras` (`id`) ON DELETE CASCADE,
  FOREIGN KEY (`ftp_account_id`) REFERENCES `ftp_accounts` (`id`) ON DELETE RESTRICT
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;
