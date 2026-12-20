"""Unit tests for DataGate matcher and client helpers (no live API)."""

from __future__ import annotations

import base64
from uuid import uuid4

import httpx
import pytest

from app.services.datagate.client import DataGateApiError, DataGateClient, DataGateServer, parse_ovpn_endpoint
from app.services.datagate.matcher import (
    LocalVpnComponent,
    match_servers,
    monitor_common_name,
    normalize_name,
    removed_linked_components,
    score_pair,
)
from app.services.datagate.url_validation import validate_datagate_base_url


def test_normalize_name_strips_emoji_and_tokens():
    assert normalize_name("🇳🇴 Norway 1 openvpn") == "norway 1"
    assert normalize_name("Helsinki 1 openvpn tcp") == "helsinki 1"


def test_monitor_common_name():
    assert monitor_common_name("statusgate", "datagate", 12) == "statusgate-datagate-12"


def test_parse_ovpn_endpoint():
    text = "client\nproto tcp\nremote vpn.example.com 443\n"
    assert parse_ovpn_endpoint(text) == {"host": "vpn.example.com", "port": 443, "proto": "tcp"}


def test_score_pair_matches_name_type_proto_and_host():
    server = DataGateServer(
        id=1,
        server_type=0,
        server_name="Norway 1",
        host="vpn.example.com",
        port=443,
        proto="tcp",
    )
    component = LocalVpnComponent(
        id=uuid4(),
        name="🇳🇴 Norway 1 openvpn",
        slug="norway-1-openvpn",
        check_type="openvpn",
        config_text="client\nproto tcp\nremote vpn.example.com 443\n",
    )
    score, endpoint_match = score_pair(server, component)
    assert endpoint_match is True
    assert score >= 40


def test_score_pair_rejects_type_mismatch():
    server = DataGateServer(id=1, server_type=1, server_name="Norway 1 xray")
    component = LocalVpnComponent(
        id=uuid4(),
        name="Norway 1 openvpn",
        slug="norway-1",
        check_type="openvpn",
    )
    score, _ = score_pair(server, component)
    assert score == 0


def test_match_servers_prefers_already_linked():
    sid = uuid4()
    server = DataGateServer(id=7, server_type=0, server_name="Cyprus", host="cy.example.com", proto="udp")
    other = DataGateServer(id=8, server_type=0, server_name="Cyprus", host="cy.example.com", proto="udp")
    linked = LocalVpnComponent(
        id=sid,
        name="Old Cyprus Name",
        slug="cyprus",
        check_type="openvpn",
        datagate_server_id=7,
        config_text="proto udp\nremote cy.example.com 1194\n",
    )
    buckets = match_servers([server, other], [linked])
    assert len(buckets.matched) == 1
    assert buckets.matched[0].already_linked is True
    assert buckets.matched[0].server.id == 7
    assert buckets.matched[0].name_differs is True
    assert len(buckets.new_servers) == 1
    assert buckets.new_servers[0].id == 8


def test_match_servers_fuzzy_by_host_and_name():
    server = DataGateServer(
        id=3,
        server_type=0,
        server_name="Helsinki 1",
        host="hel.example.com",
        port=443,
        proto="tcp",
    )
    component = LocalVpnComponent(
        id=uuid4(),
        name="Helsinki 1 openvpn tcp",
        slug="helsinki-3-openvpn",
        check_type="openvpn",
        config_text="proto tcp\nremote hel.example.com 443\n",
    )
    buckets = match_servers([server], [component])
    assert len(buckets.matched) == 1
    assert buckets.matched[0].component.slug == "helsinki-3-openvpn"
    assert buckets.new_servers == []


def test_datagate_client_token_and_list_servers(monkeypatch: pytest.MonkeyPatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/token":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "message": "Success",
                    "data": {"token": "tok-1", "expiration": "2099-01-01T00:00:00+00:00"},
                },
            )
        if request.url.path == "/api/v3/open-vpn-servers/get-all":
            assert request.headers.get("Authorization") == "Bearer tok-1"
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "message": "Success",
                    "data": {
                        "vpnServers": [
                            {
                                "id": 1,
                                "serverType": 0,
                                "serverName": "Norway 1",
                                "apiUrl": "https://n1.example.com:9443/",
                                "isEnableWss": True,
                                "isOnline": True,
                                "isDisabled": False,
                                "tags": ["tcp"],
                            }
                        ]
                    },
                },
            )
        return httpx.Response(404, json={"success": False, "message": "not found"})

    transport = httpx.MockTransport(handler)
    client = DataGateClient(
        "https://api.example.com",
        "cid",
        "secret",
        transport=transport,
    )
    servers = client.list_servers()
    assert len(servers) == 1
    assert servers[0].server_name == "Norway 1"
    assert servers[0].check_type == "openvpn"
    assert servers[0].host == "n1.example.com"
    assert servers[0].is_enable_wss

    def manager(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://n1.example.com:9443/api/proxy"
        assert "Authorization" not in request.headers
        return httpx.Response(400, text="WebSocket request required")

    with httpx.Client(transport=httpx.MockTransport(manager)) as manager_client:
        monkeypatch.setattr(httpx, "stream", manager_client.stream)
        assert servers[0].preferred_wss_url() == "wss://n1.example.com:9443/api/proxy"


def test_datagate_client_download_decodes_base64():
    payload = b"client\nproto tcp\n"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/token":
            return httpx.Response(
                200,
                json={"success": True, "message": "ok", "data": {"token": "t", "expiration": "2099-01-01T00:00:00Z"}},
            )
        if request.url.path.endswith("/download-file-by-cn"):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "message": "ok",
                    "data": {"content": base64.b64encode(payload).decode("ascii"), "fileSizeBytes": len(payload)},
                },
            )
        return httpx.Response(404, json={"success": False, "message": "missing"})

    client = DataGateClient("https://api.example.com", "c", "s", transport=httpx.MockTransport(handler))
    text = client.download_by_cn(vpn_server_id=1, common_name="statusgate-demo-1", xray=False)
    assert "proto tcp" in text


