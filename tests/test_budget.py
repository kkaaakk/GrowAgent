"""PostgreSQL contracts for atomic model and tool call admission."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from por import budget, db

pytestmark = pytest.mark.skipif(
    not os.environ.get("POR_TEST_DATABASE_URL"),
    reason="requires a PostgreSQL test server",
)


@pytest.fixture
def store(monkeypatch):
    source = make_url(os.environ["POR_TEST_DATABASE_URL"])
    name = f"por_budget_test_{uuid4().hex[:12]}"
    admin = create_engine(source, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    monkeypatch.setenv(
        "POR_DATABASE_URL",
        source.set(database=name).render_as_string(hide_password=False),
    )
    with db.engine().begin() as session:
        db.prepare_app_schema(session)
        budget.prepare(session)
    try:
        yield
    finally:
        db.engine().dispose()
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


def receipts(table, run_id):
    with db.engine().connect() as session:
        return (
            session.execute(
                text(
                    f"SELECT * FROM por_app.{table} "
                    "WHERE run_id = :run ORDER BY started_at, id"
                ),
                {"run": run_id},
            )
            .mappings()
            .all()
        )


def test_model_admission_counts_settles_and_summarizes_usage(store):
    run_id = str(uuid4())
    first = budget.admit_model(run_id, "primary", 2, None, str(uuid4()))
    budget.settle_model(
        run_id,
        first,
        "returned",
        {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    )
    budget.settle_model(run_id, first, "returned", {"total_tokens": 999})
    budget.admit_model(run_id, "secondary", 2, None)
    with pytest.raises(budget.CallLimitReached, match="model_calls"):
        budget.admit_model(run_id, "primary", 2, None)

    rows = receipts("model_calls", run_id)
    assert [row["component"] for row in rows] == ["primary", "secondary"]
    assert rows[0]["usage"]["total_tokens"] == 15
    assert rows[1]["status"] == "admitted"

    summary = budget.usage(run_id)
    assert summary["model_calls"] == 2 and summary["models_in_flight"] == 1
    assert summary["tool_calls"] == 0 and summary["total_tokens"] == 15
    assert [row["component"] for row in summary["receipts"]] == [
        "primary",
        "secondary",
    ]

    with pytest.raises(budget.TokenLimitReached):
        budget.admit_model(run_id, "primary", None, 15)
    assert budget.admit_model(run_id, "primary", None, 16)


def test_tool_admission_counts_searches_and_settles(store):
    run_id, invocation = str(uuid4()), str(uuid4())
    receipt = budget.admit_tool(
        run_id, invocation, "call-1", "web_search", True, 3, 1
    )
    budget.settle_tool(run_id, receipt, "returned")
    with pytest.raises(budget.CallLimitReached, match="search_calls"):
        budget.admit_tool(run_id, invocation, "call-2", "web_search", True, 3, 1)
    budget.admit_tool(run_id, invocation, "call-3", "read_evidence", False, 3, 1)
    with pytest.raises(budget.CallLimitReached, match="tool_calls"):
        budget.admit_tool(run_id, invocation, "call-4", "read_evidence", False, 2, 1)

    rows = receipts("tool_calls", run_id)
    assert [row["status"] for row in rows] == ["returned", "admitted"]
    assert [row["search"] for row in rows] == [True, False]
    assert budget.usage(run_id)["tool_calls"] == 2
