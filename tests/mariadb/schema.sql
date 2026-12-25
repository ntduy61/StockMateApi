-- ============================================================
-- Schema MariaDB CHỈ DÙNG CHO TEST (Phase 02C, khôi phục Phase 02E)
-- ------------------------------------------------------------
-- Phản chiếu cấu trúc thực tế dùng bởi StockMate API:
--   * ORM: app/models/models.py
--   * SQL script: Script.sql / Script2.sql
--   * Raw SQL: routers/services/scripts
-- KHÔNG phải schema production — production chưa được xác minh.
-- Chỉ chạy trên database `stockmate_test*` (guard ở tests/mariadb_guard.py).
--
-- File này được tạo lại từ metadata database TEST (SHOW CREATE TABLE) sau sự cố
-- ghi đè encoding; không chứa dữ liệu người dùng.
-- ============================================================

SET NAMES utf8mb4;
SET FOREIGN_KEY_CHECKS=0;

CREATE TABLE IF NOT EXISTS `broker_fee_presets` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `broker_code` varchar(30) NOT NULL,
  `broker_name` varchar(150) NOT NULL,
  `package_name` varchar(100) DEFAULT NULL,
  `buy_fee_rate` decimal(10,4) NOT NULL DEFAULT 0.0000,
  `sell_fee_rate` decimal(10,4) NOT NULL DEFAULT 0.0000,
  `sell_tax_rate` decimal(10,4) NOT NULL DEFAULT 0.0000,
  `custody_fee` decimal(18,4) NOT NULL DEFAULT 0.0000,
  `is_active` tinyint(1) NOT NULL DEFAULT 1,
  `sort_order` int(11) NOT NULL DEFAULT 0,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_broker_fee_presets_code` (`broker_code`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `financial_metric_definitions` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `code` varchar(50) NOT NULL,
  `name` varchar(255) NOT NULL,
  `metric_number` int(11) NOT NULL DEFAULT 0,
  `unit` varchar(50) DEFAULT NULL,
  `is_active` tinyint(1) NOT NULL DEFAULT 1,
  `updated_at` datetime NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_financial_metric_definitions_code` (`code`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `financial_report_raw_cache` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `symbol` varchar(20) NOT NULL,
  `report_type` varchar(20) NOT NULL,
  `type_time` varchar(20) NOT NULL,
  `page_index` int(11) NOT NULL DEFAULT 1,
  `page_size` int(11) NOT NULL DEFAULT 4,
  `raw_json` longtext NOT NULL,
  `data_hash` char(64) DEFAULT NULL,
  `fetched_at` datetime NOT NULL DEFAULT current_timestamp(),
  `updated_at` datetime NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_frc_period` (`symbol`,`report_type`,`type_time`,`page_index`,`page_size`),
  KEY `idx_frc_symbol_type` (`symbol`,`report_type`,`type_time`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `investment_fee_settings` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `portfolio_id` bigint(20) NOT NULL,
  `buy_fee_rate` decimal(10,4) NOT NULL DEFAULT 0.0000,
  `sell_fee_rate` decimal(10,4) NOT NULL DEFAULT 0.0000,
  `sell_tax_rate` decimal(10,4) NOT NULL DEFAULT 0.0000,
  `custody_fee` decimal(18,4) NOT NULL DEFAULT 0.0000,
  `updated_at` datetime NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_investment_fee_settings_portfolio` (`portfolio_id`),
  CONSTRAINT `fk_investment_fee_settings_portfolio` FOREIGN KEY (`portfolio_id`) REFERENCES `investment_portfolios` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `investment_portfolios` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `user_id` bigint(20) NOT NULL,
  `name` varchar(150) NOT NULL,
  `description` varchar(500) DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `updated_at` datetime NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_investment_portfolios_user` (`user_id`),
  CONSTRAINT `fk_investment_portfolios_user` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `investment_transactions` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `portfolio_id` bigint(20) NOT NULL,
  `symbol` varchar(20) NOT NULL,
  `transaction_type` varchar(10) NOT NULL,
  `quantity` decimal(18,4) NOT NULL,
  `price` decimal(18,4) NOT NULL,
  `fee` decimal(18,4) NOT NULL DEFAULT 0.0000,
  `tax` decimal(18,4) NOT NULL DEFAULT 0.0000,
  `transaction_date` datetime NOT NULL,
  `note` varchar(500) DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `updated_at` datetime NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_investment_transactions_portfolio` (`portfolio_id`),
  KEY `idx_investment_transactions_symbol` (`symbol`),
  CONSTRAINT `fk_investment_transactions_portfolio` FOREIGN KEY (`portfolio_id`) REFERENCES `investment_portfolios` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `news` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `category_id` bigint(20) DEFAULT NULL,
  `stock_symbol` varchar(20) DEFAULT NULL,
  `title` varchar(500) NOT NULL,
  `summary` text DEFAULT NULL,
  `content` longtext DEFAULT NULL,
  `source` varchar(50) DEFAULT NULL,
  `source_url` varchar(1000) DEFAULT NULL,
  `source_url_hash` char(64) DEFAULT NULL,
  `source_name` varchar(255) DEFAULT NULL,
  `published_at` datetime DEFAULT NULL,
  `thumbnail_url` varchar(1000) DEFAULT NULL,
  `content_type` varchar(30) DEFAULT NULL,
  `cafef_news_type` int(11) DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `updated_at` datetime NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_news_source_url_hash` (`source_url_hash`),
  KEY `idx_news_published` (`published_at`),
  KEY `idx_news_category_published` (`category_id`,`published_at`),
  KEY `idx_news_symbol_published` (`stock_symbol`,`published_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `news_attachments` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `news_id` bigint(20) NOT NULL,
  `file_name` varchar(255) DEFAULT NULL,
  `file_url` text DEFAULT NULL,
  `file_type` varchar(50) DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_news_attachments_news` (`news_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `news_categories` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `name` varchar(100) NOT NULL,
  `slug` varchar(120) DEFAULT NULL,
  `description` varchar(500) DEFAULT NULL,
  `is_active` tinyint(1) NOT NULL DEFAULT 1,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_news_categories_slug` (`slug`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `news_push_logs` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `user_id` bigint(20) NOT NULL,
  `news_id` bigint(20) DEFAULT NULL,
  `pushed_at` datetime NOT NULL DEFAULT current_timestamp(),
  `status` varchar(20) NOT NULL DEFAULT 'pending',
  `attempts` int(11) NOT NULL DEFAULT 0,
  `next_retry_at` datetime DEFAULT NULL,
  `ticket_id` varchar(128) DEFAULT NULL,
  `receipt_status` varchar(20) DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_news_push_logs_user_news` (`user_id`,`news_id`),
  KEY `idx_news_push_logs_user` (`user_id`),
  KEY `idx_news_push_logs_retry` (`status`,`next_retry_at`),
  CONSTRAINT `fk_news_push_logs_user` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `notification_settings` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `user_id` bigint(20) NOT NULL,
  `news_notification` tinyint(1) NOT NULL DEFAULT 1,
  `price_notification` tinyint(1) NOT NULL DEFAULT 1,
  `watchlist_notification` tinyint(1) NOT NULL DEFAULT 1,
  `system_notification` tinyint(1) NOT NULL DEFAULT 1,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `updated_at` datetime NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_notification_settings_user` (`user_id`),
  CONSTRAINT `fk_notification_settings_user` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `notifications` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `user_id` bigint(20) NOT NULL,
  `alert_id` bigint(20) DEFAULT NULL,
  `symbol` varchar(20) DEFAULT NULL,
  `notification_type` varchar(30) DEFAULT NULL,
  `title` varchar(255) DEFAULT NULL,
  `message` text DEFAULT NULL,
  `current_price` decimal(15,2) DEFAULT NULL,
  `target_price` decimal(15,2) DEFAULT NULL,
  `is_read` tinyint(1) NOT NULL DEFAULT 0,
  `push_status` varchar(20) DEFAULT NULL,
  `push_sent_at` datetime DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_notifications_user_created` (`user_id`,`created_at`),
  KEY `idx_notifications_user_read` (`user_id`,`is_read`),
  CONSTRAINT `fk_notifications_user` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `price_alerts` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `user_id` bigint(20) NOT NULL,
  `symbol` varchar(20) NOT NULL,
  `target_price` decimal(15,2) NOT NULL,
  `is_enabled` tinyint(1) NOT NULL DEFAULT 1,
  `is_triggered` tinyint(1) NOT NULL DEFAULT 0,
  `last_checked_price` decimal(15,2) DEFAULT NULL,
  `triggered_at` datetime DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `updated_at` datetime NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_price_alerts_user` (`user_id`),
  KEY `idx_price_alerts_symbol_enabled` (`symbol`,`is_enabled`),
  CONSTRAINT `fk_price_alerts_user` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `push_devices` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `user_id` bigint(20) NOT NULL,
  `expo_push_token` varchar(191) NOT NULL,
  `platform` varchar(20) DEFAULT NULL,
  `device_name` varchar(100) DEFAULT NULL,
  `is_active` tinyint(1) NOT NULL DEFAULT 1,
  `last_seen_at` datetime DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `updated_at` datetime NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_push_devices_token` (`expo_push_token`),
  KEY `idx_push_devices_user` (`user_id`),
  CONSTRAINT `fk_push_devices_user` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `stock_event_details` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `event_id` bigint(20) NOT NULL,
  `content` text DEFAULT NULL,
  `sort_order` int(11) NOT NULL DEFAULT 0,
  PRIMARY KEY (`id`),
  KEY `idx_stock_event_details_event` (`event_id`),
  CONSTRAINT `fk_stock_event_details_event` FOREIGN KEY (`event_id`) REFERENCES `stock_events` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `stock_events` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `symbol` varchar(20) NOT NULL,
  `event_datetime` datetime DEFAULT NULL,
  `event_type` varchar(100) DEFAULT NULL,
  `source` varchar(30) DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_stock_events_symbol_time` (`symbol`,`event_datetime`),
  KEY `idx_stock_events_source_time` (`source`,`event_datetime`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `stock_financial_metrics` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `symbol` varchar(20) NOT NULL,
  `fiscal_year` smallint(6) NOT NULL,
  `fiscal_quarter` tinyint(4) NOT NULL,
  `period_type` varchar(10) DEFAULT NULL,
  `data_time` datetime DEFAULT NULL,
  `metric_code` varchar(50) NOT NULL,
  `metric_value` decimal(22,4) DEFAULT NULL,
  `source` varchar(50) DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_sfm_symbol_period` (`symbol`,`fiscal_year`,`fiscal_quarter`),
  KEY `idx_sfm_source` (`source`),
  KEY `idx_sfm_source_symbol_period` (`source`,`symbol`,`fiscal_year`,`fiscal_quarter`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `stock_financial_reports` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `stock_id` bigint(20) NOT NULL,
  `fiscal_year` smallint(6) NOT NULL,
  `fiscal_quarter` tinyint(4) DEFAULT NULL,
  `revenue` decimal(20,2) DEFAULT NULL,
  `gross_profit` decimal(20,2) DEFAULT NULL,
  `operating_profit` decimal(20,2) DEFAULT NULL,
  `net_profit` decimal(20,2) DEFAULT NULL,
  `eps` decimal(18,4) DEFAULT NULL,
  `total_assets` decimal(20,2) DEFAULT NULL,
  `total_liabilities` decimal(20,2) DEFAULT NULL,
  `equity` decimal(20,2) DEFAULT NULL,
  `source` varchar(50) DEFAULT NULL,
  `report_date` date DEFAULT NULL,
  `updated_at` datetime NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_stock_period` (`stock_id`,`fiscal_year`,`fiscal_quarter`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `stock_financials` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `stock_id` bigint(20) NOT NULL,
  `period_end` date NOT NULL,
  `period_type` varchar(10) NOT NULL,
  `fiscal_quarter` decimal(22,2) DEFAULT NULL,
  `fiscal_quarter_txt` varchar(100) DEFAULT NULL,
  `revenue` decimal(22,2) DEFAULT NULL,
  `operating_profit` decimal(22,2) DEFAULT NULL,
  `net_profit` decimal(22,2) DEFAULT NULL,
  `equity` decimal(22,2) DEFAULT NULL,
  `total_assets` decimal(22,2) DEFAULT NULL,
  `total_debt` decimal(22,2) DEFAULT NULL,
  `eps` decimal(18,4) DEFAULT NULL,
  `roe` decimal(10,4) DEFAULT NULL,
  `roa` decimal(10,4) DEFAULT NULL,
  `roic` decimal(10,4) DEFAULT NULL,
  `source` varchar(50) DEFAULT NULL,
  `updated_at` datetime NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_stock_financials_period` (`stock_id`,`period_end`,`period_type`),
  KEY `idx_stock_financials_period` (`period_end`),
  CONSTRAINT `fk_stock_financials_stock` FOREIGN KEY (`stock_id`) REFERENCES `stocks` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `stock_prices` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `stock_id` bigint(20) NOT NULL,
  `trading_date` date NOT NULL,
  `open_price` decimal(18,4) DEFAULT NULL,
  `high_price` decimal(18,4) DEFAULT NULL,
  `low_price` decimal(18,4) DEFAULT NULL,
  `close_price` decimal(18,4) NOT NULL,
  `adjusted_close` decimal(18,4) DEFAULT NULL,
  `volume` bigint(20) NOT NULL DEFAULT 0,
  `value_traded` decimal(22,2) DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_stock_prices_stock_date` (`stock_id`,`trading_date`),
  KEY `idx_stock_prices_date` (`trading_date`),
  CONSTRAINT `fk_stock_prices_stock` FOREIGN KEY (`stock_id`) REFERENCES `stocks` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `stock_valuations` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `stock_id` bigint(20) NOT NULL,
  `valuation_date` date NOT NULL,
  `period_type` varchar(10) NOT NULL DEFAULT 'quarter',
  `fiscal_quarter` decimal(22,2) DEFAULT NULL,
  `fiscal_quarter_txt` varchar(100) DEFAULT NULL,
  `market_cap` decimal(22,2) DEFAULT NULL,
  `pe` decimal(12,4) DEFAULT NULL,
  `pb` decimal(12,4) DEFAULT NULL,
  `ps` decimal(12,4) DEFAULT NULL,
  `source` varchar(50) DEFAULT NULL,
  `updated_at` datetime NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_stock_valuations_date` (`stock_id`,`valuation_date`),
  KEY `idx_stock_valuations_date` (`valuation_date`),
  CONSTRAINT `fk_stock_valuations_stock` FOREIGN KEY (`stock_id`) REFERENCES `stocks` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `stocks` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `symbol` varchar(20) NOT NULL,
  `name` varchar(255) NOT NULL,
  `exchange` varchar(10) NOT NULL,
  `industry` varchar(150) DEFAULT NULL,
  `company_type` varchar(50) DEFAULT NULL,
  `status` varchar(20) NOT NULL DEFAULT 'active',
  `listed_date` date DEFAULT NULL,
  `website` varchar(255) DEFAULT NULL,
  `url_logo` text DEFAULT NULL,
  `description` text DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `updated_at` datetime NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  `reference_price` decimal(15,2) DEFAULT NULL,
  `current_price` decimal(15,2) DEFAULT NULL,
  `change_percent` decimal(10,4) DEFAULT NULL,
  `icb_code1` varchar(10) DEFAULT NULL,
  `icb_name1` varchar(150) DEFAULT NULL,
  `icb_code2` varchar(10) DEFAULT NULL,
  `icb_name2` varchar(150) DEFAULT NULL,
  `icb_code3` varchar(10) DEFAULT NULL,
  `icb_name3` varchar(150) DEFAULT NULL,
  `icb_code4` varchar(10) DEFAULT NULL,
  `icb_name4` varchar(150) DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_stocks_symbol` (`symbol`),
  KEY `idx_stocks_exchange` (`exchange`),
  KEY `idx_stocks_industry` (`industry`),
  KEY `idx_stocks_status` (`status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `sync_logs` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `task_name` varchar(100) NOT NULL,
  `symbol` varchar(20) DEFAULT NULL,
  `started_at` datetime NOT NULL DEFAULT current_timestamp(),
  `finished_at` datetime DEFAULT NULL,
  `status` varchar(20) NOT NULL DEFAULT 'running',
  `records_affected` int(11) NOT NULL DEFAULT 0,
  `error_message` text DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_sync_logs_task` (`task_name`),
  KEY `idx_sync_logs_status` (`status`),
  KEY `idx_sync_logs_started` (`started_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `user_audit_locks` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `user_id` bigint(20) NOT NULL,
  `reason` varchar(100) DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_user_audit_locks_user` (`user_id`),
  CONSTRAINT `fk_user_audit_locks_user` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `user_session_token_history` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `session_id` bigint(20) NOT NULL,
  `token_hash` varchar(128) NOT NULL,
  `replaced_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_session_history_hash` (`token_hash`),
  KEY `idx_session_history_session` (`session_id`),
  CONSTRAINT `fk_session_history_session` FOREIGN KEY (`session_id`) REFERENCES `user_sessions` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `user_sessions` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `user_id` bigint(20) NOT NULL,
  `refresh_token_hash` varchar(128) NOT NULL,
  `previous_token_hash` varchar(128) DEFAULT NULL,
  `token_family_id` varchar(64) NOT NULL,
  `device_name` varchar(255) DEFAULT NULL,
  `user_agent` varchar(255) DEFAULT NULL,
  `ip_address` varchar(64) DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `last_used_at` datetime DEFAULT NULL,
  `expires_at` datetime NOT NULL,
  `revoked_at` datetime DEFAULT NULL,
  `revoked_reason` varchar(64) DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_user_sessions_refresh_hash` (`refresh_token_hash`),
  KEY `idx_user_sessions_user` (`user_id`),
  KEY `idx_user_sessions_family` (`token_family_id`),
  KEY `idx_user_sessions_expires` (`expires_at`),
  CONSTRAINT `fk_user_sessions_user` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `users` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `username` varchar(50) NOT NULL,
  `email` varchar(255) NOT NULL,
  `password_hash` varchar(255) NOT NULL,
  `full_name` varchar(100) DEFAULT NULL,
  `role` varchar(20) NOT NULL DEFAULT 'user',
  `is_active` tinyint(1) NOT NULL DEFAULT 1,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `updated_at` datetime NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  `last_login_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_users_username` (`username`),
  UNIQUE KEY `uq_users_email` (`email`),
  KEY `idx_users_active` (`is_active`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `watchlist_price_alert_logs` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `user_id` bigint(20) NOT NULL,
  `stock_id` bigint(20) DEFAULT NULL,
  `symbol` varchar(20) DEFAULT NULL,
  `trading_date` date DEFAULT NULL,
  `reference_price` decimal(15,2) DEFAULT NULL,
  `current_price` decimal(15,2) DEFAULT NULL,
  `change_percent` decimal(10,4) DEFAULT NULL,
  `direction` varchar(10) DEFAULT NULL,
  `threshold_level` decimal(10,4) DEFAULT NULL,
  `notification_id` bigint(20) DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_alert_logs_user` (`user_id`),
  CONSTRAINT `fk_alert_logs_user` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `watchlists` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `user_id` bigint(20) NOT NULL,
  `stock_id` bigint(20) NOT NULL,
  `note` varchar(255) DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_watchlist_user_stock` (`user_id`,`stock_id`),
  KEY `idx_watchlists_stock_id` (`stock_id`),
  CONSTRAINT `fk_watchlist_stock` FOREIGN KEY (`stock_id`) REFERENCES `stocks` (`id`) ON DELETE CASCADE,
  CONSTRAINT `fk_watchlist_user` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ============================================================
-- Phase 02E: nâng cấp IDEMPOTENT cho database test đã tồn tại từ phase trước.
-- CREATE TABLE IF NOT EXISTS không thêm cột vào bảng đã có, nên cần ALTER IF
-- NOT EXISTS. Chỉ chạy trên DB test (guard loopback + prefix stockmate_test).
-- ============================================================
ALTER TABLE price_alerts ADD COLUMN IF NOT EXISTS direction VARCHAR(10) NOT NULL DEFAULT 'DOWN' AFTER target_price;
ALTER TABLE notifications ADD COLUMN IF NOT EXISTS push_attempts INT NOT NULL DEFAULT 0 AFTER push_sent_at;
ALTER TABLE notifications ADD COLUMN IF NOT EXISTS push_next_retry_at DATETIME NULL AFTER push_attempts;
ALTER TABLE notifications ADD COLUMN IF NOT EXISTS push_ticket_id VARCHAR(128) NULL AFTER push_next_retry_at;
ALTER TABLE notifications ADD COLUMN IF NOT EXISTS push_receipt_status VARCHAR(20) NULL AFTER push_ticket_id;
ALTER TABLE news_push_logs ADD COLUMN IF NOT EXISTS pushed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP;
ALTER TABLE news_push_logs ADD COLUMN IF NOT EXISTS status VARCHAR(20) NOT NULL DEFAULT 'pending';
ALTER TABLE news_push_logs ADD COLUMN IF NOT EXISTS attempts INT NOT NULL DEFAULT 0;
ALTER TABLE news_push_logs ADD COLUMN IF NOT EXISTS next_retry_at DATETIME NULL;
ALTER TABLE news_push_logs ADD COLUMN IF NOT EXISTS ticket_id VARCHAR(128) NULL;
ALTER TABLE news_push_logs ADD COLUMN IF NOT EXISTS receipt_status VARCHAR(20) NULL;
ALTER TABLE push_devices ADD COLUMN IF NOT EXISTS last_ticket_id VARCHAR(128) NULL AFTER is_active;
CREATE INDEX IF NOT EXISTS idx_notifications_push_retry ON notifications (push_status, push_next_retry_at);
CREATE INDEX IF NOT EXISTS idx_news_push_logs_retry ON news_push_logs (status, next_retry_at);
CREATE INDEX IF NOT EXISTS idx_push_devices_ticket ON push_devices (last_ticket_id);

-- ============================================================
-- ADMIN02/ADMIN03: bảng nhật ký quản trị (giống migration 0004 —
-- tương thích MariaDB 10.1.48: TEXT thay vì JSON, không CHECK).
-- ADMIN03 / TASK 00: audit BẮT BUỘC trong cùng transaction với thao tác
-- quản trị thay đổi dữ liệu ⇒ schema test cần bảng này để kiểm thử.
-- ============================================================
CREATE TABLE IF NOT EXISTS `admin_audit_logs` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `admin_user_id` bigint(20) DEFAULT NULL,
  `admin_username` varchar(50) DEFAULT NULL,
  `action` varchar(64) NOT NULL,
  `target_user_id` bigint(20) DEFAULT NULL,
  `target_username` varchar(50) DEFAULT NULL,
  `details` text DEFAULT NULL,
  `ip_address` varchar(64) DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_admin_audit_created` (`created_at`),
  KEY `idx_admin_audit_admin` (`admin_user_id`),
  KEY `idx_admin_audit_target` (`target_user_id`),
  KEY `idx_admin_audit_action` (`action`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ============================================================
-- ADMIN05A: bảng cho StockMateCollector + hàng đợi thông báo bền vững
-- (giống migration 0005_collector_service — MariaDB 10.1.48 compatible).
-- ============================================================
CREATE TABLE IF NOT EXISTS `collector_credentials` (
  `collector_id` varchar(64) NOT NULL,
  `name` varchar(128) NOT NULL,
  `is_active` tinyint(4) NOT NULL DEFAULT 1,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `revoked_at` datetime DEFAULT NULL,
  `last_seen_at` datetime DEFAULT NULL,
  `last_ip` varchar(64) DEFAULT NULL,
  `notes` varchar(255) DEFAULT NULL,
  PRIMARY KEY (`collector_id`),
  KEY `idx_collector_credentials_active` (`is_active`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `collector_request_nonces` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `collector_id` varchar(64) NOT NULL,
  `nonce` varchar(64) NOT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `expires_at` datetime NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_collector_request_nonces` (`collector_id`,`nonce`),
  KEY `idx_collector_nonces_expires` (`expires_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `collector_jobs` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `job_type` varchar(32) NOT NULL,
  `status` varchar(16) NOT NULL DEFAULT 'queued',
  `collector_id` varchar(64) DEFAULT NULL,
  `payload` text DEFAULT NULL,
  `lease_expires_at` datetime DEFAULT NULL,
  `attempts` int(11) NOT NULL DEFAULT 0,
  `max_attempts` int(11) NOT NULL DEFAULT 3,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `updated_at` datetime DEFAULT NULL,
  `started_at` datetime DEFAULT NULL,
  `finished_at` datetime DEFAULT NULL,
  `result` text DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_collector_jobs_status` (`status`,`job_type`),
  KEY `idx_collector_jobs_lease` (`status`,`lease_expires_at`),
  KEY `idx_collector_jobs_type_created` (`job_type`,`created_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `collector_sync_results` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `job_id` bigint(20) DEFAULT NULL,
  `collector_id` varchar(64) NOT NULL,
  `job_type` varchar(32) NOT NULL,
  `status` varchar(16) NOT NULL,
  `records_affected` int(11) NOT NULL DEFAULT 0,
  `failed` int(11) NOT NULL DEFAULT 0,
  `duration_ms` bigint(20) DEFAULT NULL,
  `message` varchar(500) DEFAULT NULL,
  `details` text DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_collector_results_collector` (`collector_id`,`created_at`),
  KEY `idx_collector_results_job` (`job_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `collector_heartbeats` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `collector_id` varchar(64) NOT NULL,
  `collected_at` datetime NOT NULL DEFAULT current_timestamp(),
  `queue_pending` int(11) NOT NULL DEFAULT 0,
  `queue_bytes` bigint(20) NOT NULL DEFAULT 0,
  `last_error` varchar(255) DEFAULT NULL,
  `version` varchar(32) DEFAULT NULL,
  `hostname` varchar(128) DEFAULT NULL,
  `uptime_seconds` bigint(20) DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_collector_heartbeats_collector` (`collector_id`,`collected_at`),
  KEY `idx_collector_heartbeats_time` (`collected_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `news_notify_queue` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `news_id` bigint(20) NOT NULL,
  `status` varchar(16) NOT NULL DEFAULT 'pending',
  `attempts` int(11) NOT NULL DEFAULT 0,
  `next_retry_at` datetime DEFAULT NULL,
  `last_error` varchar(255) DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_news_notify_queue_news` (`news_id`),
  KEY `idx_news_notify_queue_status` (`status`,`next_retry_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ============================================================
-- ADMIN05B: migration 0006_collector_sync_admin (additive)
--   - collector_jobs: lease_token / cancel / priority / tiến độ
--   - collector_heartbeats: tài nguyên thật (CPU/RAM/disk/load)
--   - stocks: price_source_at / price_fetched_at / price_updated_at
--   - collector_task_schedules: lịch từng tác vụ đồng bộ
-- ============================================================
ALTER TABLE collector_jobs ADD COLUMN IF NOT EXISTS lease_token VARCHAR(64) NULL AFTER collector_id;
ALTER TABLE collector_jobs ADD COLUMN IF NOT EXISTS cancel_requested SMALLINT NOT NULL DEFAULT 0 AFTER lease_token;
ALTER TABLE collector_jobs ADD COLUMN IF NOT EXISTS priority INT NOT NULL DEFAULT 100 AFTER cancel_requested;
ALTER TABLE collector_jobs ADD COLUMN IF NOT EXISTS progress_current INT NOT NULL DEFAULT 0 AFTER priority;
ALTER TABLE collector_jobs ADD COLUMN IF NOT EXISTS progress_total INT NOT NULL DEFAULT 0 AFTER progress_current;
ALTER TABLE collector_jobs ADD COLUMN IF NOT EXISTS progress_message VARCHAR(255) NULL AFTER progress_total;
ALTER TABLE collector_jobs ADD COLUMN IF NOT EXISTS progress_updated_at DATETIME NULL AFTER progress_message;
ALTER TABLE collector_heartbeats ADD COLUMN IF NOT EXISTS queue_dead INT NOT NULL DEFAULT 0 AFTER queue_bytes;
ALTER TABLE collector_heartbeats ADD COLUMN IF NOT EXISTS cpu_percent DECIMAL(6,2) NULL AFTER uptime_seconds;
ALTER TABLE collector_heartbeats ADD COLUMN IF NOT EXISTS memory_percent DECIMAL(6,2) NULL AFTER cpu_percent;
ALTER TABLE collector_heartbeats ADD COLUMN IF NOT EXISTS mem_used_bytes BIGINT NULL AFTER memory_percent;
ALTER TABLE collector_heartbeats ADD COLUMN IF NOT EXISTS mem_total_bytes BIGINT NULL AFTER mem_used_bytes;
ALTER TABLE collector_heartbeats ADD COLUMN IF NOT EXISTS disk_percent DECIMAL(6,2) NULL AFTER mem_total_bytes;
ALTER TABLE collector_heartbeats ADD COLUMN IF NOT EXISTS disk_free_bytes BIGINT NULL AFTER disk_percent;
ALTER TABLE collector_heartbeats ADD COLUMN IF NOT EXISTS disk_total_bytes BIGINT NULL AFTER disk_free_bytes;
ALTER TABLE collector_heartbeats ADD COLUMN IF NOT EXISTS load_avg_1m DECIMAL(8,2) NULL AFTER disk_total_bytes;
ALTER TABLE stocks ADD COLUMN IF NOT EXISTS price_source_at DATETIME NULL AFTER change_percent;
ALTER TABLE stocks ADD COLUMN IF NOT EXISTS price_fetched_at DATETIME NULL AFTER price_source_at;
ALTER TABLE stocks ADD COLUMN IF NOT EXISTS price_updated_at DATETIME NULL AFTER price_fetched_at;
CREATE INDEX IF NOT EXISTS idx_collector_jobs_priority ON collector_jobs (status, priority, id);
CREATE INDEX IF NOT EXISTS idx_collector_jobs_finished ON collector_jobs (status, finished_at);
CREATE INDEX IF NOT EXISTS idx_collector_results_created ON collector_sync_results (created_at);
CREATE INDEX IF NOT EXISTS idx_stocks_price_updated ON stocks (price_updated_at);
CREATE TABLE IF NOT EXISTS `collector_task_schedules` (
  `task_name` varchar(64) NOT NULL,
  `enabled` tinyint(4) NOT NULL DEFAULT 1,
  `interval_minutes` int(11) NOT NULL DEFAULT 60,
  `priority` int(11) NOT NULL DEFAULT 50,
  `window_start` varchar(5) DEFAULT NULL,
  `window_end` varchar(5) DEFAULT NULL,
  `business_days_only` tinyint(4) NOT NULL DEFAULT 0,
  `symbol_limit` int(11) DEFAULT NULL,
  `batch_size` int(11) DEFAULT NULL,
  `updated_at` datetime NOT NULL DEFAULT current_timestamp(),
  `updated_by` varchar(50) DEFAULT NULL,
  PRIMARY KEY (`task_name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ADMIN05B (Data Sync Management) — job engine, lịch, nguồn, worker, chất lượng.
CREATE TABLE IF NOT EXISTS `sync_jobs` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `job_type` varchar(40) NOT NULL,
  `source_code` varchar(40) NOT NULL,
  `status` varchar(20) NOT NULL DEFAULT 'PENDING',
  `scope_type` varchar(16) NOT NULL DEFAULT 'all',
  `scope_value` varchar(255) DEFAULT NULL,
  `params` longtext DEFAULT NULL,
  `active_dedupe_key` varchar(191) DEFAULT NULL,
  `priority` int(11) NOT NULL DEFAULT 100,
  `created_by` bigint(20) DEFAULT NULL,
  `created_by_username` varchar(50) DEFAULT NULL,
  `schedule_id` bigint(20) DEFAULT NULL,
  `parent_job_id` bigint(20) DEFAULT NULL,
  `total_items` int(11) NOT NULL DEFAULT 0,
  `processed_items` int(11) NOT NULL DEFAULT 0,
  `success_items` int(11) NOT NULL DEFAULT 0,
  `failed_items` int(11) NOT NULL DEFAULT 0,
  `skipped_items` int(11) NOT NULL DEFAULT 0,
  `records_updated` int(11) NOT NULL DEFAULT 0,
  `progress_percent` decimal(5,2) NOT NULL DEFAULT 0.00,
  `progress_message` varchar(255) DEFAULT NULL,
  `checkpoint` longtext DEFAULT NULL,
  `retry_count` int(11) NOT NULL DEFAULT 0,
  `max_retries` int(11) NOT NULL DEFAULT 2,
  `worker_id` varchar(64) DEFAULT NULL,
  `lease_token` varchar(64) DEFAULT NULL,
  `lease_expires_at` datetime DEFAULT NULL,
  `heartbeat_at` datetime DEFAULT NULL,
  `cancel_requested` tinyint(4) NOT NULL DEFAULT 0,
  `error_message` varchar(500) DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `started_at` datetime DEFAULT NULL,
  `finished_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_sync_jobs_active_dedupe` (`active_dedupe_key`),
  KEY `idx_sync_jobs_status_priority` (`status`, `priority`, `id`),
  KEY `idx_sync_jobs_type_created` (`job_type`, `created_at`),
  KEY `idx_sync_jobs_status_heartbeat` (`status`, `heartbeat_at`),
  KEY `idx_sync_jobs_schedule` (`schedule_id`, `id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `sync_job_items` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `job_id` bigint(20) NOT NULL,
  `item_key` varchar(64) NOT NULL,
  `symbol` varchar(20) DEFAULT NULL,
  `status` varchar(16) NOT NULL DEFAULT 'PENDING',
  `attempts` int(11) NOT NULL DEFAULT 0,
  `records_updated` int(11) NOT NULL DEFAULT 0,
  `source_code` varchar(40) DEFAULT NULL,
  `message` varchar(255) DEFAULT NULL,
  `error_detail` varchar(1000) DEFAULT NULL,
  `started_at` datetime DEFAULT NULL,
  `finished_at` datetime DEFAULT NULL,
  `last_heartbeat_at` datetime DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_sync_job_items_job_key` (`job_id`, `item_key`),
  KEY `idx_sync_job_items_job_status` (`job_id`, `status`),
  KEY `idx_sync_job_items_symbol` (`symbol`),
  CONSTRAINT `fk_sync_job_items_job` FOREIGN KEY (`job_id`) REFERENCES `sync_jobs` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `sync_job_logs` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `job_id` bigint(20) NOT NULL,
  `level` varchar(10) NOT NULL DEFAULT 'INFO',
  `message` varchar(500) NOT NULL,
  `detail` varchar(1000) DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_sync_job_logs_job` (`job_id`, `id`),
  KEY `idx_sync_job_logs_created` (`created_at`),
  CONSTRAINT `fk_sync_job_logs_job` FOREIGN KEY (`job_id`) REFERENCES `sync_jobs` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `sync_schedules` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `name` varchar(100) NOT NULL,
  `job_type` varchar(40) NOT NULL,
  `source_code` varchar(40) NOT NULL,
  `scope_type` varchar(16) NOT NULL DEFAULT 'all',
  `scope_value` varchar(255) DEFAULT NULL,
  `params` longtext DEFAULT NULL,
  `cron_expression` varchar(64) NOT NULL,
  `timezone` varchar(64) NOT NULL DEFAULT 'Asia/Ho_Chi_Minh',
  `enabled` tinyint(4) NOT NULL DEFAULT 1,
  `priority` int(11) NOT NULL DEFAULT 100,
  `last_run_at` datetime DEFAULT NULL,
  `last_job_id` bigint(20) DEFAULT NULL,
  `last_status` varchar(20) DEFAULT NULL,
  `last_error` varchar(255) DEFAULT NULL,
  `next_run_at` datetime DEFAULT NULL,
  `created_by` bigint(20) DEFAULT NULL,
  `created_by_username` varchar(50) DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_sync_schedules_due` (`enabled`, `next_run_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `data_sources` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `code` varchar(40) NOT NULL,
  `name` varchar(100) NOT NULL,
  `status` varchar(20) NOT NULL DEFAULT 'NOT_CONFIGURED',
  `enabled` tinyint(4) NOT NULL DEFAULT 0,
  `priority` int(11) NOT NULL DEFAULT 100,
  `rate_limit_per_minute` int(11) NOT NULL DEFAULT 60,
  `timeout_seconds` int(11) NOT NULL DEFAULT 15,
  `retry_count` int(11) NOT NULL DEFAULT 2,
  `delay_ms` int(11) NOT NULL DEFAULT 200,
  `credential_env` varchar(64) DEFAULT NULL,
  `notes` varchar(255) DEFAULT NULL,
  `last_checked_at` datetime DEFAULT NULL,
  `last_success_at` datetime DEFAULT NULL,
  `last_error_at` datetime DEFAULT NULL,
  `last_error` varchar(255) DEFAULT NULL,
  `last_test_status` varchar(20) DEFAULT NULL,
  `response_time_ms` int(11) DEFAULT NULL,
  `total_requests` bigint(20) NOT NULL DEFAULT 0,
  `failed_requests` bigint(20) NOT NULL DEFAULT 0,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_data_sources_code` (`code`),
  KEY `idx_data_sources_status` (`enabled`, `priority`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `data_source_capabilities` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `source_id` bigint(20) NOT NULL,
  `capability` varchar(40) NOT NULL,
  `supported` tinyint(4) NOT NULL DEFAULT 0,
  `status` varchar(20) NOT NULL DEFAULT 'NOT_IMPLEMENTED',
  `notes` varchar(255) DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_data_source_capabilities` (`source_id`, `capability`),
  KEY `idx_dsc_capability` (`capability`, `supported`),
  CONSTRAINT `fk_dsc_source` FOREIGN KEY (`source_id`) REFERENCES `data_sources` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `data_source_priorities` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `capability` varchar(40) NOT NULL,
  `source_id` bigint(20) NOT NULL,
  `priority` int(11) NOT NULL DEFAULT 100,
  `is_fallback` tinyint(4) NOT NULL DEFAULT 0,
  `enabled` tinyint(4) NOT NULL DEFAULT 1,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_data_source_priorities` (`capability`, `source_id`),
  KEY `idx_dsp_capability_priority` (`capability`, `priority`),
  CONSTRAINT `fk_dsp_source` FOREIGN KEY (`source_id`) REFERENCES `data_sources` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `sync_workers` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `worker_id` varchar(64) NOT NULL,
  `name` varchar(100) DEFAULT NULL,
  `version` varchar(32) DEFAULT NULL,
  `status` varchar(16) NOT NULL DEFAULT 'OFFLINE',
  `enabled` tinyint(4) NOT NULL DEFAULT 1,
  `hostname` varchar(128) DEFAULT NULL,
  `transport` varchar(16) NOT NULL DEFAULT 'db',
  `platform` varchar(32) DEFAULT NULL,
  `capabilities` longtext DEFAULT NULL,
  `max_concurrent_jobs` int(11) NOT NULL DEFAULT 1,
  `current_job_id` bigint(20) DEFAULT NULL,
  `last_heartbeat_at` datetime DEFAULT NULL,
  `started_at` datetime DEFAULT NULL,
  `last_error` varchar(255) DEFAULT NULL,
  `last_error_at` datetime DEFAULT NULL,
  `cpu_percent` decimal(6,2) DEFAULT NULL,
  `memory_percent` decimal(6,2) DEFAULT NULL,
  `mem_used_bytes` bigint(20) DEFAULT NULL,
  `mem_total_bytes` bigint(20) DEFAULT NULL,
  `disk_percent` decimal(6,2) DEFAULT NULL,
  `disk_free_bytes` bigint(20) DEFAULT NULL,
  `disk_total_bytes` bigint(20) DEFAULT NULL,
  `load_avg_1m` decimal(8,2) DEFAULT NULL,
  `outbox_pending` int(11) NOT NULL DEFAULT 0,
  `outbox_bytes` bigint(20) NOT NULL DEFAULT 0,
  `outbox_dead` int(11) NOT NULL DEFAULT 0,
  `total_jobs` int(11) NOT NULL DEFAULT 0,
  `success_jobs` int(11) NOT NULL DEFAULT 0,
  `failed_jobs` int(11) NOT NULL DEFAULT 0,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_sync_workers_worker_id` (`worker_id`),
  KEY `idx_sync_workers_status` (`status`, `last_heartbeat_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `data_quality_issues` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `check_code` varchar(40) NOT NULL,
  `severity` varchar(10) NOT NULL DEFAULT 'MEDIUM',
  `symbol` varchar(20) DEFAULT NULL,
  `source_code` varchar(40) DEFAULT NULL,
  `message` varchar(500) NOT NULL,
  `details` longtext DEFAULT NULL,
  `fingerprint` varchar(64) NOT NULL,
  `status` varchar(16) NOT NULL DEFAULT 'OPEN',
  `check_run_id` varchar(64) DEFAULT NULL,
  `detected_at` datetime NOT NULL DEFAULT current_timestamp(),
  `last_seen_at` datetime DEFAULT NULL,
  `resolved_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_data_quality_fingerprint` (`fingerprint`),
  KEY `idx_dq_issues_status_severity` (`status`, `severity`),
  KEY `idx_dq_issues_check` (`check_code`, `status`),
  KEY `idx_dq_issues_symbol` (`symbol`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `sync_control_locks` (
  `name` varchar(64) NOT NULL,
  `owner` varchar(128) NOT NULL,
  `acquired_at` datetime NOT NULL DEFAULT current_timestamp(),
  `expires_at` datetime NOT NULL,
  `notes` varchar(255) DEFAULT NULL,
  PRIMARY KEY (`name`),
  KEY `idx_sync_control_locks_expires` (`expires_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

SET FOREIGN_KEY_CHECKS=1;