def test_ensure_config_text_does_not_issue_on_server_error():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/api/auth/token":
            return httpx.Response(
                200,
                json={"success": True, "message": "ok", "data": {"token": "t", "expiration": "2099-01-01T00:00:00Z"}},
            )
        if request.url.path.endswith("/download-file-by-cn"):
            return httpx.Response(503, json={"success": False, "message": "unavailable"})
        return httpx.Response(200, json={"success": True, "message": "ok", "data": {}})

    client = DataGateClient("https://api.example.com", "c", "s", transport=httpx.MockTransport(handler))
    with pytest.raises(DataGateApiError, match="unavailable"):
        client.ensure_config_text(
            vpn_server_id=1,
            common_name="statusgate-demo-1",
            external_id="statusgate:x",
            xray=False,
        )
    assert not any(path.endswith("/add") for path in calls)


def test_ensure_config_text_issues_after_not_found():
    issued = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/token":
            return httpx.Response(
                200,
                json={"success": True, "message": "ok", "data": {"token": "t", "expiration": "2099-01-01T00:00:00Z"}},
            )
        if request.url.path.endswith("/download-file-by-cn"):
            if issued["count"] == 0:
                return httpx.Response(404, json={"success": False, "message": "missing"})
            payload = b"client\nproto udp\n"
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "message": "ok",
                    "data": {"content": base64.b64encode(payload).decode("ascii"), "fileSizeBytes": len(payload)},
                },
            )
        if request.url.path.endswith("/get-all/1"):
            return httpx.Response(200, json={"success": True, "message": "ok", "data": {"issuedOvpnFiles": []}})
        if request.url.path.endswith("/add"):
            issued["count"] += 1
            return httpx.Response(
                200,
                json={"success": True, "message": "ok", "data": {"issuedOvpnFile": {"id": 99, "commonName": "cn-1"}}},
            )
        if request.url.path.endswith("/download-file"):
            payload = b"client\nproto udp\n"
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "message": "ok",
                    "data": {"content": base64.b64encode(payload).decode("ascii"), "fileSizeBytes": len(payload)},
                },
            )
        return httpx.Response(404, json={"success": False, "message": "nope"})

    client = DataGateClient("https://api.example.com", "c", "s", transport=httpx.MockTransport(handler))
    text = client.ensure_config_text(
        vpn_server_id=1,
        common_name="cn-1",
        external_id="statusgate:x",
        xray=False,
    )
    assert "proto udp" in text
    assert issued["count"] == 1


def test_validate_datagate_base_url_allowlist():
    assert validate_datagate_base_url("https://api.datagateapp.com/") == "https://api.datagateapp.com"
    assert validate_datagate_base_url("http://localhost:5581") == "http://localhost:5581"
    with pytest.raises(ValueError, match="not allowed"):
        validate_datagate_base_url("https://evil.example")
    with pytest.raises(ValueError, match="https"):
        validate_datagate_base_url("http://api.datagateapp.com")


def test_encrypt_decrypt_client_secret_roundtrip():
    from app.services.datagate.secrets import decrypt_client_secret, encrypt_client_secret, is_encrypted_secret

    stored = encrypt_client_secret("raw-secret")
    assert is_encrypted_secret(stored)
    assert "raw-secret" not in stored
    assert decrypt_client_secret(stored) == "raw-secret"
    # Legacy plaintext rows still work.
    assert decrypt_client_secret("legacy-plain") == "legacy-plain"


def test_preferred_new_slug_includes_server_id():
    from app.services.datagate.import_service import _preferred_new_slug
    from app.services.datagate.client import DataGateServer

    server = DataGateServer(id=42, server_type=0, server_name="Norway 1 UDP", proto="udp")
    assert _preferred_new_slug(server) == "norway-1-udp-dg42"


