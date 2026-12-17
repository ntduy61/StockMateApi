"""Unit test bảo mật cho endpoint stored procedure (Task 04).

Yêu cầu tối thiểu theo Phase 02A:
- User không đủ quyền **không thể** thực thi stored procedure.
- Procedure ngoài allowlist bị từ chối.
- Tham số được validate.
- Lỗi database không bị trả ra client.

Không kết nối database thật: ``get_db`` được override bằng session giả.
"""

import pytest
from fastapi.testclient import TestClient

from app.api.v1.endpoints.store import STORE_REGISTRY
from app.core.sanitize import GENERIC_SERVER_ERROR
from app.core.security import get_current_user
from app.db.database import get_db
from app.main import app
from app.models.models import User

ENDPOINT = "/api/v1/store/{store}"


# ------------------------------------------------------------------ fakes
class FakeCursor:
    def __init__(self, rows=None, error=None):
        self._rows = rows if rows is not None else []
        self._error = error
        self.description = None
        self.executed = []
        self.closed = False

    def execute(self, sql, params=None):
        if self._error is not None:
            raise self._error
        self.executed.append((sql, params))
        self.description = [("symbol",), ("company_name",)]
        return 1

    def fetchall(self):
        return self._rows

    def nextset(self):
        return None

    def close(self):
        self.closed = True


class FakeRawConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor


class FakeSQLAlchemyConnection:
    def __init__(self, cursor):
        self.connection = FakeRawConnection(cursor)


class FakeSession:
    def __init__(self, cursor=None):
        self.cursor = cursor or FakeCursor()
        self.committed = False
        self.rollback_count = 0

    def connection(self):
        return FakeSQLAlchemyConnection(self.cursor)

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rollback_count += 1


def make_user(role: str = "user", user_id: int = 7) -> User:
    return User(
        id=user_id,
        username=f"{role}_{user_id}",
        email=f"{role}_{user_id}@example.test",
        password_hash="x",
        full_name=None,
        role=role,
        is_active=True,
    )


@pytest.fixture()
def client():
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def login_as(user: User) -> None:
    app.dependency_overrides[get_current_user] = lambda: user


def use_session(session: FakeSession) -> None:
    app.dependency_overrides[get_db] = lambda: session


# ------------------------------------------------------------------- tests
def test_registry_only_contains_read_only_procedures_by_default():
    assert STORE_REGISTRY, "STORE_REGISTRY không được rỗng"
    for spec in STORE_REGISTRY.values():
        assert spec.get("read_only") is True


def test_endpoint_disabled_by_default_returns_404_even_without_token(client, settings_env):
    settings_env(STORE_ENDPOINT_ENABLED="false")

    response = client.get(ENDPOINT.format(store="sp_get_stock"), params={"symbol": "ABC"})

    assert response.status_code == 404


def test_endpoint_disabled_also_blocks_post(client, settings_env):
    settings_env(STORE_ENDPOINT_ENABLED="false")

    response = client.post(ENDPOINT.format(store="sp_get_stock"), json={"symbol": "ABC"})

    assert response.status_code == 404


def test_endpoint_requires_authentication_when_enabled(client, settings_env):
    settings_env(STORE_ENDPOINT_ENABLED="true")

    response = client.get(ENDPOINT.format(store="sp_get_stock"), params={"symbol": "ABC"})

    assert response.status_code == 401


def test_normal_user_cannot_execute_procedure(client, settings_env):
    """Yêu cầu bắt buộc của Phase 02A: user thường bị 403."""
    settings_env(STORE_ENDPOINT_ENABLED="true")
    session = FakeSession()
    use_session(session)
    login_as(make_user(role="user"))

    response = client.get(ENDPOINT.format(store="sp_get_stock"), params={"symbol": "ABC"})

    assert response.status_code == 403
    assert session.cursor.executed == []
    assert session.committed is False


