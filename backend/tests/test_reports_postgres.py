"""Real PostgreSQL report/API/MCP checks using the shared disposable schemas."""
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.database import get_async_session
from app.main import app
from app.models.transaction import Transaction
from app.services import admin_service, report_service
import mcp_server.tools  # noqa: F401 -- registers the real MCP handlers
from mcp_server.auth import CallContext
from mcp_server.registry import REGISTRY

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """The reused user/data fixtures start in a fresh per-test PostgreSQL schema."""


@pytest_asyncio.fixture
async def client(postgres_sessions, monkeypatch):
    async def pg_session():
        async with postgres_sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_async_session, pg_session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def test_income_expenses_api_endpoint(client, auth_headers, test_transactions):
    """GET /reports/income-expenses returns valid response."""
    response = await client.get(
        "/api/reports/income-expenses",
        params={"months": 12, "interval": "monthly"},
        headers=auth_headers,
    )
    assert response.status_code == 200
    data = response.json()

    assert data["meta"]["type"] == "income_expenses"
    assert data["meta"]["series_keys"] == [
        "income", "expenses", "projectedIncome", "projectedExpenses"
    ]
    assert "summary" in data
    assert "trend" in data

    # Summary should have income, expenses, netIncome breakdowns
    breakdown_keys = [b["key"] for b in data["summary"]["breakdowns"]]
    assert "income" in breakdown_keys
    assert "expenses" in breakdown_keys
    assert "netIncome" in breakdown_keys

    # Nonzero fixtures make grouping and exclusion failures observable.
    totals = {b["key"]: b["value"] for b in data["summary"]["breakdowns"]}
    assert totals["income"] == pytest.approx(8150)
    assert totals["expenses"] == pytest.approx(110.40)

    # Verify math: net income = income - expenses
    breakdowns = {b["key"]: b["value"] for b in data["summary"]["breakdowns"]}
    assert abs(breakdowns["netIncome"] - (breakdowns["income"] - breakdowns["expenses"])) < 0.01

    # Each trend point has income/expenses breakdowns
    for dp in data["trend"]:
        assert "income" in dp["breakdowns"]
        assert "expenses" in dp["breakdowns"]
        # value = net income = income - expenses
        expected_net = dp["breakdowns"]["income"] - dp["breakdowns"]["expenses"]
        assert abs(dp["value"] - expected_net) < 0.01


async def test_income_expenses_excludes_opening_balance(client, auth_headers):
    """Income expenses report excludes opening balance transactions."""
    # Create account with opening balance
    acc_resp = await client.post(
        "/api/accounts",
        json={"name": "IE Test", "type": "checking", "balance": 10000.00, "currency": "BRL"},
        headers=auth_headers,
    )
    assert acc_resp.status_code == 201

    response = await client.get(
        "/api/reports/income-expenses",
        params={"months": 1, "interval": "monthly"},
        headers=auth_headers,
    )
    assert response.status_code == 200
    data = response.json()

    # Opening balance should NOT appear as income
    breakdowns = {b["key"]: b["value"] for b in data["summary"]["breakdowns"]}
    assert breakdowns["income"] == 0.0


async def test_income_expenses_has_category_trend(client, auth_headers, test_transactions, test_categories):
    """GET /reports/income-expenses response includes category_trend array."""
    response = await client.get(
        "/api/reports/income-expenses",
        params={"months": 12, "interval": "monthly"},
        headers=auth_headers,
    )
    assert response.status_code == 200
    data = response.json()

    assert "category_trend" in data
    assert isinstance(data["category_trend"], list)

    # Each item should have the expected shape
    for item in data["category_trend"]:
        assert "key" in item
        assert "label" in item
        assert "color" in item
        assert "total" in item
        assert "group" in item
        assert item["group"] in ("income", "expenses")
        assert "series" in item
        assert isinstance(item["series"], list)
        for point in item["series"]:
            assert "date" in point
            assert "value" in point

    categories = {item["key"]: item for item in data["category_trend"]}
    for category, expected in zip(test_categories, (45, 25.50, 8000), strict=True):
        item = categories[str(category.id)]
        assert item["label"] == category.name
        assert item["color"] == category.color
        assert item["total"] == pytest.approx(expected)
        assert sum(point["value"] for point in item["series"]) == pytest.approx(expected)