def test_score_pair_rejects_tcp_udp_cross_link():
    udp_server = DataGateServer(id=1, server_type=0, server_name="Norway 1 udp", proto="udp", host="n1.example.com")
    tcp_local = LocalVpnComponent(
        id=uuid4(),
        name="🇳🇴 Norway 1 tcp",
        slug="norway-1-tcp",
        check_type="openvpn",
        config_text="proto tcp\nremote n1.example.com 443\n",
    )
    score, _ = score_pair(udp_server, tcp_local)
    assert score == 0


def test_match_servers_keeps_tcp_and_udp_siblings_separate():
    tcp_local = LocalVpnComponent(
        id=uuid4(),
        name="🇳🇴 Norway 1 tcp",
        slug="norway-1-tcp",
        check_type="openvpn",
        config_text="proto tcp\nremote n1.example.com 443\n",
    )
    # Existing service without "udp" in the title — still must match udp server via config proto.
    helsinki = LocalVpnComponent(
        id=uuid4(),
        name="🇫🇮 Helsinki 1",
        slug="helsinki-1",
        check_type="openvpn",
        config_text="proto udp\nremote hel.example.com 1194\n",
    )
    tcp_server = DataGateServer(
        id=10, server_type=0, server_name="🇳🇴 Norway 1 tcp", host="n1.example.com", port=443, proto="tcp"
    )
    udp_server = DataGateServer(
        id=11, server_type=0, server_name="🇳🇴 Norway 1 udp", host="n1.example.com", port=1194, proto="udp"
    )
    hel_server = DataGateServer(
        id=12, server_type=0, server_name="🇫🇮 Helsinki 1 udp", host="hel.example.com", port=1194, proto="udp"
    )
    buckets = match_servers([tcp_server, udp_server, hel_server], [tcp_local, helsinki])
    by_server = {m.server.id: m.component.id for m in buckets.matched}
    assert by_server[10] == tcp_local.id
    assert by_server[12] == helsinki.id
    assert 11 in {s.id for s in buckets.new_servers}
    assert len(buckets.matched) == 2


def test_match_servers_breaks_incompatible_existing_link():
    """Wrong historical link (tcp server → udp service) must rematch, not create a duplicate."""
    local = LocalVpnComponent(
        id=uuid4(),
        name="🇫🇮 Helsinki 1",
        slug="helsinki-1",
        check_type="openvpn",
        config_text="proto udp\nremote hel.example.com 1194\n",
        datagate_server_id=99,
    )
    wrong = DataGateServer(id=99, server_type=0, server_name="Other tcp", host="other.example.com", proto="tcp")
    right = DataGateServer(
        id=12, server_type=0, server_name="🇫🇮 Helsinki 1 udp", host="hel.example.com", port=1194, proto="udp"
    )
    buckets = match_servers([wrong, right], [local])
    assert len(buckets.matched) == 1
    assert buckets.matched[0].server.id == 12
    assert buckets.matched[0].already_linked is False
    assert buckets.new_servers[0].id == 99


def test_match_servers_does_not_reassign_already_linked_component():
    """Partial selection must not steal a component linked to an omitted server."""
    linked = LocalVpnComponent(
        id=uuid4(),
        name="Helsinki 1 openvpn tcp",
        slug="helsinki-1",
        check_type="openvpn",
        datagate_server_id=1,
        config_text="proto tcp\nremote hel.example.com 443\n",
    )
    selected = DataGateServer(
        id=2,
        server_type=0,
        server_name="Helsinki 1",
        host="hel.example.com",
        port=443,
        proto="tcp",
    )
    buckets = match_servers([selected], [linked])
    assert buckets.matched == []
    assert buckets.new_servers[0].id == 2
    assert buckets.unmatched_local[0].datagate_server_id == 1


def test_removed_linked_components_only_missing_ids():
    kept = LocalVpnComponent(
        id=uuid4(),
        name="Cyprus",
        slug="cyprus",
        check_type="openvpn",
        datagate_server_id=1,
    )
    gone = LocalVpnComponent(
        id=uuid4(),
        name="Helsinki 2",
        slug="helsinki-2",
        check_type="openvpn",
        datagate_server_id=87,
    )
    never = LocalVpnComponent(
        id=uuid4(),
        name="Manual",
        slug="manual",
        check_type="openvpn",
        datagate_server_id=None,
    )
    removed = removed_linked_components([kept, gone, never], {1, 94})
    assert [c.slug for c in removed] == ["helsinki-2"]


def test_import_request_delete_wins_over_deactivate():
    from app.schemas.datagate import DatagateImportRequest

    payload = DatagateImportRequest(deactivate_removed=True, delete_removed=True)
    assert payload.delete_removed is True
    assert payload.deactivate_removed is False
