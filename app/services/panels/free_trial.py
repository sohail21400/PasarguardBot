"""Shared eligibility and provisioning for Telegram and Web App free trials."""

from __future__ import annotations

import contextlib
import hashlib
import time
from dataclasses import dataclass
from secrets import randbelow
from typing import Any

from httpx import HTTPStatusError
from pasarguard import UserCreate
from pasarguard.enums import UserDataLimitResetStrategy
from sqlalchemy import or_, select, update

from app.db.base import AsyncSessionLocal as Session
from app.db.crud.settings import SettingsManager
from app.db.crud.user import UserCRUD
from app.db.models.services import Service
from app.db.models.user import User
from app.services.bot_reseller import panel as panel_api
from app.services.panels.admins import _with_auth_retry
from app.services.panels.auth import fetch_panel_groups_with_auth
from app.services.panels.settings import panel_default_group_ids, panel_test_duration_days, panel_test_volume_gb
from app.services.panels.trials import admin_unlimited_trial, trial_panels
from app.telegram.shared.guards.channel_gate import get_not_joined_channels
from app.utils.formatting.conversions import day_to_timestamp, gigabytes_to_bytes
from config import ADMIN_ID

ALREADY = "شما قبلاً تست خود را گرفته‌اید."
UNAVAILABLE = "دریافت تست رایگان فعلاً در دسترس نیست."
MEMBERSHIP = "برای دریافت تست ابتدا عضویت کانال‌ها را در ربات تکمیل کنید."
PHONE = "برای دریافت تست ابتدا شماره تلفن خود را در ربات تأیید کنید."


class TrialRefused(Exception):
    pass


@dataclass
class TrialOptions:
    reason: str
    panels: list[Any]
    unlimited: bool


@dataclass
class TrialResult:
    code: int
    username: str
    panel: Any
    panel_user: Any
    subscription_url: str
    volume_gb: float
    duration_days: int
    creation_time: float


async def options(user_id: int) -> TrialOptions:
    settings = await SettingsManager().get_settings()
    unlimited = admin_unlimited_trial(user_id, settings)
    user = await UserCRUD().read_user(user_id=user_id)
    if not settings or not user or (not settings.bot_mode and user_id not in ADMIN_ID):
        return TrialOptions("unavailable", [], unlimited)
    if not unlimited and not settings.test_mode:
        return TrialOptions("unavailable", [], unlimited)
    if not unlimited and user.tested:
        return TrialOptions("claimed", [], unlimited)
    panels = await trial_panels(settings)
    if not panels:
        return TrialOptions("unavailable", [], unlimited)
    if not unlimited and await get_not_joined_channels(user_id):
        return TrialOptions("membership", [], unlimited)
    if not unlimited and settings.test_phone_verify and not (user.number or "").startswith(("+98", "98")):
        return TrialOptions("phone", [], unlimited)
    return TrialOptions("eligible", panels, unlimited)


def resolve_group_ids(panel, groups) -> list[int]:
    existing = {g.id for g in groups.groups}
    selected = sorted(set(panel_default_group_ids(panel)) & existing)
    return selected or [g.id for g in groups.groups]


async def _find_panel_user(panel, username: str):
    try:
        return await _with_auth_retry(
            panel, lambda api, token: api.get_user_by_username(username=username, token=token)
        )
    except HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return None
        raise


async def _new_service_code(session) -> int:
    for _ in range(20):
        code = 10000 + randbelow(9990000)
        if not await session.scalar(select(Service.code).where(Service.code == code)):
            return code
    raise TrialRefused(UNAVAILABLE)


def _stable_name(user_id: int, generation: int) -> str:
    seed = str(user_id) if generation == 0 else f"{user_id}:{generation}"
    return "test_" + hashlib.sha256(seed.encode()).hexdigest()[:20]


async def _ordinary_username(session, user_id: int) -> str:
    """Pick the account's next deterministic trial name.

    The name only repeats while no service row records it, i.e. while an earlier claim is
    uncertain (panel user created, DB rolled back). Once a trial is saved, the next claim
    after an admin resets `tested` gets a new name, so it never reuses an old expired user.
    """
    for generation in range(50):
        name = _stable_name(user_id, generation)
        if not await session.scalar(select(Service.code).where(Service.username == name).limit(1)):
            return name
    raise TrialRefused(UNAVAILABLE)


