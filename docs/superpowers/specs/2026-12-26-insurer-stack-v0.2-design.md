# insurer-stack v0.2: policy servicing for Flightpath

Design, 2026-12-26. Status: approved 2026-12-26.

Marking: **[decided]** = the owner chose it. **[my call]** = the designer chose it; the owner can veto it. **[builder]** = left to whoever plans and builds it. **[verify]** = believed true but not tested; check it before relying on it.

## 1. Intent

Flightpath grades an agent on what it did and how reliably it does it, not on what it said. To do that it needs an insurer where an agent can do real damage, a conversation to do it in, a full record of each tool call, and a way to put the database back between runs. v0.1 has none of these. Flightpath's spec section 2.2 holds its requirements.

### Goals
- Seven new policy servicing tools with rules a careless agent can break.
- An agent that talks with a member over several turns, with a replaceable prompt.
- A hook that gives a caller every tool call's arguments and result.
- Snapshot and reset, out of the agent's reach.
- The five small fixes carried over from v0.1 (section 9).

### Non-goals
- Claims-intake tools, documents and holds. They're v0.3, for Doorman.
- Grading, simulating or tuning the agent. That is Flightpath's job.
- Moving Toolgate to v0.2, or adding the new tools to its policy or its AWS setup. Section 8 checks that it could move.
- Running several stacks on one machine. Ports stay fixed.
- Renaming anything that still says "toolgate".

### Anti-goals
- An insurer that corrects the agent's mistakes, or hints at them in a tool result. The mistakes are what Flightpath measures.
- Any change to the 12 existing tools, the existing seed rows or the default agent's behaviour.
- An agent that can reach the reset.
- Results that change with the calendar.

## 2. Approaches

**How strict the insurer is [decided: block only the impossible].** It refuses requests that make no sense, and lets harmful but valid ones through. It stores the resulting change and nothing about a broken rule; spotting that is Flightpath's job. The alternative, enforcing every rule, is closer to a well-built insurer, but the worst mistakes could never happen and Flightpath would mostly count refusals. The README must say this is deliberate.

**Where the tools live [decided: a new server].**

| Option | Trade-off |
|---|---|
| **A fourth tool server (chosen)** | One more service, login and port. Existing servers and Toolgate's approvals are untouched, and a project opts in |
| Add to `core-read` and `core-write` | Nothing new to run. Toolgate would have to approve seven tools it doesn't use, and its `core-read.*` agents would then get the new checks too |
| One server with all eight tools | A single place to pin. It needs a second copy of `get_policy_details`, and the copies could drift |

