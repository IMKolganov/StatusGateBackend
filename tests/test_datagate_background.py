"""Background DataGate import/sync: running state, 409 guard, final status, worker skip."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models.datagate_integration import DatagateIntegration
from app.models.project import Project
from app.schemas.datagate import DatagateImportRequest
from app.services.datagate import client as datagate_client
from app.services.datagate.client import DataGateApiError
from app.services.datagate.import_service import DatagateIntegrationService, is_sync_running
from app.services.datagate.secrets import encrypt_client_secret
from app.worker import __main__ as worker_main


@pytest.fixture(autouse=True)
def mock_wss_probe(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    probe = MagicMock(return_value=None)
    monkeypatch.setattr(datagate_client, "_manager_supports_wss", probe)
    return probe


def _integration(db_session: Session, slug: str, **overrides) -> tuple[Project, DatagateIntegration]:
    project = Project(name="DataGate", slug=slug, description=None, is_active=True)
    db_session.add(project)
    db_session.flush()
    integration = DatagateIntegration(
        project_id=project.id,
        base_url="https://api.datagateapp.com",
        client_id="cid",
        client_secret=encrypt_client_secret("sec"),
        is_enabled=True,
        **overrides,
    )
    db_session.add(integration)
    db_session.commit()
    return project, integration


def _service(db_session: Session, *, servers=None, error: Exception | None = None) -> DatagateIntegrationService:
    mock_client = MagicMock()
    if error is not None:
        mock_client.list_servers.side_effect = error
    else:
        mock_client.list_servers.return_value = servers or []
    mock_client.enrich_server.side_effect = lambda s: s
    service = DatagateIntegrationService(db_session)
    service._client = MagicMock(return_value=mock_client)  # type: ignore[method-assign]
    return service


class TestBeginBackgroundRun:
    def test_marks_running_and_blocks_second_run(self, db_session: Session) -> None:
        project, integration = _integration(db_session, "bg-begin")
        service = DatagateIntegrationService(db_session)

        batch_id = service.begin_background_run(project.id)

        db_session.refresh(integration)
        assert integration.last_sync_status == "running"
        assert integration.last_sync_batch_id == batch_id
        assert integration.last_sync_started_at is not None
        assert integration.last_sync_error is None
        assert is_sync_running(integration)

        with pytest.raises(HTTPException) as exc_info:
            service.begin_background_run(project.id)
        assert exc_info.value.status_code == 409

    def test_stale_running_state_does_not_block(self, db_session: Session) -> None:
        project, integration = _integration(
            db_session,
            "bg-stale",
            last_sync_status="running",
            last_sync_started_at=datetime.now(UTC) - timedelta(minutes=20),
        )
        assert not is_sync_running(integration)

        batch_id = DatagateIntegrationService(db_session).begin_background_run(project.id)

        db_session.refresh(integration)
        assert integration.last_sync_batch_id == batch_id
        assert is_sync_running(integration)

    def test_requires_integration(self, db_session: Session) -> None:
        project = Project(name="DataGate", slug="bg-none", description=None, is_active=True)
        db_session.add(project)
        db_session.commit()
        with pytest.raises(HTTPException) as exc_info:
            DatagateIntegrationService(db_session).begin_background_run(project.id)
        assert exc_info.value.status_code == 404


class TestExecuteBackgroundRun:
    def test_import_success_clears_running_without_touching_schedule(self, db_session: Session) -> None:
        project, integration = _integration(db_session, "bg-import-ok")
        service = _service(db_session)
        batch_id = service.begin_background_run(project.id)

        service.execute_background_run(
            project.id,
            batch_id,
            payload=DatagateImportRequest(import_new=False),
        )

        db_session.refresh(integration)
        assert integration.last_sync_status == "ok"
        assert integration.last_sync_error is None
        assert integration.last_sync_batch_id == batch_id
        assert integration.last_synced_at is None  # manual import must not shift the auto-sync schedule
        assert not is_sync_running(integration)

    def test_import_failure_is_recorded_not_raised(self, db_session: Session) -> None:
        project, integration = _integration(db_session, "bg-import-fail")
        service = _service(db_session, error=DataGateApiError("upstream down", status_code=503))
        batch_id = service.begin_background_run(project.id)

        service.execute_background_run(project.id, batch_id, payload=DatagateImportRequest())

        db_session.refresh(integration)
        assert integration.last_sync_status == "error"
        assert "upstream down" in (integration.last_sync_error or "")
        assert integration.last_sync_batch_id == batch_id
        assert not is_sync_running(integration)

    def test_sync_success_updates_schedule_and_keeps_batch(self, db_session: Session) -> None:
        project, integration = _integration(db_session, "bg-sync-ok")
        service = _service(db_session)
        batch_id = service.begin_background_run(project.id)

        service.execute_background_run(project.id, batch_id, payload=None)

        db_session.refresh(integration)
        assert integration.last_sync_status == "ok"
        assert integration.last_sync_batch_id == batch_id
        assert integration.last_synced_at is not None

    def test_sync_failure_is_recorded(self, db_session: Session) -> None:
        project, integration = _integration(db_session, "bg-sync-fail")
        service = _service(db_session, error=DataGateApiError("boom", status_code=502))
        batch_id = service.begin_background_run(project.id)

        service.execute_background_run(project.id, batch_id, payload=None)

        db_session.refresh(integration)
        assert integration.last_sync_status == "error"
        assert "boom" in (integration.last_sync_error or "")
        assert integration.last_sync_batch_id == batch_id

    def test_superseded_batch_does_not_overwrite_newer_run(self, db_session: Session) -> None:
        project, integration = _integration(db_session, "bg-superseded")
        service = _service(db_session)
        old_batch = service.begin_background_run(project.id)
        integration.last_sync_batch_id = UUID(int=1)  # a newer run took over after the old one went stale
        db_session.commit()

        service._finish_background_run(project.id, old_batch, status_value="error", error="late")

        db_session.refresh(integration)
        assert integration.last_sync_status == "running"
        assert integration.last_sync_batch_id == UUID(int=1)


class TestBackgroundApi:
    @staticmethod
    def _setup(client: TestClient, slug: str) -> dict:
        created = client.post(
            "/api/admin/projects",
            json={"name": "DataGate", "slug": slug, "description": None, "is_active": True},
        )
        assert created.status_code == 201, created.text
        project = created.json()["data"]
        upsert = client.put(
            f"/api/admin/projects/{project['id']}/datagate",
            json={
                "base_url": "https://api.datagateapp.com",
                "client_id": "cid",
                "client_secret": "super-secret",
                "monitor_cn_prefix": "statusgate",
                "is_enabled": True,
            },
        )
        assert upsert.status_code == 200, upsert.text
        return project

    @pytest.mark.parametrize("path,body", [("import/start", {"import_new": False}), ("sync/start", None)])
    def test_start_returns_202_and_integration_reports_running(
        self,
        client: TestClient,
        admin_headers: dict,
        monkeypatch: pytest.MonkeyPatch,
        path: str,
        body: dict | None,
    ) -> None:
        jobs: list[tuple] = []
        monkeypatch.setattr("app.api.routes.datagate._run_background_job", lambda *args: jobs.append(args))
        project = self._setup(client, f"bg-api-{path.split('/')[0]}")

        response = client.post(f"/api/admin/projects/{project['id']}/datagate/{path}", json=body)
        assert response.status_code == 202, response.text
        data = response.json()["data"]
        assert data["status"] == "running"
        assert len(jobs) == 1
        assert str(jobs[0][1]) == data["batch_id"]
        assert (jobs[0][2] is None) == (body is None)

        state = client.get(f"/api/admin/projects/{project['id']}/datagate").json()["data"]
        assert state["last_sync_status"] == "running"
        assert state["last_sync_batch_id"] == data["batch_id"]
        assert state["last_sync_started_at"] is not None

        again = client.post(f"/api/admin/projects/{project['id']}/datagate/{path}", json=body)
        assert again.status_code == 409, again.text
        assert len(jobs) == 1

    def test_import_start_requires_integration(self, client: TestClient, admin_headers: dict) -> None:
        created = client.post(
            "/api/admin/projects",
            json={"name": "DataGate", "slug": "bg-api-none", "description": None, "is_active": True},
        )
        project = created.json()["data"]
        response = client.post(
            f"/api/admin/projects/{project['id']}/datagate/import/start", json={"import_new": False}
        )
        assert response.status_code == 404


class TestWorkerSkipsRunning:
    def test_running_integration_is_not_due(self, db_session: Session) -> None:
        project, integration = _integration(
            db_session,
            "bg-worker",
            auto_sync_enabled=True,
        )
        assert project.id in worker_main._list_due_project_ids(db_session)

        DatagateIntegrationService(db_session).begin_background_run(project.id)
        assert project.id not in worker_main._list_due_project_ids(db_session)
