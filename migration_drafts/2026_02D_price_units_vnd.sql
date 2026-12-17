-- ============================================================
-- DRAFT — Chuẩn hoá `stock_prices` từ nghìn VNĐ sang VNĐ
-- Phase 02D / Task 07. KHÔNG chạy tự động, KHÔNG áp production trong phase này.
-- Chỉ chạy sau khi chủ dự án duyệt + backup + staging đúng phiên bản MariaDB.
-- ============================================================
-- Bối cảnh: `stock_prices.open/high/low/close/adjusted_close` đang lưu
-- NGHÌN VNĐ (nguồn CafeF). `stocks.current_price` đã là VNĐ.
-- Mục tiêu: toàn bộ giá lịch sử về VNĐ, không đổi `stocks`,
-- không đổi `investment_transactions` (đã VNĐ).
--
-- AN TOÀN:
-- 1. Chạy PREFLIGHT, lưu kết quả.
-- 2. Backup bảng (bảng backup riêng, không xoá dữ liệu gốc).
-- 3. Kiểm tra overflow DECIMAL(18,4): max*1000 phải < 10^14.
-- 4. Chạy UPDATE theo lô (script Python đề xuất) hoặc transaction dưới đây
--    trên staging trước.
-- 5. POST-CHECK + đối chiếu mẫu; chỉ commit khi đạt.
-- 6. Rollback bằng bảng backup nếu sai.

-- ------------------------------------------------------------
-- 0) Trạng thái migration (idempotency)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS data_migration_state (
    migration_key VARCHAR(100) NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'pending',
    started_at DATETIME NULL,
    finished_at DATETIME NULL,
    note VARCHAR(500) NULL,
    PRIMARY KEY (migration_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Nếu đã 'done' ⇒ DỪNG, không chạy lại.
SELECT migration_key, status, finished_at
FROM data_migration_state
WHERE migration_key = '2026_02D_price_units_vnd';

-- ------------------------------------------------------------
-- 1) PREFLIGHT (chỉ đọc)
-- ------------------------------------------------------------
SELECT
    COUNT(*) AS total_rows,
    SUM(close_price IS NULL) AS null_close,
    SUM(close_price < 0) AS negative_close,
    MIN(close_price) AS min_close,
    MAX(close_price) AS max_close,
    MAX(close_price) * 1000 AS max_after_conversion
FROM stock_prices;

-- Phải trả 0 dòng: nếu có giá trị vượt DECIMAL(18,4) sau *1000.
SELECT id, close_price, close_price * 1000 AS after_conversion
FROM stock_prices
WHERE close_price * 1000 >= 100000000000000
LIMIT 20;

-- Mẫu đối chiếu (không chứa dữ liệu người dùng).
SELECT id, stock_id, trading_date, open_price, high_price, low_price,
       close_price, adjusted_close
FROM stock_prices
ORDER BY id
LIMIT 10;

-- ------------------------------------------------------------
-- 2) BACKUP (bảng riêng; KHÔNG xoá bảng gốc)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS stock_prices_bak_phase02d (
    id BIGINT NOT NULL,
    open_price DECIMAL(18,4) NULL,
    high_price DECIMAL(18,4) NULL,
    low_price DECIMAL(18,4) NULL,
    close_price DECIMAL(18,4) NOT NULL,
    adjusted_close DECIMAL(18,4) NULL,
    backed_up_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

INSERT INTO stock_prices_bak_phase02d
    (id, open_price, high_price, low_price, close_price, adjusted_close)
SELECT id, open_price, high_price, low_price, close_price, adjusted_close
FROM stock_prices
ON DUPLICATE KEY UPDATE
    open_price = VALUES(open_price),
    high_price = VALUES(high_price),
    low_price = VALUES(low_price),
    close_price = VALUES(close_price),
    adjusted_close = VALUES(adjusted_close);

-- Đối chiếu số dòng backup = bảng gốc trước khi UPDATE.
SELECT
    (SELECT COUNT(*) FROM stock_prices) AS source_rows,
    (SELECT COUNT(*) FROM stock_prices_bak_phase02d) AS backup_rows;

-- ------------------------------------------------------------
-- 3) UPDATE (CHỈ CHẠY SAU KHI DUYỆT; staging trước)
-- ------------------------------------------------------------
START TRANSACTION;

UPDATE data_migration_state
SET status = 'running', started_at = NOW()
WHERE migration_key = '2026_02D_price_units_vnd';

-- Idempotency: chỉ chuyển các dòng chưa có dấu hiệu đã chuyển.
-- (Giá nghìn VNĐ thực tế < 1000; sau chuyển >= 1000. Không dùng ngưỡng này
--  để suy đoán đơn vị trong code — chỉ dùng cho migration đã được duyệt.)
UPDATE stock_prices
SET open_price = open_price * 1000,
    high_price = high_price * 1000,
    low_price = low_price * 1000,
    close_price = close_price * 1000,
    adjusted_close = adjusted_close * 1000
WHERE close_price > 0
  AND close_price < 1000
  AND id IN (SELECT id FROM stock_prices_bak_phase02d);

-- POST-CHECK trước commit:
SELECT COUNT(*) AS remaining_unconverted
FROM stock_prices
WHERE close_price > 0 AND close_price < 1000;

UPDATE data_migration_state
SET status = 'done', finished_at = NOW()
WHERE migration_key = '2026_02D_price_units_vnd';

-- CHỈ COMMIT KHI remaining_unconverted = 0 và mẫu đối chiếu đúng.
-- COMMIT;
-- Nếu có bất kỳ sai lệch: ROLLBACK;
ROLLBACK;

-- ------------------------------------------------------------
-- 4) ROLLBACK (khôi phục từ backup, không xoá dòng mới)
-- ------------------------------------------------------------
-- START TRANSACTION;
-- UPDATE stock_prices p
-- JOIN stock_prices_bak_phase02d b ON b.id = p.id
-- SET p.open_price = b.open_price,
--     p.high_price = b.high_price,
--     p.low_price = b.low_price,
--     p.close_price = b.close_price,
--     p.adjusted_close = b.adjusted_close;
-- UPDATE data_migration_state
-- SET status = 'rolled_back', finished_at = NOW()
-- WHERE migration_key = '2026_02D_price_units_vnd';
-- COMMIT;

-- ------------------------------------------------------------
-- 5) Sau khi ổn định (>= 1 tuần): mới cân nhắc xoá backup
-- ------------------------------------------------------------
-- DROP TABLE stock_prices_bak_phase02d;
