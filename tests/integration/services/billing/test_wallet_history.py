"""Wallet spends are written to the audit log and come back as the user's wallet history."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.db.base as db_base
from app.db.base import Base
from app.db.models.audit import AuditLog
from app.panel import audit
from app.services.billing import wallet_charge
from app.services.billing.wallet_history import list_wallet_entries, record_wallet_spend

USER = 7637
OTHER = 42


@pytest.fixture
async def maker(monkeypatch: pytest.MonkeyPatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'audit.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=[AuditLog.__table__])
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(audit, "Session", session_maker)
    monkeypatch.setattr(db_base, "AsyncSessionLocal", session_maker)
    yield session_maker
    await engine.dispose()


async def test_spends_and_admin_changes_are_listed_for_that_user_only(maker):
    await audit.record(
        actor_id=1,
        actor_username="admin",
        action="balance_add",
        target_type="user",
        target_id=USER,
        detail={"delta": 100000, "from": 0, "to": 100000},
    )
    await record_wallet_spend(USER, 79000, "purchase", service="live_test", balance=21000)
    await record_wallet_spend(OTHER, 5000, "renew", service="someone_else")
    await audit.record(actor_id=1, actor_username="admin", action="settings_update", target_type="user", target_id=USER)

    items = await list_wallet_entries(USER)

    assert [(i["type_key"], i["amount"], i["direction"]) for i in items] == [
        ("purchase", 79000, "out"),
        ("admin_credit", 100000, "in"),
    ]
    assert items[0]["service"] == "live_test"
    assert all(i["status"] == "approved" for i in items)


async def test_unknown_kind_is_stored_as_a_generic_change(maker):
    await record_wallet_spend(USER, 1000, "something_new")
    assert [i["type_key"] for i in await list_wallet_entries(USER)] == ["service_change"]


async def test_charge_then_apply_records_only_a_spend_that_went_through(maker, monkeypatch):
    balance = {"v": 10000}

    async def debit(user_id: int, amount: int):
        if balance["v"] < amount:
            return None
        balance["v"] -= amount
        return balance["v"]

    async def refund(user_id: int, Money: int, *, allow_negative: bool = True):
        balance["v"] += Money
        return balance["v"]

    monkeypatch.setattr(wallet_charge, "debit_Money_if_sufficient", debit)
    monkeypatch.setattr(wallet_charge, "update_Money", refund)

    async def ok():
        return "done"

    async def boom():
        raise RuntimeError("panel down")

    assert await wallet_charge.charge_then_apply(USER, 3000, ok, kind="volume", service="s1") == ("done", 7000)
    with pytest.raises(RuntimeError):
        await wallet_charge.charge_then_apply(USER, 2000, boom, kind="extend", service="s1")
    assert await wallet_charge.charge_then_apply(USER, 99999, ok, kind="extend") is None

    items = await list_wallet_entries(USER)
    assert [(i["type_key"], i["amount"]) for i in items] == [("volume", 3000)]
    assert balance["v"] == 7000
