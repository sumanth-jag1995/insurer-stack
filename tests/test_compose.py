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


def test_mock_api_variables_and_command_are_unchanged():
    api = _compose()["services"]["mock-api"]
    assert set(api["environment"]) == {"JWT_ISSUER", "JWKS_URL", "DATABASE_URL"}
    assert api["command"] == [
        "/bin/sh",
        "-c",
        "python -m mock_enterprise.seed --reset && exec python -m mock_enterprise.app",
    ]