async def test_income_expenses_excludes_transfers(
    client, auth_headers, session, test_account, test_transactions,
):
    before = await client.get("/api/reports/income-expenses", headers=auth_headers)
    assert before.status_code == 200
    destination = await client.post(
        "/api/accounts",
        json={"name": "Transfer destination", "type": "savings", "balance": 0, "currency": "BRL"},
        headers=auth_headers,
    )
    assert destination.status_code == 201
    transfer = await client.post(
        "/api/transactions/transfer",
        json={
            "from_account_id": str(test_account.id),
            "to_account_id": destination.json()["id"],
            "description": "Synthetic transfer", "amount": 500,
            "date": date.today().isoformat(),
        },
        headers=auth_headers,
    )
    assert transfer.status_code == 201
    legs = list(await session.scalars(select(Transaction).where(Transaction.transfer_pair_id.is_not(None))))
    assert len(legs) == 2
    assert {leg.amount for leg in legs} == {Decimal("500")}
    response = await client.get("/api/reports/income-expenses", headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["summary"]["breakdowns"] == before.json()["summary"]["breakdowns"]
    totals = {b["key"]: b["value"] for b in response.json()["summary"]["breakdowns"]}
    assert totals["income"] == pytest.approx(8150)
    assert totals["expenses"] == pytest.approx(110.40)


async def test_monthly_trend_numeric_fields(client, auth_headers, session, test_transactions):
    today = date.today()
    previous_month = today.replace(day=1) - timedelta(days=1)
    test_transactions[0].date = previous_month
    test_transactions[0].effective_date = previous_month
    await session.commit()
    response = await client.get("/api/dashboard/monthly-trend", headers=auth_headers)
    assert response.status_code == 200
    data = response.json()
    assert len(data) > 0
    for item in data:
        assert isinstance(item["income"], (int, float))
        assert isinstance(item["expenses"], (int, float))
    buckets = {item["month"]: item for item in data}
    assert buckets[previous_month.strftime("%Y-%m")]["expenses"] == pytest.approx(25.50)
    current = buckets[today.strftime("%Y-%m")]
    assert current["income"] == pytest.approx(8150)
    assert current["expenses"] == pytest.approx(84.90)


async def test_aggregate_by_month(session, test_user, test_transactions):
    today = date.today()
    previous_month = today.replace(day=1) - timedelta(days=1)
    test_transactions[0].date = previous_month
    await session.commit()
    result = await REGISTRY["aggregate"].handler(
        session=session,
        ctx=CallContext(user_id=test_user.id, conversation_id=uuid.uuid4()),
        metric="count", group_by="month",
    )
    assert "items" in result
    for item in result["items"]:
        if item["bucket"]:
            assert len(item["bucket"]) == 7 and item["bucket"][4] == "-"
    assert {item["bucket"]: item["value"] for item in result["items"]} == {
        previous_month.strftime("%Y-%m"): 1,
        today.strftime("%Y-%m"): 4,
    }


async def test_monthly_report_follows_mode(session, test_user, test_account, monkeypatch):
    # The service asks the application clock for today, so that is what is pinned.
    monkeypatch.setattr(report_service, "app_today", lambda: date(2026, 2, 1))
    test_account.type = "credit_card"
    for when, effective, amount in [
        (date(2025, 12, 30), date(2026, 1, 16), Decimal("120")),
        (date(2026, 1, 5), date(2026, 1, 16), Decimal("30")),
    ]:
        session.add(Transaction(
            user_id=test_user.id, account_id=test_account.id,
            description="Synthetic card purchase", amount=amount, amount_primary=amount,
            currency="BRL", date=when, effective_date=effective, type="debit", source="manual",
        ))
    await session.commit()
    for mode, expected in [("cash", {"2025-12": 120, "2026-01": 30}),
                           ("accrual", {"2025-12": 0, "2026-01": 150})]:
        await admin_service.set_app_setting(session, "credit_card_accounting_mode", mode)
        report = await report_service.get_income_expenses_report(
            session, test_account.workspace_id, test_user.id, months=3, interval="monthly", currency="BRL",
        )
        buckets = {point.date: point.breakdowns["expenses"] for point in report.trend}
        assert {month: buckets[month] for month in expected} == expected
        assert sum(buckets.values()) == 150
        assert next(b.value for b in report.summary.breakdowns if b.key == "expenses") == 150


async def test_reports_data_range_returns_min_max(
    client, auth_headers, session, test_user, test_account, test_transactions
):
    """GET /reports/data-range reports the oldest and newest transaction dates."""
    expected_max = max(t.date for t in test_transactions)
    old = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id, account_id=test_account.id,
        description="STORE PURCHASE", amount=Decimal("10.00"),
        date=date(2024, 6, 15), type="debit", source="manual",
    )
    session.add(old)
    await session.commit()
    response = await client.get("/api/reports/data-range", headers=auth_headers)
    assert response.status_code == 200
    data = response.json()
    assert data["min_date"] == "2024-06-15"
    assert data["max_date"] == expected_max.strftime("%Y-%m-%d")


