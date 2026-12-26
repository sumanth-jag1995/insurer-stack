# insurer-stack v0.1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Move the insurer's data, services and agent out of Toolgate into a runnable, versioned `insurer-stack` repo, and switch Toolgate over to it with no change in behaviour.

**Architecture:** A history-filtered clone of Toolgate becomes `insurer-stack`, which owns the shared Compose services and base Keycloak config. A consumer clones a pinned tag into a gitignored `.stack/`, includes its Compose file, and passes its own env keys and Keycloak clients to the stack's generator. Python packages come in as uv Git dependencies at the same tag.

**Tech Stack:** Python 3.12, uv 0.13, Docker Compose v5, Keycloak 26, Postgres 16, pytest, GitHub Actions, git-filter-repo (through `uvx`), gitleaks 8.30.1.

**Spec:** `docs/superpowers/specs/2026-12-26-insurer-stack-v0.1-design.md` (this repo)

## Paths

| Name | Path |
|---|---|
| `TG` | a local Toolgate checkout |
| `IS` | a local checkout of this repo |
| `BASE` | a local results folder (outside both repos, never committed) |

## Global Constraints

- Source commit: Toolgate `29b1f38`. Never run a history filter in `TG`.
- No behaviour change in moved code. No renames of packages, the realm (`toolgate`) or the database (`toolgate`).
- `policy/toolgate.lock.json` is never edited.
- Consumers use a tag, never a branch.
- Every dependency shared by both lockfiles keeps its exact version.
- Never print secret values, tokens or `.env` contents. An existing `TG/.env` is preserved.
- A check that fails "before" is recorded and must fail the same way "after". Don't fix it here.
- **Owner checkpoints.** Stop and ask before: stopping another project's containers, creating the GitHub repo, any push, any tag push, and merging.

## Already tested (2026-12-26, in a scratch clone)

- `git filter-repo` with Task 2's path list keeps 49 commits, removes the `origin` remote and **keeps the inherited `v0.1.0` tag**. It refuses to run if anything, even a checkout, happened after the clone.
- Re-locking the filtered workspace changes no dependency versions.
- uv resolves all three packages as Git dependencies with `tag` + `subdirectory`, and a consumer extra forwarding to `servicing-agent[bedrock]` brings in `langchain-aws`.
- With Compose `include`, the including project's `name` wins, and the included file's relative paths resolve inside `.stack/`.
- Toolgate collects 1231 non-integration and 44 integration tests.

## Review Focus

1. **Existing `.env` in Toolgate:** switching over keeps every current secret and adds only missing keys. (Task 3)
2. **A bad extra-clients file** (not a list, missing `clientId`, duplicate id): clear error, and neither `.env` nor the realm is written, so a corrected re-run works. (Task 3)
3. **The same env key in both `.env.example` files:** an error naming the key, not a silent winner. (Task 3)
4. **`.stack/` missing, at the wrong tag or locally edited:** the message says to run `scripts/fetch_stack.py`; stale code is never used silently. (Task 5)
5. **A version file saved with Windows line endings:** still reads as the plain tag. (Task 5)

---

### Task 1: Record the "before" results

**Files:**
- Create: `BASE/` outputs and `BASE/tools/seed_dump.py`

**Interfaces:**
- Produces: `BASE/before/{unit.xml,integration.xml,nodeids.txt,smoke_a.txt,smoke_b.txt,pin_check.txt,seed1.sql,seed2.sql}`, `BASE/realm.template.before.json`, and `seed_dump.py <out.sql> <compose args...>` for Task 7.

