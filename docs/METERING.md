# Metering, consumption governance, and quotas

[Documentation home](README.md) · [Architecture](GATEWAY_INTEGRATION_GUIDE.md) ·
[Deployment guide](AWS_DEPLOYMENT_GUIDE.md) · [Cost planning](COSTS.md)

The opt-in metering module adds a user-aware consumption control plane around
the unmodified Open WebUI application. It can answer three operational
questions the base sample cannot answer by itself:

1. What token usage and estimated model cost did Open WebUI persist for each
   Cognito user?
2. Should the next request be admitted under that user's monthly USD and RPM
   policy?
3. Which gateway-available models are missing a defensible price, and what
   accounting or capture paths are unhealthy?

Enable it with `./deploy.sh --metering`. It is off by default.

> [!IMPORTANT]
> This module is a **governance sample**, not an exact billing system or an
> unconditional cost ceiling. In ENFORCE mode (the deploy default) an inference
> request that cannot be metered is refused, so the metering table and the
> user pool's signing-key URL must be reachable before traffic arrives.
> OBSERVE mode is the availability-first setting: it never refuses. Read the
> enforcement contract and failure posture below before relying on a quota.

## Is this module a fit?

Use it to evaluate:

- per-Cognito-subject monthly USD and request-rate controls at the inference
  boundary;
- pre-request reservations followed by provider-usage settlement;
- an append-only usage ledger and user counters;
- best-effort team allocation through Bedrock Project/workspace headers;
- a single pricing store refreshed from the AWS Price List plus operator
  overrides;
- proactive gateway↔pricing coverage and operational alarms; and
- separate admin and self-service Cloudscape views.

Do **not** treat it as:

- a monthly or daily token-quota engine;
- enforced group/team quota policy;
- a zero-overshoot hard limit (a request that fits is admitted whole, so the
  counter can pass the limit by one request's estimate, whether the requests
  differ or one body is sent again and again);
- mid-stream cutoff;
- guaranteed capture for every model/API/upstream release;
- durable billing for direct-to-gateway callers under the default refund mode;
- exact deployment-scoped invoice reconciliation; or
- a reason to call the sample production-ready.

## Lifecycle

