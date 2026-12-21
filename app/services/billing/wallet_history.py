"""A customer-visible trail of wallet spends, kept in the audit log.

Top-ups already have their own tables (card, crypto, gateways, stars). Money spent from
the wallet (a purchase, a renewal, extra volume or days) was only a balance change, so a
customer could not see where their balance went. Each successful spend writes one audit
row; ``/webapp/transactions`` can return them with ``include_wallet=true``.

No new table: ``audit_logs`` is already "a trail of actions performed across the bot", so
this needs no migration, and a failed write never breaks the sale (``record`` never raises).
The audit purge job keeps 180 days, so that is how far back the history goes.
"""

from __future__ import annotations

from typing import Any

# action name -> type_key shown to the web app. Admin changes are written by the panel.
SPEND_ACTIONS = {
    "wallet_purchase": "purchase",
    "wallet_renew": "renew",
    "wallet_volume": "volume",
    "wallet_extend": "extend",
    "wallet_change": "service_change",
}
ADMIN_ACTIONS = {"balance_add": "admin_credit", "balance_subtract": "admin_debit"}


async def record_wallet_spend(
    user_id: int,
    amount: int,
    kind: str,
    *,
    service: str | None = None,
    balance: int | None = None,
) -> None:
    """Write one ``wallet_<kind>`` row for a spend that went through. Never raises."""
    from app.panel.audit import record

    action = f"wallet_{kind}"
    if action not in SPEND_ACTIONS:
        action = "wallet_change"
    detail: dict[str, Any] = {"amount": int(amount)}
    if service:
        detail["service"] = str(service)[:64]
    if balance is not None:
        detail["balance"] = int(balance)
    await record(
        actor_id=int(user_id),
        actor_username=None,
        action=action,
        target_type="user",
        target_id=int(user_id),
        detail=detail,
    )


async def list_wallet_entries(user_id: int, *, limit: int = 500) -> list[dict[str, Any]]:
    """Wallet spends and admin balance changes of one user, newest first, as transaction items."""
    import json

    from sqlalchemy import select

    from app.db.base import AsyncSessionLocal as Session
    from app.db.models.audit import AuditLog

    actions = {**SPEND_ACTIONS, **ADMIN_ACTIONS}
    async with Session() as session:
        rows = (
            (
                await session.execute(
                    select(AuditLog)
                    .where(
                        AuditLog.target_type == "user",
                        AuditLog.target_id == str(int(user_id)),
                        AuditLog.action.in_(list(actions)),
                    )
                    .order_by(AuditLog.id.desc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )

    items: list[dict[str, Any]] = []
    for row in rows:
        try:
            detail = json.loads(row.detail or "{}")
        except ValueError:
            detail = {}
        if row.action in ADMIN_ACTIONS:
            amount = abs(int(detail.get("delta") or 0))
            emoji = "🎁" if row.action == "balance_add" else "➖"
        else:
            amount = int(detail.get("amount") or 0)
            emoji = "🛒"
        items.append(
            {
                "id": f"wallet_{row.id}",
                "type_key": actions[row.action],
                "currency": None,
                "amount": amount,
                "status": "approved",
                "created_at": int(row.created_at or 0),
                "emoji": emoji,
                "direction": "in" if row.action == "balance_add" else "out",
                "service": detail.get("service"),
            }
        )
    return items
