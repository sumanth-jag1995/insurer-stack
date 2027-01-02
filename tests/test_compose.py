import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _compose() -> dict:
    text = (ROOT / "infra" / "docker-compose.yml").read_text(encoding="utf-8")
    return yaml.safe_load(text)


def test_keycloak_mounts_the_realm_file_and_never_creates_it():
    mount = _compose()["services"]["keycloak"]["volumes"][0]
    assert mount["source"] == "./keycloak/generated/toolgate-realm.json"
    assert mount["target"] == "/opt/keycloak/data/import/toolgate-realm.json"
    assert mount["read_only"] is True
    assert mount["bind"]["create_host_path"] is False


def test_policy_servicing_is_off_by_default_and_set_up_like_comms():
    services = _compose()["services"]
    server, comms = services["policy-servicing"], services["comms"]
    assert server["profiles"] == ["servicing"]
    assert server["ports"] == ["127.0.0.1:8104:8104"]
    assert set(server["environment"]) == set(comms["environment"])
    assert server["environment"]["CLIENT_ID"] == "policy-servicing"
    assert server["command"][-1] == "toolgate_mcp_servers.policy_servicing"


def test_claims_processing_is_off_by_default_and_set_up_like_policy_servicing():
    services = _compose()["services"]
    like = json.dumps(services["policy-servicing"])
    for old, new in (
        ("policy-servicing", "claims-processing"),
        ("policy_servicing", "claims_processing"),
        ("POLICY_SERVICING", "CLAIMS_PROCESSING"),
        ("8104", "8105"),
        ('["servicing"]', '["claims"]'),
    ):
        assert old in like
        like = like.replace(old, new)
    assert services["claims-processing"] == json.loads(like)
    assert services["claims-processing"]["profiles"] == ["claims"]
    assert services["claims-processing"]["ports"] == ["127.0.0.1:8105:8105"]


def test_mock_api_block_is_the_one_v0_2_0_shipped():
    assert _compose()["services"]["mock-api"] == {
        "build": {
            "context": "..",
            "dockerfile": "services/mock-enterprise/Dockerfile",
        },
        "environment": {
            "JWT_ISSUER": "http://localhost:8080/realms/toolgate",
            "JWKS_URL": "http://keycloak:8080/realms/toolgate/protocol/openid-connect/certs",
            "DATABASE_URL": "postgresql+asyncpg://postgres:${POSTGRES_PASSWORD}@postgres:5432/toolgate",
        },
        "command": [
            "/bin/sh",
            "-c",
            "python -m mock_enterprise.seed --reset && exec python -m mock_enterprise.app",
        ],
        "ports": ["127.0.0.1:8000:8000"],
        "depends_on": {
            "postgres": {"condition": "service_healthy"},
            "keycloak": {"condition": "service_healthy"},
        },
        "healthcheck": {
            "test": [
                "CMD",
                "python",
                "-c",
                "import socket; socket.create_connection(('127.0.0.1', 8000), 2).close()",
            ],
            "interval": "3s",
            "timeout": "3s",
            "retries": 20,
        },
    }


def test_the_portal_login_reaches_no_service():
    text = json.dumps(_compose())
    assert "DOCUMENT_PORTAL" not in text
    assert "document-portal" not in text
    services = _compose()["services"]
    assert [n for n, s in services.items() if "CLAIMS_PROCESSING_" in str(s)] == [
        "claims-processing"
    ]


def test_admin_is_off_by_default_and_published_on_localhost_only():
    services = _compose()["services"]
    admin = services["admin"]
    assert admin["profiles"] == ["admin"]
    assert admin["ports"] == ["127.0.0.1:8010:8010"]
    assert admin["build"] == services["mock-api"]["build"]
    assert admin["command"] == ["python", "-m", "mock_enterprise.admin_app"]
    assert "8010" in str(admin["healthcheck"]["test"])
    assert set(admin["environment"]) == {
        "DATABASE_URL",
        "ADMIN_TOKEN",
        "READER_DB_PASSWORD",
    }


def test_admin_shares_a_network_with_postgres_only():
    compose = _compose()
    services = compose["services"]
    assert services["admin"]["networks"] == ["admin-db"]
    assert services["postgres"]["networks"] == ["default", "admin-db"]
    joined = {
        name for name, s in services.items() if "admin-db" in s.get("networks", [])
    }
    assert joined == {"admin", "postgres"}
    # An internal network would stop the port being published.
    assert not (compose["networks"]["admin-db"] or {}).get("internal")
    for name, service in services.items():
        assert "network_mode" not in service, name


def test_only_admin_receives_the_admin_token_and_reader_password():
    services = _compose()["services"]
    for key in ("STACK_ADMIN_TOKEN", "STACK_READER_PASSWORD"):
        assert [n for n, s in services.items() if key in str(s)] == ["admin"]
        assert f"${{{key}:?run scripts/gen_dev_env.py}}" in str(services["admin"])