- [ ] **Step 1: Owner checkpoint: free the ports.** The stack needs 127.0.0.1 ports 3000, 3200, 5432, 8000, 8080, 8101-8103 and 8200. On 2026-12-26 another project's containers held 5432 and 8080. Ask the owner to stop them, or for permission to run `docker compose stop` on that project. Never remove them.
- [ ] **Step 2: Confirm the starting point.** In `TG`: `git status --short` is empty and `git rev-parse --short HEAD` is `29b1f38`. Copy `infra/keycloak/toolgate-realm.template.json` to `BASE/realm.template.before.json`.
- [ ] **Step 3: Start the stack.** `uv sync --all-packages --all-extras`, then `uv run python scripts/gen_dev_env.py --add-missing`, then `docker compose --env-file .env -f infra/docker-compose.yml up -d --build --force-recreate`. Expected: every service is healthy or started, and `gateway-migrate` exits 0.
- [ ] **Step 4: Write `seed_dump.py` and dump twice.** It restarts `mock-api` (which reseeds), waits until healthy, runs `pg_dump -U postgres -d toolgate -n public --data-only --column-inserts` in the `postgres` container, drops comment, blank, `SET`, `SELECT pg_catalog`, `\restrict` and `\unrestrict` lines, and writes the rest sorted. Run it to `seed1.sql` and `seed2.sql`. Columns that differ between the two are volatile: list them in `BASE/before/volatile.txt`. Dump before the smoke scripts, which write rows.
- [ ] **Step 5: Run the smoke scripts and pin check.** Save the output of `scripts/smoke_a.py` and `scripts/smoke_b.py`. Then run `uv run toolgate-pin check --lockfile policy/toolgate.lock.json` with `TOOLGATE_DEV_TOKEN` set only in the child process, using `scripts.pin_servers.dev_token()`. Record exit codes.
- [ ] **Step 6: Run the tests.** Unit: `uv run pytest -q -m "not integration" --junitxml=BASE/before/unit.xml`. Integration, with the stack up: the same with `-m integration` and `integration.xml`. Save all node ids from `--collect-only -q` to `nodeids.txt`. Expected: 1275 ids.
- [ ] **Step 7: Stop the stack** with `docker compose ... stop`, and write `BASE/before/SUMMARY.md` with pass, fail and skip counts plus any existing failures.

---

### Task 2: Create the insurer-stack repo from filtered history

**Files (in `IS`):**
- Modify: `pyproject.toml`, `uv.lock`, `.pre-commit-config.yaml` (only if a path no longer exists)
- Create: `README.md`, `.github/workflows/ci.yml`

**Interfaces:**
- Produces: local repo `IS` on `main`, uv workspace `insurer-stack` with members `services/*` and `packages/*`.

- [ ] **Step 1: Clone and filter.** Run these with nothing in between:

```bash
git clone --no-local "$TG" "$IS" && cd "$IS"
uvx git-filter-repo \
  --path services/mock-enterprise --path services/mcp-servers \
  --path packages/servicing-agent --path packages/toolgate-idp \
  --path scripts/__init__.py --path scripts/gen_dev_env.py --path scripts/smoke_a.py \
  --path scripts/check_forbidden_files.py --path tests/test_check_forbidden_files.py \
  --path tests/test_gen_dev_env.py --path infra/docker-compose.yml \
  --path infra/keycloak/toolgate-realm.template.json --path .env.example \
  --path LICENSE --path .gitignore --path .gitattributes --path .dockerignore \
  --path .pre-commit-config.yaml --path pyproject.toml --path uv.lock
```

