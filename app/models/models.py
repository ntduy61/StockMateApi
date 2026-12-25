
from sqlalchemy import (
    BigInteger, String, Text, Date, DateTime, Numeric,
    Integer, Boolean, ForeignKey, UniqueConstraint,
    Index, text, Column, func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.dialects.mysql import BIGINT
from app.db.database import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=True
    )
    username: Mapped[str] = mapped_column(String(50), unique=True)
    email: Mapped[str] = mapped_column(String(255), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    full_name: Mapped[str | None] = mapped_column(String(100))
    role: Mapped[str] = mapped_column(
        String(20), default="user", server_default="user"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("1")
    )
    created_at: Mapped[object] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP")
    )
    updated_at: Mapped[object] = mapped_column(
        DateTime,
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=text("CURRENT_TIMESTAMP"),
    )
    last_login_at: Mapped[object | None] = mapped_column(DateTime)


class Stock(Base):
    __tablename__ = "stocks"

    id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=True
    )
    symbol: Mapped[str] = mapped_column(String(20), unique=True)
    name: Mapped[str] = mapped_column(String(255))
    exchange: Mapped[str] = mapped_column(String(10))
    industry: Mapped[str | None] = mapped_column(String(150))
    company_type: Mapped[str | None] = mapped_column(String(50))
    reference_price = Column(Numeric(15, 2), nullable=True)
    current_price = Column(Numeric(15, 2), nullable=True)
    change_percent = Column(Numeric(10, 4), nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), default="active", server_default="active"
    )
    listed_date: Mapped[object | None] = mapped_column(Date)
    website: Mapped[str | None] = mapped_column(String(255))
    url_logo: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    icb_code1: Mapped[str | None] = mapped_column(String(10))
    icb_name1: Mapped[str | None] = mapped_column(String(150))
    icb_code2: Mapped[str | None] = mapped_column(String(10))
    icb_name2: Mapped[str | None] = mapped_column(String(150))
    icb_code3: Mapped[str | None] = mapped_column(String(10))
    icb_name3: Mapped[str | None] = mapped_column(String(150))
    icb_code4: Mapped[str | None] = mapped_column(String(10))
    icb_name4: Mapped[str | None] = mapped_column(String(150))
    created_at: Mapped[object] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP")
    )
    updated_at: Mapped[object] = mapped_column(
        DateTime,
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=text("CURRENT_TIMESTAMP"),
    )


class StockPrice(Base):
    __tablename__ = "stock_prices"
    __table_args__ = (
        UniqueConstraint(
            "stock_id", "trading_date",
            name="uq_stock_prices_stock_date"
        ),
        Index("idx_stock_prices_date", "trading_date"),
    )

    id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=True
    )
    stock_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("stocks.id", ondelete="CASCADE")
    )
    trading_date: Mapped[object] = mapped_column(Date)
    open_price: Mapped[object | None] = mapped_column(Numeric(18, 4))
    high_price: Mapped[object | None] = mapped_column(Numeric(18, 4))
    low_price: Mapped[object | None] = mapped_column(Numeric(18, 4))
    close_price: Mapped[object] = mapped_column(Numeric(18, 4))
    adjusted_close: Mapped[object | None] = mapped_column(Numeric(18, 4))
    volume: Mapped[int] = mapped_column(
        BIGINT(unsigned=True), default=0, server_default="0"
    )
    value_traded: Mapped[object | None] = mapped_column(Numeric(22, 2))
    created_at: Mapped[object] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP")
    )


class StockFinancial(Base):
    __tablename__ = "stock_financials"
    __table_args__ = (
        UniqueConstraint(
            "stock_id", "period_end", "period_type",
            name="uq_stock_financials_period"
        ),
    )

    id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=True
    )
    stock_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("stocks.id", ondelete="CASCADE")
    )
    period_end: Mapped[object] = mapped_column(Date)
    period_type: Mapped[str] = mapped_column(String(10))
    fiscal_quarter: Mapped[object | None] = mapped_column(Numeric(22, 2))
    fiscal_quarter_txt: Mapped[str] = mapped_column(String(100))
    revenue: Mapped[object | None] = mapped_column(Numeric(22, 2))
    operating_profit: Mapped[object | None] = mapped_column(Numeric(22, 2))
    net_profit: Mapped[object | None] = mapped_column(Numeric(22, 2))
    equity: Mapped[object | None] = mapped_column(Numeric(22, 2))
    total_assets: Mapped[object | None] = mapped_column(Numeric(22, 2))
    total_debt: Mapped[object | None] = mapped_column(Numeric(22, 2))
    eps: Mapped[object | None] = mapped_column(Numeric(18, 4))
    roe: Mapped[object | None] = mapped_column(Numeric(10, 4))
    roa: Mapped[object | None] = mapped_column(Numeric(10, 4))
    roic: Mapped[object | None] = mapped_column(Numeric(10, 4))
    source: Mapped[str | None] = mapped_column(String(50))
    updated_at: Mapped[object] = mapped_column(
        DateTime,
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=text("CURRENT_TIMESTAMP"),
    )


