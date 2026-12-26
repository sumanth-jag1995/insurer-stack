# insurer-stack v0.1: move the shared stack out of Toolgate

Design, 2026-12-26. Status: approved 2026-12-26.

Marking: **[decided]** = the owner chose it. **[my call]** = the designer chose it; the owner can veto it. **[builder]** = left to whoever plans and builds it. **[verify]** = believed true but not tested; check it before relying on it.

Released as `v0.1.0` on 2026-12-26. This file was first written in the Doorman repo.

## 1. Intent

Three portfolio projects work on the same fictional UK health insurer: Toolgate (secures the tool layer), Flightpath (measures agent reliability) and Doorman (defends against hostile documents and red-teams the defense). The insurer's data, services and agent currently live inside Toolgate. Moving them into their own repo lets all three run against one identical, versioned system, which is what makes the portfolio "one system".

v0.1 is a move. The insurer behaves exactly as before.

### Build order [decided]
1. **insurer-stack v0.1**: the move, plus Toolgate switched over to it. This document.
2. **insurer-stack v0.2**: servicing tools, multi-turn agent, tool-call trace, database reset. Unblocks Flightpath, whose spec section 2.2 holds the requirements.
3. **insurer-stack v0.3**: claims-intake tools. Unblocks Doorman (section 9).
4. **Doorman**.

v0.2, v0.3 and Doorman each get their own design. [my call] The Toolgate switch-over is in this document, although Flightpath's spec planned it separately, because it is the only real proof that the move worked.

### Goals
- A new `insurer-stack` repo that starts with one command and passes its own tests and smoke check.
- Git history kept for everything that moves.
- Toolgate runs on insurer-stack v0.1, with its own copies deleted.
- A project can add its own logins without an insurer-stack release.

### Non-goals
- New tools, new data, agent changes or bug fixes in the moved code. Log problems for v0.2.
- Renaming packages, the Keycloak realm or the database, even where the name says "toolgate".
- Moving Terraform or any AWS work.
- Editing Flightpath. Section 8 lists what its plan must change later.

### Anti-goals
- Calling the move safe because of a check that never runs the moved code (section 6).
- Two live copies of the shared code after the work is finished.
- Consumers following a branch instead of a tag.

## 2. Approaches

| Approach | Trade-off | Outcome |
|---|---|---|
| **A. Runnable stack**: insurer-stack owns the code, Compose services and base login config | One shared system. Needs a small login-config addition, and Flightpath's Task 12 changes | **Picked [decided]** |
| B. Packages only: each project keeps its own Compose and login setup | Smallest move, but about 100 lines of Compose and a 450-line login config are copied per project and can drift | Rejected |
| C. Git submodule in each project | Few path changes, but every clone and CI job needs an extra step, and shared setup still has no owner | Rejected |

## 3. What goes where

Source: Toolgate at commit `29b1f38`.

**Moves to insurer-stack, at the same paths [my call]**

| Path | What it is |
|---|---|
| `services/mock-enterprise` | Mock insurer API, data model, seed data, canary member |
| `services/mcp-servers` | `core-read`, `core-write` and `comms` tool servers |
| `packages/servicing-agent` | LangGraph agent |
| `packages/toolgate-idp` | Login-token rules, used by both services and by Toolgate's gateway |
| `scripts/gen_dev_env.py` | Local secrets and login config generator |
| `scripts/smoke_a.py` | End-to-end check of the three tool servers |

**Split between the two repos**

| File | insurer-stack | Toolgate |
|---|---|---|
| `infra/docker-compose.yml` | `postgres`, `keycloak`, `mock-api`, `core-read`, `core-write`, `comms` | `gateway-migrate`, `gateway`, `tempo`, `grafana` |
| `infra/keycloak/toolgate-realm.template.json` | All scopes; clients `core-read`, `core-write`, `comms`, `dev-tester` | Clients `toolgate-gateway`, `servicing`, `claims-intake`, `fraud-triage` |
| `.env.example` | `POSTGRES_PASSWORD`, `KEYCLOAK_ADMIN_PASSWORD`, `CORE_READ_CLIENT_SECRET`, `CORE_WRITE_CLIENT_SECRET`, `COMMS_CLIENT_SECRET`, `DEV_TESTER_CLIENT_SECRET` | The other six keys |

**Stays in Toolgate**: `toolgate-pin`, `toolgate-gateway`, `eval`, `policy`, Terraform, `scripts/smoke_b.py`, `scripts/pin_servers.py` and the AWS and release scripts.

