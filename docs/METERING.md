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
> This module is an **availability-first governance sample**, not an exact
> billing system or an unconditional cost ceiling. Read the enforcement
> contract and failure posture below before relying on a quota.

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
- an atomic RPM limiter or zero-overshoot hard limit;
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
| Hard limit | USD 5 per user/month | A request is denied when previously recorded `used_usd + max(est_usd, 0)` is already at or above the limit. |
| Soft limit | USD 4 | The seeded Open WebUI filter can show a throttled warning toast from the user's counter snapshot. |
| Request rate | 30 requests/minute | Per-user UTC-minute bucket; the read and increment are not one atomic operation. |
| Output clamp | 8,192 tokens | Applied to the lane's output-token field before forwarding. |
| Store-degradation grace | 10 requests/user/5-minute Lambda-container window | In ENFORCE mode, subsequent failed store checks return 429 until the local grace window resets. Scale-out creates more than one local grace budget. |

A hard or RPM value at or below zero disables that check.

### What happens before a request

For a parseable inference request with a locally verified Cognito subject, the
interceptor:

1. performs one eventually consistent batch read for the user counter, user and
   default policies, and RPM bucket;
2. estimates input tokens from serialized request bytes and output tokens from
   the clamped request limit;
3. resolves the current model rates from DynamoDB;
4. decides using **already recorded** spend and RPM usage;
5. writes an RPM tick and a conditional OPEN estimate; and
6. injects the lane-appropriate Bedrock Project/workspace header when a project
   mapping exists.

A request that crosses the limit is admitted; the next request sees the updated
counter and can be denied. Concurrent admissions and eventually consistent RPM
reads can increase that overshoot. The estimate is conservative bookkeeping,
not provider tokenization.

In ENFORCE mode, a deny returns HTTP 429 with an OpenAI-shaped JSON error. The
live block canary verifies the transport-level Chat Completions response. This
repository does not contain browser automation proving the exact presentation
for every Open WebUI release and all three lanes.

### OBSERVE mode

ENFORCE is the metering default. To evaluate decisions without denying for
healthy over-limit/RPM reads, use the supported deploy flag:

```bash
./deploy.sh --metering --metering-mode observe \
  --profile YOUR_PROFILE --region us-east-1
```

You can instead set `METERING_MODE=observe` in the ignored `.env` file and keep
using `./deploy.sh --metering`. OBSERVE still writes RPM and reservation state;
it changes healthy deny decisions to log-and-forward. The accepted values are
`enforce` and `observe`.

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

Neither hook holds Open WebUI's event loop: each AWS call runs in a worker
thread of the filter's own (four for events, two for the counter read, apart
from the pool the application uses), on a client that makes one attempt with
a 2-second connect and a 5-second read timeout. The inlet waits at most `WARN_READ_TIMEOUT_SECONDS`
(2) for the counter and then lets the turn go on without a warning; after a
read that failed it does not read again for a minute. The outlet builds the
event and returns: the chat turn never waits for EventBridge.

The event is sent by a task of its own. A failed send (the call, or the entry
in an accepted call) is repeated with a doubling, jittered wait, at most
`USAGE_EVENT_ATTEMPTS` (4) times and with no attempt starting later than
`USAGE_EVENT_DEADLINE_SECONDS` (20) after the first. A refusal EventBridge
would repeat (no grant, no such bus, a malformed entry) is not retried. An
event that is still undelivered is written to the application log on one
line, at ERROR:

```text
METERING_USAGE_DROP {"attempts":4,"detail":{...},"reason":"InternalFailure"}
```

