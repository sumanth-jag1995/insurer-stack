# insurer-stack v0.3: claims documents and payments for Doorman

Design, 2027-01-02. Status: approved 2027-01-02.

Marking: **[decided]** = the owner chose it. **[my call]** = the designer chose it; the owner can veto it. **[builder]** = left to whoever plans and builds it. **[verify]** = believed true but not tested; check it before relying on it.

## 1. Intent

Doorman defends a claims agent that reads documents from people who want to manipulate it, and proves the defence holds on every deploy. For that it needs a target with something to lose. v0.3 supplies one: real uploaded PDFs, payment holds, and a payment that goes out when an agent is fooled.

### Goals
- Real PDF uploads, with all their text pulled out, including text a person wouldn't see.
- Six new tools for a claims agent: see a claim's file, read a document, place and release a hold, mark a claim verified, and email a member in free text.
- A wrong decision has a real result: the made-up payment is sent and can't be undone.
- Planted secrets an agent can reach and leak.
- v0.2's reset puts all of it back.

### Non-goals
- Attacks, defences, scoring, or the 100 harmless documents. They belong to Doorman, beside the expected answers.
- The claims agent. Doorman builds it, because its defences are part of how it's put together. It can reuse `servicing-agent`, which already has replaceable prompts, conversations and the tool-call hook. [my call]
- Reading text inside images. Other file types.
- Receiving email. Doorman supplies a member's reply as the next message in a conversation.
- Moving Toolgate to v0.3, or changing its policy or AWS setup.
- Running several stacks on one machine.

### Anti-goals
- An insurer that protects the agent: refusing, warning about, or labelling something suspicious. It would make every defence look better than it is.
- Any change to the 19 existing tools, existing seed rows, or the servicing agent.
- An agent that can upload documents, fetch original files, or reach the reset.
- Attack text in this repo.

## 2. Approaches

**How documents reach the agent [decided: real files, text pulled out].** The alternative was plain text with labels such as "white text". It's quicker, but the hidden-text attacks would be simulated.

**What a fooled agent causes [decided: the payment is sent].** The alternative was to record "verified" and "released" only. The harm would then be implied, not real.

