from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.check_result import CheckResult
from app.models.component_kind import OPENVPN_COMPONENT_KIND_ID
from app.models.datagate_integration import DatagateIntegration
from app.models.monitored_component import MonitoredComponent
from app.models.project import Project
from app.schemas.datagate import DatagateImportRequest
from app.services.datagate.client import DataGateServer
from app.services.datagate.import_service import DatagateIntegrationService
from app.services.datagate.matcher import LocalVpnComponent, match_servers
from app.services.datagate.secrets import encrypt_client_secret


def _server(server_id: int, name: str = "Madrid TCP", proto: str = "tcp") -> DataGateServer:
    return DataGateServer(id=server_id, server_type=0, server_name=name, proto=proto, host="new.example.com", port=443)


def _project(db_session: Session) -> Project:
    project = Project(name="DataGate", slug="dg-recreated", description=None, is_active=True)
    db_session.add(project)
    db_session.flush()
    db_session.add(
        DatagateIntegration(
            project_id=project.id,
            base_url="https://api.datagateapp.com",
            client_id="cid",
            client_secret=encrypt_client_secret("sec"),
            is_enabled=True,
        )
    )
    return project


def _component(
    db_session: Session, project: Project, slug: str, server_id: int, *, active: bool
) -> MonitoredComponent:
    component = MonitoredComponent(
        project_id=project.id,
        component_kind_id=OPENVPN_COMPONENT_KIND_ID,
        name="Madrid TCP",
        slug=slug,
        check_url="https://example.com",
        check_type="openvpn",
        check_config={"config_text": "remote old.example.com 443\\nproto tcp"},
        datagate_server_id=server_id,
        is_active=active,
    )
    db_session.add(component)
    db_session.flush()
    db_session.add(CheckResult(monitored_component_id=component.id, outcome="up", checked_at=datetime.now(UTC)))
    db_session.commit()
    return component


def _sync(db_session: Session, project: Project, servers: list[DataGateServer]):
    client = MagicMock()
    client.list_servers.return_value = servers
    client.enrich_server.side_effect = lambda s: s
    client.ensure_config_text.return_value = "remote new.example.com 443\\nproto tcp"
    service = DatagateIntegrationService(db_session)
    service._client = MagicMock(return_value=client)  # type: ignore[method-assign]
    return service.import_servers(
        project.id,
        DatagateImportRequest(import_new=True, deactivate_removed=True, refresh_configs=True),
    )


def _history_owners(db_session: Session) -> list:
    return list(db_session.scalars(select(CheckResult.monitored_component_id)))


def test_recreated_server_takes_over_component(db_session: Session) -> None:
    project = _project(db_session)
    old = _component(db_session, project, "madrid", 1, active=True)

    result = _sync(db_session, project, [_server(2)])

    db_session.refresh(old)
    assert (result.created, result.updated, result.deactivated) == (0, 1, 0)
    assert old.datagate_server_id == 2
    assert old.is_active is True
    assert "new.example.com" in old.check_config["config_text"]


def test_split_history_is_merged_into_current_component(db_session: Session) -> None:
    project = _project(db_session)
    _component(db_session, project, "madrid", 1, active=False)
    _component(db_session, project, "madrid-2", 2, active=False)
    current = _component(db_session, project, "madrid-3", 3, active=True)

    result = _sync(db_session, project, [_server(3)])

    assert result.errors == 0
    assert _history_owners(db_session) == [current.id] * 3


def test_history_of_a_still_existing_server_is_not_merged(db_session: Session) -> None:
    project = _project(db_session)
    other = _component(db_session, project, "madrid", 1, active=True)
    current = _component(db_session, project, "madrid-2", 2, active=True)

    _sync(db_session, project, [_server(1), _server(2)])

    assert sorted(_history_owners(db_session)) == sorted([other.id, current.id])


def test_takeover_needs_same_name_and_protocol() -> None:
    local = LocalVpnComponent(
        id=None, name="Madrid TCP", slug="madrid", check_type="openvpn", datagate_server_id=1
    )
    for server in (_server(2, "Madrid UDP", "udp"), _server(2, "Madrid TCP 2")):
        assert match_servers([server], [local], existing_server_ids={2}).matched == []
