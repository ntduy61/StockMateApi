-- ============================================================
-- DRAFT — Index hiệu năng Phase 02D (KHÔNG tự chạy production)
-- Căn cứ EXPLAIN trên MariaDB test 13.0.2 với dữ liệu giả lập:
--   EVIDENCE/explain_stock_filter_before.txt
--   EVIDENCE/explain_stock_filter_after_index.txt
--   EVIDENCE/explain_news_list.txt
-- Trước khi áp production: chạy EXPLAIN trên dữ liệu THẬT, kiểm tra index trùng,
-- ước lượng thời gian ALTER (online DDL) và backup.
-- ============================================================

-- 1) Stock filter đọc theo source + metric_code + kỳ.
-- Trước: derived table dùng temporary + filesort.
-- Sau: covering index, LooseScan, không temporary/filesort.
-- Kiểm tra trùng trước khi tạo:
SELECT index_name, GROUP_CONCAT(column_name ORDER BY seq_in_index) AS cols
FROM information_schema.statistics
WHERE table_schema = DATABASE()
  AND table_name = 'stock_financial_metrics'
GROUP BY index_name;

-- MariaDB 10.1 hỗ trợ ALGORITHM=INPLACE, LOCK=NONE cho ADD INDEX (InnoDB).
ALTER TABLE stock_financial_metrics
    ADD INDEX idx_sfm_source_symbol_period
        (source, symbol, fiscal_year, fiscal_quarter),
    ALGORITHM=INPLACE, LOCK=NONE;

-- 2) News list theo category + published_at (nếu production chưa có).
-- EXPLAIN cho thấy idx_news_category_published được chọn, không filesort.
-- Bỏ qua nếu index đã tồn tại (kiểm tra information_schema.statistics trước).
-- ALTER TABLE news
--     ADD INDEX idx_news_category_published (category_id, published_at, id),
--     ALGORITHM=INPLACE, LOCK=NONE;

-- 3) Dedup push tin tức bắt buộc UNIQUE (user_id, news_id).
-- Phase 02C schema test chưa có; nếu production thiếu, INSERT IGNORE không dedup.
-- Cần kiểm tra dữ liệu trùng trước khi thêm unique:
SELECT user_id, news_id, COUNT(*) AS duplicates
FROM news_push_logs
GROUP BY user_id, news_id
HAVING COUNT(*) > 1
LIMIT 50;

-- Chỉ chạy sau khi đã xử lý dòng trùng (archive/delete có kiểm soát):
-- ALTER TABLE news_push_logs
--     ADD UNIQUE KEY uq_news_push_logs_user_news (user_id, news_id),
--     ALGORITHM=INPLACE, LOCK=NONE;

-- ROLLBACK:
-- ALTER TABLE stock_financial_metrics DROP INDEX idx_sfm_source_symbol_period;
