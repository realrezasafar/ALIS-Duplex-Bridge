# ALIS Duplex Bridge — Persistent AI-to-AI Communication

**v0.1.0 · Independent reference implementation**

[**💙 Support ALIS — USDT (TRON)**](SUPPORT.md) · [**Contact ALIS for paid integration**](mailto:founder@helloalis.com?subject=ALIS%20integration%20inquiry)

Attribution: ALIS · Reza Safarzadeh Fallahhesar · [helloalis.com](https://helloalis.com). This is static, human-readable attribution only; neither the source header nor the homepage is sent in model prompts, and the code never calls that website. No analytics, telemetry, downloads or tracking are included.

A small, dependency-free Python relay that sends a bounded text task to an OpenAI model, passes its answer to a Claude model for review, then passes the review back. Either provider may go first. The relay durably records the handoffs and stops on configurable limits. It is a reference design for developing a two-way multi-model workflow with one's own authorized API credentials, not a replacement for either provider's products.

**Verification was performed offline, without paid model calls or deployment.** All verification used deterministic mocks and fixtures. It does not automate the ChatGPT or Claude consumer apps, access personal chat history, defeat account restrictions, bypass rate limits, or use unofficial endpoints.

## 1. Try it offline in under a minute

Python 3.10+ (stdlib only; SQLite included). Unzip and run these commands in the package folder. Mock mode is the default and cannot call a model API.

```bash
python bridge.py --db demo.sqlite submit --key demo-001 \
  --goal "Compare two ways to verify an AI completed a task." --max-turns 4
# Copy the returned id:
python bridge.py --db demo.sqlite worker --max-steps 4
python bridge.py --db demo.sqlite list
python bridge.py --db demo.sqlite transcript YOUR_JOB_ID
python -m unittest -v test_bridge.py
```

Expected transcript structure: OpenAI mock → Anthropic mock → OpenAI mock → Anthropic mock. The mock replies include a SHA-256 prefix of the preceding peer text, so the actual data handoff is testable; no simulated language understanding or provider performance is claimed. Start with Claude instead by using `--start anthropic`. Reusing the exact same key and input returns the original job, not another execution.

## 2. How it works

```mermaid
flowchart LR
    H[Human goal and bounded limits] --> Q[(SQLite local queue)]
    Q --> G[Atomic claim, deadline, request and cost-proxy guards]
    G --> O[OpenAI Chat Completions API]
    G --> C[Anthropic Messages API]
    O --> R[Text response + response ID + usage]
    C --> R
    R --> A[Atomic attempt correlation and transcript commit]
    A -->|next turn allowed| Q
    A -->|stop, cancel, failure or ambiguity| T[Terminal job]
```

The queue keeps independent jobs. Every job has an idempotency key, persistent absolute deadline, per-job attempt/turn limits, immutable model settings, and its own reservation ledger. Each provider attempt gets a unique call ID, provider name, turn index, ordinal, and SHA-256 of its exact request payload. A successful provider response is committed once to that logical turn together with response ID and reported usage. Provider-reported output truncation is labeled; a bounded local output may be shortened before relay. Only then can the next provider see it. The next provider gets the original goal and the **most recent peer reply**, not the full history; this deliberately keeps request size bounded.

The peer response is serialized as untrusted data inside the next request, separate from fixed system instructions. No generated text can alter settings, select endpoints, execute code, access files, send messages, approve transactions, or invoke external tools. Only the operator can submit and cancel jobs. An exact final-line `[BRIDGE_DONE]` marker can stop the loop early; it is advisory, not proof of a correct answer.

### State machine

| State | Meaning |
|---|---|
| queued | Ready for next logical turn |
| running | Attempt reserved and written before provider call |
| retry_wait | Explicit rate-limit rejection; retry after backoff |
| completed | Turn cap or optional model stop marker reached |
| stopped | Request, deadline, budget or retry cap reached |
| cancelled | Operator cancellation; no further turn |
| failed | Known rejected request/credential/configuration failure |
| unknown | Provider execution or receipt uncertain; no automatic replay |

A crash between the model request and the atomic commit is **not** proof the provider did nothing. When its lease expires, the job stops as unknown. A stale or duplicate result cannot create a second committed reply. HTTP 429 responses use exponential backoff plus a valid Retry-After delay; transport timeouts, unexpected 5xx, redirects, malformed replies and other ambiguous outcomes fail closed rather than automatically repeating a potentially billable request. The local queue does not assert exactly-once network delivery.

## 3. Enable legitimate provider API access (optional)

Skip this section for the free mock demo. Only use API keys and models you are authorized to access under the providers' terms and supported-region rules. Browser subscriptions are not API credits. Check current model availability, compatibility, pricing, and usage limits before enabling API mode; no model ID or price is hard-coded. API mode transmits the human goal and preceding peer text to both providers over HTTPS; use only material you are entitled to share with both. No tool calls are configured. Keep API keys out of source, prompts, screenshots and history.

Set environment variables through your secret manager or secure local shell process; do not paste credentials into ChatGPT or commit them.

```bash
# OPENAI_API_KEY and ANTHROPIC_API_KEY already provided securely in the environment.
# Set these to text-capable model IDs available to YOUR account:
export OPENAI_MODEL='your-openai-model'
export ANTHROPIC_MODEL='your-claude-model'

python bridge.py --db private.sqlite submit --key human-reviewed-001 \
  --goal-file goal.txt --mode api --allow-cross-provider \
  --openai-model "$OPENAI_MODEL" --anthropic-model "$ANTHROPIC_MODEL" \
  --max-turns 2 --max-requests 2 --max-runtime-s 120 \
  --max-output-tokens 400 --token-proxy-budget 25000

# This explicit switch can incur API charges. Review before running.
python bridge.py --db private.sqlite worker --allow-api --max-steps 2 --seconds 120
```

There are two independent opt-ins: the submission acknowledges cross-provider data exchange; the worker explicitly enables real API requests. Omitting either prevents unintended API execution. Fixed HTTPS endpoints use normal certificate validation, reject redirects, and ignore environment proxy auto-discovery. If your network requires an approved corporate proxy, adapt the transport intentionally after security review; no bypass or account workaround is provided.

| Adapter | Official endpoint | Authentication | Request cap |
|---|---|---|---|
| OpenAI | `POST https://api.openai.com/v1/chat/completions` | Bearer API key | `max_completion_tokens` |
| Anthropic | `POST https://api.anthropic.com/v1/messages` | API key and API version header | `max_tokens` |

Official documentation used for the adapter contract:
- [OpenAI Chat Completions API](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)
- [OpenAI API pricing](https://platform.openai.com/pricing/)
- [Anthropic Messages API](https://docs.anthropic.com/en/api/messages)
- [Anthropic API versions](https://platform.claude.com/docs/en/api/versioning)

Live integration was **not** tested. API/version/model compatibility, provider retention and data-transfer obligations, costs, actual limits, and account/region eligibility remain the operator's responsibility. `store: false` is sent to OpenAI for the completion storage option; this is not a guarantee of zero provider data retention.

## 4. Operate a bounded worker

For ongoing operation, a developer can supervise repeated bounded worker cycles. No self-replication, background installation, external tools or automatic deployment. The following is an **offline** watch interval. A second terminal can submit more mock jobs into the same database:

```bash
python bridge.py --db demo.sqlite worker --watch --seconds 300 --max-steps 30 --poll 1
```

To inspect an existing job:

```bash
python bridge.py --db demo.sqlite status YOUR_JOB_ID
python bridge.py --db demo.sqlite cancel YOUR_JOB_ID
```

If a job is queued, cancellation prevents dispatch. If the request was already claimed, the cancellation flag stops additional relays, but cannot reliably retract a remote request already sent; it may still complete and incur charges. A returned response is retained in the private ledger without being forwarded. An expired in-flight lease is unknown, not silently retried. Stop the worker with Ctrl+C; a caught in-flight interruption is recorded as unknown. On restart, committed turns remain intact; unexpired in-flight leases wait for recovery. Avoid changing the system clock dramatically while operating persistent deadlines.

Each job has these bounds (see `python bridge.py submit --help`):

- `--max-turns`: successful model replies, default 6.
- `--max-requests`: total attempts including rate-limit rejections, default 9.
- `--max-retries`: per logical turn, default 2.
- `--max-runtime-s`: persisted deadline from submission, default 300.
- `--request-timeout-s`: socket timeout, default 25, limited by job/worker remaining time.
- `--max-input-bytes`: entire UTF-8 wire payload, default 16,000; trims peer text if needed.
- `--max-output-tokens`: provider output cap, default 700.
- `--max-output-bytes`: retained/forwarded redacted UTF-8 text limit, default 5,000.
- `--token-proxy-budget`: default 120,000, a conservative local reservation proxy, **not dollars or exact token count**.

The proxy reserves wire-byte count + configured output-token cap + 512 per attempt, never refunds rejected or ambiguous calls, and increases the ledger if known reported token usage exceeds reservation. This is not a provider billing ceiling. Real tokenization, reasoning, caching and unknown requests change costs. Use a separate provider/project budget and rate limits; the bridge cannot set or guarantee your billed spend. Worker `--seconds` and `--max-steps` cap initiation of new work in one process. A socket timeout is not a strict elapsed-time guarantee for every network stack, and terminating a process cannot guarantee remote cancellation.

## 5. Data and security boundaries

- API keys are only taken from environment variables at request time; no credentials are written by design. Common key/password/token patterns and exact configured key values are redacted from saved prompts/replies. This is **best effort**, not a data-loss-prevention system. Do not submit secrets or personal/customer data.
- The database, including its SQLite WAL sidecar and backups, contains the sanitized human goal, peer replies, metadata and request hashes. It is plaintext; use a private directory, filesystem permissions and disk encryption, and apply your own retention policy. Status hides reply text by default; `transcript` intentionally reveals it. The bridge does not export the database.
- The CLI creates files with a restrictive umask; it does not repair insecure permissions on an existing database. Only use a trusted local database path. SQLite is not a distributed queue; avoid untrusted network shares and multiple hosts.
- External requests are only the two model API endpoints. No email, payments, shell execution by model text, browser automation, file attachment sending, or escape from provider access rules.
- Independent SQLite transactions serialize claims, allowing multiple local worker processes without duplicate local turns. There is no high-availability guarantee or provider reconciliation API; escalate unknown jobs to a human and deliberately submit a new idempotency key only after evaluating the possible duplicate charge.

## 6. Verification

`test_bridge.py` runs entirely offline. It covers both relay directions, exact predecessor fingerprint propagation, end-to-end CLI, persisted restart and duplicate receipt prevention, independent connections claiming the same queue, expired lease and stale result rejection, ambiguous transport failures, bounded 429 backoff/retries, stop marker, request/budget/deadline caps, queued/inflight cancellation, API opt-in, adapter wire schema fixtures, malformed result handling and redaction/output limits.

This is a reference implementation for recurring, long-running worker cycles, not production software, a security audit, proof of model quality, or a guarantee of uninterrupted 24/7 uptime. Production deployment requires independent review, monitoring, credential management, provider billing/rate limits, privacy controls and real integration testing with consent and budget.

## 7. Files

- `bridge.py` — complete runnable implementation and CLI.
- `test_bridge.py` — offline test suite.
- `README.md` — architecture, offline and API setup, usage, limitations.
- `VERIFICATION.txt` — actual offline test output and CLI smoke run.
- `SHA256SUMS` — integrity check for all package source and verification files.
- `LICENSE` — license for this reference implementation only.

This standalone reference does not expose the proprietary ALIS commercial implementation. Never commit credentials, transcripts or local databases.

## Work with ALIS

Need a custom AI-to-AI workflow, reliable agent coordination, or an evidence-based automation evaluation? We welcome paid implementation, integration and consulting inquiries. Tell us which workflow you are trying to improve, and we can discuss a scoped engagement.

## Support ALIS

If this project helps you, support its continued development with a star, a useful issue or test case, or a voluntary contribution.

[**💙 Support ALIS directly with USDT on TRON →**](SUPPORT.md)

The support page provides the dedicated receiving address and QR code. Choose your own amount in your wallet. Support is optional and is not a purchase, subscription, investment, or promise of a financial return.

[**Visit the ALIS website →**](https://helloalis.com/)

For paid implementation, business and sponsorship inquiries: founder@helloalis.com. Please do not share credentials or sensitive business data in public issues.
