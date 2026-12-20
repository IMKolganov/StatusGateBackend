from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import cast as sa_cast, delete, func, or_, select, true
from sqlalchemy.dialects.postgresql import ARRAY, UUID as PG_UUID
from sqlalchemy.engine.cursor import CursorResult
from sqlalchemy.orm import Session

from app.models.check_result import CheckResult
from app.models.connection_event import ConnectionEvent
from app.models.subscription import Subscription
from app.models.tunnel_ping_sample import TunnelPingSample
from app.models.enums import VPN_CHECK_TYPES, ConnectionMode, PERSISTENT_VPN_CHECK_TYPES
from app.models.monitored_component import MonitoredComponent
from app.models.monitoring_settings import MONITORING_SETTINGS_ID, MonitoringSettings
from app.models.project import Project
from app.services.health_check_service import run_health_check
from app.services.host_wan_speed import run_host_wan_speed_if_due

HISTORY_DELETE_BATCH_SIZE = 5000
from app.services.speed_test_config import (
    SpeedTestRunContext,
    effective_speed_test_url_template,
    extract_last_live_speed_test_from_details,
    extract_last_live_speed_test_upload_from_details,
    extract_last_successful_speed_test,
    pick_staggered_speed_test_component_ids,
    resolve_speed_test_memory,
    resolve_speed_test_upload_memory,
    should_run_speed_test,
)


def fetch_latest_check_results(
    session: Session,
    component_ids: Sequence[UUID],
    *,
    before: datetime | None = None,
) -> list[CheckResult]:
    """Latest check per component via LATERAL … LIMIT 1 (index-friendly).

    DISTINCT ON / GROUP BY max(checked_at) scan every matching row; this walks the
    (monitored_component_id, checked_at) index backward once per id.
    """
    if not component_ids:
        return []

    ids = select(
        func.unnest(sa_cast(list(component_ids), ARRAY(PG_UUID(as_uuid=True)))).label("component_id")
    ).subquery("component_ids")
    filters = [CheckResult.monitored_component_id == ids.c.component_id]
    if before is not None:
        filters.append(CheckResult.checked_at < before)

    latest = (
        select(CheckResult.id)
        .where(*filters)
        .order_by(CheckResult.checked_at.desc())
        .limit(1)
        .correlate(ids)
        .lateral()
        .alias("latest_check")
    )
    latest_ids = list(
        session.scalars(select(latest.c.id).select_from(ids.join(latest, true()))).all()
    )
    if not latest_ids:
        return []
    return list(session.scalars(select(CheckResult).where(CheckResult.id.in_(latest_ids))).all())


class MonitoringSettingsRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self) -> MonitoringSettings:
        row = self._session.get(MonitoringSettings, MONITORING_SETTINGS_ID)
        if row is None:
            row = MonitoringSettings(id=MONITORING_SETTINGS_ID)
            self._session.add(row)
            self._session.flush()
        return row

    def save(self, settings: MonitoringSettings) -> MonitoringSettings:
        self._session.add(settings)
        self._session.flush()
        return settings


class CheckResultRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def add(self, result: CheckResult) -> CheckResult:
        self._session.add(result)
        self._session.flush()
        return result

    def list_for_component_paginated(
        self,
        component_id: UUID,
        *,
        offset: int = 0,
        limit: int = 20,
    ) -> tuple[list[CheckResult], int]:
        filters = [CheckResult.monitored_component_id == component_id]
        count_stmt = select(func.count()).select_from(CheckResult).where(*filters)
        total = self._session.scalar(count_stmt) or 0
        stmt = (
            select(CheckResult)
            .where(*filters)
            .order_by(CheckResult.checked_at.desc())
            .offset(offset)
            .limit(limit)
        )
        return list(self._session.scalars(stmt).all()), total

    def latest_by_component_ids(self, component_ids: list[UUID]) -> dict[UUID, CheckResult]:
        results = fetch_latest_check_results(self._session, component_ids)
        return {result.monitored_component_id: result for result in results}

    def latest_with_meaningful_speed_test(
        self,
        component_id: UUID,
        *,
        limit: int = 50,
    ) -> CheckResult | None:
        """Most recent check that still carries a usable speed-test success (skips empty downs)."""
        stmt = (
            select(CheckResult)
            .where(CheckResult.monitored_component_id == component_id)
            .where(CheckResult.details.is_not(None))
            .where(
                or_(
                    CheckResult.details.contains({"network": {"speed_test_last_success": {"ok": True}}}),
                    CheckResult.details.contains({"network": {"speed_test": {"ok": True}}}),
                )
            )
            .order_by(CheckResult.checked_at.desc())
            .limit(limit)
        )
        for row in self._session.scalars(stmt).all():
            details = row.details if isinstance(row.details, dict) else None
            if extract_last_successful_speed_test(details, checked_at=row.checked_at):
                return row
        return None

    def count_for_component(self, component_id: UUID) -> int:
        stmt = select(func.count()).select_from(CheckResult).where(
            CheckResult.monitored_component_id == component_id
        )
        return self._session.scalar(stmt) or 0

    def delete_batch_for_component(self, component_id: UUID, *, batch_size: int = HISTORY_DELETE_BATCH_SIZE) -> int:
        id_batch = list(
            self._session.scalars(
                select(CheckResult.id)
                .where(CheckResult.monitored_component_id == component_id)
                .limit(batch_size)
            ).all()
        )
        if not id_batch:
            return 0
        result = self._session.execute(delete(CheckResult).where(CheckResult.id.in_(id_batch)))
        return cast(CursorResult[Any], result).rowcount or 0

    def delete_all_for_component_batched(
        self,
        component_id: UUID,
        *,
        batch_size: int = HISTORY_DELETE_BATCH_SIZE,
        commit_each_batch: bool = False,
    ) -> int:
        total_deleted = 0
        while True:
            deleted = self.delete_batch_for_component(component_id, batch_size=batch_size)
            if deleted == 0:
                break
            total_deleted += deleted
            if commit_each_batch:
                self._session.commit()
            else:
                self._session.flush()
        return total_deleted

    def purge_for_component(self, component_id: UUID, *, keep: int = 0) -> tuple[int, int]:
        if keep < 0:
            raise ValueError("keep must be non-negative")

        total = self.count_for_component(component_id)
        if total == 0:
            return 0, 0
        if keep == 0:
            deleted = self.delete_all_for_component_batched(component_id)
            return deleted, max(total - deleted, 0)
        if keep >= total:
            return 0, total

        keep_ids = (
            select(CheckResult.id)
            .where(CheckResult.monitored_component_id == component_id)
            .order_by(CheckResult.checked_at.desc())
            .limit(keep)
        )
        delete_stmt = (
            delete(CheckResult)
            .where(CheckResult.monitored_component_id == component_id)
            .where(CheckResult.id.not_in(keep_ids))
        )
        result = self._session.execute(delete_stmt)
        deleted = cast(CursorResult[Any], result).rowcount or 0
        remaining = total - deleted
        return deleted, remaining


class ConnectionEventRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def list_for_component_paginated(
        self,
        component_id: UUID,
        *,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[ConnectionEvent], int]:
        filters = [ConnectionEvent.monitored_component_id == component_id]
        count_stmt = select(func.count()).select_from(ConnectionEvent).where(*filters)
        total = self._session.scalar(count_stmt) or 0
        stmt = (
            select(ConnectionEvent)
            .where(*filters)
            .order_by(ConnectionEvent.occurred_at.desc(), ConnectionEvent.id.desc())
            .offset(offset)
            .limit(limit)
        )
        return list(self._session.scalars(stmt).all()), total

    def purge_for_component(self, component_id: UUID) -> int:
        delete_stmt = delete(ConnectionEvent).where(ConnectionEvent.monitored_component_id == component_id)
        result = self._session.execute(delete_stmt)
        return cast(CursorResult[Any], result).rowcount or 0