async def test_reports_data_range_excludes_opening_balance(
    client, auth_headers, session, test_user, test_account, test_transactions
):
    """Opening balances are synthetic; their date must not stretch the range."""
    opening = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id, account_id=test_account.id,
        description="OPENING BALANCE ENTRY", amount=Decimal("100.00"),
        date=date(2010, 1, 1), type="credit", source="opening_balance",
    )
    session.add(opening)
    await session.commit()
    response = await client.get("/api/reports/data-range", headers=auth_headers)
    assert response.status_code == 200
    data = response.json()
    assert data["min_date"] == min(t.date for t in test_transactions).strftime("%Y-%m-%d")
    assert data["max_date"] == max(t.date for t in test_transactions).strftime("%Y-%m-%d")


async def test_reports_data_range_empty_workspace(client, auth_headers, test_user, test_workspace):
    """No transactions at all: both bounds are null."""
    response = await client.get("/api/reports/data-range", headers=auth_headers)
    assert response.status_code == 200
    assert response.json() == {"min_date": None, "max_date": None}


async def test_reports_data_range_scoped_to_workspace(
    client, auth_headers, session, test_user, test_account, test_transactions
):
    """A transaction in another workspace must not stretch this workspace's range."""
    from app.models.account import Account

    ws_resp = await client.post(
        "/api/workspaces", json={"name": "Second workspace"}, headers=auth_headers
    )
    assert ws_resp.status_code in (200, 201), ws_resp.text
    other_ws_id = ws_resp.json()["id"]

    other_account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=other_ws_id,
        name="Other checking",
        type="checking",
        balance=Decimal("0.00"),
        currency="BRL",
    )
    session.add(other_account)
    await session.commit()
    await session.refresh(other_account)

    other_txn = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id, account_id=other_account.id,
        description="OTHER STORE PURCHASE", amount=Decimal("5.00"),
        date=date(2015, 3, 1), type="debit", source="manual",
    )
    session.add(other_txn)
    await session.commit()
    await session.refresh(other_txn)
    assert other_txn.workspace_id == uuid.UUID(other_ws_id)

    response = await client.get("/api/reports/data-range", headers=auth_headers)
    assert response.status_code == 200
    data = response.json()
    assert data["min_date"] == min(t.date for t in test_transactions).strftime("%Y-%m-%d")
    assert data["max_date"] == max(t.date for t in test_transactions).strftime("%Y-%m-%d")


async def test_reports_data_range_excludes_ignored_rows(
    client, auth_headers, session, test_user, test_account, test_transactions
):
    """Ignored rows, or rows in an ignored category, show in no report tab,
    so they must not stretch the range either."""
    from app.models.category import Category

    ignored_category = Category(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="Ignored bucket",
        icon="x",
        color="#000000",
        is_ignored=True,
    )
    session.add(ignored_category)
    await session.commit()
    session.add_all([
        Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id, account_id=test_account.id,
            description="IGNORED PURCHASE", amount=Decimal("10.00"),
            date=date(2012, 5, 1), type="debit", source="manual",
            is_ignored=True,
        ),
        Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id, account_id=test_account.id,
            description="IGNORED CATEGORY PURCHASE", amount=Decimal("10.00"),
            date=date(2013, 5, 1), type="debit", source="manual",
            category_id=ignored_category.id,
        ),
    ])
    await session.commit()
    response = await client.get("/api/reports/data-range", headers=auth_headers)
    assert response.status_code == 200
    data = response.json()
    assert data["min_date"] == min(t.date for t in test_transactions).strftime("%Y-%m-%d")