async def claim(user_id: int, panel_code: int) -> TrialResult:
    """Commit the claim and service together. A stable ordinary-user name permits safe recovery.

    Both the chat and API call this function. The conditional SQL update holds the user's
    row until the panel user and service are saved. If a panel write times out, we look up
    the same account-specific name before doing anything else; a retry cannot mint another
    trial on that panel. Admins retain their existing unlimited-test exception.
    """
    eligibility = await options(user_id)
    if eligibility.reason != "eligible":
        raise TrialRefused(
            {"claimed": ALREADY, "membership": MEMBERSHIP, "phone": PHONE}.get(eligibility.reason, UNAVAILABLE)
        )
    panel = next((p for p in eligibility.panels if int(p.code) == int(panel_code)), None)
    if panel is None:
        raise TrialRefused(UNAVAILABLE)

    started = time.monotonic()
    created = None
    commit_started = False
    # Mark the trial user on the panel using the existing note convention. Use a deterministic
    # pseudonymous name for ordinary accounts, so uncertain failures can be reconciled.
    note = f"{user_id}\ntest"
    try:
        async with Session() as session:
            if not eligibility.unlimited:
                reserve = await session.execute(
                    update(User)
                    .where(User.id == user_id, or_(User.tested.is_(False), User.tested.is_(None)))
                    .values(tested=True)
                )
                if reserve.rowcount != 1:
                    raise TrialRefused(ALREADY)
            code = await _new_service_code(session)
            username = f"test_{code}" if eligibility.unlimited else await _ordinary_username(session, user_id)
            existing = None
            if not eligibility.unlimited:
                # Check every offered panel when recovering an uncertain claim. A previously
                # created trial must not lead to another on a different selected panel.
                for candidate in eligibility.panels:
                    existing = await _find_panel_user(candidate, username)
                    if existing is not None:
                        if getattr(existing, "note", None) != note:
                            raise TrialRefused(UNAVAILABLE)
                        panel = candidate
                        break

            volume = float(panel_test_volume_gb(panel))
            duration = int(panel_test_duration_days(panel))
            expire = day_to_timestamp(duration)
            limit = gigabytes_to_bytes(volume)
            record = Service(
                code=code,
                username=username,
                enable=True,
                in_panel=panel.code,
                id=user_id,
                package_size=limit,
                createtime=int(time.time()),
                expiration_time=expire,
                is_test=True,
            )
            session.add(record)
            # Reserve the service code before provisioning, in the same uncommitted transaction.
            await session.flush()
            if existing is None:
                groups = await fetch_panel_groups_with_auth(panel)
                payload = UserCreate(
                    username=username,
                    group_ids=resolve_group_ids(panel, groups),
                    data_limit=limit,
                    expire=expire,
                    note=note,
                    data_limit_reset_strategy=UserDataLimitResetStrategy.NO_RESET,
                )
                try:
                    created = await panel_api.create_user(panel, payload)
                except Exception:
                    # A request may have reached the panel even if its response did not.
                    existing = await _find_panel_user(panel, username)
                    if existing is None or getattr(existing, "note", None) != note:
                        raise
            panel_user = created or existing
            url = panel_api.subscription_url(panel, panel_user)
            if not url:
                raise TrialRefused(UNAVAILABLE)
            record.panel_userid = int(panel_user.id)
            record.expiration_time = panel_api.expire_timestamp(panel_user.expire) or expire
            record.package_size = int(panel_user.data_limit or limit)
            commit_started = True
            await session.commit()
    except Exception:
        # If the panel creation succeeded but saving failed, compensate where possible.
        # A failed cleanup is recoverable via the stable username on the next ordinary claim.
        if created is not None and not commit_started:
            with contextlib.suppress(Exception):
                await panel_api.remove_user(panel, int(created.id))
        # When a commit itself is uncertain, do not delete a possibly recorded service.
        # The ordinary user's stable panel username permits recovery if the DB rolled back.
        raise
    return TrialResult(code, username, panel, panel_user, url, volume, duration, time.monotonic() - started)