class HealthCheckRunner:
    def __init__(self, session: Session) -> None:
        self._session = session
        self._settings_repo = MonitoringSettingsRepository(session)
        self._results_repo = CheckResultRepository(session)

    def get_settings(self) -> MonitoringSettings:
        return self._settings_repo.get()

    def effective_poll_interval(self, component: MonitoredComponent, settings: MonitoringSettings) -> int:
        return component.poll_interval_seconds or settings.default_poll_interval_seconds

    def is_due(self, component: MonitoredComponent, settings: MonitoringSettings, *, now: datetime | None = None) -> bool:
        current = now or datetime.now(UTC)
        if not component.is_active:
            return False
        if (
            component.check_type in PERSISTENT_VPN_CHECK_TYPES
            and component.connection_mode == ConnectionMode.PERSISTENT.value
        ):
            return False
        interval = self.effective_poll_interval(component, settings)
        if component.last_checked_at is None:
            return True
        last_checked = component.last_checked_at
        if last_checked.tzinfo is None:
            last_checked = last_checked.replace(tzinfo=UTC)
        return current - last_checked >= timedelta(seconds=interval)

    def list_due_components(self, *, now: datetime | None = None) -> list[MonitoredComponent]:
        settings = self.get_settings()
        current = now or datetime.now(UTC)
        stmt = (
            select(MonitoredComponent)
            .join(Project, MonitoredComponent.project_id == Project.id)
            .where(MonitoredComponent.is_active.is_(True), Project.is_active.is_(True))
        )
        components = list(self._session.scalars(stmt).all())
        return [component for component in components if self.is_due(component, settings, now=current)]

    def run_check(
        self,
        component: MonitoredComponent,
        *,
        speed_test_allowed_ids: set[UUID] | None = None,
    ) -> CheckResult:
        settings = self.get_settings()
        speed_test_context: SpeedTestRunContext | None = None
        if component.check_type in VPN_CHECK_TYPES:
            latest_map = self._results_repo.latest_by_component_ids([component.id])
            latest = latest_map.get(component.id)
            latest_details = latest.details if latest and isinstance(latest.details, dict) else None
            checked_at = latest.checked_at if latest else None
            history = None
            if extract_last_successful_speed_test(latest_details, checked_at=checked_at) is None:
                history = self._results_repo.latest_with_meaningful_speed_test(component.id)
            history_details = history.details if history and isinstance(history.details, dict) else None
            previous_speed_test, last_successful_speed_test, previous_speed_test_stats = resolve_speed_test_memory(
                latest_details,
                latest_checked_at=checked_at,
                history_details=history_details,
                history_checked_at=history.checked_at if history else None,
            )
            (
                previous_speed_test_upload,
                last_successful_speed_test_upload,
                previous_speed_test_upload_stats,
            ) = resolve_speed_test_upload_memory(
                latest_details,
                latest_checked_at=checked_at,
                history_details=history_details,
                history_checked_at=history.checked_at if history else None,
            )
            last_live_speed_test = extract_last_live_speed_test_from_details(
                latest_details, checked_at=checked_at
            )
            last_live_speed_test_upload = extract_last_live_speed_test_upload_from_details(
                latest_details, checked_at=checked_at
            )
            due = should_run_speed_test(component, settings, latest)
            if speed_test_allowed_ids is None:
                run_speed = due
            else:
                run_speed = due and component.id in speed_test_allowed_ids
            speed_test_context = SpeedTestRunContext(
                url_template=effective_speed_test_url_template(component, settings),
                run_speed_test=run_speed,
                previous_speed_test=previous_speed_test,
                last_successful_speed_test=last_successful_speed_test,
                previous_speed_test_stats=previous_speed_test_stats,
                last_live_speed_test=last_live_speed_test,
                previous_speed_test_upload=previous_speed_test_upload,
                last_successful_speed_test_upload=last_successful_speed_test_upload,
                previous_speed_test_upload_stats=previous_speed_test_upload_stats,
                last_live_speed_test_upload=last_live_speed_test_upload,
            )
        result = run_health_check(component, speed_test_context=speed_test_context)
        component.last_checked_at = result.checked_at
        self._session.add(component)
        return self._results_repo.add(result)

    def run_due_checks(self) -> list[CheckResult]:
        results: list[CheckResult] = []
        due = self.list_due_components()
        due.sort(key=lambda component: (component.check_type not in VPN_CHECK_TYPES, str(component.id)))
        settings = self.get_settings()
        # Host WAN baseline shares the global speed-test slot with VPN tests; run first so
        # ephemeral OpenVPN checks in this cycle do not block a due WAN measurement.
        run_host_wan_speed_if_due(settings)
        vpn_due = [component for component in due if component.check_type in VPN_CHECK_TYPES]
        latest_map = self._results_repo.latest_by_component_ids([component.id for component in vpn_due])
        allowed_speed_ids = pick_staggered_speed_test_component_ids(vpn_due, settings, latest_map)
        for component in due:
            results.append(self.run_check(component, speed_test_allowed_ids=allowed_speed_ids))
        self._session.commit()
        return results


def _drain_check_results(session: Session, component_id: UUID, *, commit_each_batch: bool) -> None:
    results_repo = CheckResultRepository(session)
    while True:
        deleted = results_repo.delete_batch_for_component(component_id)
        if deleted == 0:
            break
        if commit_each_batch:
            session.commit()
        else:
            session.flush()


def purge_monitored_component_history(
    session: Session,
    component_id: UUID,
    *,
    commit_check_result_batches: bool = True,
) -> None:
    """Bulk-delete monitoring history so component removal does not rely on slow ORM cascades."""
    events_repo = ConnectionEventRepository(session)

    _drain_check_results(session, component_id, commit_each_batch=commit_check_result_batches)
    # Catch rows inserted by an in-flight worker check after deactivation.
    _drain_check_results(session, component_id, commit_each_batch=commit_check_result_batches)

    events_repo.purge_for_component(component_id)
    session.execute(delete(TunnelPingSample).where(TunnelPingSample.monitored_component_id == component_id))
    session.execute(delete(Subscription).where(Subscription.monitored_component_id == component_id))
    session.flush()
