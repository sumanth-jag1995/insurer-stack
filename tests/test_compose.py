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
