import json
from pathlib import Path

import pytest
from mock_enterprise.auth import SCOPES

from scripts.gen_dev_env import generate_env, load_extra_clients, render_realm

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "infra" / "keycloak" / "toolgate-realm.template.json"


def test_generate_env_replaces_placeholders(tmp_path):
    ex = tmp_path / ".env.example"
    ex.write_text("A=change-me\nB=change-me\nC=fixed\n")
    env = generate_env(ex, tmp_path / ".env")
    assert (
        env["C"] == "fixed"
        and env["A"] != "change-me"
        and env["A"] != env["B"]
        and len(env["A"]) >= 32
    )
    assert (tmp_path / ".env").read_text().splitlines()[2] == "C=fixed"


def test_generate_env_refuses_overwrite(tmp_path):
    ex = tmp_path / ".env.example"
    ex.write_text("A=change-me\n")
    out = tmp_path / ".env"
    out.write_text("A=keep\n")
    with pytest.raises(FileExistsError):
        generate_env(ex, out)
    assert out.read_text() == "A=keep\n"
    env = generate_env(ex, out, overwrite=True)
    assert env["A"] != "keep"


def test_render_realm_fails_on_unresolved(tmp_path):
    t = tmp_path / "t.json"
    t.write_text('{"secret": "${MISSING}"}')
    with pytest.raises(ValueError):
        render_realm(t, tmp_path / "o.json", {})


def test_render_realm_substitutes(tmp_path):
    t = tmp_path / "t.json"
    t.write_text('{"secret": "${S}"}')
    render_realm(t, tmp_path / "o.json", {"S": "abc"})
    assert json.loads((tmp_path / "o.json").read_text()) == {"secret": "abc"}


def test_committed_template_has_no_literal_secrets():
    data = json.loads(TEMPLATE.read_text())
    secrets_ = [c["secret"] for c in data["clients"] if "secret" in c]
    assert secrets_ and all(s.startswith("${") and s.endswith("}") for s in secrets_)


def test_committed_template_renders_with_example_keys(tmp_path):
    env = generate_env(ROOT / ".env.example", tmp_path / ".env")
    out = tmp_path / "realm.json"
    render_realm(TEMPLATE, out, env)
    rendered = json.loads(out.read_text())
    assert rendered["realm"] == "toolgate"
    assert "${" not in out.read_text()


def test_committed_template_client_default_scopes_are_exact():
    data = json.loads(TEMPLATE.read_text())
    got = {c["clientId"]: set(c["defaultClientScopes"]) for c in data["clients"]}
    assert got["core-read"] == {
        "members:read",
        "policies:read",
        "claims:read",
        "payments:read",
        "comms:read",
    }
    assert got["core-write"] == {"claims:write", "members:write"}
    assert got["comms"] == {"comms:write"}


def test_policy_servicing_login_is_exact_and_dev_tester_can_call_it():
    realm = json.loads(TEMPLATE.read_text())
    clients = {c["clientId"]: c for c in realm["clients"]}
    assert sorted(clients["policy-servicing"]["defaultClientScopes"]) == sorted(
        [
            "members:read",
            "policies:read",
            "policies:write",
            "members:write",
            "comms:write",
        ]
    )
    assert clients["dev-tester"]["defaultClientScopes"] == []
    audiences = {
        m["config"]["included.custom.audience"]
        for m in clients["dev-tester"]["protocolMappers"]
    }
    assert audiences == {
        "core-read",
        "core-write",
        "comms",
        "policy-servicing",
        "claims-processing",
    }
    scopes = {s["name"]: s for s in realm["clientScopes"]}
    assert scopes["policies:write"] == {
        **scopes["members:write"],
        "name": "policies:write",
    }


def test_claims_processing_and_document_portal_logins_are_exact():
    realm = json.loads(TEMPLATE.read_text())
    clients = {c["clientId"]: c for c in realm["clients"]}
    like = clients["policy-servicing"]
    for client_id, secret, scopes in (
        (
            "claims-processing",
            "${CLAIMS_PROCESSING_CLIENT_SECRET}",
            ["documents:read", "payments:write", "comms:write"],
        ),
        (
            "document-portal",
            "${DOCUMENT_PORTAL_CLIENT_SECRET}",
            ["documents:write", "documents:original"],
        ),
    ):
        # Equal to a login with no mappers of its own, so no tool server's audience.
        assert clients[client_id] == {
            **like,
            "clientId": client_id,
            "name": client_id,
            "secret": secret,
            "defaultClientScopes": scopes,
        }


def test_every_scope_the_insurer_checks_gives_its_audience_and_no_other():
    scopes = {s["name"]: s for s in json.loads(TEMPLATE.read_text())["clientScopes"]}
    assert set(scopes) == set(SCOPES)
    like = scopes["members:write"]
    assert [
        m["config"]["included.custom.audience"] for m in like["protocolMappers"]
    ] == ["mock-enterprise"]
    for name, scope in scopes.items():
        assert scope == {**like, "name": name}