![Optional metering lifecycle showing real-time admission, asynchronous settlement, pricing coverage, estimate recovery, operator controls, and assurance signals.](images/metering-flow-light.svg#gh-light-mode-only)
![Optional metering lifecycle showing real-time admission, asynchronous settlement, pricing coverage, estimate recovery, operator controls, and assurance signals.](images/metering-flow-dark.svg#gh-dark-mode-only)

The editable source is [`diagrams/metering-flow.mmd`](diagrams/metering-flow.mmd).
This is a mechanism sequence; the canonical system topology remains in the
[gateway guide](GATEWAY_INTEGRATION_GUIDE.md#canonical-architecture).

## Enforcement contract

### Scope and policy precedence

Admission keys usage by Cognito `sub` and UTC calendar month. The effective
policy is:

1. `USER#<sub>` policy, when present;
2. explicit `DEFAULT` policy, when present; or
3. deployment defaults.

Group policies and group counters are stored and displayed as advisory team
ceilings. The gateway admission path does not read them.

Default interceptor values are:

| Control | Default | Semantics |
|---|---:|---|
| Hard limit | USD 5 per user/month | A request is denied when previously recorded `used_usd + max(est_usd, 0)` is already at or above the limit. The check and the request's own estimate are one write, so of requests that arrive together only those that find room are admitted. Every admitted request holds an estimate of its own, a body the same user sends again included, so the counter can pass the limit by at most one request's estimate, with the request rate on or disabled. |
| Soft limit | USD 4 | The seeded Open WebUI filter can show a throttled warning toast from the user's counter snapshot. |
| Request rate | 30 requests/minute | Per-user UTC-minute bucket. The bucket is counted only while it is under the rate, in the same write as the estimate: requests that arrive together cannot pass it. |
| Output clamp | 8,192 tokens | Applied to the lane's output-token field (`max_tokens`; `max_output_tokens` on Responses) before forwarding. An absent or `null` field is set to the clamp and a larger value is lowered to it. A whole number written as `256.0` is forwarded as `256`. A value that is not a positive integer is refused (`output_tokens` below). The estimate is priced at the value that is forwarded. |
| Store-degradation grace | 10 requests per user, per container, per 5-minute window | While the quota store fails (the read, or the admission write for a cause that is not one of its own conditions or a conflict with another write), each Lambda container forwards this many requests per user and window, without an estimate (after a failed write, with the clamp, the usage option and the attribution header of an admitted request). In ENFORCE mode it then answers 503 until its window resets. The count is per container: every concurrent container has its own, so scale-out multiplies it. `GRACE_REQUESTS=0` means no grace. |

A hard or RPM value at or below zero disables that check.

### What happens before a request

For a parseable inference request with a locally verified Cognito subject, the
interceptor:

1. reads the lane from the path, once: the query string, a fragment, white
   space around the path, trailing slashes and letter case do not change it,
   and every later choice (output-token field, `include_usage`, attribution
   header, the estimate's lane) uses that lane;
2. checks the lane's output-token field (a value that is not a positive integer
   is refused before anything is read);
3. performs one strongly consistent batch read for the user counter and the
   user and default policies;
4. estimates input tokens from serialized request bytes and output tokens from
   the clamped request limit, at the current model rates from DynamoDB;
5. admits and reserves in one DynamoDB transaction: the request's own OPEN
   estimate (new key only), the counter plus the estimate (only if recorded spend is what
   was read and the open estimates leave room under the hard limit) and the
   RPM bucket plus one (only while it is under the rate). All three are
   written, or none; and
6. injects the lane-appropriate Bedrock Project/workspace header when a project
   mapping exists.

The decision uses what is **already recorded**: a request that crosses the
limit is admitted, and the next request sees the updated counter and is
denied. Requests that arrive together are decided one after another by the
store, so those that find no room, or no place in the minute's bucket, get the
429. The overshoot is at most one request's estimate, for distinct bodies and
for one body sent again alike (below). The estimate is conservative
bookkeeping, not provider tokenization.

When another write to the same counter (another admission, a settlement, the
sweeper) gets in between, the transaction is tried again on the counter as it
then is, up to 8 times in all, with a short random wait after a transaction
conflict. A request still contended after the last try is refused with 429
(`contention` below) and nothing is written: it is the user's own traffic that
kept the counter busy, so it gets no store-degradation grace.

Each admission reserves for itself. The estimate row's key is made at random
for the request (128 bits, once per invocation of the function) and is not
derived from the request, so no request is forwarded on another's estimate. A
user who sends the same body again, in the same minute or after the first
call has settled, is admitted like any other request: a row of their own, one
more estimate on the counter and one more in the bucket, or the 429 when the
counter is at the limit or the bucket full. The bound for a repeated body is
therefore the bound for distinct bodies, one request's estimate over the hard
limit, and it does not depend on the request rate: it holds with `rpm_limit`
at 0.

The gateway may run the interceptor a second time for one request (AWS asks
that an interceptor be idempotent because the gateway "may retry on
failures"), and the event it sends carries no identifier of the request, so a
retry cannot be told from the caller sending the same body again. A retry
therefore reserves again, under the same conditions: it is refused if the
first run's estimate brought the counter to the limit or filled the bucket,
and otherwise leaves a second OPEN estimate for one model call. That call's
usage event closes the oldest OPEN estimate of the user and model; the other
is closed by the first sweeper run after it is 15 minutes old, unless a later
usage event of that user and model has closed it first. While that user's calls on the model
keep settling inside that time, each closes the oldest estimate, and one
estimate more than the calls in flight stays on the counter. With `refund`
(what the stack deploys) the sweeper takes it off the counter and nothing is charged for it.
In `settle` mode it is debited at the estimate, like
[any estimate with no usage event](#orphaned-estimates-and-direct-callers):
a gateway retry then costs the user one estimate in addition to the call's
usage.

The admission path makes two DynamoDB calls for an admitted request (the read
and the transaction), a repeat and a gateway retry included, and one more for
each further try. In OBSERVE mode a request that ENFORCE would refuse at the write is
written with a second transaction. The price rows are a third read once per model and container every five
minutes. A transactional write costs twice the write units of a plain one, and
a strongly consistent read twice the read units.

In ENFORCE mode, a quota or rate deny returns HTTP 429 with an OpenAI-shaped
JSON error. The live block canary verifies the transport-level Chat Completions response. This
repository does not contain browser automation proving the exact presentation
for every Open WebUI release and all three lanes.

### A request that cannot be metered

On the three inference paths (`/chat/completions`, `/responses`, `/messages`),
ENFORCE mode forwards a request only after the steps above, with its estimate
written; the one exception is the store-degradation grace in the limits table.
One that cannot be metered is refused with an OpenAI-shaped JSON error. Only
`quota`, `rate` and `contention` are answered 429; the other answers do not
say what failed. The cause is the `Reason`
dimension of the `Metering/DenyDecisions` metric (with `Mode`) and the `reason`
field of the interceptor's decision log line.

| `Reason` | When | Answer in ENFORCE |
|---|---|---|
| `quota` | Recorded spend is at or above the hard limit | 429 `quota_exceeded` |
| `rate` | The minute's requests are at or above the RPM limit | 429 `rate_limit_exceeded`, `Retry-After: 60` |
| `contention` | Other writes to the user's counter got ahead of every try of the admission (many requests of one user at once), or a row already stood under the request's estimate key at every try | 429 `too_many_concurrent_requests`, `Retry-After: 1` |
| `no_token` | The request reaches the interceptor without a bearer token | 401 `subject_not_verified` |
| `token_unverified` | The token's signature, key ID, algorithm, or expiry does not verify against the pool's keys | 401 `subject_not_verified` |
| `no_subject` | The token verifies and has no `sub` claim | 401 `subject_not_verified` |
| `no_key_url` | The interceptor has no `JWKS_URL` | 503 `metering_unavailable`, `Retry-After: 60` |
| `key_fetch` | The signing keys were needed and could not be read from `JWKS_URL` | 503 `metering_unavailable`, `Retry-After: 60` |
| `no_table` | The interceptor has no `TABLE` | 503 `metering_unavailable`, `Retry-After: 60` |
| `store` | The read of the quota state, or the admission write, fails for a cause that is not one of its own conditions or a conflict with another write, and the container's grace for that user is spent | 503 `metering_unavailable`, `Retry-After: 60` |
| `body` | The body is absent or is not a JSON object | 400 `invalid_request_body` |
| `output_tokens` | The lane's output-token field is present and is not a positive integer (negative, zero, a fraction, text, a boolean, a list) | 400 `invalid_output_tokens` |
| `internal` | Any other error in the interceptor (a stored policy value or a request field it cannot use, for example), or an event it cannot read | 500 `internal_error`, one fixed body with no error text |

The model list and every other path are served as before in both modes: they
need none of the above and are never refused.

Before ENFORCE takes traffic, the metering table must exist and the interceptor
must be able to read the user pool's signing keys over HTTPS. The stacks this
sample deploys set both names; a deployment that changes them, removes the
table, or blocks the function's outbound access gets `no_table`, `store`, or
`key_fetch` refusals. There is no setting that keeps ENFORCE forwarding in
those states: use OBSERVE for that.

### OBSERVE mode

ENFORCE is the metering default. To evaluate decisions without refusing any
request, use the supported deploy flag:

```bash
./deploy.sh --metering --metering-mode observe \
  --profile YOUR_PROFILE --region us-east-1
```

You can instead set `METERING_MODE=observe` in the ignored `.env` file and keep
using `./deploy.sh --metering`. OBSERVE still writes RPM and reservation state
for requests it can meter, including those ENFORCE would refuse for quota or
rate. Every decision ENFORCE would refuse on (each
`Reason` above) is logged, counted on `DenyDecisions` with `Mode=OBSERVE`, and
the request is forwarded; a request that could not be metered is forwarded
exactly as it arrived. The accepted values are `enforce` and `observe`.

`deploy.sh` and the Gateway stack always set the function's `ENFORCE_MODE`.
The function refuses only when that variable is exactly `ENFORCE`; unset or
any other value behaves as OBSERVE.

### Legacy console-GSI upgrade

Fresh metering deployments create both console indexes in one pass. A metering
table created before the console indexes may require two CloudFormation updates
because DynamoDB permits one GSI addition per table update:

```bash
# First pass: add by-window only
./deploy.sh --metering --metering-gsi-phase 1 \
  --profile YOUR_PROFILE --region us-east-1

# After that update completes: add by-sub
./deploy.sh --metering \
  --profile YOUR_PROFILE --region us-east-1
```

Use this only after confirming the live table lacks both indexes. Do not leave
the phase-1 flag in routine deploy configuration.

## Usage capture and settlement

When metering is enabled, the Compute stack delivers and seeds
[`pipe/metering_filter.py`](../pipe/metering_filter.py). It is a global Open
WebUI filter with two fail-soft hooks:

- **inlet:** reads the user's counter for a rate-limited soft-limit warning;
- **outlet:** reads normalized usage persisted on the latest assistant message
  and emits one EventBridge usage event.

The interceptor forces `stream_options.include_usage=true` only for streamed
Chat Completions. Responses and Messages depend on provider/Open WebUI usage
normalization. If no nonzero usage is persisted, the outlet emits nothing.

The debit Lambda prices the event and attempts one DynamoDB transaction that:

- inserts a unique `LEDGER#<day>` row;
- adds actual USD/input/output/request counts to the monthly user counter;
- subtracts the matched reservation; and
- changes the matched estimate from OPEN to SETTLED.

Provider response ID is the preferred idempotency input. Duplicate ledger puts
are counted and skipped. Estimate matching uses the oldest OPEN estimate for the
same subject and canonical model from a bounded query; concurrent requests can
associate an event with the wrong same-model estimate even though the actual
usage still lands once.

Ledger rows expire after roughly 15 months. User counters and policies do not
use the same TTL. Resetting a counter does not delete ledger history or close
OPEN estimates; it is an enforcement reset, not an accounting correction.

## Orphaned estimates and direct callers

A five-minute sweeper looks for OPEN estimates older than 15 minutes:

- **`refund` (deployed default):** close as REFUNDED and subtract the estimate;
- **`settle`:** close at the estimate and create an estimate-based ledger row.

The stack currently hard-codes `refund`; it exposes no `deploy.sh` flag for
strict settlement. A direct caller can receive inference through the gateway
without producing an Open WebUI filter event, so its reservation is normally
refunded after the stale window. Do not describe default direct-gateway traffic
as durably metered.

## Pricing and coverage

### One runtime price store

Admission and settlement import the same resolver from [`metering/pricing/`](../metering/pricing/).
Rate precedence is:

1. model-specific operator `OVERRIDE` row;
2. AWS-published `PUBLISHED` row; then
3. unpriced.

The scheduled/on-demand refresher reads three regional AWS Price List offer
files, Bedrock control-plane model metadata, the Mantle catalog, the served
capability snapshot, and operator aliases. It writes model-keyed rates,
unmatched-review rows, refresh metadata, and `PRICING#_COVERAGE`.

A new deployment does not synchronously seed the pricing catalog. After the
first metering deploy, sign in to the console as an admin and select **Model
pricing → Refresh from AWS**, or wait for the daily schedule, before treating
USD policies as meaningful.

### Unpriced models remain available

If either input or output rate cannot be resolved, the call remains available,
its tokens are recorded, and its authoritative settled cost is `$0` with
`unpriced: true`. The coverage join and reactive metrics surface the gap; they
do not invent a price or remove the model.

Use [`scripts/diagnose-model-pricing.py`](../scripts/diagnose-model-pricing.py)
to distinguish parser/join failures from an AWS publishing gap. Add an operator
override only from a defensible source and record that provenance in the note.
Do not copy a number from a dated planning document.

### Coverage is an observation, not an invocation test

The coverage item joins:

- lane membership served by the interceptor;
- model IDs currently reported available by the Mantle catalog;
- Bedrock control-plane presence; and
- resolvable published/override rates.

It does not invoke every model. A Mantle-catalog fetch failure writes partial
coverage with an error; inspect refresh health as well as the unpriced gauge.

## Team attribution

[`config/metering-groups.json`](../config/metering-groups.json) defines ordered
Cognito groups. The Gateway stack provisions a Mantle Project per configured
group plus a catch-all and freezes the group→project map into the live
interceptor version. The interceptor chooses the first configured group and
adds:

- `OpenAI-Project` for Chat Completions/Responses; or
- `anthropic-workspace-id` for Messages.

This creates an attribution path, not an automatic finance guarantee. Activate
the project cost-allocation tags in Billing, account for propagation delay and
non-retroactivity, and validate the resulting CUR/Cost Explorer dimensions.
Requests with no configured group use the catch-all. DynamoDB group rollups are
asynchronous and advisory; exact application usage comes from ledger rows, and
billed cost comes from AWS billing data.

## Console and API

The metering deployment builds a React/Cloudscape SPA and serves it from a
private S3 origin through a separate CloudFront distribution. A dedicated
public Cognito app client uses authorization code + PKCE. API Gateway validates
JWT audiences; the Lambda separately checks Cognito group claims for admin
routes.

- **Any authenticated pool user:** module config, own current usage, own ledger.
- **Members of `admin`, `admins`, or `webui-admins`:** users/groups, policies,
  audit, estimates, metrics, alarms, subscriptions, pricing/coverage, counter
  resets, and pricing refresh.

Client-side navigation mirrors these roles, but the API is the authorization
boundary. Admin mutations are audited. Self-targeted user policy changes,
overrides, and counter resets are rejected so a second admin must act.

### Policy caveats

- `until` is a future-date marker for operator cleanup; enforcement does not
  ignore or delete an expired policy automatically.
- `GROUP#...` policy rows are advisory, not admission inputs.
- A counter reset does not rewrite the ledger or resolve reservations.
- The pricing surface has a bounded full-table-scan fallback for older
  installations whose catalog metadata lacks the current key inventory.

For a populated, non-sensitive evaluation view, follow the authorized
seed/capture/cleanup procedure in
[`images/SCREENSHOT-SPEC.md`](images/SCREENSHOT-SPEC.md). The demo script creates
no Cognito user, uses a unique conditional namespace, and blocks a second run
until its manifest is cleaned up.

## Assurance and failure posture

| Mechanism or failure | What it proves or does | What it does not prove |
|---|---|---|
| No locally verified subject (no token, no key URL, keys unreadable, token does not verify, no `sub`) | ENFORCE refuses (401 or 503 by cause); OBSERVE forwards and logs the decision; both emit `DenyDecisions` with the cause as `Reason`. AgentCore remains the upstream JWT authorizer | That the interceptor is the authorizer, or that a key-read outage leaves chat available in ENFORCE |
| No metering table configured | ENFORCE refuses with 503; OBSERVE forwards and logs the decision | Availability of chat in ENFORCE without the table |
| Body absent or not a JSON object, or the lane's output-token field not a positive integer | ENFORCE refuses with 400; OBSERVE forwards and logs the decision | Validation of the other fields inside a JSON object |
| DynamoDB failure on the admission path (the read, or the write for a cause that is not one of its own conditions or a conflict with another write) | Requests pass within the grace budget (per user and per container) without an estimate: as they came after a failed read, as an admitted request is forwarded after a failed write; ENFORCE returns 503 after that container's budget is exhausted; OBSERVE keeps forwarding | Permanent fail-open or one account-wide grace count |
| Any other interceptor error | ENFORCE answers 500 with one fixed body and no error text; OBSERVE forwards and logs the decision | That the cause is visible to the caller; it is in the function's log |
| Pricing read, metric, or filter failure | Logs/signals and preserves chat, in both modes: a failed price read estimates the request at $0 | Complete accounting for the affected request |
| Missing price | Admits and settles at $0, records tokens, emits coverage/traffic signals | Free inference or a hard pricing gate |
| Block canary | Real Cognito auth + real gateway Chat Completions path returns the expected quota 429 | Browser rendering or Responses/Messages blocking UX |
| Capture canary | Synthetic EventBridge event reaches debit/counter settlement | Open WebUI filter health, real model usage, or estimate matching |
| Disable seeded filter | Stops new Open WebUI usage events while chat continues | Capture canary failure—the canary bypasses the filter |
| Nightly reconciliation | Compares D-2 ledger token totals with matching account Cost Explorer usage types above a volume floor | Deployment/project-isolated invoice accuracy |
| Group stream rollup | Provides a low-cost advisory aggregate | Exactly-once team accounting under stream redelivery |

The CloudWatch dashboard includes degraded checks, but the stack does not create
a dedicated `DegradedChecks` alarm, and none on `DenyDecisions`. To tell
requests that were not metered from requests over a limit, read `DenyDecisions`
by its `Mode` and `Reason` dimensions. Canary alarms treat missing data as
not-breaching, so schedule/function health also deserves operator review.

## Enable and validate

```bash
./deploy.sh --metering --profile YOUR_PROFILE --region us-east-1
```

After deployment:

1. record the `ConsoleUrl`, `AdminApiUrl`, and alerts-topic outputs;
2. add the operator to a recognized Cognito admin group and sign in;
3. refresh pricing and inspect `PRICING#_COVERAGE` on **Model pricing**;
4. set an explicit DEFAULT policy only after confirming priced coverage;
5. activate and validate project cost-allocation tags if team attribution is
   required;
6. subscribe a verified endpoint to the alert topic;
7. verify block/capture canary metrics after their schedules run; and
8. test each enabled lane with non-sensitive prompts while inspecting ledger
   rows and reservations.

Keep `--metering` on every full deploy that should retain the integration.
Omitting it removes metering wiring from newly synthesized Gateway/Compute
resources but does not automatically delete an already-existing metering stack.

## Common operations

### Review module health

Use **Module health** in the console for alarms, metrics, and SNS subscriptions.
Also inspect:

- debit DLQ depth;
- pricing refresh status and coverage timestamp/error;
- unpriced invocation/admission metrics;
- OPEN estimate age/count;
- block and capture canary datapoints; and
- reconciliation scope before interpreting drift.

### Redrive debit failures

Failed events land in the metering debit DLQ. Settlement ledger puts are
idempotent, but redrive only after fixing the failure and reviewing the event
shape. Verify `DuplicateSettles` and user counters after replay.

### Roll back enforcement

Redeploy with `--metering --metering-mode observe`. This preserves resources
and accounting. Every decision ENFORCE refuses on is then logged, counted with
`Mode=OBSERVE`, and forwarded.

### Disable capture only

Deactivating the seeded metering function in Open WebUI stops new filter events
but leaves admission active. The capture canary remains green because it begins
at EventBridge; watch for missing real ledger activity and later reconciliation
signals.

### De-wire the module

A full deploy without `--metering` restores the base gateway interceptor and
omits metering assets/environment from the new task definition. The existing
Metering stack is not automatically destroyed and can keep billing. Resource
deletion is a separate, destructive operation; follow the deployment guide's
[cleanup](AWS_DEPLOYMENT_GUIDE.md#cleanup) warnings.

## Known limits

- Per-user USD/RPM policy only; no enforced token or group quota.
- Next-request enforcement: the counter can pass the hard limit by one
  request's estimate. Every admitted request reserves its own, a repeated
  body included.
- A gateway retry of the interceptor cannot be told from a repeated request,
  so it leaves a second estimate, carried until the sweeper closes one
  ([how long](#what-happens-before-a-request)): refunded by default, debited in `settle` mode.
- Input estimate uses serialized bytes rather than provider tokenization.
- All-lane persisted usage is not guaranteed by the interceptor.
- Direct gateway traffic normally refunds after 15 minutes.
- Estimate matching is oldest same-subject/same-model within a bounded query.
- Missing rates settle at $0 and do not block.
- Group rollup can double-add after partial stream redelivery.
- Reconciliation is account-wide and D-2, not an invoice subsystem.
- Policy expiry is manual.
- No browser test in this repository proves all-lane quota-error presentation.
- The base sample's metering-off isolation is implemented through conditional
  CDK wiring, but no committed synth-diff test currently gates byte identity.

## Implementation map

| Area | Source |
|---|---|
| Admission and request mutation | [`gateway/metering-interceptor/`](../gateway/metering-interceptor/) |
| Usage capture and seeding | [`pipe/metering_filter.py`](../pipe/metering_filter.py), [`pipe/metering_seed.py`](../pipe/metering_seed.py) |
| Settlement | [`metering/debit/`](../metering/debit/) |
| Pricing and coverage | [`metering/pricing/`](../metering/pricing/), [`metering/pricing-refresher/`](../metering/pricing-refresher/) |
| Recovery and derived data | [`metering/sweeper/`](../metering/sweeper/), [`metering/rollup/`](../metering/rollup/), [`metering/reconciler/`](../metering/reconciler/) |
| Assurance | [`metering/canary/`](../metering/canary/) |
| API and UI | [`metering/admin-api/`](../metering/admin-api/), [`console/`](../console/) |
| Infrastructure | [`infra/lib/metering-stack.ts`](../infra/lib/metering-stack.ts), [`infra/lib/metering-console.ts`](../infra/lib/metering-console.ts) |

The dated design investigations and rejected alternatives are indexed under
[`plans/`](plans/README.md). They are historical evidence, not current operator
guidance.
