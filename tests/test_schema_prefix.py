"""Chống tái xuất hiện hardcode schema `stockmate.` (Phase 02D / Task 02)."""

from __future__ import annotations

import re
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
SQL_PREFIX = re.compile(
    r"\b(?:FROM|JOIN|UPDATE|INTO|TABLE)\s+stockmate\.",
    re.IGNORECASE,
)


def test_no_hardcoded_schema_prefix_in_sql():
    offenders = []
    for path in APP_DIR.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for match in SQL_PREFIX.finditer(text):
            offenders.append(f"{path}: {match.group(0)}")
    assert offenders == []


def test_logger_names_are_not_sql_prefix():
    """`stockmate.errors`/`stockmate.sync` là tên logger — được phép giữ."""
    errors = (APP_DIR / "core" / "errors.py").read_text(encoding="utf-8")
    assert 'getLogger("stockmate.errors")' in errors