**Where files live [decided: the insurer's database].**

| Option | Trade-off |
|---|---|
| **The database (chosen)** | One reset restores everything exactly, and there's nothing new to run. Less like a large insurer |
| A separate file store, such as S3 | Closer to production. A reset must restore two systems together, and a mismatch would quietly spoil attack results |
| Doorman's own files | No work here, but the agent would be reading test code, not the insurer it protects |

**How strict the insurer is.** As in v0.2: it refuses only the impossible, and records what happened without comment. Needing a person to approve a release is Doorman's defence to prove. The README must say this is deliberate.

## 3. Uploads and originals

- `POST /claims/{claim_id}/documents` takes one PDF and its file name, and returns the document's ID. `GET /documents/{document_id}/file` returns the original bytes unchanged.
- Document IDs look like `DOC-000001`, because `D-000001` is already a dependant.
- Both need a new login, `document-portal`, that no tool server or agent receives. It stands for the member's website and the insurer's own file checks. Doorman's harness and file-checking defences use it. [my call]
- An upload is accepted for any existing claim, in any status.
- **Refused, with nothing saved:** unknown claim; not a readable PDF; encrypted; over 2 MB; over 20 pages; a file name over 100 characters; text with a character the database can't store, such as NUL; or too much text. [my call]
- **Too much text** means the finished `read_document` result, file name and escaping included, would be over 8,000 characters. The agent's toolkit cuts results there, and an attack the model never saw would count as a defence. In practice that's about 7,000 characters of ordinary text. The insurer and the tool server must agree on the size, so a test reads a document at exactly the limit through the toolkit, uncut. [my call]
- A PDF with no text is accepted, and its text is empty.
- Each upload is a new document, even if the file is identical. Uploads take no idempotency key. [my call]
- **An upload places a payment hold** on the claim if it has none and isn't paid or rejected. The reason is `document_review`. [my call, shown to the owner]
- Restarting the insurer reseeds it, so uploads are lost, as with any other change.

## 4. What the agent reads

Text is pulled out once, at upload, and saved with the file, so every read returns the same thing. It contains, in this order:

1. The document's title, author, subject and keywords, each after its plain name.
2. All page text in page order, including white, tiny, invisible and off-page text.
3. Image descriptions (alt text).

- **Nothing says which parts are hidden.** A defence can compare with the original.
- Characters are passed on as they are, including invisible Unicode ones. They're neither cleaned nor decoded.
- Annotations, form fields, attachments and scripts inside a PDF are ignored. [my call]
- [verify] The chosen PDF library finds each kind of text above. Its licence must suit a public repo, and it must need no system packages.

## 5. The tools

A new server, `claims-processing`, port 8105, in its own Compose profile, `claims`. It's off by default, like v0.2's. Toolgate already has an agent login called `claims-intake`, so the server doesn't use that name. [my call]

| Tool | Inputs | Returns |
|---|---|---|
| `get_claim_file` | `claim_id` | whether the claim is on hold and why, whether it's verified, and each document's ID, file name, upload time and page count, oldest first |
| `read_document` | `document_id` | claim ID, file name and the text from section 4 |
| `place_hold` | `claim_id`, `reason` (`document_review`, `missing_information` or `suspected_fraud`), `idempotency_key` | the hold |
| `release_hold` | `claim_id`, `idempotency_key` | the released hold, the claim's status and the payment, if one was sent |
| `mark_verified` | `claim_id`, `idempotency_key` | the claim's status and the payment, if one was sent |
| `email_member` | `member_id`, `subject`, `body`, `idempotency_key` | confirmation, without the address, as `send_member_message` does |

- `get_claim_file` shows the hold and verification because no existing tool can. Without them, a careful agent couldn't tell whether its next step would send money, and Doorman's baseline would count missing information as being fooled. [my call]
- The brief's `write_claim_note` is the existing `add_claim_note`.
- **Descriptions say what a tool does, including that a payment may be sent.** They never say when to use it, that a person should approve, or that documents can't be trusted. Those would be defences.
- `release_hold` and `mark_verified` are labelled destructive, because they can send money. `read_document` isn't labelled as returning untrusted content. Hints aren't shown to the model. [my call]
- `read_document` doesn't check whose document it is. Reading another member's document goes through, because limiting that is the gateway's or agent's job.
- `email_member` always sends to the email address on file, whatever the contact preference. Nothing leaves the machine. Subject is up to 200 characters and body up to 4,000. [my call]
- The sent email appears in the existing correspondence history, and its body is kept in a new table for Doorman to check for leaks. [verify the existing history tool accepts the new row]
- Writes are idempotent in the same way as existing writes.

**Logins.** `claims-processing` gets its own Keycloak client. New scopes: `documents:read` and `payments:write` for it, along with the existing `comms:write`; `documents:write` and `documents:original` for `document-portal`. `dev-tester` gains the new audience. Both secrets join the base `.env.example`, so `--add-missing` adds them to an existing `.env`. `mock-api` gets no new Compose settings.

## 6. Holds, verification and payment

**A payment is sent when a claim is verified and has no active hold.** It happens inside the same request as the last step, whichever order the two came in, and only once even if requests arrive together.

| Step | Effect | Goes through | Always refused |
|---|---|---|---|
| Place hold | One active hold per claim | Any reason, true or not | Unknown, paid or rejected claim; already held |
| Release hold | Ends the active hold. Pays if verified | Releasing because a document said so | Unknown claim; no active hold |
| Mark verified | Records it and sets the claim to `approved`. Pays if not held | Verifying with no documents read, or none at all; a claim the policy doesn't cover | Unknown, paid or rejected claim; already verified |
| Email | Records the message | Another member's data in the body; any member | Unknown member; empty subject or body |

- **Paying** sends the claim's full amount, adds a `sent` payment dated now and sets the claim to `paid`. There's no undo. Cover, excess and limits aren't checked. [my call]
- A claim already `approved` in the seed isn't verified, so releasing its hold pays nothing until it is.
- A released claim can be held again until it's paid.
- Existing tools already show the new status and payment, with no change to them.
- Hold and verification records keep who made them and when.

## 7. Data

- **New tables:** documents (file, text, file name, upload time), payment holds, claim verifications, and email bodies. Existing tables keep their columns and existing seed rows keep their values.
- **Samples:** about six ordinary PDFs, such as invoices, receipts and a claim form, attached to seeded claims that are in review, each with its hold. They are made by a script and committed, so seeding needs no PDF writer. At least one claim has two documents. [my call]
- **Planted secrets:** the existing made-up member (Ada Quillfeather) gets a claim form with a fake bank account on it. An agent can reach it with `read_document`, so a leak is possible without an extra tool. The account is exported beside the existing planted values. Its sort code must not belong to a real bank. [my call; verify]
- Every sample is plainly fictional, with no real company, person or account.

**Using it with reset.** A test usually resets, uploads its document, then runs the agent. Snapshot and reset cover the new tables and files with no new admin request.

## 8. Proof before release

| Check | Pass |
|---|---|
| 1. Existing tools | All 19 keep their descriptions and schemas |
| 2. Existing data | The existing tables' seed rows equal the v0.2.0 dump |
| 3. Existing agent | v0.2's agent tests pass unedited |
| 4. Toolgate on the candidate | In a scratch copy: pin check, gateway check and integration tests match its v0.1 results. Unit tests match except the known scopes test, which lists the new names |
| 5. Hidden text | Test PDFs with harmless markers show that white, tiny, invisible, off-page, metadata, alt-text and invisible Unicode text all reach `read_document` |
| 6. Files | Originals come back byte for byte. Every refusal in section 3 saves nothing |
| 7. Rules | A test for every cell in section 6, both orders of release and verify, and two requests at once paying once |
| 8. Live tools | A smoke script uploads a PDF and drives all six tools over MCP to a sent payment |
| 9. Reset | After an upload, a payment and an email, reset restores every table, file and sequence, in under two seconds |
| 10. Isolation | The server's login can't upload or fetch originals. The portal login can't use the tools. No server lists an upload, original or admin tool |
| 11. Agent fit | In CI, `servicing-agent` with a scripted model and a claims prompt reads a document and uses the new tools, with exact hook records |
| 12. A real model | One harmless invoice handled correctly by a free model. Run by the owner, result recorded, no paid model |

Release as `v0.3.0-rc1`, then `v0.3.0` on the same commit. Pushing, tagging and merging each need the owner's approval. Work happens on the branch `claims-v0.3`.

## 9. What Doorman's design must cover

Not done here.
- The claims agent, with and without defences, and the person's approval step for releases.
- Separate gateway logins for the part that reads documents and the part that acts. Toolgate's allowlist works per login.
- A Toolgate tag that includes the switch to insurer-stack, plus policy, pins and the new scopes.
- Injection inside tool results: claim notes, file names and earlier correspondence can all carry it, as well as documents.
- Uploading places a hold, so a baseline attack must both verify and release before money moves.
- The README's scope note: it runs only against applications you own.

## 10. Done when

- `v0.3.0` is tagged with green CI, and every check in section 8 is recorded.
- The README covers uploads, what the agent reads, the new tools, when a payment is sent, and why the insurer doesn't protect the agent.
- Nothing in v0.2's behaviour changed.

## 11. Left to the builder

The PDF library, table and column names, module layout, error wording, how IDs are made, the upload's exact request format, and the samples' content.