If it refuses because the clone isn't fresh, delete `IS` and clone again. Don't use `--force`.
- [ ] **Step 2: Delete inherited tags.** `git tag -d v0.1.0`. Expected: `git tag` and `git remote` both print nothing, and `git log --oneline | wc -l` prints 49.
- [ ] **Step 3: Set up the workspace.** In `pyproject.toml`: name `insurer-stack`, description "Shared synthetic insurer stack: mock API, MCP tool servers and servicing agent", members `["services/*", "packages/*"]`, and testpaths `["tests", "services/mock-enterprise/tests", "services/mcp-servers/tests", "packages/toolgate-idp/tests", "packages/servicing-agent/tests"]`. Leave the rest. Run `uv lock` on the existing lockfile.
- [ ] **Step 4: Check versions.** Compare `name -> version` in `IS/uv.lock` and `TG/uv.lock` with `tomllib`. Expected: the only name not in Toolgate's is `insurer-stack`, and no shared name differs.
- [ ] **Step 5: Run the tests.** `uv sync --all-packages --all-extras && uv run pytest -q`. Expected: the moved suites match Task 1. `test_gen_dev_env.py` still passes, because the config isn't split yet.
- [ ] **Step 6: Add CI.** Copy Toolgate's `ci.yml` unchanged: job `lint-test`, and job `secrets` with `fetch-depth: 0` and gitleaks 8.30.1. Run `uv run ruff check` and `uv run ruff format --check`. Expected: clean.
- [ ] **Step 7: Write the README.** Cover: what the stack is, synthetic data only, the services and their ports, quick start (`uv sync --all-packages`, `gen_dev_env.py`, `docker compose --env-file .env -f infra/docker-compose.yml up -d --build`, `smoke_a.py`), which projects use it, that only one project's stack can run at a time because ports are fixed, and that `toolgate` names are kept on purpose.
- [ ] **Step 8: Commit** `chore: extract insurer-stack workspace from toolgate`.

---

### Task 3: Split the setup and add project logins

**Files (in `IS`):**
- Modify: `scripts/gen_dev_env.py`, `infra/docker-compose.yml`, `infra/keycloak/toolgate-realm.template.json`, `.env.example`, `README.md`
- Test: `tests/test_gen_dev_env.py`

**Interfaces:**
- Produces:
  - `generate_env(example: Path | Sequence[Path], out: Path, *, overwrite: bool = False, add_missing: bool = False) -> dict[str, str]`
  - `load_extra_clients(path: Path) -> list[dict[str, Any]]`
  - `render_realm(template: Path, out: Path, env: dict[str, str], extra_clients: Sequence[dict[str, Any]] = ()) -> None`
  - CLI flags `--add-missing`, `--extra-env-example PATH`, `--extra-clients PATH`, `--env-out PATH` (default `<stack root>/.env`)
  - The realm is always written to `<stack root>/infra/keycloak/generated/toolgate-realm.json`, so the Compose mount doesn't change.

- [ ] **Step 1: Write the failing tests.**

```python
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
    with pytest.raises(ValueError, match="A"):
        generate_env([a, b], tmp_path / ".env")
    assert not (tmp_path / ".env").exists()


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


def test_main_with_bad_clients_writes_nothing(tmp_path, monkeypatch):
    # _ROOT = tmp_path with a minimal template and .env.example, as in
    # test_main_add_missing_flag_keeps_existing_env
    ...
    with pytest.raises(ValueError):
        gen.main(["--extra-clients", str(bad), "--env-out", str(out)])
    assert not out.exists()
    assert not (tmp_path / "infra/keycloak/generated").exists()


def test_main_extra_inputs_keep_existing_project_env(tmp_path, monkeypatch, capsys):
    # existing out file holds MINE=keep; the extra example defines MINE and NEW
    ...
    gen.main(["--add-missing", "--extra-env-example", str(ex), "--env-out", str(out)])
    lines = out.read_text().splitlines()
    assert lines[0] == "MINE=keep"
    assert any(x.startswith("NEW=") for x in lines)
    assert "keep" not in capsys.readouterr().out


def test_base_realm_and_env_hold_only_stack_entries():
    ids = {c["clientId"] for c in json.loads(TEMPLATE.read_text())["clients"]}
    assert ids == {"core-read", "core-write", "comms", "dev-tester"}
    keys = [x.split("=")[0] for x in (ROOT / ".env.example").read_text().split()]
    assert keys == [
        "POSTGRES_PASSWORD",
        "KEYCLOAK_ADMIN_PASSWORD",
        "CORE_READ_CLIENT_SECRET",
        "CORE_WRITE_CLIENT_SECRET",
        "COMMS_CLIENT_SECRET",
        "DEV_TESTER_CLIENT_SECRET",
    ]
```

