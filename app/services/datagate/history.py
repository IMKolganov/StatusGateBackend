"""Move the history of deleted DataGate servers onto their recreated component."""

from __future__ import annotations

from sqlalchemy import exists, select, update
from sqlalchemy.orm import Session, aliased

from app.models.check_result import CheckResult
from app.models.connection_event import ConnectionEvent
from app.models.incident import Incident
from app.models.monitored_component import MonitoredComponent
from app.models.subscription import Subscription
from app.models.tunnel_ping_sample import TunnelPingSample


def move_history(session: Session, *, source: MonitoredComponent, target: MonitoredComponent) -> int:
    """Re-point everything recorded for ``source`` to ``target``. Returns rows moved."""
    moved = 0
    for model in (CheckResult, ConnectionEvent, Incident, Subscription):
        statement = (
            update(model)
            .where(model.monitored_component_id == source.id)
            .values(monitored_component_id=target.id)
        )
        moved += session.execute(statement).rowcount

    # Ping samples are unique per (component, target, minute): keep the target's on overlap.
    taken = aliased(TunnelPingSample)
    statement = (
        update(TunnelPingSample)
        .where(
            TunnelPingSample.monitored_component_id == source.id,
            ~exists(
                select(taken.id).where(
                    taken.monitored_component_id == target.id,
                    taken.target == TunnelPingSample.target,
                    taken.bucket_start == TunnelPingSample.bucket_start,
                )
            ),
        )
        .values(monitored_component_id=target.id)
    )
    moved += session.execute(statement, execution_options={"synchronize_session": False}).rowcount
    return moved
