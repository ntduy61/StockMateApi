"""Endpoint thá»±c thi Stored Procedure â€” phiÃªn báº£n an toÃ n (Phase 02A).

Thay Ä‘á»•i so vá»›i báº£n cÅ©:
1. **Máº·c Ä‘á»‹nh Táº®T** â€” chá»‰ báº­t khi ``STORE_ENDPOINT_ENABLED=true`` (env). Khi táº¯t
   endpoint tráº£ 404 trÆ°á»›c cáº£ bÆ°á»›c xÃ¡c thá»±c (khÃ´ng tiáº¿t lá»™ sá»± tá»“n táº¡i).
2. **Chá»‰ admin** (``require_admin``) â€” khÃ´ng suy ra quyá»n tá»« dá»¯ liá»‡u client gá»­i lÃªn.
3. **Allowlist cá»‘ Ä‘á»‹nh** â€” ``STORE_REGISTRY`` + ``STORE_PROCEDURE_ALLOWLIST`` (env).
   Procedure ngoÃ i allowlist â†’ 404, khÃ´ng dÃ² ``information_schema`` theo tÃªn client gá»­i.
4. **Validate tham sá»‘ cháº·t** â€” Ä‘Ãºng táº­p key, Ä‘Ãºng kiá»ƒu scalar, Ä‘Ãºng regex.
5. **KhÃ´ng tráº£ lá»—i database ná»™i bá»™** â€” client chá»‰ nháº­n thÃ´ng bÃ¡o chung.
6. **Transaction theo tá»«ng procedure** â€” chá»‰ ``commit`` khi procedure Ä‘Æ°á»£c khai bÃ¡o
   lÃ  ghi dá»¯ liá»‡u (``read_only=False``).
7. **Háº¿t cáº£nh bÃ¡o Duplicate Operation ID** â€” tÃ¡ch GET vÃ  POST thÃ nh 2 hÃ m riÃªng.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.sanitize import GENERIC_SERVER_ERROR, log_exception
from app.core.security import require_admin
from app.db.database import get_db
from app.models.models import User

logger = logging.getLogger(__name__)

router = APIRouter()

#: Regex tÃªn procedure há»£p lá»‡ (dÃ¹ng Ä‘á»ƒ cháº¯c cháº¯n khÃ´ng cÃ³ kÃ½ tá»± láº¡ khi ghÃ©p SQL).
_STORE_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_]{1,64}$")

#: Allowlist **cá»‘ Ä‘á»‹nh** cÃ¡c stored procedure Ä‘Æ°á»£c phÃ©p gá»i.
#: - ``params``: map tÃªn tham sá»‘ â†’ regex validate giÃ¡ trá»‹.
#: - ``read_only``: True â‡’ khÃ´ng commit (chá»‰ Ä‘á»c dá»¯ liá»‡u).
STORE_REGISTRY: dict[str, dict[str, Any]] = {
    "sp_get_stock": {
        "params": {"symbol": r"^[A-Za-z0-9._\-]{1,20}$"},
        "read_only": True,
    },
    "sp_get_stock_count": {
        "params": {},
        "read_only": True,
    },
}


def serialize_value(value: Any):
    """Chuáº©n hÃ³a dá»¯ liá»‡u tráº£ vá» JSON."""
    if isinstance(value, (datetime, date)):
        return value.isoformat()

    if isinstance(value, Decimal):
        return float(value)

    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")

    return value


def get_allowed_procedures() -> dict[str, dict[str, Any]]:
    """Registry hiá»‡u lá»±c = registry trong code + tÃªn bá»• sung tá»« env.

    Procedure bá»• sung qua env chá»‰ Ä‘Æ°á»£c phÃ©p **khÃ´ng cÃ³ tham sá»‘** (an toÃ n máº·c Ä‘á»‹nh),
    vÃ  váº«n pháº£i gá»i bá»Ÿi admin.
    """
    allowed: dict[str, dict[str, Any]] = {
        name: dict(spec) for name, spec in STORE_REGISTRY.items()
    }

    for name in get_settings().store_procedure_allowlist:
        if not _STORE_NAME_PATTERN.fullmatch(name):
            logger.warning("Bá» qua STORE_PROCEDURE_ALLOWLIST khÃ´ng há»£p lá»‡")
            continue
        allowed.setdefault(name, {"params": {}, "read_only": True})

    return allowed


def _require_store_endpoint_enabled() -> None:
    """404 khi endpoint bá»‹ táº¯t (máº·c Ä‘á»‹nh) â€” cháº¡y trÆ°á»›c cáº£ bÆ°á»›c xÃ¡c thá»±c."""
    if not get_settings().STORE_ENDPOINT_ENABLED:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


def _coerce_parameter(value: Any, pattern: str, param_name: str) -> str:
    """Chuáº©n hoÃ¡ + validate má»™t giÃ¡ trá»‹ tham sá»‘."""
    if isinstance(value, bool):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Tham sá»‘ '{param_name}' khÃ´ng há»£p lá»‡",
        )
    if isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Tham sá»‘ '{param_name}' khÃ´ng há»£p lá»‡",
        )
    if not re.fullmatch(pattern, value):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Tham sá»‘ '{param_name}' khÃ´ng há»£p lá»‡",
        )
    return value


def _validate_parameters(
    procedure_spec: dict[str, Any],
    input_data: dict[str, Any],
) -> list[str]:
    """Tráº£ vá» danh sÃ¡ch giÃ¡ trá»‹ theo Ä‘Ãºng thá»© tá»± tham sá»‘ Ä‘Ã£ khai bÃ¡o."""
    declared: dict[str, str] = procedure_spec.get("params", {})

    if any(key not in declared for key in input_data):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tham sá»‘ khÃ´ng há»£p lá»‡",
        )

    missing = [key for key in declared if key not in input_data]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Thiáº¿u tham sá»‘: {', '.join(missing)}",
        )

    return [
        _coerce_parameter(input_data[name], pattern, name)
        for name, pattern in declared.items()
    ]


def _execute_procedure(
    store_name: str,
    procedure_spec: dict[str, Any],
    values: list[str],
    db: Session,
) -> dict[str, Any]:
    """Cháº¡y procedure báº±ng allowlist + transaction theo ``read_only``."""
    cursor = None

    try:
        connection = db.connection().connection
        cursor = connection.cursor()

        placeholders = ", ".join(["%s"] * len(values))
        # ``store_name`` Ä‘Ã£ náº±m trong allowlist + khá»›p regex â‡’ ghÃ©p tÃªn an toÃ n.
        cursor.execute(f"CALL `{store_name}`({placeholders})", values)

        data: dict[str, Any] = {}
        index = 1

        while True:
            if cursor.description:
                columns = [column[0] for column in cursor.description]
                rows = cursor.fetchall()
                data[f"result_{index}"] = [
                    {
                        column: serialize_value(value)
                        for column, value in zip(columns, row)
                    }
                    for row in rows
                ]
                index += 1

            if not cursor.nextset():
                break

        if procedure_spec.get("read_only", True):
            # Procedure chá»‰ Ä‘á»c: káº¿t thÃºc transaction, khÃ´ng commit ghi.
            db.rollback()
        else:
            db.commit()

        return {
            "success": True,
            "message": "ThÃ nh cÃ´ng",
            "data": data,
            "meta": {
                "store": store_name,
                "total_results": len(data),
            },
        }

    except HTTPException:
        db.rollback()
        raise

    except Exception as exc:
        db.rollback()
        log_exception(logger, f"Stored Procedure '{store_name}' thá»±c thi tháº¥t báº¡i", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_SERVER_ERROR,
        )

    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                logger.debug("KhÃ´ng Ä‘Ã³ng Ä‘Æ°á»£c cursor", exc_info=False)


def _run_store(
    store_name: str,
    input_data: dict[str, Any],
    db: Session,
    current_user: User,
) -> dict[str, Any]:
    """Pháº§n xá»­ lÃ½ chung cho GET/POST (sau khi Ä‘Ã£ qua gate enabled + admin)."""
    if not _STORE_NAME_PATTERN.fullmatch(store_name):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Not Found",
        )

    procedure_spec = get_allowed_procedures().get(store_name)
    if procedure_spec is None:
        # KhÃ´ng tiáº¿t lá»™ procedure cÃ³ tá»“n táº¡i trong database hay khÃ´ng.
        logger.warning(
            "Tá»« chá»‘i gá»i stored procedure ngoÃ i allowlist (user_id=%s)",
            current_user.id,
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Not Found",
        )

    values = _validate_parameters(procedure_spec, input_data)
    return _execute_procedure(store_name, procedure_spec, values, db)


@router.get("/api/v1/store/{store_name}")
def execute_store_get(
    store_name: str,
    request: Request,
    _enabled: None = Depends(_require_store_endpoint_enabled),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """Thá»±c thi procedure chá»‰ Ä‘á»c qua query string (chá»‰ admin)."""
    input_data = dict(request.query_params)
    return _run_store(store_name, input_data, db, current_user)


@router.post("/api/v1/store/{store_name}")
async def execute_store_post(
    store_name: str,
    request: Request,
    _enabled: None = Depends(_require_store_endpoint_enabled),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """Thá»±c thi procedure qua JSON body (chá»‰ admin)."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="JSON khÃ´ng há»£p lá»‡",
        )

    if not isinstance(body, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Dá»¯ liá»‡u pháº£i lÃ  JSON object",
        )

    return _run_store(store_name, body, db, current_user)