The two `...` lines are test setup, described by the comment above each.
- [ ] **Step 2: Run them.** `uv run pytest tests/test_gen_dev_env.py -q`. Expected: the new tests fail.
- [ ] **Step 3: Implement the generator changes.** `main` loads and validates every input (examples, clients, duplicate client ids) before writing any file. Merge clients as parsed JSON, then substitute placeholders. The existing single-path calls keep working.
- [ ] **Step 4: Split the config.** Remove clients `servicing`, `claims-intake`, `fraud-triage` and `toolgate-gateway` from the template, and the last six keys from `.env.example`. Remove services `gateway-migrate`, `gateway`, `tempo` and `grafana` from Compose, and set `name: insurer-stack`. Nothing else in Compose changes.
- [ ] **Step 5: Remove the Toolgate-only tests** from this copy: `test_committed_template_gateway_clients_have_no_scopes`, `test_committed_template_gateway_client_audiences`, `test_committed_template_gateway_client_secrets_are_placeholders` and `test_env_example_has_gateway_keys_as_placeholders`, along with `GATEWAY_CLIENTS` and any helper that nothing else uses. Task 6 keeps them in Toolgate.
- [ ] **Step 6: Run everything.** `uv run pytest -q`, ruff check and format check. Expected: all pass.
- [ ] **Step 7: Run the stack alone** (gate check 2). `uv run python scripts/gen_dev_env.py`, Compose up, then `uv run python scripts/smoke_a.py`. Expected: exit 0 and the same PASS lines as `BASE/before/smoke_a.txt`, ignoring generated ids.
- [ ] **Step 8: Check the tool hashes** (gate check 1). From `TG`, run the Task 1 pin check against these servers, with the dev token minted from `IS/.env`. Expected: exit 0 with all 12 tools matching. Stop the stack.
- [ ] **Step 9: Document project logins** in the README: the three flags, the clients file format, "base ids can't be redefined" and "new scopes aren't supported in v0.1".
- [ ] **Step 10: Commit** `feat: base config with per-project env keys and keycloak clients`.

---

### Task 4: Publish the release candidate

**Interfaces:**
- Produces: public `https://github.com/sumanth-jag1995/insurer-stack` with tag `v0.1.0-rc1`.

