# Metering, consumption governance, and quotas

[Documentation home](README.md) · [Architecture](GATEWAY_INTEGRATION_GUIDE.md) ·
[Deployment guide](AWS_DEPLOYMENT_GUIDE.md) · [Cost planning](COSTS.md)

The opt-in metering module adds a user-aware consumption control plane around
the unmodified Open WebUI application. It can answer three operational
questions the base sample cannot answer by itself:

1. What token usage did the provider report for each Cognito user's replies,
   and what does it cost at the catalog's prices?
2. Should the next request be admitted under that user's monthly USD and RPM
   policy?
3. Which gateway-available models are missing a defensible price, and what
   accounting or capture paths are unhealthy?

Enable it with `./deploy.sh --metering`. It is off by default.

> [!IMPORTANT]
> This module is a **governance sample**, not an exact billing system or an
> unconditional cost ceiling. In ENFORCE mode (the deploy default) an inference
> request that cannot be metered is refused, so the metering table and the
> user pool's signing-key URL must be reachable before traffic arrives. With
> the module on, the gateway's inference endpoint serves the three metered
> paths and the model list; in ENFORCE a request on any other path is refused
> ([what that changes for a deployment already in use](#a-path-outside-the-metered-lanes)).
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
- the provider's own count for a reply that was stopped before its end: such a
  reply is charged from the text that had passed
  ([What a stopped reply costs](#what-a-stopped-reply-costs));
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

A hard limit or a request rate of 0 means no limit: that check is off. The
admin API accepts 0 and refuses a negative value; enforcement reads a stored
value that is not above 0 as no limit.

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

The counter's other writers are refused the same way while a transaction holds
it, and none of them reads that as a failure of the store on the first
refusal: the reset, the block canary's pin of its own counter and the debit
function's threshold stamp try again up to five times in all after a short
random wait (a stamp still refused is left to that user's next settlement), a
settlement fails its invocation so that Lambda runs it again, and the
sweeper leaves the estimate OPEN for its next run.

Each admission reserves for itself. The estimate is stored under the id the
gateway gives the request (`REQUEST_ID`, which the gateway hands the
interceptor in the invocation's client context), and the reply is settled
against that one row ([Settlement](#settlement)). The id is not derived from
the request's content, and no header or field a client sends sets it. A
user who sends the same body again, in the same minute or after the first
call has settled, is admitted like any other request: a row of their own, one
more estimate on the counter and one more in the bucket, or the 429 when the
counter is at the limit or the bucket full. The bound for a repeated body is
therefore the bound for distinct bodies, one request's estimate over the hard
limit, and it does not depend on the request rate: it holds with `rpm_limit`
at 0.

The gateway may run the interceptor a second time for one request (AWS asks
that an interceptor be idempotent because the gateway "may retry on
failures"). A row then already stands under the request's id. The second run
reserves again, under a random key and under the same conditions: it is
refused if the first run's estimate brought the counter to the limit or filled
the bucket, and otherwise leaves a second OPEN estimate for one model call. The
reply settles the row under the request's id. The other is closed by the
first sweeper run after it is 15 minutes old: with `refund` (what the stack
deploys) nothing is charged for it, and in `settle` mode it is debited at the
estimate, in addition to the call's usage. The same random key is used for a
request that reaches the interceptor without an id; no reply can be matched to
such a row ([Replies that are not matched](#replies-that-are-not-matched)).

The admission path makes two DynamoDB calls for an admitted request (the read
and the transaction), a repeat and a gateway retry included, and one more for
each further try. In OBSERVE mode a request that ENFORCE would refuse at the write is
written with a second transaction. The price rows are a third read once per model and container every five
minutes. A transactional write costs twice the write units of a plain one, and
a strongly consistent read twice the read units. The reply adds one
asynchronous invocation of the debit function and, for a stream, one plain
write for each batch of up to three events
([What a stopped reply costs](#what-a-stopped-reply-costs)). A reply that is
not streamed adds one such write.

In ENFORCE mode, a quota or rate deny returns HTTP 429 with an OpenAI-shaped
JSON error. The live block canary verifies the transport-level Chat Completions response. This
repository does not contain browser automation proving the exact presentation
for every Open WebUI release and all three lanes.

### A request that cannot be metered

On the three inference paths (`/chat/completions`, `/responses`, `/messages`),
ENFORCE mode forwards a request only after the steps above, with its estimate
written; the one exception is the store-degradation grace in the limits table.
One that cannot be metered is refused with an OpenAI-shaped JSON error, and
so is a request on a path that is none of the three and is not the model list
(`path` below). Only `quota`, `rate` and `contention` are answered 429; of the
other answers only `path`, `body` and `output_tokens` say what was wrong with
the request. The cause is the `Reason`
dimension of the `Metering/DenyDecisions` metric (with `Mode`) and the `reason`
field of the interceptor's decision log line.

| `Reason` | When | Answer in ENFORCE |
|---|---|---|
| `quota` | Recorded spend is at or above the hard limit | 429 `quota_exceeded` |
| `rate` | The minute's requests are at or above the RPM limit | 429 `rate_limit_exceeded`, `Retry-After: 60` |
| `contention` | Other writes to the user's counter got ahead of every try of the admission (many requests of one user at once) | 429 `too_many_concurrent_requests`, `Retry-After: 1` |
| `no_token` | The request reaches the interceptor without a bearer token | 401 `subject_not_verified` |
| `token_unverified` | The token's signature, key ID, algorithm, or expiry does not verify against the pool's keys | 401 `subject_not_verified` |
| `no_subject` | The token verifies and has no `sub` claim | 401 `subject_not_verified` |
| `no_key_url` | The interceptor has no `JWKS_URL` | 503 `metering_unavailable`, `Retry-After: 60` |
| `key_fetch` | The signing keys were needed and could not be read from `JWKS_URL` | 503 `metering_unavailable`, `Retry-After: 60` |
| `no_table` | The interceptor has no `TABLE` | 503 `metering_unavailable`, `Retry-After: 60` |
| `store` | The read of the quota state, or the admission write, fails for a cause that is not one of its own conditions or a conflict with another write, and the container's grace for that user is spent | 503 `metering_unavailable`, `Retry-After: 60` |
| `path` | The path names none of the three inference paths and is not the model list. Decided before the token, the body or the table is read | 404 `unsupported_path` (an MCP request: a JSON-RPC error, see below) |
| `body` | The body is absent or is not a JSON object | 400 `invalid_request_body` |
| `output_tokens` | The lane's output-token field is present and is not a positive integer (negative, zero, a fraction, text, a boolean, a list) | 400 `invalid_output_tokens` |
| `internal` | Any other error in the interceptor (a stored policy value or a request field it cannot use, for example), or an event it cannot read | 500 `internal_error`, one fixed body with no error text |

The model list (a path ending in `/models`) is answered by the interceptor
itself in both modes: it needs none of the above, is never refused for a
quota or a missing token, and is not forwarded to a target. If the interceptor
fails while making the list, the answer is the 500 of `internal` in both
modes.

#### A path outside the metered lanes

A path is read the same way for all of this: without its query string and
fragment, without trailing slashes, in any letter case, by how it ends. What
ends in `/chat/completions`, `/responses` or `/messages` is metered; what ends
in `/models` is the model list; everything else is `path`, an event that
carries no path included. The rule is written
from what the module meters, not from a list of other paths: a request it has
no estimate, counter or price for is not sent to a model under ENFORCE.

**An MCP request.** The interceptor is the gateway's one request interceptor,
and the sample adds no MCP target to the gateway. If you add one, the gateway
hands each MCP request (`POST /mcp`) to the interceptor too. It is on no
metered lane, so it is decided as `path` and counted like any other, with
`/mcp` as the path of its decision line; the answer is in the form the gateway
takes for an MCP request:

| Mode | What an MCP request gets |
|---|---|
| OBSERVE | Passed on to the gateway's MCP targets unchanged. |
| ENFORCE | Not passed on. The caller gets a JSON-RPC error response with the request's `id` (HTTP status 200, error code `-32600`, the `unsupported_path` message, and under `error.data` the `type` `invalid_request_error` and the `code` `unsupported_path`). The `id` is `null` for a request that carries none: a notification, or a batch, which gets one error. |
| Module off (the default) | Passed on unchanged by the base interceptor. |

An interceptor error on an MCP request is answered in the same form: `path`
as above, or, if that cannot be made either, a JSON-RPC error with code
`-32603` and the fixed `internal_error` text in ENFORCE, and the request
passed on in OBSERVE. If the gateway also calls the interceptor for the
response, the response is passed on unchanged in both modes.

The module does not meter tool calls. A deployment that wants MCP tools while
ENFORCE is on puts them on a gateway of their own, without this interceptor.

What the sample itself sends is inside that: Open WebUI's two connections
(`/v1/models`, `/v1/chat/completions`, `/v1/responses`), the Anthropic pipe
(`/v1/messages`), the block canary (`/v1/chat/completions`) and the capture
and served canaries (the lanes they are given, `/v1/chat/completions` and
`/v1/responses` unless set otherwise). The model refresher does not call
the gateway's inference endpoint.

**What changes for a deployment already in use.** A client of
your own that calls the gateway's inference endpoint on another path now gets 404
`unsupported_path` in ENFORCE. To see whether you have one before it is
refused, deploy with `--metering-mode observe` first: OBSERVE forwards those
requests as they came and counts each on `Metering/DenyDecisions` with `Mode` =
`OBSERVE` and `Reason` = `path`; the decision log line carries the path as it
was received, up to 200 characters. A
count of zero over a period that covers your clients' normal use means ENFORCE
refuses nothing of theirs for this reason. With the module off (the default)
nothing changes: the gateway's base interceptor is not touched.

Before ENFORCE takes traffic, the metering table must exist and the interceptor
must be able to read the user pool's signing keys over HTTPS. The stacks this
sample deploys set both names; a deployment that changes them, removes the
table, or blocks the function's outbound access gets `no_table`, `store`, or
`key_fetch` refusals. There is no setting that keeps ENFORCE forwarding in
those states: use OBSERVE for that.

### The service tier a request is forwarded at

The module counts a call at the model's standard rate, so with the module on
a request is sent to the model asking for the standard service tier, whatever
tier its body asked for. This is a rewrite, never a refusal, and it is the
same in ENFORCE and OBSERVE: OBSERVE meters too, and the tier is what the call
is billed at.

On the three lanes the tier is asked for in the body field `service_tier`. A
request without the field is served at standard.

| Lane | Left as sent | Anything else in `service_tier` |
|---|---|---|
| `/chat/completions`, `/responses` | no field, or `default` | The field is taken out: `priority`, `flex`, `auto`, `scale`, `reserved`, `ultrafast`, a name the interceptor does not know, or a value that is not a name |
| `/messages` | no field, or `standard_only` | The field is taken out: `auto`, `priority`, `default` and the rest as above |

The field is taken out, not set to a standard name, because a request without
it is the one form every model on a lane accepts. `auto` is taken out too: it
leaves the tier to a setting outside the request. On the Messages lane the
endpoint served `auto` at standard and refused `priority` and `flex` when
this was measured (one Claude model, December 2026); the rewrite there means
such a request is answered at standard instead of refused.

The rewrite is made as soon as the lane is known, before the token is read,
on a body the interceptor can read as a JSON object. It therefore holds on
each way such a request is forwarded: admitted, forwarded by OBSERVE where
ENFORCE would refuse, and forwarded within the store-degradation grace. A
body that carries `service_tier` goes on serialized again from what the
interceptor read (the same JSON values; spacing and escapes can differ), with
the field once at most. Each request that asked for another tier is:

- logged by the interceptor as `{"decision": "tier_rewrite", "mode", "lane",
  "asked", "path"}` (`asked` is the value's first 40 characters, or the type
  of a value that is not text). The line has no subject, since it is written
  before the token is read; the `allow` line of an admitted request and the
  `quota` or `rate` line, which have the subject, carry `tier_asked`;
- counted on `Metering/TierRewrites` with the dimensions `Mode` and `Lane`,
  once per request that asked, whether it is then forwarded or refused. The
  metric is published only with its dimensions; it has no alarm and no
  dashboard line.

The reply names the tier it was served at (`service_tier`; on the Messages
lane `usage.service_tier`), so a client that asked for another tier reads
`default` or `standard` there.

**The gateway's role holds the same rule.** With the module on, the role the
gateway calls the model endpoint with carries a deny
(`StandardServiceTierOnly`) of `bedrock-mantle:CreateInference` where the
condition key `bedrock-mantle:ServiceTier` is present and is not `default`. A
request that names no tier, or `default`, was not matched when this was
measured, and neither was `auto` or the Messages lane's `standard_only`. One
that reached the model endpoint still asking for `priority` or `flex` is
answered 403 `access_denied` there; the interceptor's rewrite comes first, so
a client sees that only where OBSERVE forwards a request without the rewrite
(a body the interceptor cannot read as a JSON object, a path that names no
lane, or an error in the rewrite itself). The deny names "not `default`" and
no list of tiers, so a tier added later is covered. With the module off the
role has no such statement.

Not measured: an account that has bought reserved capacity. Where the
condition key holds `reserved` for a request that names no tier, the deny
matches every request. Before turning the module on in such an account, send
one request through the gateway and read the answer.

Headers and other fields: a tier or a latency setting sent as a header
(`X-Amzn-Bedrock-Service-Tier`, `X-Amzn-Bedrock-PerformanceConfig-Latency`)
or as the body's `performanceConfig` did not change the tier served on these
lanes when measured, and the Messages lane refused `speed` and
`inference_geo`; the interceptor leaves all of them as sent. The lifetime of a
prompt-cache write (`cache_control` with `ttl`) is forwarded as sent
([how a write is priced](#how-each-token-count-is-priced)).

**What changes for a deployment already in use.** With the module on, a
client that sets `service_tier` to `priority`, `flex` or another tier is now
served, and billed by AWS, at standard. To see whether you have such a client,
read `Metering/TierRewrites` or the `tier_rewrite` log lines. A deployment
that wants another tier for some traffic is outside what this module meters.
With the module off (the default) nothing changes: requests are forwarded
with the tier they ask for and the role is as it was.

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
as it arrived, but for a
[service tier it asked for](#the-service-tier-a-request-is-forwarded-at) in a
body the interceptor can read. The accepted values are `enforce` and `observe`.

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

### Where a charge comes from

With the module on, the gateway calls the interceptor twice: before a request
goes to the model, and again while the reply passes back. A charge is made
from those two moments and from nothing else:

| Part of the charge | Where it comes from |
|---|---|
| The token counts | The `usage` the provider wrote at the end of the reply, read by the interceptor as the reply passes; for a Messages stream, also the one-hour cache writes named at its start. For a stream that never reached its end, a count of the text that had passed ([below](#what-a-stopped-reply-costs)) |
| The model, its routing, the lane | The admitted request, stored on its estimate |
| The person, their groups, the billing group | The verified access token of the admitted request, stored on the same estimate |
| The rates | The pricing catalog, or the operator's override, when the reply is settled |
| The service tier | `standard`, the tier every request is [forwarded at](#the-service-tier-a-request-is-forwarded-at) |

The estimate and the reply are joined by the gateway's id of the request. No
reply is charged more than the usage the provider reported for it, at the
catalog price of the model and routing the gateway admitted.

Every model call is a charge of its own: each round of a turn with tool calls,
each time a reply is continued, each background task of Open WebUI (a chat's
title, for example), and each call a client makes to the gateway without the
application.

**What a signed-in user can and cannot change.** A person chooses what to ask,
of which model, how often, and with what output limit up to the clamp, and is
charged for the calls that follow. A person cannot set or change the token
counts, the model, the routing, the rates, the tier or the user of a charge.
Nothing the browser or the application sends after the reply reaches the
settlement: not the stored message, not a call to Open WebUI's API, not the
filter's event (below). A person can stop a reply before its end, and is then
charged for what had passed ([What a stopped reply costs](#what-a-stopped-reply-costs)).

### How the reply is read

The interceptor takes the usage from what ends a reply, except for one count of
a Messages stream (below the table):

| Lane | Streamed | Not streamed (status 200) |
|---|---|---|
| `/chat/completions` | The chunk with an empty `choices` list and a `usage` | The body's `usage` |
| `/responses` | `response.completed` or `response.incomplete`; `response.failed` where it holds a usage | The body's `usage`; a body with `status` `failed` only where it holds one |
| `/messages` | `message_delta` with a `stop_reason` | The body's `usage` |

A streamed Chat Completions reply reports usage only when asked, so the
interceptor sends each such request on with `stream_options` set to
`{"include_usage": true}`. A reply with an error status carries no usage and
is passed by; the sweeper closes its estimate.

The interceptor hands the counts and the request's id to the debit function
with an asynchronous invocation and passes the reply on unchanged. It never
ends a reply because of an error of its own: whatever fails, the events go on
as they came, and the estimate is left to the sweeper. The hand-over waits at
most 1 second.

One count is not in what ends a stream: how many of a Messages reply's cache
writes live one hour. The stream reports it at its start, in `message_start`,
and the end has only the sum of all writes. When the count is above zero and
the end is not in the same batch, the interceptor writes it on the request's
open estimate (`cache_write_1h_tokens`), where the debit function reads it.
That is a second table write beside the one for the text of the batch
([What a stopped reply costs](#what-a-stopped-reply-costs)), and the first batch
waits for it, at most 1 second. If it fails or takes longer, the interceptor logs a line
that ends `were not noted`. The reply's writes are then all priced as
five-minute ones, unless a slow write still lands before the reply is settled.

A Responses reply has to be the answer to its own request for this to work. The
interceptor therefore takes the field `background` out of each request on that
lane that it meters, in both modes: the client gets the finished reply, or its
stream, and not an id to ask for it later. A request that is forwarded as it came
keeps the field. That is, in OBSERVE mode, one that ENFORCE would refuse for
another cause than a limit (no verified subject, a body that cannot be read) and,
in either mode, one let through when the quota read failed. It has no estimate,
so nothing is charged for it with or without the field.

A client may ask for a compressed reply. With `Accept-Encoding` set to `gzip`,
`br` or both, the gateway handed the interceptor plain text on every lane, for
streams and whole replies (18 requests, December 2026), and the client got plain
text too. The interceptor leaves the header as it is.

**What it does to a stream.** The gateway hands the interceptor a streamed
reply in batches of up to three events (`MaxEventsPerInvocation` in
`infra/lib/gateway-stack.ts`) and sends each batch on when the function
returns. Measured in one Region in December 2026, a few requests for each
figure, at the client:

| Interceptor | Chat Completions, first event | Messages, first event | Messages, end of the reply |
|---|---:|---:|---:|
| Requests only | 486 ms | 416 ms | 1,118 ms |
| Batches of 3 (what the stack deploys) | 526 ms | 604 ms | 1,164 ms |
| Batches of 10 | 1,120 ms | 601 ms | 1,117 ms |
| Batches of 1 | 564 ms | 468 ms | 1,532 ms |

So with batches of 3 the first event came less than 0.1 second later on Chat
Completions and about 0.2 seconds later on Messages, where the first event is
`message_start` and not yet text. These figures are from before a batch waited
for a table write; [What a stopped reply costs](#what-a-stopped-reply-costs) has
what the write adds.

### What the filter in Open WebUI does

The Compute stack also delivers and seeds
[`pipe/metering_filter.py`](../pipe/metering_filter.py), a global Open WebUI
filter with two hooks. Neither can fail a chat, and neither sets a charge:

- **inlet:** reads the user's counter and shows a rate-limited warning when
  the soft limit is passed. It waits at most `WARN_READ_TIMEOUT_SECONDS` (2)
  for the counter, then lets the turn go on without a warning; after a read
  that failed it does not read again for a minute. For a router model it also
  keeps the router's choice for the outlet, up to 4,096 turns at once.
- **outlet:** sends one event with the usage Open WebUI stored on the message
  to the metering event bus. **No rule of the module reads that bus**, so the
  event has no effect. The bus stays for a rule of your own. The event is
  written by the application: do not charge from it.

An event the filter cannot deliver is one line in the application log that
starts `METERING_USAGE_DROP`. It needs no action
([Send a dropped usage event again](#send-a-dropped-usage-event-again)).

The seeder installs the filter's code when a task starts, so a deployment
runs a changed filter only after the Compute stack has been deployed with it
and its tasks replaced. The seeder's log line `filter content sha256=` is the
hash of the file it installed (`sha256sum pipe/metering_filter.py`); the
valves an administrator set are kept, and the ones a version adds take
their defaults.

### How each token count is priced

A settlement works from five counts. `input_tokens` is the whole input of the
call. Two parts of it have rates of their own: `cached_tokens`, the
tokens read from a prompt cache, and `cache_write_tokens`, the tokens written
to one. `cache_write_1h_tokens` says how many of those written live one hour;
only the Messages API reports it. `output_tokens` is the output.

| Count | Catalog rate | Where a row has no such rate |
|---|---|---|
| Input less the reads and the writes | `input` | The model is unpriced |
| Cache reads (`cached_tokens`) | `cache_read` | `input` |
| Cache writes that live one hour (`cache_write_1h_tokens`) | `cache_write_1h` | `cache_write`, the write rate without a lifetime, then `input` |
| All other cache writes (`cache_write_tokens` less those) | `cache_write_5m` for a Claude model (a catalog id that starts with `anthropic.`), `cache_write_30m` for any other | `cache_write`, the write rate without a lifetime, then `input` |
| Output | `output` | The model is unpriced |

A cache rate is looked up only for a reply that holds that count. A cache
count charged at the `input` rate sets `rate_fallback` on the ledger row, as
a rate taken from another tier or routing does. A write charged at the rate
without a lifetime does not, since that is the rate the catalog holds for it;
a one-hour write does, since its own rate is a different one. The price list
held a one-hour rate for every Claude model in `config/model-capabilities.json`
on 2026-12-29, in-Region and global.
An operator override is followed before the published rates. A cache count
the override does not name is charged at the override's `cache_write` where
it is a write and the override sets one, otherwise at the override's `input`
where it sets one (flagged `rate_fallback`): the published cache rates are
not mixed into a model whose input rate the operator set. With neither, the
published rate applies. The row's `price_source` is that of its input and
output rates.

The ledger row keeps the whole input in `tokens_in`, the reads in
`tokens_cached` and the writes in `tokens_cache_write`, with `rate_in`,
`rate_out` and, for a count the row charged, `rate_cache_read` and
`rate_cache_write`. A row with one-hour writes also has their count in
`tokens_cache_write_1h`, which is part of `tokens_cache_write`, and their rate
in `rate_cache_write_1h`; `rate_cache_write` is then the rate of the other
writes, and absent where there are none. The monthly counter's input count
stays the whole input.

A reply whose reads and writes together exceed its input cannot be split.
Its whole input is charged at the `input` rate, its row holds no cache count,
and the debit function logs one line that starts `cache counts exceed the
input`.

Where the interceptor takes the cache counts from:

- Chat Completions and Responses report them inside the input, in
  `prompt_tokens_details` and `input_tokens_details` (`cached_tokens`,
  `cache_write_tokens`).
- The Messages API reports them beside the input (`cache_read_input_tokens`,
  `cache_creation_input_tokens`). The interceptor adds both to the input, so
  the input is whole on every lane. The one-hour writes are
  `cache_creation.ephemeral_1h_input_tokens` of the same usage; a stream has
  them [only at its start](#how-the-reply-is-read). They are never counted
  above the writes the end of the reply reports.

The Claude pipe does not ask for caching: it sends no `cache_control`, so a
Claude request through it reads and writes no cache today.

Nothing is recomputed. Ledger rows written by an earlier version stay as they
are; the oldest have no `tokens_cache_write` and no cache rate, and their
`tokens_cached` was charged at the `input` rate.

Measured in December 2026:

- GPT-5.4 and GPT-5.5 report `cached_tokens` on Responses through the gateway:
  10,513 of 10,515 input tokens when a prompt was sent a second time.
- Of the open-weight models on Chat Completions, `openai.gpt-oss-20b` reported
  cached tokens on some repeated prompts and none on others. Its rows in the
  price list have no cache-read rate, so they are charged as input.
- `cache_write_tokens` of a Chat Completions usage sits in
  `prompt_tokens_details`, where the interceptor reads it. That is from GPT-5.4
  called at the endpoint's own `/openai/v1` path: through the gateway, GPT-5.4
  and GPT-5.5 answer Chat Completions with 400, since the endpoint does not serve
  them on the route the gateway uses. The count was 0, so a write above zero is
  still not measured on this lane.

A model that reports no cache count is charged its whole input at
the `input` rate.

### Settlement

The debit function reads the estimate stored under the request's id, prices
the counts and attempts one DynamoDB transaction that:

- inserts a unique `LEDGER#<day>` row;
- adds actual USD/input/output/request counts to the monthly user counter;
- subtracts the estimate from the counter that holds it, the one of the month
  the estimate was admitted in (the same counter, except for a reply that ends
  in the month after its request); and
- changes the estimate from OPEN to SETTLED and writes the reply's input and
  output counts on it.

**One reply is one charge.** The estimate leaves OPEN once, in the same
transaction as the debit. The same usage delivered twice finds it SETTLED with
the same counts, is counted in `DuplicateSettles` and writes nothing. Usage
that finds no open estimate for any other reason is counted in
`UnmatchedReplies` and charges nothing
([Replies that are not matched](#replies-that-are-not-matched)). No search is
made for another estimate, so requests of one user that run together cannot
take each other's.

The ledger row's `idem` is `req#<request id>`, its `source` `GATEWAY`, or
`GATEWAY_PARTIAL` for [a stopped reply](#what-a-stopped-reply-costs). It has
no chat, message or workspace-model id: the gateway does not see them. A chat
through a workspace model or a router model is on the ledger under the model
the gateway was asked for. Rows of an earlier version keep the
attributes they were written with.

A turn with tool calls passes admission once per model call, holds one
estimate per call, and each call's reply settles its own.

A model with no price row settles at $0 and is flagged unpriced. A price read
that fails is different: it is not cached, the invocation fails, and after
Lambda's two further tries the hand-over is kept in the debit DLQ, whose alarm
fires. Nothing is settled at $0 because the catalog could not be read. A
hand-over kept there can be settled only while its estimate is open
([Redrive debit failures](#redrive-debit-failures)).

Ledger rows expire after roughly 15 months. User counters and policies do not
use the same TTL. Resetting a counter does not delete ledger history; it is an
enforcement reset, not an accounting correction. It sets the recorded spend of
that user and month to 0 and closes the user's OPEN estimates of that month in
the state `RESET`, taking each one off the counter in the same write. The
sweeper and the debit function act only on OPEN estimates, so a reply that
was under way at the reset is not charged: its estimate is closed, and its
usage is counted in `UnmatchedReplies`
([Counter reset](#counter-reset)).

### What a stopped reply costs

A reader who stops a reply, or a connection that is lost, ends the stream before
the provider reports its usage. The user is then charged for what had passed:
the text the gateway had received from the model, and the request's input. The
charge is never more than the request's estimate, and is meant to stay below
what the provider bills for the same text. A request whose estimate was 0 USD,
because its model had no price when it was admitted, stays free when it is
stopped.

**How it is counted.** The interceptor counts the text of each batch as it
passes and adds the count to a row beside the estimate (`SEEN`). The row holds
counts and times, never text. A sweeper run that finds the estimate open and the
row at least 15 minutes old hands the counts to the debit function, which writes
the charge and closes the estimate in one transaction. The ledger row's `source`
is `GATEWAY_PARTIAL`.

| Part | Messages | Chat Completions, Responses |
|---|---|---|
| Input | The provider's own count, which a Messages stream reports at its start, cache reads and writes included | A count of the text in the request. Images, files, and the names and parameters of tools are not in it |
| Rate of the input | Each part at its own rate | The model's `cache_read` rate, or its `input` rate where it has none (below) |
| Output | A count of the text, thinking, and tool arguments that passed | The same |

A token is counted for every six characters, or for every 3.3 of Chinese,
Japanese, or Korean; the letters 6 to 20 of a long word are left out. An event
with text in it is one token at least. The count of a request stops at one
million characters, of which each part of a message takes 20 beside its text, so
that a very long request does not hold up its admission. On Chat Completions and
Responses, what is behind that is not charged if the reply is stopped.

For example, a reader stopped a GPT-5.4 reply on Responses after 32 events with
text. The text counted as 71 tokens and the short prompt as 10. At 16.50 USD a
million output tokens and 0.275 USD a million cached ones, the charge was
0.00117 USD. The estimate it replaced, for the longest reply the request
allowed, was 0.04136 USD.

**Measured in December 2026.** On complete replies this count can be compared
with the provider's. It was never above it, in 1,257 replies taken from the endpoint
directly and, through a gateway, 118 outputs and 160 inputs:

| Counted, as a share of the provider's count | Median of the direct replies |
|---|---:|
| Output, English text | 0.68 |
| Output, tool calls | 0.57 |
| Output, code | 0.53 |
| Output, Chinese text | 0.40 |
| Output, JSON | 0.30 |
| Highest output of all | 0.77 |
| Highest input of all | 0.91 |

So the output of a stopped reply costs about a third less than at the provider's
count for English text, and half or less of it for JSON and Chinese. That is the
price of a rule that is meant never to charge too much.

Some of what the provider counts is not counted here at all: reasoning that the
model does not show (GPT-5.5 reported 20 such tokens in a reply of 27) or shows
only as a summary on Responses, the names of the tools it calls, and what it
wrote after the gateway stopped reading. In the other direction, the gateway was
up to five events ahead of the reader at the stop, and those are charged.

A Responses request with `truncation` set to `auto` can lose part of a prompt
that is longer than the model's context. The count is of the whole prompt then;
the estimate is the bound.

**The rate of the input.** On Chat Completions and Responses the provider says
only at the end how much of the input came from its cache. The variable
`STOPPED_INPUT_RATE` of the sweeper function, set in `infra/lib/metering-stack.ts`,
decides; there is no `deploy.sh` flag for it:

| Value | What it does | Where it is wrong |
|---|---|---|
| `cache_read` (deployed default) | Charges the counted input at the cache-read rate | Undercharges input that was not cached. For GPT-5.4 and GPT-5.5 the rate is a tenth of the input rate, so up to nine tenths of that input's price is not charged |
| `input` | Charges it at the input rate | Overcharges input that was cached, for those models up to ten times its price |

The default follows from how a chat works: each turn sends the earlier ones
again, and a repeated input is nearly all cached. GPT-5.4 and GPT-5.5 reported
10,513 of 10,515 input tokens as cached when a prompt was sent a second time. A
model without a cache-read rate is charged at its input rate under either value,
as its complete replies are. A Messages reply is not affected.

**When it is charged.** 15 to 20 minutes after the last batch: the row has to be
15 minutes old, and the sweeper runs every 5. Until then the estimate stays on
the user's counter. A reply that is still running keeps its estimate open for as
long as batches come, those that only keep the connection alive included. If the
debit function fails each time, the sweeper hands the counts over at every run
for an hour from the first; `SWEEPER_MODE` then closes the estimate, 75 to 80
minutes after the last batch. A sweeper that did not run for a while starts its
hour when it runs again.

**What is not charged this way.**

- *A request the provider refused, or a reply it ended with an error.* It has no
  such row or a row marked `failed`, and `SWEEPER_MODE` decides
  ([Orphaned estimates](#orphaned-estimates-and-direct-callers)).
- *A stream stopped before the model's first output.* The same. On Responses the
  events `response.created` and `response.in_progress` come before that.
- *A reply that is not streamed.* The gateway fetches it whole, so a client that
  leaves early is charged the full usage the provider reported (three of three
  requests, one on each lane).

A stream that ends by itself and reports no usage is charged by its text too.

**What the counting costs.** Each batch waits for its write: 6 ms at the median,
at most 14 ms for nine in ten, 155 ms at most in 2,452 writes. Medians of eight
streams each, at the client; the replies differ in length, and so more than the
writes do:

| Lane | First event, without → with | End of the reply, without → with |
|---|---:|---:|
| Chat Completions | 637 → 645 ms | 3.9 → 3.8 s |
| Responses | 357 → 375 ms | 3.9 → 4.3 s |
| Messages | 506 → 520 ms | 3.3 → 3.5 s |

A write is tried once and waited for at most 250 ms. After two failures in a row
the container writes none for 10 seconds, so a table that is slow or down costs a
long reply two such waits in every 10 seconds. The write of the reported usage,
or of the error that ended the reply, is tried all the same. Text that is not counted then is not charged if the reply is
stopped.

**A batch handed over twice.** A Responses event has a sequence number, and a
batch that comes again adds nothing. The events of the other two lanes have
nothing to tell a second delivery by, and would be counted twice. No batch came
twice in 3,100, with up to 12 streams at once. The estimate is the bound.

### Replies that are not matched

`UnmatchedReplies` (namespace `Metering`, no dimensions) counts replies whose
usage charged nothing. The alarm `…-unmatched-replies` notifies the alerts
topic at the first one in 15 minutes, because such a reply is charged late, by
its text only, or not at all. The dashboard shows the count as "Replies not charged by their
usage". It is normally 0.

The cause is in one of two logs. The interceptor's
(`…-gw-metering-interceptor`) has one JSON line per reply, with `reason`:

| `reason` | What happened | What to do |
|---|---|---|
| `no_usage` | The reply ended without counts the interceptor can read | See which `lane` it is. A provider that changed the shape of its usage shows here for every reply of the lane. The exception is a Chat Completions stream that ends with no usage chunk at all: no line is written, it is charged by its text ([above](#what-a-stopped-reply-costs)), and the capture canary reports Failure |
| `no_request_id` | The gateway handed over no request id with the reply | The join is gone for every reply until the interceptor is changed; the line has the counts |
| `not_queued` | The debit function could not be invoked within a second, or refused the invocation | Read the warning before it. The sweeper sends the same counts again from the reply's row, 15 to 20 minutes later. If the log also says `what the reply has shown was not written`, the row may lack them: send the line's hand-over, under `gateway_usage`, again (below) while the estimate is open |
| `failed` | An error in the interceptor's own code | The line and the log around it have the error's class |

The debit function's log (`…-metering-debit`) has `usage of request <id>
settles nothing: its estimate is <state>`:

| State | What happened |
|---|---|
| `none` | No estimate was written under that id: the request was forwarded in OBSERVE or within the store-degradation grace without one, or the id of the reply is not the id of the request |
| `REFUNDED`, `SETTLED_AT_ESTIMATE` | The sweeper closed it first. Either the reply had no row of what it showed, or one marked `failed`, and took longer than 15 minutes (or its hand-over waited that long); or the debit had failed for the whole hour in which the sweeper sent its counts |
| `RESET` | The user's counter was reset while the reply was under way |
| `SETTLED` | It was settled before, on other counts. One case is a stream that paused for more than 15 minutes, was charged by its text, and then ended |

**When many replies are `none` or `no_request_id` at once**, the id no longer
joins the two calls. That the gateway gives one request the same id at both
calls is measured (35 of 35 requests, 152 batches of streamed events, one
Region, December 2026) and is not promised by the service's documentation; the
alarm is there for the day it changes. Until the interceptor is
changed, no reply is charged by its usage and the sweeper closes the estimates, so decide on
its mode ([below](#orphaned-estimates-and-direct-callers)).

To send a `not_queued` line's hand-over again, take the object under
`gateway_usage` and invoke the debit function with it. Sending it twice
charges once:

```bash
aws lambda invoke --function-name <prefix>open-webui-metering-debit \
  --cli-binary-format raw-in-base64-out \
  --payload '{"gateway_usage": {"request_id": "…", "ts": 0, "input_tokens": 0, "output_tokens": 0, "cached_tokens": 0, "cache_write_tokens": 0}}' \
  /dev/null
```

It settles only while the estimate is open: until the first sweeper run after it
is 15 minutes old, or 15 minutes after the reply's last batch where the row
holds counts. Later it charges nothing, and there is no command that adds the
charge afterwards.

## Orphaned estimates and direct callers

A client that calls the gateway without the application is charged as the
application is: the usage is read from the reply, whoever asked for it. An
estimate is left open when its request got no reply that ends with a usage: the
provider refused or failed it, the reply was cut before its end, or it
[was not matched](#replies-that-are-not-matched).

A five-minute sweeper looks for OPEN estimates older than 15 minutes. One whose
reply had begun is charged for what had passed, or, where the reply's row holds
the usage the provider reported, by that usage
([What a stopped reply costs](#what-a-stopped-reply-costs)). `SWEEPER_MODE`
decides for all others:

- **`refund` (deployed default):** close as REFUNDED and subtract the estimate;
- **`settle`:** close at the estimate and create an estimate-based ledger row.

It is a variable of the function, set in
`infra/lib/metering-stack.ts`; there is no `deploy.sh` flag for it.
`settle` charges the estimate for every such request, those the
provider refused included.

An estimate that a settlement or a reset closed first is skipped. One whose
write DynamoDB cancelled because another write held the estimate or its
counter is not closed: it stays OPEN and the next run takes it. `SweptEstimates`
and `SweptEstimateUSD` count only what the sweeper closed itself. In `settle`
mode the ledger row is dated by the estimate (its `created_at`), not by the
sweep, so an estimate made in a month's last minutes and swept in the next
month is in the same month on the ledger, on the user counter and on the group
counter.

An estimate whose write DynamoDB cancels for any other cause (the reason on
its counter is a validation error, for example) is one the sweeper cannot
close. It writes an error to its log with the estimate's key and the codes of
the cancellation's reasons, leaves the estimate OPEN, and goes on: the
estimates behind it, of every user, are closed in the same run. When the pages
are finished and `SweptEstimates`, `SweptEstimateUSD` and the summary line
(with the count as `failed`, and those left for a reply that may still be running or
handed to the debit function as `running` and `handed_over`) are out, the run fails, naming the count, the
first such estimate and its reasons. Such an estimate stays OPEN, on its
user's counter, and fails every run for as long as its cause lasts: one run
where the reason was a throttled write; where the cause is in the rows
themselves, until it is removed or DynamoDB deletes the expired row, 7 days
after its admission at the earliest (the deletion takes nothing off the
counter). No writer of this version makes such rows. A write
that fails without a cancellation (throttling, the table or the role
refusing) ends the run where it is, after the metrics and the summary line for
what it had closed (`"complete": false` on the line); the next run starts
over 5 minutes later. Lambda does not
run a failed sweep again (the function's asynchronous retries are 0): the
schedule is the retry, and a failed run is one error on the function's
`Errors` metric. The alarm `…-sweeper-errors`
([Assurance and failure posture](#assurance-and-failure-posture)) notifies when
runs fail for 15 minutes on end.

## Pricing and coverage

### One runtime price store

Admission and settlement import the same resolver from [`metering/pricing/`](../metering/pricing/).
Rate precedence is:

1. model-specific operator `OVERRIDE` row;
2. AWS-published `PUBLISHED` row; then
3. unpriced.

The scheduled/on-demand refresher reads three regional AWS Price List offer
files, Bedrock control-plane model metadata, the Mantle catalog, the served
capability list, and operator aliases. It writes model-keyed rates,
unmatched-review rows, refresh metadata, and `PRICING#_COVERAGE`.

A Price List row that names a model, not a model id, is bound to the Bedrock
control-plane model of the same name. A marketplace product is listed with its
provider in front (`OpenAI GPT-6 Astra (Amazon Bedrock Edition)`), so a name
that matches no model's name is compared once more with each model's provider
and name together. Both comparisons take the whole name, normalized the same way; a name with no
match or more than one stays in the unmatched review list.

The published grid has one leaf per service tier the Price List names:
`standard`, `batch`, `flex`, `priority`, `latency_optimized` and `ultrafast`.
Settlement is at `standard`, and so is admission. Every call
is therefore metered at the model's standard rate, and the gateway sends each
request on the three lanes asking for the standard tier
([the service tier a request is forwarded at](#the-service-tier-a-request-is-forwarded-at)).
The other leaves are in the grid for the console and the export; no call
through the gateway is priced from them.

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

"Lane membership served by the interceptor" is the same list the interceptor
answers `GET /v1/models` from, found by the same rule (next section). If the
row cannot be read during a pricing refresh, that refresh joins against the
packaged snapshot and logs a warning.

## The model list with the scheduled refresher

This section applies when the module is deployed together with the scheduled
model refresher (`ENABLE_MODEL_REFRESH=true`, see the
[gateway guide](GATEWAY_INTEGRATION_GUIDE.md#scheduled-refresh)). Without that
refresher the interceptor serves the snapshot in its package
(`config/model-capabilities.json` as of the deployment) and reads nothing else.

### Where the list is

The refresher writes one row of the metering table:

| Attribute | Type | Meaning |
|---|---|---|
| `pk`, `sk` | S | `CONFIG#MODEL_CAPS`, `CURRENT` |
| `caps` | S | JSON: `{"chat_completions": [...], "responses": [...], "messages": [...]}` |
| `rev` | N | 1 on the first write, one more on each later write |
| `updated_at` | N | Epoch seconds of the write |
| `previous` | S | JSON of the list that write replaced; on the first write, the packaged snapshot |
| `hold` | BOOL | Set by an operator: the refresher writes nothing while it is there with any value but `false` |

One rule decides what is served, and the interceptor's listing, the refresher's
comparison and the pricing coverage join all use it
([`gateway/served_caps.py`](../gateway/served_caps.py)):

- the row's `caps`, when the refresher is deployed and `caps` is valid: three
  lanes, each a list of model ids, with at least one chat model;
- otherwise the packaged snapshot. That covers no row, a row without `caps`,
  and a `caps` that is not valid.

The refresher has no permission on the interceptor function. Of the table it
may read and write the `CONFIG#MODEL_CAPS` partition, which holds this row and
nothing else, so the interceptor's code and
configuration change only by a deployment, behind the canary. The list is not
in the interceptor's environment; a `MODEL_CAPS` variable there is not read.

Each interceptor container reads the row at most once a minute, so a write, a
hold or a deletion is served everywhere about a minute later. A read that fails
is not retried within that minute and never fails the listing: the container
keeps the last list it read, or the packaged snapshot if it has read none, and
counts `ModelCapsFallback` (namespace `Metering`, dimension `Reason` =
`read_failed`). A `caps` that is not valid counts the same metric with
`Reason` = `malformed`. Neither has an alarm; add one if the list matters to
you more than the snapshot's age.

### A list change has no canary

The CodeDeploy canary covers interceptor code and configuration. A new list is
data, and is served by every container within about a minute of the write.
What stands in for a canary:

- the refresher writes only a list the rule above serves;
- the collapse guard refuses a run in which a populated lane loses more than
  half its models, compared with what is served (the packaged snapshot when
  there is no valid row);
- the write is conditional on the row having the `rev` the run read and no
  `hold`, so it never overwrites a hold, a deletion or another run's write
  made during the run (a `caps` edited by hand without `hold` is not seen:
  set `hold` with it); and
- every write keeps the list it replaced in `previous`.

Every refusal is published to the `ModelRefreshTopicArn` topic. Subscribe to
it: it is also where a held row is reported, on every run, and where a run
says that its refresh of the gateway target failed or found no target, also
when the list is unchanged.

The guard has one case with no automatic way out: the packaged snapshot was
probed in another Region or account, or a lane has lost more than half its
models for good, and there is no valid row. Every run is then refused and the
snapshot stays served. Probe again
(`scripts/probe-model-capabilities.py`, see the
[gateway guide](GATEWAY_INTEGRATION_GUIDE.md#manual-snapshot-refresh)), commit
`config/model-capabilities.json` and deploy; the notification says the same.

### Read, put back, hold, release

`TABLE` is the metering table (`open-webui-metering`, with the environment
prefix if the deployment has one). `hold` is a reserved word in DynamoDB
expressions, hence `#h`.

```bash
KEY='{"pk":{"S":"CONFIG#MODEL_CAPS"},"sk":{"S":"CURRENT"}}'

# What is in the row (nothing printed: no row, the packaged snapshot is served).
aws dynamodb get-item --table-name "$TABLE" --key "$KEY" --consistent-read

# Serve the list from before the last write again, and keep it.
aws dynamodb update-item --table-name "$TABLE" --key "$KEY" \
  --update-expression 'SET caps = previous, #h = :t' \
  --condition-expression 'attribute_exists(previous)' \
  --expression-attribute-names '{"#h":"hold"}' \
  --expression-attribute-values '{":t":{"BOOL":true}}'

# Serve the packaged snapshot again, and keep it.
aws dynamodb update-item --table-name "$TABLE" --key "$KEY" \
  --update-expression 'SET #h = :t REMOVE caps' \
  --expression-attribute-names '{"#h":"hold"}' \
  --expression-attribute-values '{":t":{"BOOL":true}}'

# Release: the next run compares with what is served and may write.
aws dynamodb update-item --table-name "$TABLE" --key "$KEY" \
  --update-expression 'REMOVE #h' --expression-attribute-names '{"#h":"hold"}'

# Start over from the packaged snapshot: no row, no hold.
aws dynamodb delete-item --table-name "$TABLE" --key "$KEY"
```

`previous` holds one list. After `SET caps = previous` the row's `caps` and
`previous` are equal until the next write; to go further back, use the table's
point-in-time recovery or write `caps` by hand (and set `hold`, or the next run
replaces it). While `hold` is set the refresher still probes, still refreshes
the connector target, and publishes "list HELD by an operator" with the diff it
did not apply on every run, so a hold is not forgotten.

### After an upgrade, and when the refresher is turned off and on

- **Upgrading a deployment that had both the module and the refresher.** Until
  the refresher's next run the served list is the packaged snapshot, not the
  list the earlier refresher had last written to the function. Invoke the
  refresher once after the deployment (the function of the gateway stack
  whose name contains `ModelRefresher`, with an empty event; find it with
  `aws lambda list-functions --query "Functions[?contains(FunctionName, 'ModelRefresher')].FunctionName"`)
  instead of waiting for the schedule, or accept the snapshot for that time. The interceptor's new version goes
  through the canary like any deployment; during it, the new version serves
  the snapshot and then the row, and the old version serves what it served.
- **The gateway stack is updated before the metering stack.** A run of the
  refresher before the table exists publishes "LIST READ FAILED" and writes
  nothing; the next run after the metering stack is deployed writes the row.
- **Turning the refresher off** (a deployment without `ENABLE_MODEL_REFRESH`)
  makes the interceptor and the coverage join stop reading the row: the
  packaged snapshot is served. The row stays in the table.
- **Turning it on again** serves that row again until the next run. If the row
  is old and you do not want it served for that time, delete it before the
  deployment. If the next run's collapse guard trips against it (the old list
  has more than twice the models the Region now answers for a lane), the row
  stays and the notification says so: delete the row, and the following run
  compares with the packaged snapshot.
- **Rolling back to a version from before this row** leaves the row unread.
  That version's interceptor serves the list of its own environment or
  package, as it did.

## Team attribution

[`config/metering-groups.json`](../config/metering-groups.json) defines ordered
Cognito groups: `admin`, `power-users` and `basic-users`, three of the groups
the Auth stack creates. A name in the file that is not a group of the pool
attributes nobody's requests. If you made a group of your own in the pool,
add its name to the file, in the place its precedence has.

The Gateway stack provisions a Mantle Project per configured
group plus a catch-all and freezes the group→project map into the live
interceptor version. The interceptor chooses the first configured group and
adds:

- `OpenAI-Project` for Chat Completions/Responses; or
- `anthropic-workspace-id` for Messages.

Projects can be archived but not deleted, and an archived project refuses
inference. When the provisioner's resource is deleted (the Gateway stack is
deleted, the module is taken out
([De-wire the module](#de-wire-the-module)), or the environment prefix changes),
it archives only the projects it names exactly (the environment prefix plus each
configured group, and the catch-all); any other project is left as it is,
whatever its name starts with. One it could not list or archive is named in the
provisioner's log and stays active. Removing a group from the configuration, or
changing the Mantle Region, leaves the projects that are no longer mapped active
and names them in the log; archive them yourself once nothing sends their ids.

A deployment made while the file had `admins` in the place of `admin` changes
at its next deploy with metering on: a project for `admin` is made; requests
of the members of `admin` are attributed to it from then on (before, to the
next of their groups in the file, or to the catch-all); the interceptor gets
the new map as a new version, through its staged deployment; and the `admins`
project stays active with nothing mapped to it, named in the provisioner's
log. Spend already attributed does not move. Admission is not touched: it is
by person and by default, not by these groups; the ledger rows and the
advisory group counters of those members carry `admin` from then on. If your
pool has a group `admins` of your own, put that name back in the file.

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

The console's client, `metering-console`, has no secret and signs a person in
through Managed Login alone. It names one flow, `ALLOW_REFRESH_TOKEN_AUTH`,
the refresh of a token it issued: no SRP, no password and no admin flow, so
the Cognito API signs nobody in through it. Its scopes are `openid`, `email`
and `profile`. An existing deployment gets the flow at its next deploy
([upgrade runbook](UPGRADE_RUNBOOK.md#the-metering-consoles-client-names-its-flow-on-an-existing-deployment)).

- **Any authenticated pool user:** module config, own current usage, own ledger.
- **Members of `admin`, `admins`, or `webui-admins`:** users/groups, policies,
  audit, estimates, metrics, alarms, subscriptions, pricing/coverage, counter
  resets, and pricing refresh.

The API takes 50 requests a second and a burst of 100, set as the default of
the routes of the `$default` stage (scripts) and of the console's `api` stage
alike; above that the API answers 429. The console asks for a handful of
things when a page opens and one for each action, so a person does not reach
the limit. The settings `adminApiRateLimit` and `adminApiBurstLimit` change it
([`infra/README.md`](../infra/README.md)). Both stages write one line for each
request to the log group `/aws/vendedlogs/apigateway/open-webui-metering-admin`
(with the environment's name before `open-webui` in a named environment), kept
30 days: the request's id and time, the stage, the route, the status, the
address the request came from, the subject of the token, the authorizer's or
the integration's error, and the answer's size and time. The address is the
one API Gateway records as the request's source; on `api`, which the
console's requests reach through CloudFront, treat it as the browser's all
the same. No header, query string or body is written. The
subject and the address are personal data: who may read the group, and
whether 30 days suits, are yours to decide. What an administrator changed is
in the audit records, not here.

Client-side navigation mirrors these roles, but the API is the authorization
boundary. Admin mutations are audited. Self-targeted user policy changes,
overrides, and counter resets are rejected so a second admin must act.

### Policy and override input

`PUT /policy/{scope}` and `POST /override` take `hard_limit_usd` (required),
`soft_limit_usd`, `rpm_limit`, `until` and `note`. A value the API refuses is
a 400 whose body names the field, and nothing is stored:

```json
{"error": "soft_limit_usd: must not be above hard_limit_usd", "field": "soft_limit_usd"}
```

| Field | Accepted | Refused |
|---|---|---|
| `hard_limit_usd` | 0 (**0 means no limit**), or 0.000001 to 1,000,000,000 | not a number, `NaN`, `Infinity`, negative, outside the range |
| `soft_limit_usd` | as the hard limit; absent or `null` is the hard limit | the same, and a value above a hard limit that is above 0 |
| `rpm_limit` | a whole number from 0 (**0 means no limit**) to 1,000,000; absent or `null` is 30 | not a number, a fraction, negative, above the range |
| `until` | epoch seconds in the future; absent or `null` is no marker | not a whole number, now or earlier, a value in milliseconds |

A number may be sent as a JSON number or as text of digits with an optional
fraction and exponent (`"12.5"`, `"1e3"`); `true` and `false` are not numbers. The body of every route is a JSON object.

### Policy caveats

- `until` is a future-date marker for operator cleanup; enforcement does not
  ignore or delete an expired policy automatically.
- `GROUP#...` policy rows are advisory, not admission inputs.
- A counter reset does not rewrite the ledger. It closes the user's open
  reservations of that month ([Counter reset](#counter-reset)).
- The pricing surface has a bounded full-table-scan fallback for older
  installations whose catalog metadata lacks the current key inventory.

### Counter reset

`POST /counter-reset` (`{"sub": ..., "window": "YYYY-MM"}`, the current month
when `window` is absent) answers 200 with the number of estimates it closed:

```json
{"reset": true, "sub": "...", "window": "2026-07", "estimates_closed": 2, "estimates_closed_usd": 0.75}
```

Recorded spend (`used_usd`) is set to 0 and the soft-limit alert marker is
cleared. `est_usd` is lowered by exactly the estimates that were closed, in
the same transaction that closes them, so it goes to 0 unless a request was
admitted while the reset ran: that request's estimate stays OPEN, stays on the
counter and is settled or swept as usual. A reply still under way whose
estimate the reset closed is not charged. The audit row (`COUNTER_RESET`)
holds the counter as it was and the number and sum of the estimates closed.

The other case is a counter left by an earlier version of the reset, which set
`est_usd` to 0 and left the estimates open: reset while estimates were open,
it holds a negative `est_usd`, because their settlements subtracted
afterwards. A reset does not clear it. Until that month ends, admission's
condition on open estimates (`est_usd` below the room that recorded spend
leaves under the hard limit) leaves that much of the user's open estimates
uncounted. The check on recorded spend is not affected (it counts a negative
`est_usd` as 0), nor are the soft-limit warning in Open WebUI and the admin
API's totals, which count it as 0 too; the next month's counter is new. No
writer of this version makes `est_usd` negative: a settlement takes the
estimate it matched off the counter of the month the estimate was admitted in,
as the sweeper and the reset do, also when the reply ends in the next month
(the charge and its ledger row are the next month's). Earlier versions took it
off the counter of the month of the settlement, which never held it, and left
it on the old month's. A counter they left below 0 this way stays so until its
month ends, as in the reset's case above.

The reset reads the OPEN estimates of every user (they share one index
partition) to the end before it writes anything, with no page bound: a read
that takes longer than the function's 15 seconds ends as a 5xx with nothing
written.

One transaction holds the counter and up to 99 estimates. A user with more
open estimates is reset in several transactions; the last one sets the spend
to 0. A request that arrives between two of them is checked against the spend
of before the reset plus the estimates still open: the counter never holds
less than what is open.

While an admission, a settlement or the sweeper is writing the same counter,
DynamoDB refuses the reset's transaction. The API tries it again, five times
in all with a short random wait (an estimate that another writer closed in
the meantime is left out and is not one of the five). If every try is refused
the answer is 409
(`the counter is busy ...`): the spend was not reset, no `COUNTER_RESET` audit
row is written, and the request can be sent again. When earlier transactions
of a reset in several had already closed estimates, the 409 carries
`estimates_closed` and the audit row is `COUNTER_RESET_INCOMPLETE`; the same
row is written when a later transaction fails for another cause (a 500).
Sending the request again finishes the reset.

### Pricing refresh

`POST /pricing/refresh` starts the refresher and answers 202 at once with the
generation that was in force:

```json
{"started": true, "refresh_generation": 41, "refreshed_at": 1783000000}
```

A run takes up to five minutes. Its result is the catalog's record:
`GET /pricing` returns `meta.refresh_generation`, `model_count`, `row_count`,
`unmatched_count` and `partial`, and the run has ended when the generation is
later than the one the 202 named. The console's **Refresh from AWS** waits for
that and then shows the counts. A request is one run: a run that fails is not
repeated by Lambda. A run that fails writes no new generation: it raises the
`PricingRefreshFailure` metric (alarm `open-webui-metering-pricing-refresh`),
the console says after six minutes that no result was recorded, and the next
request or the daily schedule (also one run a day) makes the next attempt.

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
| A path that is none of the three inference paths and is not the model list, an MCP request included | ENFORCE refuses with 404 (an MCP request: with a JSON-RPC error, [above](#a-path-outside-the-metered-lanes)) and forwards nothing; OBSERVE forwards the request as it came and logs the decision; both emit `DenyDecisions` with `Reason` = `path` | That OBSERVE refuses anything |
| A request that asks for a service tier other than standard (`service_tier`) | A body the interceptor can read is forwarded asking for standard in both modes, logged and counted on `TierRewrites`; with the module on the gateway's role also denies inference that names another tier | That a call is priced at another tier's rate, or that an alarm watches the count |
| Any other interceptor error | ENFORCE answers 500 with one fixed body and no error text (an MCP request: decided as `path`, [above](#a-path-outside-the-metered-lanes)); OBSERVE forwards and logs the decision. An error while making the model list is answered 500 in both modes and never forwarded | That the cause is visible to the caller; it is in the function's log |
| Pricing read or metric failure on the admission path | Logs/signals and preserves chat, in both modes: a failed price read estimates the request at $0 | Complete accounting for the affected request |
| The interceptor cannot read a reply's usage or hand it over | The reply reaches its reader unchanged; `UnmatchedReplies` counts it, the alarm `…-unmatched-replies` notifies, and the sweeper has it charged from what the interceptor had counted ([what to read](#replies-that-are-not-matched)) | That the reply is charged in full: with no usage read it is charged by its text, and with nothing counted it is by default not charged |
| Missing price | Admits and settles at $0, records tokens, emits coverage/traffic signals | Free inference or a hard pricing gate |
| Block canary | Real Cognito auth (the canary client's `ADMIN_USER_PASSWORD_AUTH`, signed with the function's role) + real gateway Chat Completions path returns the expected quota 429 | Browser rendering or Responses/Messages blocking UX |
| Capture canary | One streamed request on each lane it is given is answered, and the user's counter settles every one of them within 60 seconds: the interceptor reads the usage in the stream, the request id joins it to the estimate, the hand-over reaches the debit function and the debit is written | That the amount is right to the cent; a lane it is not given; the application |
| Served canary | A request the gateway admits is answered 200 with a model's reply, on each lane it is given: real Cognito auth, the gateway's authorizer, the interceptor's admission, the gateway role's call to Bedrock ([the served canary](#the-served-canary)) | The application, the pipe or the filter (it calls the gateway directly); a lane it is not given; streaming; a model other than the one it asks; that the reply's content is right |
| Disable seeded filter | Stops the soft-limit warning and the filter's events; chat, admission and charges go on | That anything is no longer charged |
| Nightly reconciliation | Compares D-2 ledger token totals with the Cost Explorer usage types the stack's own account was billed in the stack's Region, above a volume floor ([what it compares](#what-the-reconciliation-compares)) | Deployment/project-isolated invoice accuracy: two deployments in one account and Region share the comparison |
| Group stream rollup | Provides a low-cost advisory aggregate; a batch whose counter write fails part-way is retried from its first failed record, so the rows before it are added once | Exactly-once team accounting under stream redelivery: a write applied but answered with an error, or an invocation that ends without an answer, is added again; a row the function cannot read is logged and left out of the counter |

The alarm `…-fault-refusals` notifies the alerts topic when ENFORCE refuses
inference for metering's own fault: 3 or more `DenyDecisions` in one 15-minute
period with `Mode` = `ENFORCE` and a `Reason` answered 503 or 500
(`no_key_url`, `key_fetch`, `no_table`, `store`, `internal`). The alarm's state
reason gives the count; the dashboard and the interceptor's log give the
reason. The threshold is the stack's default (`infra/lib/metering-stack.ts`):
one stray answer does not notify, and a missing setting or signing keys out of
reach refuse every request, so a single person using chat reaches it. What it
does not see: a store failure while each user stays within the grace budget
(those requests are forwarded unmetered and counted on `DegradedChecks` with
`Reason` = `store`, and are refused only past the budget), and the answer of the
last resort, when the interceptor's own error handling fails (counted on
`DegradedChecks` with `Reason` = `outer`). A store failure within the grace
budget is not silent when it lasts: the block canary fails within the hour,
because its own writes to the table raise or its request is forwarded instead
of refused. What neither that canary nor this alarm sees is an admission write
that fails for the interceptor alone while reads work (the canary's counter is
over its limit, so its request is refused on the read, before any write), and
a failure that comes and goes; **Module health** shows both on the `store`
line of degraded checks. A period with no such refusal does
not breach, and OBSERVE, which refuses nothing, never raises it. The refusals
that are the caller's (`quota`, `rate`, `contention`, the 401 reasons, `path`,
`body`, `output_tokens`) have no alarm, and neither has `DegradedChecks`.

`DenyDecisions` (dimensions `Mode` and `Reason`) and `DegradedChecks`
(dimension `Reason`: `store`, a quota read or admission write that failed;
`jwt`, a request that carried a token from which no verified subject came;
`outer`, an error the interceptor did not expect) are published only with their
dimensions, so CloudWatch returns them only to a query that names those
dimensions. The CloudWatch dashboard and the console read both with a search
over the dimension names, one line per value that has reported: a reason the
interceptor gains later appears without a change. The console's dashboard
shows requests refused (ENFORCE) or that would have been (OBSERVE) by reason,
with the limit decisions (`quota`, `rate`, `contention`) marked apart from the
requests that were not metered; **Module health** shows degraded checks by
reason. Where `contention` is frequent, one user sends more requests at once
than the admission's retries absorb. A search finds a series only if it
reported in the last two weeks.

Each canary owns the policy row of its synthetic user, and the block canary
that user's counter for the month: every run sets the policy's limits again
and the block canary sets `used_usd` back to its pinned value, so an edit to a
canary user's policy or counter through the admin API lasts until that
canary's next run (the capture and served canaries' counters are not written
by their canaries).

Each canary signs in as a user of the pool that it makes itself, with the
stack's generated password, which it sets at every run
(`metering-block-canary@example.invalid`,
`metering-capture-canary@example.invalid`,
`metering-served-canary@example.invalid`), so a user left in the pool by an
earlier Metering stack signs in with the new stack's password. At every run
it also puts that
user in the Cognito group `metering-canary`, which the Gateway stack makes
with the canary app client. The gateway's group check lets that group through
([deployment guide](AWS_DEPLOYMENT_GUIDE.md#4-review-registration-and-groups));
it is not one of the application's role groups and not a cost-center group of
`config/metering-groups.json`, so the canary users have no role in the
application and attribute to `unassigned`. Do not take the users out of the
group or delete it: each canary's next run puts its user back, and
without the group the run fails before it signs in. The canary functions'
roles hold `cognito-idp:AdminAddUserToGroup` on the pool for this; Cognito has
no narrower resource for it than the pool.

Each canary has two alarms. `…-block-canary`, `…-capture-canary` and
`…-served-canary` fire on a
reported failure, which includes a run that ended in an error before its
verdict (Lambda retries such a run of the block canary, and
each failed attempt reports, so an error that a retry gets past still
notifies once; a run of the capture or the served canary calls models and is not retried); they treat missing data as
not breaching. `…-block-canary-silent`,
`…-capture-canary-silent` and `…-served-canary-silent` fire when a canary has reported neither OK nor
Failure in two consecutive hourly periods: its schedule is gone, or the
function cannot start, is cut off by its timeout, or cannot write its metric.
A silent alarm goes to
`ALARM` soon after it is created and stays there until the first runs have
reported (the canaries run hourly), so expect one notification per canary
after the deployment that adds it.

The alarm `…-unmatched-replies` notifies at the first reply whose usage
charged nothing ([Replies that are not matched](#replies-that-are-not-matched)).
The alarm `…-sweeper-errors` notifies the alerts topic when the sweeper
function's `Errors` (`AWS/Lambda`) is 1 or more in each of three consecutive
5-minute periods, the schedule's rate: three failed runs in a row. One failed
run does not notify, and a period with no run does not breach. It notifies
once, when it goes to `ALARM`, and not again while the runs keep failing,
whatever the cause then is. It fires for an
estimate the sweeper cannot close (the other estimates are still closed; the
key and the reasons are in the function's log), for a table or a role that
refuses its reads or writes, and for runs cut off by the timeout. It does not
see a sweeper that is not invoked at all (a schedule that is disabled or
gone): OPEN estimates then stay on the counters, and no alarm of this stack
says so.

### The served canary

The block canary passes on a refusal, and the capture canary's verdict is about
the settlement of a streamed reply. Neither says which lane does not serve an
admitted request after
a change to the gateway's role, to the interceptor or to the
account's model access. The served
canary (`…-metering-served-canary`, hourly) sends that request. It signs in
as its own user, as the block canary does, and calls the gateway's address
with that user's token, once on each lane it is given, asking for the fewest
output tokens the lane takes (`max_tokens` 1 on `chat/completions` and
`messages`, `max_output_tokens` 16 on `responses`, the least that API takes).
On `chat/completions` and `responses` the request says `store: false`, as a
chat of the deployment does by its default, so Amazon Bedrock does not keep
the canary's hourly Responses request for 30 days
([what it keeps otherwise](AWS_DEPLOYMENT_GUIDE.md#gwr-store)); `messages`
has no such field. It does not go through the application, the pipe or the
filter, and no person's sign-in is involved.

A run reports `ServedCanaryOK` only when every lane it called answered 200
with a model's reply: a chat completion with a choice, a response that is
`completed` or cut at the token limit (`incomplete`) and carries no error, a
message. Anything else is `ServedCanaryFailure`, and the lanes after a failed
one are still called.

The served canary is part of the module and goes when the module is taken
out. A deployment that wants the same question asked without the module, or
while it is being taken out, turns on the
[served check](AWS_DEPLOYMENT_GUIDE.md#the-served-check) (`servedCheck=on`):
a function of the Gateway stack with its own user, client and group, which
calls the same lanes and needs no table and no bus. The two can run side by
side; turn the check on, and see it report OK, before the first step of
[De-wire the module](#de-wire-the-module) if the deployment should not be
without such a check in between.

**Which lanes, which models.** `servedCanaryLanes` (CDK context or
`infra/deploy.config.json`, `devServedCanaryLanes`/`prodServedCanaryLanes` for
a named environment; no shell flag) is a JSON object of lane to model id.
Unset, it is

```json
{"chat/completions": "qwen.qwen3-32b", "responses": "openai.gpt-oss-20b"}
```

two open-weight models an account calls without a step of its own, so the
canary reports OK on a new deployment. Name `messages` once the account can
call an Anthropic model (its one-time use-case form is submitted):

```bash
npx cdk deploy --all -c metering=on \
  -c servedCanaryLanes='{"chat/completions":"qwen.qwen3-32b","responses":"openai.gpt-oss-20b","messages":"anthropic.claude-haiku-4-5"}'
```

A lane that is not one of the three, or a model that is not a model id
(`provider.model`, without the `bedrock/` prefix), stops the synthesis. The
model is not checked against the catalog: a lane whose model the account
cannot call, or that the Region does not serve on that lane, is answered 403
or 404, and the canary reports Failure every hour, naming the lane, until the
lane is given another model or left out. Each such call was admitted before
it was refused, so it also leaves an estimate that the sweeper refunds: one
more on `SweptEstimates` an hour for each such lane. Before naming a lane's
model, read `aws bedrock get-foundation-model-availability --model-id ID`: an
`agreementAvailability.status` of `NOT_AVAILABLE` says the model's agreement
is not accepted in the account, and a call may then be answered 403 with a
message that names `aws-marketplace` although the model is listed and
authorized. Accepting the agreement is the account owner's step.

**What a Failure means.** At least one lane did not serve an admitted request
in that run; people's requests on that lane probably fail the same way. The
block canary green and the served canary red is enforcement that works in
front of a model nobody reaches. First reads:

1. The function's log (`/aws/lambda/…-metering-served-canary`). Each failed
   lane has one line, `SERVED CANARY FAILED: lane=… status=… code=… body=…`
   (the first 300 characters of the answer's JSON object, as the block
   canary logs, with the canary's token replaced if the answer repeats it;
   `body={}` and an empty `code=` for an answer that is not a JSON object,
   an HTML error page for one). `status=none` is a call that got no
   connection, or no answer or a broken one within 30 seconds; `code` is
   then the kind of error.
2. The status and code. 401, or 403 (`insufficient_scope` where the answer
   carries a code): the gateway's authorizer (the canary client, the group
   check); 401 `subject_not_verified` is the interceptor's, for a token it
   could not verify. 429 `quota_exceeded`:
   the canary user's counter for the month stands at its limit, which its own
   traffic does not do (the run sets the policy before it calls): read that
   user's counter and ledger rows. 429 `rate_limit_exceeded`: something else
   calls as that user. 429 `too_many_concurrent_requests`: the interceptor
   could not write that user's counter for other writes to it. 503
   `metering_unavailable`, 500
   `internal_error`: the interceptor, whose own log has the cause. 403 or 404
   with a model-side code (`not_found_error`, an access-denied message): the
   gateway's role or the account may not call that model. Another 429 or
   5xx: the gateway or Bedrock.
3. The interceptor's log for the canary user's `sub` at that time. A
   `"decision": "allow"` line means the request was admitted and failed
   behind the interceptor (the gateway's role, Bedrock, the model); a
   `"decision": "deny"` line names the reason (with `meteringMode` `observe`
   such a request is still sent on). No line with that `sub` at that time:
   look for a `deny` line with `sub` `unknown` (the interceptor could not
   read or verify the token) and for the warning `quota check degraded for
   <sub>` (sent on while the table did not answer); with neither, the request
   did not reach the interceptor.

A run that ends in an error before its verdict (it cannot sign in, or its
lanes are not lanes) also reports Failure. Like the capture canary's it is
not tried again by Lambda: a second try would be a second call on every
lane, and the next hour's run is the next reading.

**The books.** Each call the gateway admits is estimated and settled like any
other request, from the usage in its reply. The ledger holds what the canary's
calls cost, as the bill does, so they are no
reconciliation drift. They count in `SettledUSD` and `SettledCalls`, and on
the month's counter of the group `unassigned`: with three lanes, 72 calls and
well under a cent a day. An admitted call that was not answered with a reply
(refused or failed behind the interceptor: the gateway's role, Bedrock, a
model the account cannot call) leaves its estimate to
the sweeper, which refunds it 15 to 20 minutes later and adds 1 to
`SweptEstimates` and its amount to `SweptEstimateUSD`. A lane refused
before admission (the authorizer's 401 or 403, the interceptor's own
refusals) writes no estimate.

The user's policy is the canary's, set again at each run: $100 a month and 60
requests a minute. Its own traffic cannot reach either. Three lanes hourly
are 2,232 calls in a 31-day month; at $100 each would have to cost over $0.04,
which with one-word prompts and at most 16 output tokens is an output rate
above $2,500 per million tokens, and the counter starts again each month. At
list price in `us-east-1` (2026-12) the three calls with the models above
cost about $0.00003 an hour, $0.02 a month. The capture canary asks the same
models once an hour too, streamed, which about doubles that
([costs](COSTS.md#optional-metering-module-cost)).

### What each canary leaves in the books

| Canary | What it writes each run | Counted as spend | What the bill holds |
|---|---|---|---|
| Block | Its user's policy row and counter (`used_usd` set over the limit). In ENFORCE the gateway refuses its one request before admission: no estimate, no event, no ledger row. In OBSERVE the request is forwarded with an estimate (the canary reports Failure), and its reply settles it: one ledger row | Nothing in ENFORCE. In OBSERVE all of it, as for the next two | Nothing in ENFORCE; in OBSERVE one call an hour |
| Capture | Its user's policy row; for each lane an admission estimate and a real, streamed call. The reply settles the estimate and writes a ledger row (`source` `GATEWAY`) | All of it: `SettledUSD`, `SettledCalls`, the user's counter, the group `unassigned`, the ledger side of the reconciliation | The same calls, at the same token counts |
| Served | The same, with calls that are not streamed | All of it, as above | The same calls, at the same token counts ([the served canary](#the-served-canary)) |

The opt-in served check of the Gateway stack
([deployment guide](AWS_DEPLOYMENT_GUIDE.md#the-served-check)) is no canary
of the module. Where it is on beside the module, its requests are admitted and
settled like any other: one ledger row an hour on each lane, counted as spend
of the check's own user in the group `unassigned`, on both sides of the
reconciliation.

**Rows of the capture canary of an earlier version.** Until this release that
canary sent a made-up usage event of 1,000 input and 100 output tokens and called no
model. Those rows stay on the ledger with `source` `CANARY`, `synthetic` true
and `usd` 0; the console shows them as "canary, not spend", and the
reconciliation reports them apart. A row older than the mark `synthetic` was
counted as spend and stays so. No new row carries the mark, and the canary's
next run takes it off its user's policy row.

### What the reconciliation compares

`ReconciliationDriftPct` is, for day D-2, the difference between the tokens of
the settled ledger rows that are not `synthetic` and the tokens Cost Explorer reports, as a percentage
of the billed tokens and without its sign, for each model and for all of them
(`Model` `ALL`), where at least the volume floor was billed. The
billed side is every page of one Cost Explorer query, grouped by Region and
usage type and limited to the account the reconciler runs in (the linked
account). In an account that pays for others, the usage of the other accounts
is left out. Of that, the reconciler compares:

- what is under the Region of the metering stack, which is the Region the
  gateway calls as the stacks are wired (a gateway stack given another
  `mantleRegion` needs the reconciler's `MANTLE_REGION` set to it). Cost
  Explorer reports a Region for these usage types. Usage of the endpoint
  under any other Region is not compared: it is reported under
  `left_out.other_region`, by Region and usage type. Read that key when a
  model is metered above its billed side: if `other_region` holds that model
  for the same day, the model was called in that Region. Setting
  `MANTLE_REGION` to it is the fix only when that is the Region the gateway
  calls; usage there from anything else is not this deployment's; and
- the token usage types of the gateway's endpoint, each against its count
  of the settled ledger rows:

  | Direction | Usage types | Ledger side |
  |---|---|---|
  | `input` | `…-mantle-input-tokens-<tier>` | `tokens_in` less `tokens_cached` less `tokens_cache_write` |
  | `output` | `…-mantle-output-tokens-<tier>` | `tokens_out` |
  | `cache_read` | `…-mantle-cache-read-tokens-<tier>` | `tokens_cached` |
  | `cache_write` | `…-mantle-cache-write-tokens-<tier>`, and the same with a lifetime before the tier (`-1h-`, `-30m-`, `-5m-`), all added | `tokens_cache_write` |

  The tier is one or more lower-case words. Measured forms are `standard`
  and, for a model called through a global cross-Region profile,
  `global-standard`; measured lifetimes of a write are none, `-1h-` and
  `-30m-`, and `-5m-` is the form the price list names. All tiers of a model
  are added: a model called both ways on one day has one billed side.

A model's drift is that of its four directions together. The report holds
each direction's two sides under the model's `directions`, so cache tokens
that were metered as plain input (a lane
that reports no cache count) show there as input metered above its bill and
a cache direction billed with nothing metered, while the model's drift stays
level. A ledger row of before the cache counts were priced is read the same
way: its `tokens_cached` is taken out of its input.

Usage types of the endpoint (those that hold `-mantle-`) that are not compared
are not dropped. The reconciler's report, which is its return value and its
one JSON log line, names each under `left_out` with the quantity Cost Explorer
gives (thousands of tokens for a token type):

| `left_out` key | Usage types | Why not compared |
|---|---|---|
| `not_recognised` | Any other usage type under the gateway's Region that holds `-mantle-` | Its form is not one the reconciler knows; read the entry before trusting the drift of that model |
| `other_region` | Every usage type that holds `-mantle-` under any other Region, by Region, whatever its form | The ledger does not say which Region a request was served in; see the Region item above |

Neither key has a metric or an alarm. To read the report, open the
reconciler's log group and take the last JSON line. The same report counts
the day's `synthetic` ledger rows (the capture canary's of an earlier version, one a run) and their
tokens under `synthetic`; they are on neither side of the comparison.

A stopped reply is in the ledger with the count of its text, which is below the
provider's, and all of its input is under `input` (a Messages reply apart). So
many stopped replies show as drift, with the ledger below the bill.

The two sides are joined on the model's name. The ledger holds the id the
request named, without its routing scope (`global.`, `us.`, …); the bill's
usage type holds the model without a version suffix. A ledger id that is not
billed under its own name is compared under the first of its shorter forms
that is. The shorter forms are those the pricing catalog uses
(`id_aliases` in `metering/pricing/identity.py`): a trailing `:N` or `:N:tag`,
then `-vN`, then `-YYYYMMDD`, then a release counter after a size (`…120b-1`),
one removed at a time. A number that is part of the model's name (`…-4-7`) is
never removed. Two ledger ids that shorten to one billed name are added under
it. The report lists the ledger ids under that model as `ledger_models`. An id with no billed
form keeps its name and has no billed side: its drift is not published, and in
`ALL` its ledger tokens count as metered with nothing billed against them.

Not measured: the usage type of a model called through a geographic
cross-Region profile (`us.`, `eu.`, …). If its tier is lower-case words it is
compared like the others; if not, it appears under `not_recognised`.

The comparison is not limited to this deployment. Anything else in the same
account and Region that calls the same endpoint is billed under the same usage
types and shows as drift, a second deployment of this sample included. A
cost-allocation tag would separate them, but it has to be activated in the
payer account, which a stack cannot do, so the reconciler uses none. Not
measured: the linked-account filter in an account that belongs to no
organization.

Before this scope, the query had no account or Region limit and read one page:
drift recorded then, in a payer account or with the models used in several
Regions, was measured against more usage than this deployment's.

Before the comparison took every tier, only usage types ending in one word
(`-standard`) were billed usage. Drift recorded then left global cross-Region
usage out: a model called only through a global profile published no drift,
and `ALL` compared all metered tokens with part of the bill.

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
7. verify block/capture/served canary metrics after their schedules run, and
   that the three `-canary-silent` alarms have returned to `OK` (a served
   canary that reports Failure names the lane in its log:
   [the served canary](#the-served-canary)); and
8. test each enabled lane with non-sensitive prompts while inspecting ledger
   rows and reservations.

Keep `--metering` on every full deploy that should retain the integration
(and `--self-signup` and `--waf` where the deployment uses them).
Omitting it is how the module is taken out, but on a deployment that has the
Metering stack that deploy does not complete by itself, and it never deletes
the stack: [De-wire the module](#de-wire-the-module) has the three steps.

## Common operations

### Review module health

Use **Module health** in the console for alarms, metrics, and SNS subscriptions.
Also inspect:

- debit DLQ depth;
- pricing refresh status and coverage timestamp/error;
- unpriced invocation/admission metrics;
- OPEN estimate age/count;
- block, capture and served canary datapoints; and
- reconciliation scope before interpreting drift.

### Redrive debit failures

A hand-over the debit function failed to settle three times lands in the
metering debit DLQ, and its alarm fires. The message's body is the event
itself: `{"gateway_usage": {…}}` with the request's id and the counts.
Nothing consumes the queue.

**The sweeper sends them again by itself.** The interceptor keeps the same counts
in the reply's row, and from 15 minutes after the reply each sweeper run hands
them to the debit function, for an hour. So a failure that is over within the
hour needs no redrive: the reply is charged in full, once. Each of those tries
that fails adds one more message to the queue, so one reply can have several.

**A redrive charges only while the estimate is open.** 75 to 80 minutes after
the reply, `SWEEPER_MODE` closes it: 15 to 20 minutes after the request where the
interceptor could not write the row. After that the redriven usage finds it
closed: nothing is charged, `UnmatchedReplies` counts it, and there is no
command that adds the charge afterwards. In the default `refund`
mode those replies stay free; in `settle` mode they were debited at the
estimate. After an outage that lasted longer (the catalog rows could not be
read, for example), the queue is therefore a record of what was not charged:
read the counts before you empty it.

Fix the failure, then run this with the deployment's resource prefix. It takes
one message at a
time, invokes the function with it, and deletes the message only after the
invocation was accepted (202):

```bash
QUEUE_URL=$(aws sqs get-queue-url --queue-name <prefix>open-webui-metering-debit-dlq \
  --query QueueUrl --output text)
while :; do
  MSG=$(aws sqs receive-message --queue-url "$QUEUE_URL" --visibility-timeout 120 \
    --wait-time-seconds 5 --query 'Messages[0].[ReceiptHandle,Body]' --output text)
  if [ -z "$MSG" ] || [ "$MSG" = "None" ]; then break; fi
  HANDLE=${MSG%%$'\t'*}
  BODY=${MSG#*$'\t'}
  STATUS=$(aws lambda invoke --function-name <prefix>open-webui-metering-debit \
    --invocation-type Event --cli-binary-format raw-in-base64-out \
    --payload "$BODY" --query StatusCode --output text /dev/null)
  if [ "$STATUS" != 202 ]; then echo "invoke answered $STATUS; message kept"; break; fi
  aws sqs delete-message --queue-url "$QUEUE_URL" --receipt-handle "$HANDLE"
done
```

A hand-over that fails again comes back to the queue after the function's
retries, so the redrive is finished when the queue stays empty and the DLQ
alarm returns to OK. `DuplicateSettles` counts those that had settled already
(an invocation that failed after its transaction was written): they change
nothing. The queue keeps a message for 14 days. A message from before this
release holds an application's usage event; it settles nothing and the
function logs `no usage from the gateway in this event`.

### Send a dropped usage event again

There is no need to. The filter writes a line that starts
`METERING_USAGE_DROP` to the Open WebUI log group, `/ecs/<prefix>open-webui`,
when it could not deliver its event to the metering bus. Nothing in the module
reads that event: the reply was charged from the usage the gateway saw
([Where a charge comes from](#where-a-charge-comes-from)), whether the event
arrived or not. The debit function settles nothing from such an event, sent
to it by any way.

If a rule of your own reads the bus, the line's `detail` is the event's detail
as it was sent. It holds the user's subject and group names, the model, the
chat and message ids and the token counts, no prompt and no reply.

### Roll back enforcement

Redeploy with `--metering --metering-mode observe`. This preserves resources
and accounting. Every decision ENFORCE refuses on is then logged, counted with
`Mode=OBSERVE`, and forwarded.

### Disable the filter only

Deactivating the seeded metering function in Open WebUI stops the soft-limit
warning and the filter's events. Admission, charges and the capture canary go
on unchanged.

There is no setting that stops the reading of replies and leaves admission
on. To take the module out, [de-wire it](#de-wire-the-module).

### The table outlives the stack

The metering table holds the usage ledger, quota policies, the admin audit
trail, and price overrides. It is retained: deleting the Metering stack, or an
update that would replace the table, leaves the table in the account under its
name (`open-webui-metering`, with the environment prefix when one is set), with
its data, its stream, and point-in-time recovery still enabled. Point-in-time
recovery reaches back 35 days. It keeps billing for storage until you delete
it yourself.

The table also has deletion protection on: DynamoDB refuses to delete it
until you turn that off on the table
(`aws dynamodb update-table --table-name <name> --no-deletion-protection-enabled`).

The rollback of a failed first creation of the stack keeps the table too,
still empty. Delete that empty table (deletion protection off first) before
you deploy again, or the retry stops on a table whose name exists.

A deployment whose table was created before these settings gets them on its
next deploy, as an update in place; the table and its data are not touched.

Because the name is fixed, a Metering stack created later in the same account
and Region does not adopt a retained table. Take an on-demand backup of the
retained table before you deploy metering again.
CloudFormation refuses to
create a table whose name exists and rolls the stack creation back; it is
documented to delete on rollback only what that operation created, which the
retained table is not. Then decide what becomes of the old table:

- **Keep the data:** bring the table under the new stack with a CloudFormation
  resource import, then deploy. `cdk import` does this (see
  [Import existing resources into a stack](https://docs.aws.amazon.com/cdk/v2/guide/cli.html#cli-import)):
  on a stack that does not exist yet it offers every importable resource of
  the template, so import the table alone and decline the rest. The sample
  neither automates nor tests this path; run drift detection on the stack
  afterwards.
- **Start empty:** export or back up what you need, turn the table's deletion
  protection off, delete the table, then deploy.

### De-wire the module

On a deployment that never had the Metering stack, a full deploy without
`--metering` (and without `METERING=on` in `.env`) is all there is to it.

A deployment made with `--metering` has the Metering stack, and there the
module is taken out in three steps, in this order. The order is needed because
the stacks hold each other through CloudFormation exports. The Metering stack
reads two values that the other stacks export only for it: the user pool's ARN
from the Auth stack and the canaries' app client from the Gateway stack. The
Compute stack reads the event bus and the table from the Metering stack.
CloudFormation deletes neither an export that a deployed stack reads nor a
stack that publishes one.

Take `METERING=on` out of `.env` first: `deploy.sh` stops at step 1 while
the line is there, because the deploy of step 3 would read it. Both deploys
keep every other option the deployment uses. The last deploy printed them as
its "Redeploy" command: use that command without `--metering` and
`--metering-mode` (`--profile`, `--region`, `--environment`, `--cpu`,
`--memory`, `--self-signup`, `--waf` and `--no-gateway-group-check` stay; a
deploy without `--waf` takes the web ACL off). The commands below show a
deployment that uses none of them.

1. **Deploy with `--metering-detach`** (`-c metering=detach` for a plain
   `cdk deploy`):

   ```bash
   ./deploy.sh --metering-detach
   ```

   Every stack is deployed as it is without metering: the Gateway stack gets
   the base interceptor back and loses the canaries' group, and the Compute
   stack's new task definition has no metering assets or environment. This
   step also archives the Mantle Projects of the configured groups
   ([Team attribution](#team-attribution)); a later deploy with `--metering`
   creates new ones. The only difference from a deploy without metering is
   that the Auth and Gateway stacks keep the two exports the Metering stack
   reads (and the canaries' app client, which the gateway no longer admits),
   so both updates complete. The Metering stack is not touched. When the step
   ends nothing reads it any more.

2. **Delete the Metering stack.** For a named environment, change the
   `stack=` line to `OpenWebUI-Dev-Metering` or `OpenWebUI-Prod-Metering`;
   the messages quoted below then name that environment's stacks:

   ```bash
   PROFILE=YOUR_PROFILE
   REGION=YOUR_DEPLOYMENT_REGION
   ACCOUNT=$(aws sts get-caller-identity \
     --profile "$PROFILE" --query Account --output text)
   stack=OpenWebUI-Metering
   aws cloudformation describe-stacks \
     --profile "$PROFILE" --region "$REGION" --stack-name "$stack" \
     --query 'Stacks[0].[StackName,StackStatus,StackStatusReason]' \
     --output text &&
   printf 'Type %s to delete it from account %s in %s: ' "$stack" "$ACCOUNT" "$REGION" &&
   read -r answer &&
   [ "$answer" = "$stack" ] &&
   aws cloudformation delete-stack \
     --profile "$PROFILE" --region "$REGION" --stack-name "$stack" &&
   aws cloudformation wait stack-delete-complete \
     --profile "$PROFILE" --region "$REGION" --stack-name "$stack"
   ```

   The stack is deleted only when you type its name. Deleting the Metering
   stack does not delete the metering table (above), which keeps billing for
   what it stores. A stack with termination protection on refuses the
   deletion, and a deletion that fails is read as the deployment guide's
   [cleanup](AWS_DEPLOYMENT_GUIDE.md#cleanup) says, which also names the
   permissions these commands need. One that ends in `DELETE_FAILED` on the
   admin API's permissions is under "Measured" below.

   A deletion that CloudFormation cancels leaves the stack as it was, and
   the `wait` then ends with an error at once (a stack last updated) or polls
   for up to an hour (a stack never updated since it was created): stop it
   and run the `describe-stacks` command again. "Delete canceled. Cannot delete export …
   as it is in use by OpenWebUI-Compute" means step 1 did not complete:
   CloudFormation cancelled the deletion and the stack is as it was. The
   stack keeps that sentence from a deletion tried before step 1, so the
   block may print it before it asks for the name; it counts only when it is
   read after the attempt.

3. **Deploy without either option:**

   ```bash
   ./deploy.sh
   ```

   The Auth and Gateway stacks drop the two exports and the canaries' app
   client. Nothing else changes. Run before step 2, this deploy changes
   nothing: the Auth stack's update rolls back with "Delete canceled. Cannot
   delete export … as it is in use by OpenWebUI-Metering" and `cdk deploy`
   stops there.

Between step 1 and step 2 the Metering stack still stands and still bills.
Its canaries fail at every run, because step 1 deleted the group they put
their user in and the gateway no longer admits their app client, so their
alarms ([Assurance and failure posture](#assurance-and-failure-posture)) go
to `ALARM` and notify until the stack is deleted: do step 2 right after
step 1. The [served check](AWS_DEPLOYMENT_GUIDE.md#the-served-check)
(`servedCheck=on`), where the deployment has it, is admitted by the gateway
in every step and keeps reporting. Inside step 1 the Gateway
stack is updated before the Compute stack, so until the new tasks are running
the old ones still carry the metering environment while the gateway no longer
enforces a quota.

If step 1 rolls back at the Gateway stack with "Cannot delete export … as it
is in use by OpenWebUI-Metering", the Metering stack was last deployed from an
earlier version of the sample that read more from the Gateway stack: deploy
this version once with `--metering`, then start again.

**What the three steps leave.** The metering table stays
([The table outlives the stack](#the-table-outlives-the-stack)), and the
Mantle Projects that step 1 archived stay archived
([Team attribution](#team-attribution)). Three more things stay, because no
stack owns them:

- **The canaries' three users**, in the user pool:
  `metering-block-canary@example.invalid`,
  `metering-capture-canary@example.invalid` and
  `metering-served-canary@example.invalid`. Each canary made its own with
  calls to Cognito, so CloudFormation deletes none of them. After step 1 they
  are in no group (the group `metering-canary` is deleted, and their
  membership with it); after step 2 nothing holds their password, which was
  in a secret of the Metering stack. They count as users of the pool and do
  nothing else. Delete them after step 2 (before it, a canary's next run
  makes its user again), with the pool's ID from the Auth stack's
  `UserPoolId` output and a principal allowed `cognito-idp:AdminDeleteUser`
  on the pool:

  ```bash
  for mode in block capture served; do
    aws cognito-idp admin-delete-user \
      --profile YOUR_PROFILE --region YOUR_DEPLOYMENT_REGION \
      --user-pool-id YOUR_USER_POOL_ID \
      --username "metering-$mode-canary@example.invalid"
  done
  ```

  "User does not exist" for one of the three means that canary never ran;
  the loop goes on to the next. Deleting them is tidying, not a condition of
  a later deploy with `--metering`. That deploy generates a new password, and
  each canary sets its user's password from the new secret at every run,
  for a user it finds in the pool as for one it creates: with the old users
  still in the pool, each canary's first run gives its user the new password
  and signs in with it.
- **The filter `Usage Metering`** (function ID `metering`) in Open WebUI's
  database, active and global, as the seeder wrote it. The tasks that step 1
  starts no longer run the seeder and no longer have `METERING_BUS` and
  `METERING_TABLE` in their environment. The filter reads both names from
  there, so it stays loaded, sends no usage event and reads no counter. The
  exception is a filter whose valves hold a name of their own
  (`METERING_BUS`, `METERING_TABLE`), which the database keeps. From step 1
  the task's role may write to no metering bus and read no metering table,
  so such a filter logs each reply's usage event as dropped
  (`METERING_USAGE_DROP`) and each failed read of the counter as a warning
  (`metering_filter: inlet failed`); the chat goes on. Delete the filter in
  **Admin Panel → Functions**. Delete it there, not only switch it off: a
  later deploy with `--metering` creates the filter, active, when it is
  missing, and changes only the code of one that exists, so a filter left
  switched off stays off, and nobody sees the soft-limit warning until an
  administrator switches it on. Charges do not depend on it.
- **The log groups of the functions the steps delete**
  (`/aws/lambda/<function name>`): those of the Metering stack, and those of
  the three functions step 1 takes out of the Gateway stack (the metering
  interceptor, `open-webui-gw-metering-interceptor`, the Projects provisioner
  and its provider). They are not stack resources, so they stay, with the 30
  days of retention the stacks set on them
  ([Application and Lambda logs](AWS_DEPLOYMENT_GUIDE.md#application-and-lambda-logs)),
  until you delete them.

**Measured.** The three steps were run once, in this order, on a deployment
of the application that had the module on and the
[served check](AWS_DEPLOYMENT_GUIDE.md#the-served-check) on all three lanes
(2026-12-15 and 16):

| Step | What happened |
|---|---|
| 1 | The Gateway stack and then the Compute stack were updated, two minutes apart, and nothing failed. The new tasks carry no `METERING_*` name. Each of the three canaries failed at every hourly run from its next one ("Group not found") and the three alarms went to `ALARM` within the hour, as said above. |
| 2 | The first deletion ended in `DELETE_FAILED` after three and a half minutes. 144 resources were deleted and 16 were refused: the admin API's `AWS::Lambda::Permission` resources on the admin function. CloudFormation asked for all 16 to be removed in the same half second, and each was refused with "The function could not be updated due to a concurrent update operation" (status code 409). Nine more were not reached and stayed in the stack: the admin API, the admin function and the price refresher with their roles and policies, the alerts topic and the table. The stack's two exports were already gone. A second deletion that kept those 16 (`--retain-resources`) ended in `DELETE_COMPLETE` in one minute. It deleted the admin function, and a function's permissions go with it, so nothing of the 16 is left. |
| 3 | The Auth stack lost the export of the user pool's ARN and nothing else. The Gateway stack's change set removed the canaries' app client and changed CDK's own metadata resource, nothing else. The Network, Data and Compute stacks had no changes. |

**Where step 2 ends in `DELETE_FAILED` on those permissions**, the stack is
still there: do step 3 only when it is gone. Run step 2's block again. In
the measured run of the deployment guide's
[cleanup](AWS_DEPLOYMENT_GUIDE.md#cleanup), with one permission refused, the
second ask deleted the stack; whether a plain second ask goes through with
16 refused is not measured. Where it fails again the same way, read what was
not deleted with the cleanup's `describe-stack-events` command, in the same
shell (it uses the block's `PROFILE`, `REGION` and `stack`). The read lists
every attempt, newest first. Its first row with the stack's own name is the
last attempt's, and its reason names the resources that attempt did not
delete ("The following resource(s) failed to delete: […]"). Run the block
once more with `--retain-resources` and those logical IDs, separated by
spaces, put before the `&&` that ends its `delete-stack` command.
CloudFormation takes the option only for a stack in `DELETE_FAILED`. Here
the second ask was already the one with `--retain-resources`, with the 16 of
the first attempt: a plain one was not tried in between.

**How a chat was answered between the steps is not measured by a chat.** No
person's request was sent for the measurement. The served check answered on
all three lanes at each of its 12 hourly runs from before step 1 until after
step 3, and the deployment's monitoring of the application's 5xx responses,
latency and healthy hosts stayed quiet throughout.

**What the steps left, as far as it was read.** The table: active, with
deletion protection and point-in-time recovery on and its time-to-live
attribute set, holding its items, with no write since before step 2. The log
groups: the Metering stack's nine function log groups and the metering
interceptor's, each with 30 days of retention. Not read after the steps: the
canaries' three users, the filter `Usage Metering`, the archived Mantle
Projects, and the log groups of the Projects provisioner and its provider.
What is said of those above is from the templates and the code of the
canaries, the seeder and the filter.

## Known limits

- Per-user USD/RPM policy only; no enforced token or group quota.
- Next-request enforcement: the counter can pass the hard limit by one
  request's estimate. Every admitted request reserves its own, a repeated
  body included.
- A gateway retry of the interceptor leaves a second estimate, carried until
  the sweeper closes it
  ([how long](#what-happens-before-a-request)): refunded by default, debited in `settle` mode.
- Input estimate uses serialized bytes rather than provider tokenization.
- A reply stopped before its end is charged from a count of the text that had
  passed, which is below the provider's: about a third less for English output,
  half or more for JSON and Chinese, and more again where the model reasons
  without showing it
  ([What a stopped reply costs](#what-a-stopped-reply-costs)).
- Lambda takes at most 6 MB in one invocation, and what the gateway hands the
  interceptor with a reply holds the request too. A request that nearly fills
  that (large images in its body) and a long reply can together pass it. The
  function is then not run for that reply, and what the reader gets is the
  gateway's to decide. Not tested.
- A reply that is not streamed and takes longer than 15 minutes, or a stream that
  sends nothing for that long, can lose its estimate to the sweeper before it
  ends, and is then not charged by its usage.
- A reply whose usage cannot be read, joined or handed over is not charged by
  its usage; an alarm says so
  ([Replies that are not matched](#replies-that-are-not-matched)). The join by
  the gateway's request id is measured, not promised by the service.
- A debit that failed can be sent again only while its estimate is open, 75 to
  80 minutes ([Redrive debit failures](#redrive-debit-failures)).
- A counter reset leaves the replies under way at that moment uncharged.
- The ledger does not name the chat, the message or the workspace model of a
  reply.
- Missing rates settle at $0 and do not block.
- Requests on the three lanes are asked for, and every call is priced, at
  the standard service tier; the module does not price a call at another
  tier. The values of `service_tier`
  and the role's condition key were measured on two models (one per dialect),
  not on a model that takes `ultrafast` or on reserved capacity.
- Group rollup can double-add when a counter write is applied but answered
  with an error, or when an invocation ends without an answer (a timeout); a
  batch whose write fails part-way is retried from its first failed record.
  A ledger row it cannot read is logged and left out of the group counter.
- Reconciliation is D-2 and covers the stack's account and Region, not the
  deployment: it is not an invoice subsystem, and usage of the endpoint under
  another Region is reported, not compared
  ([what it compares](#what-the-reconciliation-compares)).
- The Claude pipe does not ask for prompt caching, and three points of
  [how cache counts are reported](#how-each-token-count-is-priced) are not
  measured on a deployment.
- Policy expiry is manual.
- No browser test in this repository proves all-lane quota-error presentation.
- The base sample's metering-off isolation is implemented through conditional
  CDK wiring, but no committed synth-diff test currently gates byte identity.

## Implementation map

| Area | Source |
|---|---|
| Admission and request mutation | [`gateway/metering-interceptor/`](../gateway/metering-interceptor/) |
| Usage capture | [`gateway/metering-interceptor/`](../gateway/metering-interceptor/) |
| Soft-limit warning in Open WebUI | [`pipe/metering_filter.py`](../pipe/metering_filter.py), [`pipe/metering_seed.py`](../pipe/metering_seed.py) |
| Settlement | [`metering/debit/`](../metering/debit/) |
| Pricing and coverage | [`metering/pricing/`](../metering/pricing/), [`metering/pricing-refresher/`](../metering/pricing-refresher/) |
| Recovery and derived data | [`metering/sweeper/`](../metering/sweeper/), [`metering/rollup/`](../metering/rollup/), [`metering/reconciler/`](../metering/reconciler/) |
| Assurance | [`metering/canary/`](../metering/canary/) |
| API and UI | [`metering/admin-api/`](../metering/admin-api/), [`console/`](../console/) |
| Infrastructure | [`infra/lib/metering-stack.ts`](../infra/lib/metering-stack.ts), [`infra/lib/metering-console.ts`](../infra/lib/metering-console.ts) |

The dated design investigations and rejected alternatives are indexed under
[`plans/`](plans/README.md). They are historical evidence, not current operator
guidance.