async def _pg_account(session, user_id, name, acct_type="checking"):
    from app.models.account import Account
    acct = Account(id=uuid.uuid4(), user_id=user_id, name=name, type=acct_type,
                   balance=Decimal("0"), currency="BRL")
    session.add(acct)
    await session.commit()
    return acct


async def _pg_txn(session, user_id, account_id, amount, txn_type, txn_date):
    from datetime import datetime, timezone
    txn = Transaction(id=uuid.uuid4(), user_id=user_id, account_id=account_id,
                      description=f"Test {txn_type}", amount=Decimal(str(amount)), date=txn_date,
                      type=txn_type, source="manual", currency="BRL", status="posted",
                      created_at=datetime.now(timezone.utc))
    session.add(txn)
    await session.commit()
    return txn


@pytest.mark.asyncio
async def test_income_expenses_sets_aside_paired_loan_principal(
    session, test_user, test_workspace
):
    """Fork: a paired payment from cash into a loan shows in the set-aside
    (investments) lane of the money map instead of vanishing into surplus;
    a transfer between two cash accounts still doesn't."""
    from app.models.category import Category
    from app.services.report_service import get_income_expenses_report

    checking = await _pg_account(session, test_user.id, "MM Cash")
    savings = await _pg_account(session, test_user.id, "MM Savings", acct_type="savings")
    loan = await _pg_account(session, test_user.id, "MM Mortgage", acct_type="loan")
    repay = Category(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
                     name="Loan repayments", icon="landmark", color="#000000", treat_as_transfer=True)
    move = Category(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
                    name="Transfers", icon="arrow-left-right", color="#111111", treat_as_transfer=True)
    session.add_all([repay, move])
    await session.commit()
    day = date.today() - timedelta(days=3)
    for src, dst, amount, cat in ((checking, loan, 900, repay), (checking, savings, 400, move)):
        pair = uuid.uuid4()
        out = await _pg_txn(session, test_user.id, src.id, amount, "debit", day)
        inn = await _pg_txn(session, test_user.id, dst.id, amount, "credit", day)
        for t in (out, inn):
            t.transfer_pair_id = pair
            t.category_id = cat.id
    await session.commit()

    report = await get_income_expenses_report(session, test_workspace.id, test_user.id, months=1)
    lanes = {(c.group, c.label): c.value for c in report.composition}
    assert lanes[("investments", "Loan repayments")] == 900
    assert ("investments", "Transfers") not in lanes


async def test_income_expenses_nets_refunds_against_spending(session, test_user, test_workspace):
    """Fork: a credit in a category that has spending nets against it; a
    credit in an income category stays income (upstream's is_income)."""
    from app.models.category import Category
    from app.services.report_service import get_income_expenses_report

    cash = await _pg_account(session, test_user.id, "MM Refund Cash")
    shop = Category(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
                    name="Shopping", icon="shopping-bag", color="#222222")
    pay = Category(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
                   name="Salary", icon="briefcase", color="#333333", is_income=True)
    session.add_all([shop, pay])
    await session.commit()
    day = date.today() - timedelta(days=3)
    for amount, kind, cat in ((100, "debit", shop), (30, "credit", shop), (500, "credit", pay)):
        t = await _pg_txn(session, test_user.id, cash.id, amount, kind, day)
        t.category_id = cat.id
    await session.commit()

    report = await get_income_expenses_report(session, test_workspace.id, test_user.id, months=1)
    lanes = {(c.group, c.label): c.value for c in report.composition}
    assert lanes[("expenses", "Shopping")] == 70
    assert ("income", "Shopping") not in lanes
    assert lanes[("income", "Salary")] == 500
