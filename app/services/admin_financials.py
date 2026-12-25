"""Báo cáo tài chính — CHỈ ĐỌC (ADMIN03 / TASK 03).

Rà soát 4 bảng: ``stock_financials``, ``stock_valuations``,
``stock_financial_metrics`` và ``financial_metric_definitions``.

Nguyên tắc:

- **Chỉ đọc**: không tạo dữ liệu giả, không tự động sửa/chuẩn hoá dữ liệu tài
  chính, không xóa bản ghi.
- **Dữ liệu thật** theo mã cổ phiếu + kỳ (quý/năm); chỉ tiêu lấy từ
  ``stock_financials`` (doanh thu, lợi nhuận, EPS, ROE, ROA…), ``stock_valuations``
  (P/E, P/B, P/S, vốn hóa) và ``stock_financial_metrics`` (bộ chỉ tiêu CafeF,
  kèm định nghĩa + đơn vị từ ``financial_metric_definitions``).
- **Kiểm tra dữ liệu thiếu/bất thường**: thiếu EPS/doanh thu/lợi nhuận, P/E-P/B
  thiếu, chỉ tiêu không có trong danh mục định nghĩa, thiếu ``data_time``, trùng
  kỳ, thiếu năm giữa dải dữ liệu.
- Tương thích MariaDB 10.1.48: dùng LEFT JOIN + GROUP BY + derived table, không
  CTE/window function.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.models import Stock, StockFinancial, StockValuation
from app.services.admin_common import AdminActionError
from app.services.admin_dashboard import iso_date, iso_datetime, utcnow_naive

logger = logging.getLogger(__name__)

#: Giá trị ``period_type`` hợp lệ cho bộ lọc báo cáo.
PERIOD_TYPE_VALUES = ("all", "quarter", "year")
#: Số kỳ tối đa trả về cho 1 mã (báo cáo quý/năm trong nhiều năm vẫn đủ).
MAX_PERIOD_ROWS = 120
#: Năm hợp lệ nhỏ nhất / lớn nhất cho bộ lọc.
MIN_YEAR = 1990
MAX_YEAR = 2100


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _safe_scalar(db: Session, stmt: Any) -> Any:
    try:
        return db.execute(stmt).scalar()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được thống kê báo cáo tài chính")
        return None


def _safe_all(db: Session, stmt: Any) -> list[Any]:
    try:
        return list(db.execute(stmt).all())
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được dữ liệu báo cáo tài chính")
        return []


def _safe_one(db: Session, stmt: Any) -> Any:
    try:
        return db.execute(stmt).one()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được dữ liệu báo cáo tài chính")
        return None


def _metric_definitions(db: Session) -> list[dict[str, Any]]:
    """Danh mục chỉ tiêu (bảng có thể chưa tồn tại ở DB tối giản ⇒ rỗng)."""
    rows = _safe_all(
        db,
        text(
            "SELECT code, name, metric_number, unit, is_active, updated_at "
            "FROM financial_metric_definitions ORDER BY metric_number, code"
        ),
    )
    return [
        {
            "code": row[0],
            "name": row[1],
            "metric_number": int(row[2] or 0),
            "unit": row[3],
            "is_active": bool(row[4]),
            "updated_at": iso_datetime(row[5]),
        }
        for row in rows
    ]


def _get_stock_by_symbol_or_404(db: Session, symbol: str) -> Stock:
    code = (symbol or "").strip().upper()
    if not code:
        raise AdminActionError(404, "Không tìm thấy cổ phiếu.")
    stock = db.scalar(select(Stock).where(Stock.symbol == code))
    if stock is None:
        raise AdminActionError(404, "Không tìm thấy cổ phiếu.")
    return stock


def _validate_year(year: int | None) -> int | None:
    if year is None:
        return None
    if year < MIN_YEAR or year > MAX_YEAR:
        raise AdminActionError(422, f"Năm không hợp lệ (trong khoảng {MIN_YEAR}–{MAX_YEAR}).")
    return int(year)


def get_admin_financials_overview(db: Session) -> dict[str, Any]:
    """Tổng quan 4 bảng báo cáo tài chính + thời điểm cập nhật gần nhất."""
    financials_row = _safe_one(
        db,
        select(
            func.count(StockFinancial.id),
            func.count(func.distinct(StockFinancial.stock_id)),
            func.min(StockFinancial.period_end),
            func.max(StockFinancial.period_end),
            func.max(StockFinancial.updated_at),
        ),
    )
    valuations_row = _safe_one(
        db,
        select(
            func.count(StockValuation.id),
            func.count(func.distinct(StockValuation.stock_id)),
            func.min(StockValuation.valuation_date),
            func.max(StockValuation.valuation_date),
            func.max(StockValuation.updated_at),
        ),
    )
    metrics_row = _safe_one(
        db,
        text(
            "SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(fiscal_year), MAX(fiscal_year), "
            "MAX(data_time) FROM stock_financial_metrics"
        ),
    )
    definitions = _metric_definitions(db)

    stocks_total = _safe_scalar(db, select(func.count(Stock.id)))
    stocks_with_financials = _safe_scalar(
        db, text("SELECT COUNT(DISTINCT stock_id) FROM stock_financials")
    )
    stocks_without_financials = _safe_scalar(
        db,
        text(
            "SELECT COUNT(*) FROM stocks s WHERE NOT EXISTS "
            "(SELECT 1 FROM stock_financials f WHERE f.stock_id = s.id)"
        ),
    )
    stocks_without_metrics = _safe_scalar(
        db,
        text(
            "SELECT COUNT(*) FROM stocks s WHERE NOT EXISTS "
            "(SELECT 1 FROM stock_financial_metrics m WHERE m.symbol = s.symbol)"
        ),
    )

    financials_updated = financials_row[4] if financials_row else None
    valuations_updated = valuations_row[4] if valuations_row else None
    metrics_updated = metrics_row[4] if metrics_row else None
    updates = [
        value
        for value in (financials_updated, valuations_updated, metrics_updated)
        if isinstance(value, (datetime, date))
    ]
    latest_update = max(updates) if updates else None

    return {
        "generated_at": utcnow_naive().isoformat() + "Z",
        "stock_financials": {
            "records": int(financials_row[0] or 0) if financials_row else 0,
            "stocks": int(financials_row[1] or 0) if financials_row else 0,
            "first_period": iso_date(financials_row[2]) if financials_row else None,
            "latest_period": iso_date(financials_row[3]) if financials_row else None,
            "latest_update": iso_datetime(financials_updated),
        },
        "stock_valuations": {
            "records": int(valuations_row[0] or 0) if valuations_row else 0,
            "stocks": int(valuations_row[1] or 0) if valuations_row else 0,
            "first_date": iso_date(valuations_row[2]) if valuations_row else None,
            "latest_date": iso_date(valuations_row[3]) if valuations_row else None,
            "latest_update": iso_datetime(valuations_updated),
        },
        "stock_financial_metrics": {
            "records": int(metrics_row[0] or 0) if metrics_row else 0,
            "stocks": int(metrics_row[1] or 0) if metrics_row else 0,
            "first_year": (
                int(metrics_row[2]) if metrics_row and metrics_row[2] is not None else None
            ),
            "last_year": (
                int(metrics_row[3]) if metrics_row and metrics_row[3] is not None else None
            ),
            "latest_data_time": iso_datetime(metrics_updated),
        },
        "financial_metric_definitions": {
            "records": len(definitions),
            "active": sum(1 for item in definitions if item["is_active"]),
            "items": definitions,
        },
        "stocks": {
            "total": int(stocks_total) if stocks_total is not None else None,
            "with_financials": (
                int(stocks_with_financials) if stocks_with_financials is not None else None
            ),
            "without_financials": (
                int(stocks_without_financials)
                if stocks_without_financials is not None
                else None
            ),
            "without_metrics": (
                int(stocks_without_metrics) if stocks_without_metrics is not None else None
            ),
        },
        "latest_update": iso_datetime(latest_update),
        "read_only": True,
    }


def get_admin_financials_detail(
    db: Session,
    symbol: str,
    *,
    period_type: str = "all",
    year: int | None = None,
) -> dict[str, Any]:
    """Báo cáo tài chính của 1 mã theo kỳ (quý/năm) — CHỈ ĐỌC, không sửa dữ liệu."""
    stock = _get_stock_by_symbol_or_404(db, symbol)
    safe_period_type = period_type if period_type in PERIOD_TYPE_VALUES else "all"
    safe_year = _validate_year(year)

    definitions = _metric_definitions(db)
    definition_map = {item["code"]: item for item in definitions}

    # ---------------------------------------------------- stock_financials
    financial_conditions: list[Any] = [StockFinancial.stock_id == stock.id]
    if safe_period_type != "all":
        financial_conditions.append(
            func.lower(StockFinancial.period_type) == safe_period_type
        )
    if safe_year is not None:
        financial_conditions.extend(
            [
                StockFinancial.period_end >= date(safe_year, 1, 1),
                StockFinancial.period_end <= date(safe_year, 12, 31),
            ]
        )
    financial_total = int(
        db.scalar(select(func.count(StockFinancial.id)).where(*financial_conditions)) or 0
    )
    financial_rows = list(
        db.scalars(
            select(StockFinancial)
            .where(*financial_conditions)
            .order_by(StockFinancial.period_end.desc(), StockFinancial.id.desc())
            .limit(MAX_PERIOD_ROWS)
        ).all()
    )
    periods = [
        {
            "id": int(row.id),
            "period_end": iso_date(row.period_end),
            "period_type": row.period_type,
            "fiscal_quarter": row.fiscal_quarter_txt,
            "revenue": _to_float(row.revenue),
            "operating_profit": _to_float(row.operating_profit),
            "net_profit": _to_float(row.net_profit),
            "equity": _to_float(row.equity),
            "total_assets": _to_float(row.total_assets),
            "total_debt": _to_float(row.total_debt),
            "eps": _to_float(row.eps),
            "roe": _to_float(row.roe),
            "roa": _to_float(row.roa),
            "roic": _to_float(row.roic),
            "source": row.source,
            "updated_at": iso_datetime(row.updated_at),
        }
        for row in financial_rows
    ]

    # ---------------------------------------------------- stock_valuations
    valuation_conditions: list[Any] = [StockValuation.stock_id == stock.id]
    if safe_period_type != "all":
        valuation_conditions.append(
            func.lower(StockValuation.period_type) == safe_period_type
        )
    if safe_year is not None:
        valuation_conditions.extend(
            [
                StockValuation.valuation_date >= date(safe_year, 1, 1),
                StockValuation.valuation_date <= date(safe_year, 12, 31),
            ]
        )
    valuation_total = int(
        db.scalar(select(func.count(StockValuation.id)).where(*valuation_conditions)) or 0
    )
    valuation_rows = list(
        db.scalars(
            select(StockValuation)
            .where(*valuation_conditions)
            .order_by(StockValuation.valuation_date.desc(), StockValuation.id.desc())
            .limit(MAX_PERIOD_ROWS)
        ).all()
    )
    valuations = [
        {
            "id": int(row.id),
            "valuation_date": iso_date(row.valuation_date),
            "period_type": row.period_type,
            "fiscal_quarter": row.fiscal_quarter_txt,
            "market_cap": _to_float(row.market_cap),
            "pe": _to_float(row.pe),
            "pb": _to_float(row.pb),
            "ps": _to_float(row.ps),
            "source": row.source,
            "updated_at": iso_datetime(row.updated_at),
        }
        for row in valuation_rows
    ]

    # ---------------------------------------------- stock_financial_metrics
    metric_sql = (
        "SELECT m.fiscal_year, m.fiscal_quarter, m.period_type, m.data_time, "
        "m.metric_code, m.metric_value, m.source "
        "FROM stock_financial_metrics m "
        "WHERE m.symbol = :symbol "
    )
    metric_params: dict[str, Any] = {"symbol": stock.symbol}
    if safe_year is not None:
        metric_sql += "AND m.fiscal_year = :year "
        metric_params["year"] = safe_year
    metric_sql += "ORDER BY m.fiscal_year DESC, m.fiscal_quarter DESC, m.metric_code"
    metric_rows = _safe_all(db, text(metric_sql).bindparams(**metric_params))

    metric_periods: dict[tuple[int, int], dict[str, Any]] = {}
    metrics_missing_data_time = 0
    metrics_unknown_codes = 0
    metrics_rows_total = 0
    for row in metric_rows:
        metrics_rows_total += 1
        year_value = int(row[0]) if row[0] is not None else 0
        quarter_value = int(row[1]) if row[1] is not None else 0
        key = (year_value, quarter_value)
        bucket = metric_periods.get(key)
        if bucket is None:
            bucket = {
                "fiscal_year": year_value,
                "fiscal_quarter": quarter_value,
                "period_type": row[2],
                "data_time": iso_datetime(row[3]),
                "data_time_missing": row[3] is None,
                "source": row[6],
                "values": [],
            }
            metric_periods[key] = bucket
        if row[3] is None:
            metrics_missing_data_time += 1
        code = str(row[4])
        definition = definition_map.get(code)
        if definition is None:
            metrics_unknown_codes += 1
        bucket["values"].append(
            {
                "code": code,
                "name": definition["name"] if definition else None,
                "unit": definition["unit"] if definition else None,
                "metric_number": definition["metric_number"] if definition else None,
                "value": _to_float(row[5]),
            }
        )

    for bucket in metric_periods.values():
        bucket["values"].sort(
            key=lambda item: (
                item["metric_number"] if item["metric_number"] is not None else 9999,
                item["code"],
            )
        )

    metric_period_list = [
        metric_periods[key] for key in sorted(metric_periods, reverse=True)
    ]
    duplicate_groups = _safe_scalar(
        db,
        text(
            "SELECT COUNT(*) FROM ("
            "SELECT fiscal_year, fiscal_quarter, metric_code, source, COUNT(*) AS c "
            "FROM stock_financial_metrics WHERE symbol = :symbol "
            "GROUP BY fiscal_year, fiscal_quarter, metric_code, source "
            "HAVING COUNT(*) > 1) dup"
        ).bindparams(symbol=stock.symbol),
    )

    return {
        "stock": {
            "id": int(stock.id),
            "symbol": stock.symbol,
            "name": stock.name,
            "exchange": stock.exchange,
            "industry": stock.industry,
            "status": stock.status,
        },
        "filters": {
            "period_type": safe_period_type,
            "year": safe_year,
            "available_period_types": list(PERIOD_TYPE_VALUES),
        },
        "periods": periods,
        "periods_total": financial_total,
        "valuations": valuations,
        "valuations_total": valuation_total,
        "metric_periods": metric_period_list,
        "metric_periods_total": len(metric_period_list),
        "metric_rows_total": metrics_rows_total,
        "metric_definitions": definitions,
        "checks": _financial_checks(
            periods=periods,
            valuations=valuations,
            metric_periods=metric_period_list,
            metrics_rows_total=metrics_rows_total,
            metrics_missing_data_time=metrics_missing_data_time,
            metrics_unknown_codes=metrics_unknown_codes,
            metrics_duplicate_groups=duplicate_groups,
        ),
        "latest_update": _latest_update(periods, valuations, metric_period_list),
        "read_only": True,
    }


def _financial_checks(
    *,
    periods: list[dict[str, Any]],
    valuations: list[dict[str, Any]],
    metric_periods: list[dict[str, Any]],
    metrics_rows_total: int,
    metrics_missing_data_time: int,
    metrics_unknown_codes: int,
    metrics_duplicate_groups: Any,
) -> dict[str, Any]:
    """Đếm dữ liệu thiếu/bất thường (chỉ báo cáo — KHÔNG tự sửa dữ liệu)."""
    checks: dict[str, Any] = {
        "financials_missing_eps": sum(1 for item in periods if item["eps"] is None),
        "financials_missing_revenue": sum(
            1 for item in periods if item["revenue"] is None
        ),
        "financials_missing_net_profit": sum(
            1 for item in periods if item["net_profit"] is None
        ),
        "financials_missing_roe_roa": sum(
            1 for item in periods if item["roe"] is None or item["roa"] is None
        ),
        "financials_negative_revenue": sum(
            1 for item in periods if item["revenue"] is not None and item["revenue"] < 0
        ),
        "valuations_missing_pe": sum(1 for item in valuations if item["pe"] is None),
        "valuations_missing_pb": sum(1 for item in valuations if item["pb"] is None),
        "valuations_missing_market_cap": sum(
            1 for item in valuations if item["market_cap"] is None
        ),
        "metrics_rows": metrics_rows_total,
        "metrics_missing_data_time": metrics_missing_data_time,
        "metrics_periods_missing_data_time": sum(
            1 for item in metric_periods if item["data_time_missing"]
        ),
        "metrics_unknown_codes": metrics_unknown_codes,
        "metrics_duplicate_groups": (
            int(metrics_duplicate_groups)
            if metrics_duplicate_groups is not None
            else None
        ),
        "metrics_missing_years": _missing_years(metric_periods),
    }
    labels = {
        "financials_missing_eps": "Kỳ báo cáo thiếu EPS",
        "financials_missing_revenue": "Kỳ báo cáo thiếu doanh thu",
        "financials_missing_net_profit": "Kỳ báo cáo thiếu lợi nhuận ròng",
        "financials_missing_roe_roa": "Kỳ báo cáo thiếu ROE/ROA",
        "financials_negative_revenue": "Doanh thu âm bất thường",
        "valuations_missing_pe": "Định giá thiếu P/E",
        "valuations_missing_pb": "Định giá thiếu P/B",
        "valuations_missing_market_cap": "Định giá thiếu vốn hóa",
        "metrics_periods_missing_data_time": "Kỳ chỉ tiêu thiếu thời điểm dữ liệu (data_time)",
        "metrics_unknown_codes": "Mã chỉ tiêu không có trong danh mục định nghĩa",
        "metrics_duplicate_groups": "Nhóm chỉ tiêu bị trùng",
    }
    issues: list[dict[str, Any]] = []
    for key, label in labels.items():
        value = checks.get(key)
        if value:
            issues.append(
                {
                    "code": key,
                    "label": label,
                    "count": int(value),
                    "level": "danger" if key == "financials_negative_revenue" else "warning",
                }
            )
    return {**checks, "issues": issues}


def _missing_years(metric_periods: list[dict[str, Any]]) -> list[int]:
    """Năm bị thiếu giữa dải dữ liệu chỉ tiêu (ví dụ thiếu 2022 trong 2015–2025)."""
    years = sorted(
        {int(item["fiscal_year"]) for item in metric_periods if item["fiscal_year"]}
    )
    if len(years) < 2:
        return []
    present = set(years)
    return [year for year in range(years[0], years[-1] + 1) if year not in present]


def _latest_update(
    periods: list[dict[str, Any]],
    valuations: list[dict[str, Any]],
    metric_periods: list[dict[str, Any]],
) -> str | None:
    candidates = [item["updated_at"] for item in periods if item.get("updated_at")]
    candidates += [item["updated_at"] for item in valuations if item.get("updated_at")]
    candidates += [item["data_time"] for item in metric_periods if item.get("data_time")]
    return max(candidates) if candidates else None


__all__ = [
    "MAX_PERIOD_ROWS",
    "PERIOD_TYPE_VALUES",
    "get_admin_financials_detail",
    "get_admin_financials_overview",
]
