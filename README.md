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
| `comms` | 8103 | MCP tools for member messages |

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
Git ignores both. `smoke_a.py` checks the three MCP servers from end to end.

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