def test_add_missing_gives_a_v0_2_env_the_two_new_logins(tmp_path):
    out = tmp_path / ".env"
    before = (
        "# local\nPOSTGRES_PASSWORD=keep-1\nKEYCLOAK_ADMIN_PASSWORD=keep-2\n"
        "CORE_READ_CLIENT_SECRET=keep-3\nCORE_WRITE_CLIENT_SECRET=keep-4\n"
        "COMMS_CLIENT_SECRET=keep-5\nPOLICY_SERVICING_CLIENT_SECRET=keep-6\n"
        "STACK_ADMIN_TOKEN=keep-7\nSTACK_READER_PASSWORD=keep-8\n"
        "DEV_TESTER_CLIENT_SECRET=keep-9\nMINE=keep-10\n"
    )
    out.write_text(before)
    env = generate_env(ROOT / ".env.example", out, add_missing=True)
    added = ("CLAIMS_PROCESSING_CLIENT_SECRET", "DOCUMENT_PORTAL_CLIENT_SECRET")
    assert out.read_text() == before + "".join(f"{k}={env[k]}\n" for k in added)
    assert env[added[0]] != env[added[1]]
    assert all(len(env[k]) >= 32 for k in added)


def test_generate_env_add_missing_keeps_existing_and_appends_new(tmp_path):
    ex = tmp_path / ".env.example"
    ex.write_text("A=change-me\nB=change-me\nC=fixed\n")
    out = tmp_path / ".env"
    out.write_text("# local\nA=keep-a\n")
    env = generate_env(ex, out, add_missing=True)
    lines = out.read_text().splitlines()
    assert lines[:2] == ["# local", "A=keep-a"]
    assert env["A"] == "keep-a"
    assert env["C"] == "fixed"
    assert env["B"] != "change-me" and len(env["B"]) >= 32
    assert lines[2:] == [f"B={env['B']}", "C=fixed"]


def test_generate_env_add_missing_is_idempotent(tmp_path):
    ex = tmp_path / ".env.example"
    ex.write_text("A=change-me\n")
    out = tmp_path / ".env"
    first = generate_env(ex, out, add_missing=True)  # no .env yet: creates it
    before = out.read_text()
    again = generate_env(ex, out, add_missing=True)
    assert again == first and out.read_text() == before


def test_generate_env_add_missing_handles_missing_trailing_newline(tmp_path):
    ex = tmp_path / ".env.example"
    ex.write_text("A=change-me\nB=fixed\n")
    out = tmp_path / ".env"
    out.write_text("A=keep")
    generate_env(ex, out, add_missing=True)
    assert out.read_text().splitlines() == ["A=keep", "B=fixed"]


def test_generate_env_add_missing_and_overwrite_are_exclusive(tmp_path):
    ex = tmp_path / ".env.example"
    ex.write_text("A=change-me\n")
    with pytest.raises(ValueError):
        generate_env(ex, tmp_path / ".env", overwrite=True, add_missing=True)


def test_main_add_missing_flag_keeps_existing_env(tmp_path, monkeypatch, capsys):
    import scripts.gen_dev_env as gen

    (tmp_path / "infra" / "keycloak").mkdir(parents=True)
    (tmp_path / "infra" / "keycloak" / "toolgate-realm.template.json").write_text(
        '{"a": "${A}", "b": "${B}"}'
    )
    (tmp_path / ".env.example").write_text("A=change-me\nB=change-me\n")
    (tmp_path / ".env").write_text("A=keep-a\n")
    monkeypatch.setattr(gen, "_ROOT", tmp_path)
    with pytest.raises(SystemExit):
        gen.main([])
    gen.main(["--add-missing"])
    env = dict(
        line.split("=", 1) for line in (tmp_path / ".env").read_text().splitlines()
    )
    assert env["A"] == "keep-a" and len(env["B"]) >= 32
    rendered = json.loads(
        (tmp_path / "infra/keycloak/generated/toolgate-realm.json").read_text()
    )
    assert rendered == {"a": "keep-a", "b": env["B"]}
    assert env["B"] not in capsys.readouterr().out


def _clients_file(tmp_path, data):
    p = tmp_path / "clients.json"
    p.write_text(json.dumps(data))
    return p


