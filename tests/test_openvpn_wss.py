import re
import socket
import ssl
from datetime import UTC, datetime, timedelta
from threading import Thread

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from websockets.sync.server import serve

from app.services.openvpn_wss import OpenVpnWssBridge, loopback_profile


@pytest.fixture
def proxy_tls(tmp_path, monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(minutes=5))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    monkeypatch.setenv("SSL_CERT_FILE", str(cert_path))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    return context


@pytest.mark.parametrize("protocol", ["tcp-client", "udp"])
def test_openvpn_bridge_relays_binary_over_tls(protocol, proxy_tls):
    is_udp = protocol == "udp"
    path = "/api/proxy?mode=udp" if is_udp else "/api/proxy"
    received = []

    def proxy(ws):
        data = ws.recv(timeout=5)
        received.append((ws.request.path, data))
        ws.send(b"\x00\x03one\x00\x03two" if is_udp else b"onetwo")

    with serve(proxy, "127.0.0.1", 0, ssl=proxy_tls) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            profile = f"client\nproto {protocol}\nremote vpn.example.com 1194\n"
            bridge = OpenVpnWssBridge(profile, f"wss://localhost:{server.socket.getsockname()[1]}/api/proxy")
            try:
                match = re.search(r"^remote 127\.0\.0\.1 (\d+)$", bridge.config_text, re.M)
                assert match is not None
                endpoint = ("127.0.0.1", int(match[1]))
                with socket.socket(type=socket.SOCK_DGRAM if is_udp else socket.SOCK_STREAM) as local:
                    local.settimeout(5)
                    local.connect(endpoint)
                    local.sendall(b"hello")
                    if is_udp:
                        assert local.recv(64) == b"one"
                        assert local.recv(64) == b"two"
                    else:
                        with local.makefile("rb") as stream:
                            assert stream.read(6) == b"onetwo"
                assert received == [(path, b"\x00\x05hello" if is_udp else b"hello")]
            finally:
                bridge.close()
        finally:
            server.shutdown()
            thread.join()


def test_wss_profile_preserves_inline_data_and_rewrites_the_remote_protocol():
    profile = "client\nproto udp\nremote vpn.example.com 1194 tcp6-client\n<ca>\nremote keep-me\n</ca>\n"
    config, is_udp = loopback_profile(profile, 5678)
    assert not is_udp
    assert config == "proto tcp-client\nremote 127.0.0.1 5678\nclient\n<ca>\nremote keep-me\n</ca>\n"