def test_normal_user_cannot_execute_via_post(client, settings_env):
    settings_env(STORE_ENDPOINT_ENABLED="true")
    session = FakeSession()
    use_session(session)
    login_as(make_user(role="user"))

    response = client.post(ENDPOINT.format(store="sp_get_stock_count"), json={})

    assert response.status_code == 403
    assert session.cursor.executed == []


def test_admin_cannot_call_procedure_outside_allowlist(client, settings_env):
    settings_env(STORE_ENDPOINT_ENABLED="true")
    session = FakeSession()
    use_session(session)
    login_as(make_user(role="admin"))

    response = client.get(ENDPOINT.format(store="sp_drop_everything"))

    assert response.status_code == 404
    assert session.cursor.executed == []


def test_invalid_store_name_rejected(client, settings_env):
    settings_env(STORE_ENDPOINT_ENABLED="true")
    session = FakeSession()
    use_session(session)
    login_as(make_user(role="admin"))

    response = client.get(ENDPOINT.format(store="sp-get-stock"))

    assert response.status_code == 404
    assert session.cursor.executed == []


def test_missing_parameter_rejected(client, settings_env):
    settings_env(STORE_ENDPOINT_ENABLED="true")
    session = FakeSession()
    use_session(session)
    login_as(make_user(role="admin"))

    response = client.get(ENDPOINT.format(store="sp_get_stock"))

    assert response.status_code == 400
    assert session.cursor.executed == []


def test_extra_parameter_rejected(client, settings_env):
    settings_env(STORE_ENDPOINT_ENABLED="true")
    session = FakeSession()
    use_session(session)
    login_as(make_user(role="admin"))

    response = client.get(
        ENDPOINT.format(store="sp_get_stock"),
        params={"symbol": "ABC", "extra": "1"},
    )

    assert response.status_code == 400
    assert session.cursor.executed == []


@pytest.mark.parametrize("bad_symbol", ["AB'C", "ABC;DROP", "A" * 40, "AB C"])
def test_invalid_parameter_value_rejected(client, settings_env, bad_symbol):
    settings_env(STORE_ENDPOINT_ENABLED="true")
    session = FakeSession()
    use_session(session)
    login_as(make_user(role="admin"))

    response = client.get(
        ENDPOINT.format(store="sp_get_stock"),
        params={"symbol": bad_symbol},
    )

    assert response.status_code == 400
    assert session.cursor.executed == []


def test_admin_valid_call_executes_and_does_not_commit_for_read_only(client, settings_env):
    settings_env(STORE_ENDPOINT_ENABLED="true")
    cursor = FakeCursor(rows=[("ABC", "Cong ty ABC")])
    session = FakeSession(cursor)
    use_session(session)
    login_as(make_user(role="admin"))

    response = client.get(
        ENDPOINT.format(store="sp_get_stock"),
        params={"symbol": "abc"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["meta"]["store"] == "sp_get_stock"
    assert payload["data"]["result_1"][0]["symbol"] == "ABC"

    assert session.committed is False          # read_only ⇒ không commit
    assert session.rollback_count >= 1
    assert cursor.closed is True

    sql, params = cursor.executed[0]
    assert sql == "CALL `sp_get_stock`(%s)"
    assert params == ["abc"]


def test_database_error_is_not_leaked_to_client(client, settings_env):
    settings_env(STORE_ENDPOINT_ENABLED="true")
    cursor = FakeCursor(error=RuntimeError("SQL syntax error near 'SELECT * FROM users'"))
    session = FakeSession(cursor)
    use_session(session)
    login_as(make_user(role="admin"))

    response = client.get(
        ENDPOINT.format(store="sp_get_stock"),
        params={"symbol": "ABC"},
    )

    assert response.status_code == 500
    detail = response.json()["detail"]
    assert detail == GENERIC_SERVER_ERROR
    assert "SQL" not in detail
    assert "SELECT" not in detail
    assert session.rollback_count >= 1