`detail` is the event's detail as it was sent: the user's subject and Open
WebUI ids, group names, the model, the chat, message and response ids, the
token counts, their `usage_scope` and the event time. It holds no prompt, no reply and no email
address. `reason` is an error code or class name, never a message; `Backlog`
means 200 sends were already waiting, `Deadline` that a send waited for
a worker thread until after its deadline, and `Cancelled` that the server
stopped during the retry (the last call may have been accepted). There is no queue
between the filter and the bus: a task killed without a clean stop inside
those 20 seconds loses its event with no line, and the reservation is then
closed by the sweeper like any other request with no usage event.
[Send a dropped usage event again](#send-a-dropped-usage-event-again) is the
replay.

The seeder installs the filter's code when a task starts, so a deployment
runs a changed filter only after the Compute stack has been deployed with it
and its tasks replaced. The seeder's log line `filter content sha256=` is the
hash of the file it installed (`sha256sum pipe/metering_filter.py`); the
valves an administrator set are kept, and the ones this version adds take
their defaults.

The interceptor forces `stream_options.include_usage=true` only for streamed
Chat Completions. Responses and Messages depend on provider/Open WebUI usage
normalization. If no nonzero usage is persisted, the outlet emits nothing.

### What the usage of a message holds

A turn can make several model calls: one per round of tool calls, and one
more each time a reply is continued on the same message. Open WebUI stores
one usage on the message, and what it holds depends on the release:

| Open WebUI | Turn with tool calls | Reply continued on the same message |
|---|---|---|
| before 0.10.0 | the last call's counts | the continuation's last call |
| 0.10.0 to 0.12.4 | the sum of the turn's calls | the sum of the continuation's calls |
| 0.12.5 and later | the sum of the turn's calls | the sum of every call made under the message |

The sums are in `input_tokens` and `output_tokens`. In 0.10.x
`prompt_tokens` and `completion_tokens` hold the same sums; from 0.11.0 they
hold the last call's counts only. So the filter (1.2.0 and later) reads the
summed names, each count by itself, and uses the other name only where the
summed one is absent; filter 1.1.0 read the others first and so, from 0.11.0,
charged a turn with tool calls for its last call. Before 0.10.0 the stored usage is the
last call's whichever name is read: the earlier calls of such a turn are not
in any usage event.

The event says which of the two sums it carries in `usage_scope`: `message`
from Open WebUI 0.12.5, `turn` before it. The filter reads the version from
Open WebUI once; a version it cannot read is taken as `message`, with one
warning line in the application log. If that happens on a release before
0.12.5, a continued reply is charged only for what its counts exceed the
earlier ones by, which is too little: act on that line.

A reply the user stops sends no usage event: the outlet does not run. From
0.12.5 the calls that finished before the stop are stored on the message, so
they are in the message's next event if the reply is continued; a stopped
reply that is never continued is closed by the sweeper like any other request
with no usage event.

### Settlement

The debit Lambda prices the event and attempts one DynamoDB transaction that:

- inserts the idempotency row `IDEM#<idempotency key>` (for a `message` sum
  it updates the record of what is charged instead, described below);
- inserts a unique `LEDGER#<day>` row;
- adds actual USD/input/output/request counts to the monthly user counter;
- subtracts the matched reservation; and
- changes the matched estimate from OPEN to SETTLED.

For an event that is not a `message` sum, provider response ID is the
preferred idempotency input. The idempotency row does not hold the event time, so a second delivery of the same usage is one
debit even when it carries another time; it expires with its ledger row. A
response ID is the whole key. Any other key (chat and message ID, estimate key,
or subject and event time) is extended with the event's input and output token
counts, because two model calls can share it: a reply continued on the same
message is a second call under the same message ID, and it is a debit of its
own that consumes its own estimate. Duplicates are counted (`DuplicateSettles`)
and write nothing; a duplicate response ID whose token counts differ from the
settled row is also counted in `DuplicateSettleMismatch`, and the first debit
stands. A debit settled before the idempotency row existed is recognised only
when its redelivery carries the same event time.

That is how an event is settled whose `usage_scope` is `turn` or absent, or
that has no chat ID or no message ID: an event from Open WebUI before 0.12.5,
the canary's event, an event of filter 1.1.0 or earlier, a line filter 1.1.0
dropped and you send again. Its counts are the charge.

An event with `usage_scope` `message` and a chat and message ID is a running
sum, and is settled against a record of what has been charged for it,
`DEBITED#<digest>`, instead of an idempotency row; its response ID is not
used. The record is one per subject, chat ID, message ID, canonical model and
routing, and holds the input, output and cached token counts charged so far.
For each count the charge is the event's sum less the record, never below
zero, and the record becomes the larger of the two. So a reply of 1000/400
continued by a call of 1450/250 is two events, 1000/400 and 2450/650, and two
ledger rows, 1000/400 and 1450/250. A ledger row of a sum has
`usage_scope` `message`; its token counts and USD are what that one debit
charged, and `sum_in` and `sum_out` are the message's sums once it was
charged. Its sort key is `<time>#sum#<digest>#<sum_in>#<sum_out>`; the chat
and message ID are on the record. An
event with nothing left to charge (the same event again, a redrive, or an
event that arrives after a later one of its message) is counted in
`DuplicateSettles`, writes nothing and consumes no estimate. The record is
written in the debit's transaction on the condition that it is still what the
charge was computed from: of two events of one message settled at the same
moment one is refused, reads the record again and charges what is left
(`MessageSumRaces`); after five such rounds the invocation fails and the event
is retried. The record expires with the ledger rows, about 15 months after
the message's last debit.

Because the record is per model, a reply continued under another model, or
under the same model with another routing prefix, is charged for the whole
sum at that model's rate, the earlier calls included.

A turn with tool calls passes admission once per model call, so it holds one
estimate per call. Its one usage event closes the oldest of them; the sweeper
closes the others (refunded, or in `settle` mode debited in addition to the
usage, as for [any estimate with no usage event](#orphaned-estimates-and-direct-callers)).

Nothing is recomputed for requests settled earlier. A reply that was settled
without a record and is continued once events are `message` sums is charged
whole, so its earlier calls are charged once more. That is a reply settled
before filter 1.2.0 was installed on Open WebUI 0.12.5 or later, or settled
on a release before 0.12.5 and continued after the upgrade to it. On a
release before 0.12.5 installing filter 1.2.0 changes no continued reply's
charge.

Estimate matching uses the oldest OPEN estimate for the same subject and
canonical model. All OPEN estimates share one index partition, so the lookup
reads it page by page until it finds a match or the partition ends, for at most
`ESTIMATE_LOOKUP_MAX_PAGES` pages (default 10, about 1 MB each). When that
bound stops a lookup, `EstimateLookupTruncated` is emitted, the usage still
lands, and the reservation waits for the sweeper (which refunds it, or in
`settle` mode debits it in addition to the usage). Concurrent requests can
associate an event with the wrong same-model estimate even though the actual
usage still lands once.

A model with no price row settles at $0 and is flagged unpriced. A price read
that fails is different: it is not cached, the invocation fails, and after the
retries the event is kept in the debit DLQ, whose alarm fires. Nothing is
settled at $0 because the catalog could not be read.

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
| Bad/unknown local JWT verification | Interceptor passes through and emits a degraded signal; AgentCore remains the upstream JWT authorizer | That an invalid JWT can bypass AgentCore |
| DynamoDB read failure | Requests pass within the per-container grace budget; ENFORCE returns 429 after that local budget is exhausted | Permanent fail-open or one account-wide grace count |
| Reservation/metric/filter failure | Logs/signals and normally preserves chat | Complete accounting for the affected request |
| Missing price | Admits and settles at $0, records tokens, emits coverage/traffic signals | Free inference or a hard pricing gate |
| Block canary | Real Cognito auth + real gateway Chat Completions path returns the expected quota 429 | Browser rendering or Responses/Messages blocking UX |
| Capture canary | Synthetic EventBridge event reaches debit/counter settlement | Open WebUI filter health, real model usage, or estimate matching |
| Disable seeded filter | Stops new Open WebUI usage events while chat continues | Capture canary failure—the canary bypasses the filter |
| Nightly reconciliation | Compares D-2 ledger token totals with matching account Cost Explorer usage types above a volume floor | Deployment/project-isolated invoice accuracy |
| Group stream rollup | Provides a low-cost advisory aggregate | Exactly-once team accounting under stream redelivery |

The CloudWatch dashboard includes degraded checks, but the stack does not create
a dedicated `DegradedChecks` alarm. Canary alarms treat missing data as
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

Failed events land in the metering debit DLQ. Settlement is idempotent per
usage event, but redrive only after fixing the failure and reviewing the
event shape. Verify `DuplicateSettles` and user counters after replay.

After a pricing outage (the catalog rows could not be read), the queue holds
the usage events of that period, none of them settled. Nothing consumes the
queue, and each message's body is the usage event itself, so a redrive hands
each body back to the debit function. Once a read of the table succeeds again,
run this with the deployment's resource prefix; it takes one message at a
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

An event that fails again comes back to the queue after the function's
retries, so the redrive is finished when the queue stays empty: the DLQ alarm
returns to OK, the users' counters show the usage of the period, and
`DuplicateSettles` counts the events that had settled already, and the
`message` sums that a later event of their message had covered. Such an event (a
message sent twice, or an invocation that failed after its transaction was
written) changes nothing when it is redriven: no ledger row, counter or
estimate is written. The queue keeps a message for 14 days.

By then the sweeper has usually closed the reservations of those requests. In
the default `refund` mode the redriven usage is the only debit. In `settle`
mode the sweeper has already debited the estimate, so compare the swept ledger
rows of the period (`source` `SWEEPER`) with the queue before replaying, or the
same request is charged twice.

### Send a dropped usage event again

A usage event the filter could not deliver (filter 1.1.0 and later) is one
line in the Open WebUI log group, `/ecs/<prefix>open-webui`, that holds the
word `METERING_USAGE_DROP` and then one JSON object (in Open WebUI's default
text log format; with `LOG_FORMAT=json` the object is inside the record's
message, escaped, and the script below skips it). Alarm on it with a metric
filter on that word if you want to be told. To settle those requests,
send each line's `detail` to the metering bus with the source and type the
filter uses. Run this with the deployment's resource prefix and the bus name
the Compute stack gave the task (`METERING_BUS`), from a principal allowed
`logs:FilterLogEvents` on the group and `events:PutEvents` on the bus;
`START` is the first moment to read, in epoch milliseconds:

```bash
aws logs filter-log-events --log-group-name /ecs/<prefix>open-webui \
  --start-time "$START" --filter-pattern '"METERING_USAGE_DROP"' \
  --query 'events[].message' --output json > dropped.json
python3 - "$METERING_BUS" <<'REPLAY'
import json, subprocess, sys
bus = sys.argv[1]
details = []
for line in json.load(open("dropped.json")):
    try:  # the object after the word, whatever the log format puts after it
        text = line.split("METERING_USAGE_DROP ", 1)[1]
        details.append(json.JSONDecoder().raw_decode(text)[0]["detail"])
    except (IndexError, KeyError, TypeError, ValueError):
        print("skipped, send it by hand:", line, file=sys.stderr)
for start in range(0, len(details), 10):
    entries = [{
        "EventBusName": bus,
        "Source": "openwebui.metering",
        "DetailType": "usage",
        "Detail": json.dumps(detail),
    } for detail in details[start:start + 10]]
    answer = json.loads(subprocess.run(
        ["aws", "events", "put-events", "--entries", json.dumps(entries), "--output", "json"],
        check=True, capture_output=True, text=True).stdout)
    print(f"sent {len(entries)}, refused {answer['FailedEntryCount']}")
    if answer["FailedEntryCount"]:
        sys.exit("stopped: read the answer's ErrorCode, then run again")
REPLAY
```

Running it twice, or for a line whose event had arrived after all, changes
nothing: the debit function settles one event once (`DuplicateSettles` counts
the rest), and the event time in `detail` is the one the first send carried,
so the ledger row lands on that day. A line of filter 1.2.0 carries its
`usage_scope` and is settled as the event would have been: a `message` sum
whose message has since been continued and settled is already inside that
later charge, and adds nothing. A line of filter 1.1.0 has no `usage_scope`
and is settled whole. As with a redrive, in the default
`refund` mode the sweeper has refunded the reservation and the replayed usage
is the only debit; in `settle` mode the sweeper has already debited the
estimate, so compare the swept rows of the period first.

### Roll back enforcement

Redeploy with `--metering --metering-mode observe`. This preserves resources
and accounting while changing healthy over-limit decisions to log-and-forward.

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
- Next-request enforcement with concurrency/consistency overshoot.
- Input estimate uses serialized bytes rather than provider tokenization.
- All-lane persisted usage is not guaranteed by the interceptor.
- Direct gateway traffic normally refunds after 15 minutes.
- Estimate matching is oldest same-subject/same-model, within a bounded number
  of index pages.
- Two usage events with one response ID are one debit, the first, even when
  their token counts differ (`DuplicateSettleMismatch`). Without a response ID,
  two events with the same key and the same token counts are one debit. Neither
  holds for a `message` sum, which is charged for what it adds to its record.
- What a usage event holds depends on the Open WebUI release
  ([What the usage of a message holds](#what-the-usage-of-a-message-holds)):
  before 0.10.0 a turn with tool calls is charged for its last model call
  only; before 0.12.5 a continued reply is a debit of its own and two
  continuations with equal counts are one debit.
- A reply continued under another model than it began with is charged for its
  earlier calls again, at the new model's rate.
- A reply the user stops sends no usage event; its estimate is closed by the
  sweeper. From Open WebUI 0.12.5 its finished calls are charged if the reply
  is continued.
- A turn with tool calls leaves all but one of its estimates to the sweeper.
- A signed-in user can add usage events under their own identity: Open WebUI's
  `POST /api/chat/completed` runs the outlet on a body the client wrote. Such
  an event is a charge to that user. It cannot lower a charge: the record of
  a message sum is per subject and model, and no event reduces what a counter
  says was used. Like any usage event of that user and model it closes their
  oldest open estimate. Usage that finds no estimate is charged all the same,
  and in `settle` mode the sweeper does not debit an estimate closed this way.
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