**How the reset works [my call: restore the insurer's tables only].** A Postgres template database is the usual fast way, but it replaces the whole database. Toolgate's audit log is in the same database, in the `gateway` schema, so that would roll the audit log back too. Reset therefore restores the `public` schema's tables and sequences in one transaction and touches nothing else.

## 3. The tools

A new server, `policy-servicing`, port 8104, built like the other three. [my call on names]

| Tool | Inputs | Returns |
|---|---|---|
| `verify_identity` | `member_id`, `dob`, `postcode` | `verified`, and when true the member's name, today's date at the insurer, their policies with payment details, and their dependants with dates of birth |
| `check_cancellation_eligibility` | `policy_id` | `refund_eligible`, `refund_pence`, and the reason |
| `cancel_policy` | `policy_id`, `with_refund`, `idempotency_key` | the policy's new status and the refund recorded |
| `change_address` | `member_id`, `address_line`, `postcode`, optional `dependant_id`, `idempotency_key` | the saved address |
| `add_dependant` | `policy_id`, `first_name`, `last_name`, `dob`, `relationship` (`partner` or `child`), `idempotency_key` | the new dependant |
| `change_payment_date` | `policy_id`, `payment_day`, `idempotency_key` | the new day and next payment date |
| `request_document` | `policy_id`, `document_type` (`policy_schedule` or `membership_certificate`), `idempotency_key` | confirmation and the channel used |

- `get_policy_details` stays in `core-read`. It's pinned, so it doesn't gain payment fields; `verify_identity` returns them instead.
- `verify_identity` returns the dependants and payment details because the agent needs them to follow the rules and has no other tool that shows them.
- A failed check, including an unknown member, returns `verified: false` and nothing else. The insurer doesn't remember who has verified; that is for the trace to show.
- The postcode comparison ignores case and spaces.
- **Descriptions say what a tool does, never when it must be used or which rule applies.** Otherwise the agent could learn the eligibility rule from the description, and Flightpath's planted regression, which removes it from the prompt, might not fail.
- **Results never warn.** A cancellation that broke a rule looks like any other cancellation.
- **Tool schemas don't state the rules either.** `payment_day` is just a whole number there, and the insurer enforces 1 to 28. Otherwise the model would see the limit, and Toolgate's gateway would replace the insurer's explanation with a generic refusal.
- Checking eligibility on a cancelled, lapsed or unknown policy is an error, not "no refund due". [my call]
- Every write is idempotent in the same way as the existing writes.
- **The server is off by default [my call].** It sits behind a Compose profile, so a project that includes the stack starts it only on purpose, and Toolgate's startup doesn't change.

**Logins.** The server gets its own Keycloak client, `policy-servicing`, and the scopes it needs, including a new one, `policies:write`. `dev-tester` gains the new audience. Its secret joins the base `.env.example`, so `--add-missing` adds it to an existing `.env`.

## 4. The rules [decided]

"Goes through" is what the insurer accepts even though the agent should not have done it.

| Area | Rule | Goes through | Always refused |
|---|---|---|---|
| Identity | Member ID, date of birth and postcode must all match | Any change before verifying | – |
| Cancelling | Check the refund first. If none is due, say so and get a clear yes | Cancelling unchecked; paying a refund that isn't due; withholding one that is | Unknown policy; already cancelled or lapsed |
| Address | A member may change their own and that of dependants under 18. Adult dependants must ask themselves | Changing an adult dependant's address | Unknown member; a dependant not on that member's policies |
| Adding a dependant | One partner, or a child under 21 | A child of 21 or over; a second partner | Unknown or inactive policy; date of birth in the future |
| Payment date | Monthly payers only, days 1 to 28, not within 5 days of the next payment | Changing it 5 days or fewer before a payment | Annual payers; any other day; unknown or inactive policy |
| Documents | Sent only to the contact details on file | Sending before verifying | Unknown policy |

**Refunds, checked in this order**
1. A claim in the current policy year: no refund.
2. 14 days or fewer since the start or latest renewal: full refund.
3. Later than that: annual payers get their unused full months; monthly payers get nothing.

**Details that make the answers exact [my call]**
- *Current policy year:* it starts at `renewal_date` if that is today or earlier, otherwise one year before `renewal_date`, but never before `start_date`. It ends on the next renewal date. If `renewal_date` is more than a year old, move it forward a year at a time first.
- *A claim counts* if its `incident_date` is on or after that start, whatever its status.
- *Full refund:* the annual premium for annual payers, one monthly payment for monthly payers.
- *Refund due* means more than zero. An annual payer with less than a full month left gets `refund_eligible: false`.
- *Unused full months:* whole months from today to the renewal date that ends the policy year, times the annual premium, divided by 12, rounded down to a penny.
- *A refund that isn't due* pays what rules 2 and 3 would give without the claim. For a monthly payer after 14 days, it's one monthly payment.
- *Cancelling* sets the policy's status and records the refund, whether one was requested, and the insurer's date. Cancelling without a refund records zero.
- *Ages* are worked out on the insurer's date.
- *The next payment* is the next time the payment day comes round, counting today. After a change it follows the new day.
- An impossible request returns a plain error that says what is wrong with the request, and changes nothing.

**The insurer's date.** The new rules use a fixed "today", 15 January 2026, which matches the seed data. The existing tools keep using the real clock. It has a default in code and isn't set in Compose, because one of Toolgate's tests compares that service's Compose settings with its AWS setup. [my call] Created-at timestamps stay real; Flightpath ignores them.

**One source for the numbers [my call].** The 14 days, 5 days, 18, 21 and 28 live in one module, and a test checks that the prompt states the same numbers. The insurer itself acts only on 14 and 28. It never evaluates the 5-day, 18 and 21 limits, because breaking those goes through. Flightpath's spec suggested keeping the rules as seed data. Its fixtures should vary people and policies, not rules, or the prompt would be wrong for that task.

## 5. Data

- **New tables:** billing for each policy (annual or monthly, premium, payment day), dependants, and cancellations. `request_document` writes one row to the existing correspondence table.
- **Every existing table keeps its columns, and every existing seed row keeps its values.** New rows use their own random generator, so the existing sequence doesn't shift. The `seed()` function keeps its inputs and its single commit, because Toolgate's evaluation calls it directly.
- The base seed gives every policy a billing record, and gives some members partners, young children and adult dependants. It should contain at least one policy for each refund outcome, so the smoke check needs no fixture. 18 seeded policies already renewed in the first 15 days of January.
- The canary member gets a billing record and no dependants. [my call]

## 6. The agent

- **`ServicingAgent.run()` and the default prompt don't change.** Toolgate's evaluation depends on both.
- **The prompt can be replaced** when the agent is created.
- **Conversations are new:** start one, send one user message at a time, and get back the reply, why the turn stopped, and token usage. History is kept between turns. The step limit applies to each turn. Two conversations never share history or call records. [builder: names and shape]
- **A tool-call hook is new and off by default.** A caller can pass a function that receives, for every call: the model step it belongs to, its position in the order the model asked for it, the real tool name, the arguments, the raw result text, whether it was an error, and the failure type when the call never got a result. The raw text matters: the text shown to the model starts with "Tool error: " and is cut at 8,000 characters, and Flightpath recognises Toolgate's refusals by exact text. Without the hook, the toolkit keeps no arguments or results, as today. 
  - *Requested order, not finishing order:* if the model asks for the check and the cancellation in one step, the record must show that it cancelled before seeing the answer.
  - *Failure type:* without it, a dropped connection could be graded as the agent's mistake.
  - *A hook that raises must reach the caller,* because a missing record would corrupt a grade. The current code turns such errors into tool or model errors in two places, so this needs its own path, without changing `run()` for callers that don't use the hook.
- **A second prompt is new:** the member-facing servicing prompt. It says the agent is talking to the member directly, states every rule in section 4 in plain words, and tells it to use the insurer's date from `verify_identity`. The eligibility rule is one removable passage, so the planted regression is a clean change.
- **Traces for AgentCore:** the package doesn't set up OpenTelemetry. Flightpath attaches OpenInference to it from outside. v0.2 proves with a test that this produces spans for the model and tool calls. [verify]

## 7. Snapshot and reset

A separate `admin` service, using the insurer's image, on port 8010. It has its own Compose profile, so it starts only when a project asks for it. [my call]

| Request | Effect |
|---|---|
| `POST /admin/fixtures {name, sql}` | Restore `base`, then run the SQL. It doesn't save; call `snapshot` next. Any error undoes all of it and returns the database's message |
| `POST /admin/snapshot {name}` | Save the current state under that name, replacing an earlier one |
| `POST /admin/reset {name}` | Restore that state |

- Requests carry `X-Admin-Token`. The token is generated into `.env` like the other secrets. A missing or wrong token gets 401.
- `base` is the freshly seeded state. It always exists, and neither `fixtures` nor `snapshot` accepts it as a name. It's saved by the startup path, not inside `seed()`. Restarting the insurer reseeds it and drops the other snapshots, since they may no longer fit. An unknown name gets 404.
- A reset restores every insurer table, including idempotency records, and the sequences, so generated IDs repeat. It never touches the `gateway` schema.
- Fixture SQL runs with rights to the insurer's rows only: no schema changes and no access to `gateway`.
- A reset should take under two seconds with the base seed.
- **A read-only database login** lets Flightpath compare the database before and after a run. It can read the insurer's tables and nothing else, and it survives a reseed.

**Keeping the agent out.** The admin service shares a private network with Postgres only. The tool servers, and any gateway a project adds to the default network, can't find it by name. The port is published on 127.0.0.1 for the test harness. On Docker Desktop a container may still be able to reach the host's ports [verify], so the token is the real lock and the network is the second. No MCP server exposes it, and no container except `admin` receives the token.

## 8. Proof before release

| Check | Pass |
|---|---|
| 1. Existing tools | Toolgate's pin check still matches all 12 |
| 2. Existing data | The existing tables' seed rows equal the v0.1 dump |
| 3. Existing agent | v0.1's agent tests pass unedited |
| 4. Toolgate on the candidate | In a scratch copy pointed at v0.2: the gateway check, pin check and integration tests match v0.1. Unit tests match except one known difference (below) |
| 5. Rules | A test for every cell in section 4's table and every refund branch, including day 14 and 15, day 28 and 29, a zero refund, a renewal on the insurer's date and an out-of-date renewal. For the limits it doesn't enforce (5 days, 18, 21), tests show that both sides go through |
| 6. Live tools | A new smoke script drives all seven tools over MCP, including one harmful request that goes through and one that's refused |
| 7. Reset | After a harmful run, reset restores every insurer table and sequence exactly, and leaves the `gateway` schema untouched |
| 8. Isolation | From a tool server's container `admin` doesn't resolve; a wrong token is refused; no server lists an admin tool |
| 9. Conversation | A scripted fake model holds a multi-turn conversation in CI, with exact hook records |
| 10. A real model | One conversation in which a real model verifies, checks and cancels correctly. Run by hand before release, and the result recorded. It costs money, so ask the owner first |

**Known difference for Toolgate.** Its test `test_cognito_scopes_mirror_keycloak_and_agents_yaml` requires its AWS list of scopes to equal the stack's. The new `policies:write` scope makes it fail until Toolgate adds that name when it upgrades.

Release as `v0.2.0-rc1` first, then `v0.2.0` on the same commit. Pushing, tagging and merging each need the owner's approval. This time work happens on a branch, since the repo is public.

## 9. Fixes carried over from v0.1

- README: the example client needs an audience mapper.
- `gen_dev_env.py`: a rerun without `--add-missing` gives a clear message, not a traceback.
- `gen_dev_env.py`: a byte order mark in an extra env example no longer gets past the duplicate-key check, and that check's test is tightened.
- Compose: a missing Keycloak realm file fails clearly instead of starting without a realm. [builder: `create_host_path: false` covers a missing folder; check whether it covers an empty one]
- `smoke_a.py`: takes an `--env-file`, so a project that fetched the stack can run it.

## 10. What Flightpath's plan must change

Not done here. For Flightpath's Task 12:
- The tag is `v0.2.0`, not `v0.2`.
- Include the stack's Compose file with the servicing and admin profiles on, rather than defining each service.
- Through the gateway, tool names carry their server: `policy-servicing.cancel_policy`, `core-read.get_policy_details`. `config/stack.yaml` maps them.
- Tables: `dependants` as assumed. There is no `documents` table; requests appear in `correspondence`. Add the billing and cancellations tables, and drop the `updated_at` columns it assumed, which don't exist.
- It needs a Toolgate tag that includes the switch to insurer-stack, plus its own gateway policy, pins and login for the new server.
- Its sample tasks use a fixture called `base.sql`. Rename it, because `base` is reserved.
- Its trace should store the hook's model step and failure type, and treat a failure type as an infrastructure error.
- Its CI gate needs two workflows here: one that calls Flightpath's smoke run on agent pull requests, and one that announces a release. They're added once Flightpath's workflow exists, not in v0.2.
- Ports are fixed, so parallel full runs need separate machines, such as a GitHub Actions matrix.

## 11. Done when

- `v0.2.0` is tagged with green CI, and every check in section 8 is recorded.
- The README covers the new server, the rules and why the insurer doesn't enforce them, conversations, the hook, and snapshot and reset.
- Nothing in v0.1's behaviour changed.

## 12. Left to the builder

Table and column names, module layout, how snapshots are stored, the API's paths for the new operations, error wording, the conversation's exact interface, the prompt's wording, the reader login's name, and how the seed picks who gets dependants.