class StockValuation(Base):
    __tablename__ = "stock_valuations"
    __table_args__ = (
        UniqueConstraint(
            "stock_id", "valuation_date",
            name="uq_stock_valuations_date"
        ),
    )

    id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=True
    )
    stock_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("stocks.id", ondelete="CASCADE")
    )
    valuation_date: Mapped[object] = mapped_column(Date)
    period_type: Mapped[str] = mapped_column(String(10))
    fiscal_quarter: Mapped[object | None] = mapped_column(Numeric(22, 2))
    fiscal_quarter_txt: Mapped[str] = mapped_column(String(100))
    market_cap: Mapped[object | None] = mapped_column(Numeric(22, 2))
    pe: Mapped[object | None] = mapped_column(Numeric(12, 4))
    pb: Mapped[object | None] = mapped_column(Numeric(12, 4))
    ps: Mapped[object | None] = mapped_column(Numeric(12, 4))
    source: Mapped[str | None] = mapped_column(String(50))
    updated_at: Mapped[object] = mapped_column(
        DateTime,
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=text("CURRENT_TIMESTAMP"),
    )


class SyncLog(Base):
    __tablename__ = "sync_logs"

    id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=True
    )
    task_name: Mapped[str] = mapped_column(String(100))
    symbol: Mapped[str | None] = mapped_column(String(20))
    started_at: Mapped[object] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP")
    )
    finished_at: Mapped[object | None] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(
        String(20), default="running", server_default="running"
    )
    records_affected: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0"
    )
    error_message: Mapped[str | None] = mapped_column(Text)

class Watchlist(Base):
    __tablename__ = "watchlists"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    stock_id = Column(
        Integer,
        ForeignKey("stocks.id", ondelete="CASCADE"),
        nullable=False,
    )
    note = Column(String(255), nullable=True)
    created_at = Column(
        DateTime,
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "stock_id",
            name="uq_watchlist_user_stock",
        ),
    )

    user = relationship("User")
    stock = relationship("Stock")


class UserSession(Base):
    """Phiên đăng nhập bền vững để refresh-token rotation & thu hồi (Phase 02B).

    - Refresh token **không** lưu plaintext: chỉ lưu SHA-256.
    - ``token_family_id`` nhóm các refresh token sau nhiều lần rotate, dùng để
      phát hiện tấn công tái sử dụng (reuse) và thu hồi cả họ token.
    - ``previous_token_hash`` giữ hash của refresh token ngay trước đó để phát hiện
      reuse (token cũ được trình lại).
    """

    __tablename__ = "user_sessions"
    __table_args__ = (
        Index("idx_user_sessions_user", "user_id"),
        Index("idx_user_sessions_family", "token_family_id"),
        Index("idx_user_sessions_expires", "expires_at"),
    )

    id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=True
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    refresh_token_hash: Mapped[str] = mapped_column(
        String(128), unique=True, nullable=False
    )
    previous_token_hash: Mapped[str | None] = mapped_column(String(128))
    token_family_id: Mapped[str] = mapped_column(String(64), nullable=False)
    device_name: Mapped[str | None] = mapped_column(String(255))
    user_agent: Mapped[str | None] = mapped_column(String(255))
    ip_address: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[object] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP")
    )
    last_used_at: Mapped[object | None] = mapped_column(DateTime)
    expires_at: Mapped[object] = mapped_column(DateTime, nullable=False)
    revoked_at: Mapped[object | None] = mapped_column(DateTime)
    revoked_reason: Mapped[str | None] = mapped_column(String(64))

    user = relationship("User")


class UserSessionTokenHistory(Base):
    """Lịch sử hash refresh token đã rotate (Phase 02C).

    Phase 02B chỉ so sánh ``previous_token_hash`` ⇒ chỉ phát hiện reuse 1 vòng.
    Bảng này lưu tối đa ``REFRESH_TOKEN_HISTORY_MAX`` hash gần nhất mỗi phiên để
    phát hiện replay token cũ hơn (A → B → C rồi dùng lại A).

    - Chỉ lưu **SHA-256**, không lưu plaintext.
    - Dọn định kỳ theo ``REFRESH_TOKEN_HISTORY_RETENTION_DAYS``.
    """

    __tablename__ = "user_session_token_history"
    __table_args__ = (
        Index("idx_session_history_session", "session_id"),
    )

    id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=True
    )
    session_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("user_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    token_hash: Mapped[str] = mapped_column(
        String(128), unique=True, nullable=False
    )
    replaced_at: Mapped[object] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP")
    )

    session = relationship("UserSession")


class AdminAuditLog(Base):
    """Nhật ký hoạt động quản trị (ADMIN02).

    - Ghi các thao tác nhạy cảm: khóa/mở khóa tài khoản, sửa thông tin cơ bản,
      thu hồi phiên đăng nhập.
    - **Không bao giờ** lưu mật khẩu, token, secret hay hash token: ``details``
      là JSON đã được lọc ở ``app.services.admin_audit``.
    - Không đặt FK tới ``users`` để nhật ký còn nguyên khi tài khoản bị xoá theo
      yêu cầu người dùng; lưu kèm ``admin_username`` / ``target_username`` dạng
      snapshot.
    - Tương thích MariaDB 10.1.48: ``details`` dùng ``TEXT`` (không dùng kiểu
      ``JSON`` vì 10.1 chưa có kiểu JSON thực sự).
    """

    __tablename__ = "admin_audit_logs"
    __table_args__ = (
        Index("idx_admin_audit_created", "created_at"),
        Index("idx_admin_audit_admin", "admin_user_id"),
        Index("idx_admin_audit_target", "target_user_id"),
        Index("idx_admin_audit_action", "action"),
    )

    id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=True
    )
    admin_user_id: Mapped[int | None] = mapped_column(BigInteger)
    admin_username: Mapped[str | None] = mapped_column(String(50))
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    target_user_id: Mapped[int | None] = mapped_column(BigInteger)
    target_username: Mapped[str | None] = mapped_column(String(50))
    details: Mapped[str | None] = mapped_column(Text)
    ip_address: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[object] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP")
    )



