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