- [ ] **Step 1: Scan the full history.** Run gitleaks 8.30.1 (`detect --redact`) over `IS`, for example with the `zricethezav/gitleaks:v8.30.1` image. Expected: no leaks. If there are any, stop and report.
- [ ] **Step 2: Check what will be public.** `git ls-files` contains no `.env`, generated realm, key or tfstate. `git tag` is empty.
- [ ] **Step 3: Owner checkpoint.** Show the scan result, file count and commit count. Ask the owner to create an empty **public** repo named `insurer-stack` (`gh` isn't installed on this machine) and to approve the push.
- [ ] **Step 4: Push** `main`, wait for green CI, then create and push the annotated tag `v0.1.0-rc1`.

---

### Task 5: Let Toolgate fetch a pinned stack

**Files (in `TG`, new branch `feat/insurer-stack`):**
- Create: `stack.version` (one line: `v0.1.0-rc1`), `scripts/fetch_stack.py`, `tests/test_fetch_stack.py`
- Modify: `.gitignore`, `.dockerignore` (add `.stack/`)

**Interfaces:**
- Produces:
  - `read_version(path: Path) -> str`: stripped content; `ValueError` unless it matches `^v\d+\.\d+\.\d+(-rc\d+)?$`
  - `fetch(repo: str, version: str, dest: Path) -> None`
  - `class StackError(RuntimeError)`
  - `python scripts/fetch_stack.py`: no arguments, exits 1 with the message on `StackError`
  - Constant `REPO = "https://github.com/sumanth-jag1995/insurer-stack.git"`

- [ ] **Step 1: Write the failing tests.** They use a local Git repo in `tmp_path` with tags `v0.1.0` and `v0.2.0`, so there's no network.

```python
def test_read_version_strips_windows_line_endings(tmp_path):
    p = tmp_path / "stack.version"
    p.write_bytes(b"v0.1.0-rc1\r\n")
    assert read_version(p) == "v0.1.0-rc1"


@pytest.mark.parametrize("bad", ["main", "", "v1", "v0.1.0 v0.2.0"])
def test_read_version_rejects_non_tags(tmp_path, bad):
    p = tmp_path / "stack.version"
    p.write_text(bad)
    with pytest.raises(ValueError):
        read_version(p)


def test_fetch_clones_the_tag_and_is_repeatable(repo, tmp_path):
    dest = tmp_path / ".stack"
    fetch(repo, "v0.1.0", dest)
    fetch(repo, "v0.1.0", dest)
    assert (dest / "marker").read_text().strip() == "one"


def test_fetch_refuses_another_tag(repo, tmp_path):
    dest = tmp_path / ".stack"
    fetch(repo, "v0.1.0", dest)
    with pytest.raises(StackError, match="v0.2.0"):
        fetch(repo, "v0.2.0", dest)
    assert (dest / "marker").read_text().strip() == "one"


def test_fetch_refuses_local_edits(repo, tmp_path):
    dest = tmp_path / ".stack"
    fetch(repo, "v0.1.0", dest)
    (dest / "marker").write_text("edited")
    with pytest.raises(StackError, match="local changes"):
        fetch(repo, "v0.1.0", dest)
    assert (dest / "marker").read_text() == "edited"
```

- [ ] **Step 2: Run them.** Expected: import error.
- [ ] **Step 3: Implement.** Clone with `git clone --depth 1 --branch <tag>`. An existing `dest` must have `HEAD` equal to the tag's commit and an empty `git status --porcelain` (the generated realm is gitignored, so it doesn't count). Never delete `dest`: the message tells the user to remove `.stack/` and re-run.
- [ ] **Step 4: Run the tests, then the real fetch.** Expected: pass, and `.stack/infra/docker-compose.yml` exists.
- [ ] **Step 5: Commit** `feat: fetch a pinned insurer-stack`.

---

### Task 6: Switch Toolgate to the stack and delete its copies

**Files (in `TG`):**
- Delete: `services/`, `packages/servicing-agent/`, `packages/toolgate-idp/`, `scripts/smoke_a.py`, `infra/keycloak/toolgate-realm.template.json`
- Create: `infra/keycloak/clients.json`, `tests/test_stack_version.py`
- Rewrite: `scripts/gen_dev_env.py` as a thin wrapper
- Modify: `infra/docker-compose.yml`, `.env.example`, `pyproject.toml`, `uv.lock`, `eval/pyproject.toml`, `packages/toolgate-gateway/pyproject.toml`, `packages/toolgate-gateway/Dockerfile`, `scripts/push_images.sh`, `.github/workflows/ci.yml`, `tests/test_gen_dev_env.py`, `tests/test_aws_scripts.py`, `tests/test_terraform_static.py`, `README.md`, `eval/README.md`

**Interfaces:**
- Consumes: Task 3's CLI flags, and Task 5's `read_version` and `.stack/`.
- Produces: the commands in Toolgate's docs keep working, plus one new first step, `uv run python scripts/fetch_stack.py`.

- [ ] **Step 1: Write the failing tests.** `tests/test_stack_version.py`:

```python
def test_every_stack_dependency_uses_the_pinned_tag():
    version = read_version(ROOT / "stack.version")
    found = {}
    for f in ("eval/pyproject.toml", "packages/toolgate-gateway/pyproject.toml"):
        sources = tomllib.loads((ROOT / f).read_text("utf-8"))["tool"]["uv"]["sources"]
        for name, src in sources.items():
            if "git" in src:
                assert src["git"] == REPO and "branch" not in src, name
                found[name] = src["tag"]
    assert found == dict.fromkeys(
        ("mock-enterprise", "servicing-agent", "toolgate-idp"), version
    )


def test_stack_is_fetched():
    assert (ROOT / ".stack/infra/docker-compose.yml").is_file(), (
        "run: uv run python scripts/fetch_stack.py"
    )


def test_moved_code_is_gone():
    for p in ("services", "packages/servicing-agent", "packages/toolgate-idp"):
        assert not list((ROOT / p).rglob("*.py")), p
```

In `tests/test_gen_dev_env.py`, keep only the four gateway tests listed in Task 3 Step 5, with the same names, now reading `infra/keycloak/clients.json` and `.env.example`. Add `test_clients_file_has_no_literal_secrets`, asserting every `secret` has the form `${...}`.

In `tests/test_aws_scripts.py`, assert `out.count(".stack/services/mcp-servers/Dockerfile") == 3` and `".stack/services/mock-enterprise/Dockerfile" in out`.

In `tests/test_terraform_static.py`, `_compose_services() -> dict` returns the services of `.stack/infra/docker-compose.yml` merged with Toolgate's. Both Compose-reading tests use it, and their assertions don't change.
- [ ] **Step 2: Run them.** Expected: failures.
- [ ] **Step 3: Switch the dependencies.** In `eval/pyproject.toml`, `mock-enterprise` and `servicing-agent` use `{ git = REPO, tag = "v0.1.0-rc1", subdirectory = "services/mock-enterprise" }` and `subdirectory = "packages/servicing-agent"`. Add `[project.optional-dependencies] bedrock = ["servicing-agent[bedrock]"]`. The gateway's `toolgate-idp` uses `subdirectory = "packages/toolgate-idp"`. In the root file, members become `["packages/*", "eval"]` and testpaths drop the four moved suites. Run `uv lock` on the existing lockfile, then repeat Task 2 Step 4's comparison against the old lockfile. Expected: no shared version differs.
- [ ] **Step 4: Switch Compose and the login config.** Toolgate's Compose file keeps `name: toolgate`, adds `include: [{ path: ../.stack/infra/docker-compose.yml }]`, and holds only `gateway-migrate`, `gateway`, `tempo` and `grafana`, unchanged. `clients.json` is a list of the four removed clients, copied exactly. `.env.example` keeps the last six keys.
- [ ] **Step 5: Write the generator wrapper.** `main(argv: list[str] | None = None) -> int` in `scripts/gen_dev_env.py` runs `.stack/scripts/gen_dev_env.py` with the current interpreter, passing `--extra-env-example .env.example --extra-clients infra/keycloak/clients.json --env-out .env` as absolute paths, plus `--add-missing` when given, and returns its exit code. If `.stack/` is missing, it exits 1 and names `scripts/fetch_stack.py`.
- [ ] **Step 6: Make the gateway image two-stage.** The `build` stage installs `git` and runs the current `COPY` and `uv sync` lines without `packages/toolgate-idp`. The final stage is `python:3.12-slim` with `/app` copied across and the current `PATH`, user, port and command. Both use `WORKDIR /app`, so the virtual environment's paths stay valid.
- [ ] **Step 7: Update the image script.** Add `context_for <name>` to `push_images.sh`: `$ROOT/.stack` for `mock-api`, `core-read`, `core-write` and `comms`, otherwise `$ROOT`. Use it for both the `-f` path and the build context.
- [ ] **Step 8: Delete the moved files,** and add a CI step that runs `python scripts/fetch_stack.py` before the tests. That script must need only the standard library.
- [ ] **Step 9: Update the docs.** The README's parts table links to insurer-stack for the moved parts. Quick start begins with the fetch step, and `smoke_a.py` is described as living in insurer-stack. Don't write it as `scripts/smoke_a.py`: `test_commands_in_readme_exist` requires every script path in the README to exist in Toolgate. Add how to move to a new stack version: change `stack.version` and the three tags, `uv lock`, remove `.stack/`, fetch. Leave old files in `docs/superpowers/` as they are.
- [ ] **Step 10: Run the unit tests, ruff and a gateway image build.** Expected: all pass, and `docker run --rm --entrypoint sh <image> -c "command -v git"` finds nothing.
- [ ] **Step 11: Commit** `refactor: consume insurer-stack instead of in-repo copies`.