def test_generate_env_merges_examples_in_order(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_text("A=change-me\n")
    b.write_text("B=fixed\n")
    env = generate_env([a, b], tmp_path / ".env")
    assert list(env) == ["A", "B"] and env["B"] == "fixed"


def test_generate_env_duplicate_key_across_examples_is_an_error(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_text("A=change-me\n")
    b.write_text("A=other\n")
    with pytest.raises(ValueError, match=r"already defined .*\['A'\]"):
        generate_env([a, b], tmp_path / ".env")
    assert not (tmp_path / ".env").exists()


def test_generate_env_duplicate_key_behind_a_bom_is_an_error(tmp_path):
    first, extra = tmp_path / "first", tmp_path / "extra"
    first.write_text("A=1\n")
    extra.write_bytes(b"\xef\xbb\xbfA=2\n")
    with pytest.raises(ValueError, match=r"already defined .*\['A'\]"):
        generate_env([first, extra], tmp_path / ".env")


def test_render_realm_appends_extra_clients(tmp_path):
    t = tmp_path / "t.json"
    t.write_text('{"clients": [{"clientId": "base"}]}')
    extra = load_extra_clients(
        _clients_file(tmp_path, [{"clientId": "mine", "secret": "${S}"}])
    )
    render_realm(t, tmp_path / "o.json", {"S": "abc"}, extra)
    assert json.loads((tmp_path / "o.json").read_text())["clients"] == [
        {"clientId": "base"},
        {"clientId": "mine", "secret": "abc"},
    ]


def test_render_realm_rejects_client_already_in_base(tmp_path):
    t = tmp_path / "t.json"
    t.write_text('{"clients": [{"clientId": "base"}]}')
    with pytest.raises(ValueError, match="base"):
        render_realm(t, tmp_path / "o.json", {}, [{"clientId": "base"}])
    assert not (tmp_path / "o.json").exists()


@pytest.mark.parametrize(
    "data", [{"clientId": "x"}, [{"name": "x"}], ["x"], [{"clientId": "x"}] * 2]
)
def test_load_extra_clients_rejects_bad_files(tmp_path, data):
    with pytest.raises(ValueError):
        load_extra_clients(_clients_file(tmp_path, data))


def _fake_root(tmp_path, monkeypatch):
    import scripts.gen_dev_env as gen

    (tmp_path / "infra" / "keycloak").mkdir(parents=True)
    (tmp_path / "infra" / "keycloak" / "toolgate-realm.template.json").write_text(
        '{"a": "${A}", "clients": [{"clientId": "base"}]}'
    )
    (tmp_path / ".env.example").write_text("A=change-me\n")
    monkeypatch.setattr(gen, "_ROOT", tmp_path)
    return gen


def test_main_existing_env_without_add_missing_exits_with_a_message(
    tmp_path, monkeypatch
):
    gen = _fake_root(tmp_path, monkeypatch)
    env = tmp_path / ".env"
    env.write_text("A=keep\n")
    before = env.read_bytes()
    with pytest.raises(SystemExit) as err:
        gen.main([])
    assert "--add-missing" in str(err.value)  # a message, not a traceback
    assert env.read_bytes() == before


def test_main_replaces_the_empty_folder_docker_left_at_the_realm_path(
    tmp_path, monkeypatch
):
    gen = _fake_root(tmp_path, monkeypatch)
    realm = tmp_path / "infra/keycloak/generated/toolgate-realm.json"
    realm.mkdir(parents=True)  # some Docker hosts create a missing bind source
    gen.main([])
    assert json.loads(realm.read_text())["clients"] == [{"clientId": "base"}]


def test_main_with_bad_clients_writes_nothing(tmp_path, monkeypatch):
    gen = _fake_root(tmp_path, monkeypatch)
    bad = _clients_file(tmp_path, [{"name": "x"}])
    out = tmp_path / "project.env"
    with pytest.raises(ValueError):
        gen.main(["--extra-clients", str(bad), "--env-out", str(out)])
    assert not out.exists()
    assert not (tmp_path / "infra/keycloak/generated").exists()


@pytest.mark.parametrize(
    "client", [{"clientId": "base"}, {"clientId": "mine", "secret": "${NOPE}"}]
)
def test_main_render_error_leaves_env_and_realm_untouched(
    tmp_path, monkeypatch, client
):
    gen = _fake_root(tmp_path, monkeypatch)
    (tmp_path / ".env.example").write_text("A=change-me\nB=change-me\n")
    out = tmp_path / "project.env"
    out.write_text("A=keep\n")
    realm = tmp_path / "infra/keycloak/generated/toolgate-realm.json"
    realm.parent.mkdir()
    realm.write_text("old")
    clients = _clients_file(tmp_path, [client])
    with pytest.raises(ValueError):
        gen.main(
            ["--add-missing", "--extra-clients", str(clients), "--env-out", str(out)]
        )
    assert out.read_text() == "A=keep\n" and realm.read_text() == "old"


def test_main_extra_inputs_keep_existing_project_env(tmp_path, monkeypatch, capsys):
    gen = _fake_root(tmp_path, monkeypatch)
    ex = tmp_path / "project.env.example"
    ex.write_text("MINE=change-me\nNEW=change-me\n")
    out = tmp_path / "project.env"
    out.write_text("MINE=keep\n")
    gen.main(["--add-missing", "--extra-env-example", str(ex), "--env-out", str(out)])
    lines = out.read_text().splitlines()
    assert lines[0] == "MINE=keep"
    assert any(x.startswith("NEW=") for x in lines)
    assert "keep" not in capsys.readouterr().out
    assert not (tmp_path / ".env").exists()


def test_main_resolves_relative_paths_against_cwd(tmp_path, monkeypatch):
    gen = _fake_root(tmp_path / "stack", monkeypatch)
    project = tmp_path / "project"
    project.mkdir()
    (project / "extra.example").write_text("S=change-me\n")
    _clients_file(project, [{"clientId": "mine", "secret": "${S}"}])
    monkeypatch.chdir(project)
    gen.main(
        [
            "--extra-env-example",
            "extra.example",
            "--extra-clients",
            "clients.json",
            "--env-out",
            ".env",
        ]
    )
    assert (project / ".env").exists()
    realm = tmp_path / "stack/infra/keycloak/generated/toolgate-realm.json"
    ids = [c["clientId"] for c in json.loads(realm.read_text())["clients"]]
    assert ids == ["base", "mine"]


def test_base_realm_and_env_hold_only_stack_entries():
    ids = {c["clientId"] for c in json.loads(TEMPLATE.read_text())["clients"]}
    assert ids == {
        "core-read",
        "core-write",
        "comms",
        "policy-servicing",
        "claims-processing",
        "document-portal",
        "dev-tester",
    }
    keys = [x.split("=")[0] for x in (ROOT / ".env.example").read_text().split()]
    assert keys == [
        "POSTGRES_PASSWORD",
        "KEYCLOAK_ADMIN_PASSWORD",
        "CORE_READ_CLIENT_SECRET",
        "CORE_WRITE_CLIENT_SECRET",
        "COMMS_CLIENT_SECRET",
        "POLICY_SERVICING_CLIENT_SECRET",
        "CLAIMS_PROCESSING_CLIENT_SECRET",
        "DOCUMENT_PORTAL_CLIENT_SECRET",
        "STACK_ADMIN_TOKEN",
        "STACK_READER_PASSWORD",
        "DEV_TESTER_CLIENT_SECRET",
    ]


def _project(tmp_path, monkeypatch, env_text, client):
    """Fake stack plus a project env, a clients file and an existing realm file."""
    gen = _fake_root(tmp_path, monkeypatch)
    out = tmp_path / "project.env"
    out.write_bytes(env_text.encode())
    realm = tmp_path / "infra/keycloak/generated/toolgate-realm.json"
    realm.parent.mkdir()
    realm.write_bytes(b"old realm\n")
    clients = _clients_file(tmp_path, [client])
    argv = ["--add-missing", "--extra-clients", str(clients), "--env-out", str(out)]
    return gen, argv, out, realm


def _assert_rejected(gen, argv, out, realm, capsys, value):
    before = out.read_bytes(), realm.read_bytes()
    with pytest.raises(ValueError) as err:
        gen.main(argv)
    assert (out.read_bytes(), realm.read_bytes()) == before
    assert value not in str(err.value)
    assert value not in capsys.readouterr().out
    return str(err.value)


@pytest.mark.parametrize(
    "value",
    ['"quoted-dummy"', "'quoted-dummy'", "back\\slash-dummy", "spaced dummy # note"],
    ids=["double-quoted", "single-quoted", "backslash", "space-and-hash"],
)
def test_main_rejects_unsafe_realm_value(tmp_path, monkeypatch, capsys, value):
    client = {"clientId": "mine", "secret": "${S}"}
    project = _project(tmp_path, monkeypatch, f"S={value}\n", client)
    message = _assert_rejected(*project, capsys, value)
    assert message.startswith("S:") and "unquoted" in message
    assert "dummy" not in message


def test_main_rejects_placeholder_client_id_resolving_to_base_id(
    tmp_path, monkeypatch, capsys
):
    client = {"clientId": "${S}"}
    project = _project(tmp_path, monkeypatch, "S=base\n", client)
    message = _assert_rejected(*project, capsys, "base")
    assert "${S}" in message


def test_main_allows_unsafe_value_the_realm_does_not_use(tmp_path, monkeypatch):
    client = {"clientId": "mine"}
    gen, argv, out, realm = _project(
        tmp_path, monkeypatch, 'UNUSED="a b # c\\d"\n', client
    )
    gen.main(argv)
    assert out.read_text().splitlines()[0] == 'UNUSED="a b # c\\d"'
    ids = [c["clientId"] for c in json.loads(realm.read_text())["clients"]]
    assert ids == ["base", "mine"]
