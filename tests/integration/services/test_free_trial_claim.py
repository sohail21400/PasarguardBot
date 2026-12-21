import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.models.services import Service
from app.db.models.user import User
from app.services.panels import free_trial as trial


@pytest.fixture
async def trial_db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'trial.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(User.__table__.create)
        await connection.run_sync(Service.__table__.create)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        session.add(User(id=700, tested=False))
        await session.commit()
    panel = SimpleNamespace(code=1, name="Demo", base_url="https://invalid.example")
    monkeypatch.setattr(trial, "Session", session_factory)
    monkeypatch.setattr(trial, "options", AsyncMock(return_value=trial.TrialOptions("eligible", [panel], False)))
    monkeypatch.setattr(trial, "panel_test_volume_gb", lambda p: 1)
    monkeypatch.setattr(trial, "panel_test_duration_days", lambda p: 1)
    monkeypatch.setattr(
        trial, "fetch_panel_groups_with_auth", AsyncMock(return_value=SimpleNamespace(groups=[SimpleNamespace(id=1)]))
    )
    monkeypatch.setattr(trial, "panel_default_group_ids", lambda p: [1])
    users = {}

    async def create(panel, payload):
        await asyncio.sleep(0.02)
        u = SimpleNamespace(
            id=1,
            username=payload.username,
            note=payload.note,
            status="active",
            data_limit=payload.data_limit,
            expire=payload.expire,
            used_traffic=0,
            subscription_url="https://invalid.example/demo",
        )
        users[payload.username] = u
        return u

    async def fetch(panel, username):
        return users.get(username)

    mock_create = AsyncMock(side_effect=create)
    monkeypatch.setattr(trial, "_find_panel_user", fetch)
    monkeypatch.setattr(trial.panel_api, "create_user", mock_create)
    yield session_factory, mock_create, users
    await engine.dispose()


async def counts(session_factory):
    async with session_factory() as session:
        user = await session.get(User, 700)
        count = await session.scalar(select(func.count()).select_from(Service))
        return user.tested, count


async def test_concurrent_claims_create_one_trial(trial_db):
    sessions, create, _ = trial_db
    results = await asyncio.gather(trial.claim(700, 1), trial.claim(700, 1), return_exceptions=True)
    assert sum(isinstance(r, trial.TrialResult) for r in results) == 1
    assert sum(isinstance(r, trial.TrialRefused) for r in results) == 1
    assert create.await_count == 1
    assert await counts(sessions) == (True, 1)


async def test_failed_creation_releases_trial(trial_db):
    sessions, create, _ = trial_db
    original = create.side_effect
    create.side_effect = RuntimeError("panel failed")
    with pytest.raises(RuntimeError):
        await trial.claim(700, 1)
    assert await counts(sessions) == (False, 0)
    create.side_effect = original
    await trial.claim(700, 1)
    assert await counts(sessions) == (True, 1)


async def test_lost_response_recovers_same_panel_user(trial_db):
    sessions, create, users = trial_db
    original = create.side_effect

    async def lost(panel, payload):
        await original(panel, payload)
        raise RuntimeError("response lost")

    create.side_effect = lost
    result = await trial.claim(700, 1)
    assert result.username in users
    assert create.await_count == 1
    assert await counts(sessions) == (True, 1)


async def test_reset_trial_gets_a_new_panel_user(trial_db):
    sessions, create, users = trial_db
    first = await trial.claim(700, 1)
    async with sessions() as session:
        user = await session.get(User, 700)
        user.tested = False  # an admin resets the trial
        await session.commit()
    second = await trial.claim(700, 1)
    assert second.username != first.username
    assert create.await_count == 2
    assert len(users) == 2
    assert await counts(sessions) == (True, 2)