**New in insurer-stack**: root `pyproject.toml` (a uv workspace over the moved packages) and `uv.lock`, README, and CI with lint, tests and the full-history secret scan. `LICENSE`, `.gitignore`, `.gitattributes` and the pre-commit secret checks are carried over, with `scripts/check_forbidden_files.py` and its test copied because both repos need them.

**`tests/test_gen_dev_env.py` is split.** Tests of the generator itself move. Tests that assert Toolgate's own clients or `.env` keys stay in Toolgate and point at its extra-clients file.

## 4. How a project uses the stack

1. **Fetch.** The project keeps the wanted tag in one committed file. A small script clones that tag into `.stack/`, which is gitignored. It is safe to re-run, and it fails if `.stack/` is at a different tag or has local edits. [my call]
2. **Generate.** The project runs insurer-stack's generator with its own `.env.example` and its own login clients. This writes one merged `.env` in the project root and one merged Keycloak realm file.
3. **Start.** The project's Compose file includes `.stack/infra/docker-compose.yml` and adds its own services.

Why fetch first: Docker's docs say `include` can reference Git repositories, but the two pages checked don't show how to pin a tag. A local folder avoids depending on that, and also gives the image build script somewhere to build from.

Python code comes in as uv Git dependencies at the same tag: `mock-enterprise` and `servicing-agent` for Toolgate's `eval`, and `toolgate-idp` for its gateway. A test asserts that the tag in `pyproject.toml` and the tag in the fetch file match. [my call]

### Facts the plan must handle
- **Relative paths** in an included Compose file resolve against that file's own folder. The Keycloak realm mount `./keycloak/generated` therefore points inside `.stack/`, so the generator must write there or the mount must be configurable. [builder]
- **An included service can't be redefined** by the including file. Toolgate's services should only add to the stack.
- **Project name:** Toolgate's Compose project stays `toolgate`. [verify] The including file's name wins over the included one.
- **Dockerfiles** build from the repo root and copy the root `uv.lock`. In insurer-stack that must be the new lockfile.
- **Dependency versions:** start the new lockfile from Toolgate's, so shared packages keep their exact versions. A version change here would break "same behaviour".
- **The gateway image** currently copies `packages/toolgate-idp`. Once that is a Git dependency, `uv sync` needs `git` during the build, and `python:3.12-slim` doesn't include it. Use a build stage, so the final image doesn't gain it.
- **Bedrock support:** `langchain-aws` arrives only through the `bedrock` extra on `servicing-agent`, and Toolgate gets it today because that package is in its workspace. Once it is a Git dependency, `--all-extras` no longer reaches it. `toolgate-eval` needs its own `bedrock` extra that forwards to `servicing-agent[bedrock]`, and the documented Bedrock install command must still install `langchain-aws`.
- **`scripts/push_images.sh`** builds the moved services from local paths, and `tests/test_aws_scripts.py` checks those paths. Both switch to `.stack/`.
- **The seed command resets the database each time `mock-api` starts.** Keep this in v0.1.

## 5. The one addition: project logins [decided as part of approach A]

The generator gains an optional input: a JSON file with a list of extra Keycloak clients, using the same `${SECRET_NAME}` placeholders as the base template.

- Extra clients are appended to the base realm's `clients` list.
- A client id that already exists in the base is an error, so a project can't quietly change a shared login.
- An unresolved placeholder is an error, as today.
- Extra clients may use the base scopes. Adding new scopes isn't supported in v0.1.
- `--add-missing` still leaves existing `.env` lines untouched, and secrets are still never printed.
- With no extra clients, insurer-stack runs alone.

**Check:** base plus Toolgate's clients must produce the same realm as today's template when compared as parsed JSON, ignoring client order.

## 6. Proving the move changed nothing

Flightpath's spec says to require Toolgate's benchmark to reproduce 28/30 attacks detected and 0/50 false positives. **That benchmark can't detect a broken move.** It scans a fixed set of tool definitions inside `toolgate-pin`, which imports none of the moved code. Run it as a check on Toolgate, but not as the gate.

The gate is a before-and-after comparison. Record the "before" on Toolgate `29b1f38` first, on the same machine.