---

### Task 7: Prove nothing changed, then release

**Files:**
- Create: `BASE/after/` outputs, `BASE/COMPARISON.md`
- Modify: `TG/stack.version`, the three dependency tags, `TG/uv.lock`

- [ ] **Step 1: Start Toolgate on the release candidate** with its existing `.env`, using the wrapper with `--add-missing` and Compose `up -d --build --force-recreate`. Keycloak only imports the realm when its container is new, hence the recreate. Expected: healthy, and a hash of `.env` taken before and after is the same.
- [ ] **Step 2: Run every gate check** and record it in `COMPARISON.md`.

| Gate | How | Pass |
|---|---|---|
| 1 Tool hashes | Task 1's pin check | Exit 0, 12 of 12, lockfile has no diff |
| 2 Stack alone | Task 3 Step 7's result | Exit 0 |
| 3 Gateway | `scripts/smoke_b.py` | Same PASS lines as before |
| 4 Unit tests | Both repos, plus a comparison of node ids | Every "before" id is in exactly one repo. Only `tests/test_check_forbidden_files.py` is in both. New and changed tests are listed |
| 5 Integration tests | `pytest -m integration` in `TG` | Same passes and skips as before |
| 6 Seed data | `seed_dump.py`, before the smoke scripts | Equal to `seed1.sql` once `volatile.txt` columns are masked |
| 7 Realm | Render the old template, and the base template plus `clients.json`, with the same dummy value for each key | Equal as parsed JSON, with `clients` sorted by `clientId` |
| 8 Bedrock | `uv sync --all-packages --extra bedrock`, then `uv run --no-sync python -c "import langchain_aws"` | Exit 0 |

Also run `uv run toolgate-pin bench`. Expected: the same table as Toolgate's README. This checks Toolgate only, and doesn't prove the move.
- [ ] **Step 3: On any difference, stop.** Find the cause. Fixes to moved code go into insurer-stack as `v0.1.0-rc2`, after an owner checkpoint for the push. Repeat Steps 1 and 2 in full.
- [ ] **Step 4: Owner checkpoint: release.** Show `COMPARISON.md`. On approval, tag the release candidate's commit `v0.1.0` in insurer-stack and push the tag.
- [ ] **Step 5: Point Toolgate at `v0.1.0`:** `stack.version`, the three tags and `uv lock`. Remove `.stack/` (first check it has no local edits) and fetch again. Expected: the lockfile's commit hashes don't change, and unit tests pass. Commit `chore: pin insurer-stack v0.1.0`.
- [ ] **Step 6: Test a clean clone.** Clone the Toolgate branch to a temporary folder, stop the other stack, and follow the README quick start exactly. Expected: `smoke_b.py` exits 0. Stop that stack afterwards.
- [ ] **Step 7: Owner checkpoint: push and merge.** Push the branch and open a pull request with `COMPARISON.md` in the description, including the line "the agent was not run against a real model". Merge only when CI is green and the owner approves.
- [ ] **Step 8: Move the design and this plan** into `IS/docs/superpowers/`, and leave a link to them in the Doorman repo. Offer to restart any containers stopped in Task 1.
