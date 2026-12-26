# insurer-stack

A small mock of a UK health insurer that AI agent projects can run against.
It has a mock API, three MCP tool servers, a login server and a LangGraph servicing agent.

**All data is synthetic.** There are no real members, policies, claims or payments.

## Services

Docker Compose runs these. All ports listen on `127.0.0.1` only.

| Service | Port | What it is |
|---|---|---|
| `postgres` | 5432 | Database |
| `keycloak` | 8080 | Login server that issues the tokens |
| `mock-api` | 8000 | Mock insurer API |
| `core-read` | 8101 | MCP tools that read members, policies, claims and payments |
| `core-write` | 8102 | MCP tools that change claims and members |
| `comms` | 8103 | MCP tools for member messages and callbacks |

`mock-api` resets and reseeds the database every time it starts.

## Packages

| Path | What it is |
|---|---|
| `services/mock-enterprise` | Mock API, data model and seed data |
| `services/mcp-servers` | The `core-read`, `core-write` and `comms` servers |
| `packages/servicing-agent` | LangGraph agent. It is a library, not a Compose service |
| `packages/toolgate-idp` | Rules for reading login tokens |

## Quick start

You need Docker and [uv](https://docs.astral.sh/uv/). Run these from the repo root.

```bash
uv sync --all-packages
uv run python scripts/gen_dev_env.py
docker compose --env-file .env -f infra/docker-compose.yml up -d --build
uv run python scripts/smoke_a.py
```

`gen_dev_env.py` writes local secrets to `.env` and the Keycloak realm to `infra/keycloak/generated/`.
Git ignores both. Run it before Compose. If Keycloak stops with `bind source path does not exist`
or `Is a directory`, the realm file is missing: run `gen_dev_env.py --add-missing`, then start again.
`smoke_a.py` checks the three MCP servers from end to end.
It reads the `dev-tester` secret from `.env` in the stack root. If your env file is elsewhere,
as for a project that fetched the stack, pass it:

```bash
uv run --directory .stack python scripts/smoke_a.py --env-file "$PWD/.env"
```

## Project logins

A project that shares this stack can add its own env keys and Keycloak clients
without editing this repo. It clones the stack into its own `.stack/` folder,
and from the project root runs:

```bash
uv run --directory .stack python scripts/gen_dev_env.py --add-missing \
  --extra-env-example "$PWD/stack.env.example" \
  --extra-clients "$PWD/stack.clients.json" \
  --env-out "$PWD/.env"
docker compose --env-file .env -f .stack/infra/docker-compose.yml up -d --build
```

The two input file names are examples. Relative paths given to the flags resolve against
the current directory, and `uv run --directory` changes it, so the command above passes full paths.

| Flag | What it does |
|---|---|
| `--extra-env-example PATH` | Merges the project's example file after `.env.example`. A key may be defined in only one of the two. `change-me` values get fresh random secrets |
| `--extra-clients PATH` | Adds the project's Keycloak clients to the realm |
| `--env-out PATH` | Writes the env file there instead of `.env` in the stack root |

With `--add-missing`, keys already in the env file keep their values and only new keys are appended.
Without it, the script refuses to replace an existing env file.
The realm is always written to `infra/keycloak/generated/toolgate-realm.json` in the stack.

The clients file is a JSON list of Keycloak client objects. Each needs a unique `clientId`.
A client needs an audience mapper for each server it calls, because a server refuses a token
that does not name it. The example below calls `core-read`.
A `${KEY}` in it is replaced with the value of that key from the env file.
Such a value must be unquoted and use only `A-Z a-z 0-9 . _ ~ + / = -`:

```json
[
  {
    "clientId": "my-agent",
    "secret": "${MY_AGENT_CLIENT_SECRET}",
    "publicClient": false,
    "serviceAccountsEnabled": true,
    "standardFlowEnabled": false,
    "fullScopeAllowed": false,
    "defaultClientScopes": [],
    "protocolMappers": [
      {
        "name": "aud-core-read",
        "protocol": "openid-connect",
        "protocolMapper": "oidc-audience-mapper",
        "consentRequired": false,
        "config": {
          "included.custom.audience": "core-read",
          "id.token.claim": "false",
          "access.token.claim": "true"
        }
      }
    ]
  }
]
```

Base ids (`core-read`, `core-write`, `comms`, `dev-tester`) can't be redefined.
New scopes aren't supported in v0.1.
If any input is wrong, the script writes nothing.
Keycloak imports the realm only when it creates it, so recreate the `keycloak` container
after you change the clients.

## Who uses it

Three projects work on this same insurer:

- Toolgate secures the tool layer.
- Flightpath measures agent reliability.
- Doorman defends against hostile documents.

Ports are fixed, so only one project's stack can run at a time.
Stop one before you start another.

## Names

This code started in the Toolgate repo, and its Git history came with it.
The `toolgate` names are kept on purpose: the `toolgate-idp` and `toolgate-mcp-servers` packages,
the Keycloak realm and the database. Renaming them would change how the system behaves for its users.

## Tests

```bash
uv sync --all-packages --all-extras
uv run pytest -q
```

Some tests start a temporary Postgres container, so Docker must be running.

## Licence

See [LICENSE](LICENSE).