| # | Check | Pass means |
|---|---|---|
| 1 | Tool definitions from the running v0.1 servers against Toolgate's committed `policy/toolgate.lock.json` | All 12 hashes match, with the lockfile unedited |
| 2 | `smoke_a.py` against insurer-stack alone | Every check passes |
| 3 | `smoke_b.py` against Toolgate on v0.1 | Every check passes |
| 4 | Unit tests in both repos | All pass, and every test from "before" exists in exactly one repo, except the copied `check_forbidden_files` test and any tests deliberately changed and listed in the pull request |
| 5 | Integration tests, in the repo that owns them | Same passes and skips as before |
| 6 | Seeded database | Same rows as before, ignoring values the database generates at insert time |
| 7 | Realm comparison (section 5) | Equal |
| 8 | Toolgate's documented Bedrock install command | `langchain-aws` is installed |

A check that already fails "before" is recorded and must fail the same way after. It isn't fixed as part of the move.

**Not covered:** the agent against a real model. Toolgate has no live model results to compare with, so v0.1 can claim that the agent code is unchanged and its tests pass, and nothing more.

## 7. Order of work and rollback

1. Record the "before" results.
2. Make a **fresh clone** of Toolgate and filter its history to the moved paths with `git filter-repo`. It isn't installed on this machine; [verify] `uvx git-filter-repo` runs it without an install. The working Toolgate checkout is never filtered. **Delete every inherited tag straight after filtering**: Toolgate already has a `v0.1.0` tag for its PyPI release, which would otherwise collide with this repo's own `v0.1.0`. Confirm no tags remain before the first push.
3. In the new repo: split the setup, add the workspace, README and CI, and pass checks 2, 4 and 7.
4. Scan the full history for secrets, then publish and tag a release candidate, `v0.1.0-rc1`.
5. On a Toolgate branch, switch to the release candidate, delete the moved code and pass every check.
6. Tag `v0.1.0` on the same commit, point the Toolgate branch at it and merge.

Until step 6, Toolgate's `main` still has everything, so rollback means dropping the branch. After it, rollback means reverting one merge.

**Visibility [my call]:** insurer-stack is a public GitHub repo. A private one would make every other project's CI need an access token. All its data is synthetic. Creating and publishing it needs the owner's explicit go-ahead at step 4.

Local folder [my call]: `02_Projects/16_insurer-stack/insurer-stack`, matching the siblings.

## 8. Effects on Flightpath

For Flightpath's own plan to pick up, not done here:
- Task 12 includes the stack instead of defining each insurer service itself.
- The v0.2 pin stays as written.
- The 28/30 and 0/50 prerequisite is replaced by section 6.

## 9. What Doorman will need from v0.3

Recorded so it isn't lost. It isn't built in v0.1 and gets its own design.

- Claims tools: `read_document`, `place_hold`, `release_hold`, `mark_verified` and `email_member`, plus the documents and holds data behind them. The brief's `write_claim_note` is the existing `add_claim_note`.
- `email_member` takes free text, but only sends to the member's address on file. The existing `send_member_message` sends fixed templates, so nothing can leak through it and it would make every defense look perfect. [my call]
- From v0.2: multi-turn conversations (for email-reply attacks), the tool-call trace and the database reset.
- Separate reader and actor logins. Toolgate's allowlist works per login, not per context, so this is how Doorman gets per-context tool limits. The logins come from Doorman, using section 5.

## 10. Done when

- `insurer-stack` `v0.1.0` is tagged, starts with one documented command sequence and has green CI.
- Every check in section 6 passes, with before and after results in the Toolgate pull request.
- Toolgate's `main` runs on `v0.1.0`, contains none of the moved code and has green CI.
- Both READMEs describe the split, and Toolgate's quick start works from a clean clone.

## 11. Left to the builder

Script names and flags, the format of the tag file, how the generator receives its paths, Compose file layout, the exact path list for the history filter, and how each comparison in section 6 is scripted.

## Carried over to v0.2

Small points the final review accepted for v0.1:

- README: the example client needs an audience mapper, or the servers reject its tokens. Fix before Flightpath starts.
- `gen_dev_env.py`: a rerun without `--add-missing` ends in a traceback. Catch it and suggest the flag.
- `gen_dev_env.py`: a byte order mark in an extra env example gets past the duplicate-key check, and that check's test matches too loosely.
- Compose: set `create_host_path: false` on Keycloak's realm mount, so a missing realm fails clearly.
- `smoke_a.py`: add an `--env-file` option, so a project that fetched the stack can run it.
