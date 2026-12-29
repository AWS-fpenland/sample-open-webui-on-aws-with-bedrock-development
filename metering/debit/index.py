# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
Metering debit Lambda — settles a reply's usage against the quota counter.

Invoked, asynchronously, by the gateway interceptor with the usage it read in
the reply the gateway was passing on:

  {"gateway_usage": {"request_id", "ts", "input_tokens", "output_tokens",
                     "cached_tokens", "cache_write_tokens",
                     "cache_write_1h_tokens" (only where there are any)}}

`request_id` is the gateway's id of the request. The interceptor stored the
request's admission estimate under it (EST#est#<request_id> / EST), and that
row says everything else a charge needs: the subject, the groups, the lane,
the model and its routing, all as they were when the request was admitted. So
the counts come from the provider's reply, the rest from the admitted request,
and nothing from the application or the browser.

The metering sweeper invokes it too, for a request whose reply began and was
never charged. Either with the same event, the provider's counts as the
interceptor stored them, or, for a reply that was cut before the provider
reported any, with counts of the text that passed: that event has `partial`
(and `input_at`: "cache_read" where the input's cached share is not known).
Such a charge is never more than the request's estimate, and its ledger row
has the source GATEWAY_PARTIAL.

Settlement contract (design §4.2 E2):
  TransactWriteItems {
    Put ledger row        IF attribute_not_exists(pk)
    Update user counter   ADD used_usd/actual tokens, subtract the estimate
    Update the estimate   OPEN → SETTLED, IF it is still OPEN
  }
The estimate is the idempotency guard: it leaves OPEN once, in the same
transaction as the debit, so usage that arrives twice is one debit. Usage with
no open estimate under its id settles nothing (_not_open).
The estimate comes off the counter that holds it, the one of the month it was
admitted in. When that is not the month of the reply (one that ends after a
month's last midnight), the transaction holds two counter updates: the reply's
month gets the charge, the estimate's month loses the estimate.
Group rollups are NOT in the transaction (hot-partition risk) — the rollup
Lambda builds them from this table's DynamoDB Stream.

An event of the metering bus (`detail`), which the application's filter sends,
charges nothing and writes nothing here (handler).

The input is whole. Two parts of it have rates of their own: the tokens read
from a prompt cache (`cached_tokens`) and those written to one
(`cache_write_tokens`). The rest is charged at the input rate (_input_classes,
_charge). Of the tokens written, those that live one hour
(`cache_write_1h_tokens`) have a rate of their own (_one_hour_writes).

Environment: TABLE (single-table name), SNS_TOPIC (threshold alerts),
SOFT_DEFAULT/HARD_DEFAULT. Rates come from the DynamoDB pricing catalog
through the shared resolver — no bundled snapshot (Requirement 8.2).
"""

import datetime
import json
import logging
import os
import random
import sys
import time

import boto3
from botocore.exceptions import ClientError

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (_HERE, os.path.join(_HERE, "..")):  # Lambda task root / repo tree
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pricing.resolver import resolve_rate, unwrap_item  # noqa: E402

log = logging.getLogger()
log.setLevel(logging.INFO)

TABLE = os.environ["TABLE"]
SNS_TOPIC = os.environ.get("SNS_TOPIC", "")
ddb = boto3.client("dynamodb")
sns = boto3.client("sns") if SNS_TOPIC else None
cw = boto3.client("cloudwatch")

# ── Live pricing catalog (DynamoDB) ──────────────────────────────────────────
# Rate precedence is exactly: operator OVERRIDE row → AWS-PUBLISHED row →
# unpriced (Requirement 9.3), resolved by the shared pricing resolver so the
# admission estimate and this settle path can never disagree (Requirement 8.4).
# Catalog rows are cached per-container so the hot settle path stays cheap; the
# published tier is refreshed daily so a 5-min TTL is plenty fresh.
_CATALOG_TTL = int(os.environ.get("PRICING_CACHE_TTL", "300"))
_catalog_cache: dict = {}  # model key -> (fetched_ts, {"override": {...}|None, "published": {...}|None})


def _catalog_entry(model: str) -> dict:
    """OVERRIDE and PUBLISHED rows of one model, cached per container.

    Only a read that answered is cached: "no row" is an answer (the model
    settles unpriced), a read that failed is not. A failed read raises, the
    invocation fails, and the event is retried and then kept in the debit
    queue — it is never settled at 0 USD because the catalog was unreachable.
    """
    hit = _catalog_cache.get(model)
    if hit and time.time() - hit[0] < _CATALOG_TTL:
        return hit[1]
    entry = {"override": None, "published": None}
    resp = ddb.batch_get_item(
        RequestItems={
            TABLE: {
                "Keys": [
                    {"pk": {"S": f"PRICING#{model}"}, "sk": {"S": "OVERRIDE"}},
                    {"pk": {"S": f"PRICING#{model}"}, "sk": {"S": "PUBLISHED"}},
                ]
            }
        }
    )
    if resp.get("UnprocessedKeys"):
        # a throttled BatchGetItem answers 200 with the keys it did not read
        raise RuntimeError(f"pricing catalog read incomplete for {model}")
    for it in resp.get("Responses", {}).get(TABLE, []):
        sk = it.get("sk", {}).get("S", "")
        if sk == "OVERRIDE":
            entry["override"] = unwrap_item(it)
        elif sk == "PUBLISHED":
            entry["published"] = unwrap_item(it)
    _catalog_cache[model] = (time.time(), entry)
    return entry


def _month_window(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m")


def _estimate_window(est: dict, default: str) -> str:
    """The month of the counter that holds an estimate: the `window` the
    interceptor wrote on it; for a row without one, the month of its
    `created_at` (as the sweeper); with neither, `default`."""
    window = est.get("window", {}).get("S")
    if window:
        return window
    if "created_at" in est:
        return _month_window(int(float(est["created_at"]["N"])))
    return default


def _metric(name: str, value: float = 1, unit: str = "Count", dims: dict | None = None):
    try:
        cw.put_metric_data(
            Namespace="Metering",
            MetricData=[{
                "MetricName": name,
                "Value": value,
                "Unit": unit,
                "Dimensions": [{"Name": k, "Value": v} for k, v in (dims or {}).items()],
            }],
        )
    except Exception as e:  # noqa: BLE001
        log.warning(f"metric {name} failed: {e}")


def _event_count(detail: dict, name: str) -> int:
    return max(0, int(detail.get(name) or 0))


def _input_classes(detail: dict, model: str) -> tuple[int, int, int]:
    """(whole input, read from a cache, written to a cache) of a reply. The
    two cache counts are parts of the whole. A reply whose cache counts
    exceed its input cannot be split: its whole input is charged at the input
    rate, and one line says so."""
    whole = _event_count(detail, "input_tokens")
    read = _event_count(detail, "cached_tokens")
    written = _event_count(detail, "cache_write_tokens")
    if read + written > whole:
        log.warning(
            f"cache counts exceed the input ({read} read + {written} written > {whole}) for model "
            f"{model[:128]}; the whole input is charged at the input rate"
        )
        return whole, 0, 0
    return whole, read, written


def _one_hour_writes(usage: dict, est: dict, written: int) -> int:
    """How many of the `written` tokens live one hour: the count handed over
    with the usage or, for a stream, the one the interceptor kept on the
    estimate when the reply began. Never more than were written."""
    noted = int(float(est.get("cache_write_1h_tokens", {}).get("N", "0")))
    return min(written, _event_count(usage, "cache_write_1h_tokens") or max(0, noted))


def _estimate_key(request_id: str) -> dict:
    return {"pk": {"S": f"EST#est#{request_id}"}, "sk": {"S": "EST"}}


def _read_estimate(request_id: str) -> dict | None:
    return ddb.get_item(TableName=TABLE, Key=_estimate_key(request_id), ConsistentRead=True).get("Item")


def _settle(usage: dict):
    """The usage of one reply, charged to the request it answers."""
    request_id = usage["request_id"]
    est = _read_estimate(request_id)
    if not est or est.get("state", {}).get("S") != "OPEN":
        _not_open(request_id, est, usage)
        return
    _charge(usage, est)


def _not_open(request_id: str, est: dict | None, usage: dict):
    """Usage with no open estimate under its id: nothing is written.

    Where this same usage closed the estimate it is a redelivery, already
    charged. Otherwise a reply was served that is not charged by its usage: no
    estimate was ever written under the id, or the sweeper or a reset closed it
    first, or it was settled on other counts. The interceptor counts the
    replies it cannot hand over under the same name, and one alarm watches
    both."""
    state = (est or {}).get("state", {}).get("S") or "none"
    if usage.get("partial"):
        # the sweeper's count of a stopped reply: whatever closed the estimate
        # since then charged the reply, or was meant to
        log.info(f"stopped reply of request {request_id} not charged by its text: its estimate is {state}")
        return
    if state == "SETTLED" and all(
        est.get(name, {}).get("N") == str(_event_count(usage, count))
        for name, count in (("tokens_in", "input_tokens"), ("tokens_out", "output_tokens"))
    ):
        log.info(f"duplicate settle skipped for request {request_id}")
        _metric("DuplicateSettles")
        return
    log.warning(f"usage of request {request_id} settles nothing: its estimate is {state}")
    _metric("UnmatchedReplies")


def _cache_rate(entry: dict, direction: str, res_in, **where):
    """(rate result, priced from the input rate) of a cache direction.

    The resolver's chain: the direction, for a write lifetime the undated
    write rate, then `input`. An operator's override is flat per direction and
    the resolver reads it for the asked direction alone, so a lifetime would
    not take the operator's undated write rate, and a model whose input is
    overridden and whose cache direction is not would take the published
    cache rate, or none at all. The chain is therefore followed in the
    override first: a cache count the override does not name is charged at
    the override's undated write rate where it is a write and there is one,
    otherwise at the override's input rate where there is one.
    """
    res = resolve_rate(entry, direction, **where)
    if res.source != "override":
        if direction.startswith("cache_write_"):
            undated = resolve_rate(entry, "cache_write", **where)
            if undated.source == "override":
                return undated, False
        if res_in.source == "override":
            return res_in, True
    return res, res.matched_direction == "input"


def _counter_and_estimate_updates(
    sub: str, window: str, ts: int, usd: float, tin: int, tout: int, est: dict
) -> list:
    """The transaction's updates of the user's counters and of the estimate:
    always the last item.

    Counter model: total-in-force = used_usd + est_usd. Settlement moves the
    estimate out of est_usd and the actual into used_usd. The w stamp projects
    the counter into the by-window GSI (admin console reads, D4). The actual
    goes to the month of the reply; the estimate comes off the counter the
    interceptor added it to, the month of its admission. They are one counter
    except for a reply that ends in the month after its request: then the
    estimate's counter has an update of its own in the transaction, and the
    reply's counter's est_usd, which never held this estimate, is not
    written."""
    expr = "ADD used_usd :d, used_in :i, used_out :o, req_count :one SET updated_at = :now, w = :w"
    values = {
        ":d": {"N": str(round(usd, 8))},
        ":i": {"N": str(tin)},
        ":o": {"N": str(tout)},
        ":one": {"N": "1"},
        ":now": {"N": str(ts)},
        ":w": {"S": window},
    }

    def counter(month: str, expression: str, vals: dict) -> dict:
        return {
            "Update": {
                "TableName": TABLE,
                "Key": {"pk": {"S": f"USE#{sub}#{month}"}, "sk": {"S": "COUNTER"}},
                "UpdateExpression": expression,
                "ExpressionAttributeValues": vals,
            }
        }

    est_window = _estimate_window(est, window)
    less = "est_usd = if_not_exists(est_usd, :zero) - :e"
    less_values = {":e": {"N": str(float(est.get("usd", {}).get("N", "0")))}, ":zero": {"N": "0"}}
    if est_window == window:
        updates = [counter(window, f"{expr}, {less}", {**values, **less_values})]
    else:
        updates = [
            counter(window, expr, values),
            counter(est_window, f"SET {less}, updated_at = :now, w = :w",
                    {**less_values, ":now": {"N": str(ts)}, ":w": {"S": est_window}}),
        ]
    updates.append(
        {
            "Update": {
                "TableName": TABLE,
                "Key": {"pk": est["pk"], "sk": {"S": "EST"}},
                "UpdateExpression": "SET #s = :settled, tokens_in = :i, tokens_out = :o",
                "ConditionExpression": "#s = :open",
                "ExpressionAttributeNames": {"#s": "state"},
                "ExpressionAttributeValues": {
                    ":settled": {"S": "SETTLED"},
                    ":open": {"S": "OPEN"},
                    ":i": {"N": str(tin)},
                    ":o": {"N": str(tout)},
                },
            }
        }
    )
    return updates


def _charge(usage: dict, est: dict):
    """Price a reply's counts as its estimate says the request was admitted
    and write the debit in one transaction. Each part of the input (read from
    a cache, written to one for an hour, written for less, the rest) has its
    rate.

    A `partial` usage is the sweeper's, for a reply that was cut before the
    provider reported one: the counts are of the text that passed. It is never
    charged more than the request's estimate."""
    partial = bool(usage.get("partial"))
    request_id = usage["request_id"]
    sub = est["sub"]["S"]
    ts = int(usage.get("ts") or time.time())
    window = _month_window(ts)
    model = est.get("model", {}).get("S") or "unknown"
    # a row written before the interceptor stored the routing has none
    routing = est.get("routing", {}).get("S") or "in_region"
    # the interceptor holds every request to the standard tier
    tier, context = "standard", "default"
    tin, tcached, twritten = _input_classes(usage, model)
    t1h = _one_hour_writes(usage, est, twritten)
    tshort = twritten - t1h
    tout = _event_count(usage, "output_tokens")

    entry = _catalog_entry(model)
    res_in = resolve_rate(entry, "input", tier=tier, routing=routing, context=context)
    res_out = resolve_rate(entry, "output", tier=tier, routing=routing, context=context)
    rin, rout = res_in.per_token(), res_out.per_token()
    # A cache direction is resolved only for a count that is charged. A write
    # not reported as a one-hour one is priced at the lifetime the lane writes
    # with: 5 minutes for a Claude model (the Messages API's default), 30
    # minutes for any other. Where the catalog does not hold that lifetime it
    # takes the undated write rate, which is that rate and no substitution. A
    # one-hour write at any rate but its own is a substitution, and so is a
    # cache count priced at the input rate.
    where = {"tier": tier, "routing": routing, "context": context}
    used = [res_in, res_out]
    substituted = False
    rread = rwrite = r1h = None
    if tcached:
        res_read, at_input = _cache_rate(entry, "cache_read", res_in, **where)
        rread, substituted = res_read.per_token(), at_input
        used.append(res_read)
    if tshort:
        write_direction = "cache_write_5m" if model.startswith("anthropic.") else "cache_write_30m"
        res_write, at_input = _cache_rate(entry, write_direction, res_in, **where)
        rwrite, substituted = res_write.per_token(), substituted or at_input
        used.append(res_write)
    if t1h:
        res_1h, _ = _cache_rate(entry, "cache_write_1h", res_in, **where)
        r1h = res_1h.per_token()
        substituted = substituted or res_1h.matched_direction not in ("cache_write_1h", None)
        used.append(res_1h)
    if partial and usage.get("input_at") == "cache_read":
        # The share of the input that was read from a cache is not known: all
        # of it is charged at the rate of a read, where the model has one. The
        # row's rate_in is then that rate.
        res_read, at_input = _cache_rate(entry, "cache_read", res_in, **where)
        if not at_input:
            rin = res_read.per_token()
            used.append(res_read)
    unpriced = any(res.per_token() is None for res in used)
    tplain = tin - tcached - twritten
    usd = 0.0 if unpriced else round(
        tplain * rin + tcached * (rread or 0) + tshort * (rwrite or 0) + t1h * (r1h or 0) + tout * rout, 8)
    # pricing source drives the ledger's price_source (override|aws-published|unpriced)
    est_usd = float(est.get("usd", {}).get("N", "0"))
    capped = partial and usd > est_usd
    if capped:
        usd = round(est_usd, 8)
    price_source = "unpriced" if unpriced else (
        res_in.source if res_in.source == res_out.source else res_in.source or res_out.source)
    # the version stamp is the offer version of the row that supplied the rate
    # (or the override stamp) — truthful provenance per row (Requirement 8.3)
    price_version = (res_in.version or res_out.version or "none") if not unpriced else "none"
    rate_fallback = bool(substituted or any(res.routing_fallback or res.tier_fallback for res in used))
    if unpriced:
        _metric("UnpricedModel", dims={"Model": model[:64]})
    else:
        if any(res.routing_fallback for res in used):
            _metric("PricingRoutingFallback", dims={"Model": model[:64]})
        if any(res.tier_fallback for res in used):
            _metric("PricingTierFallback", dims={"Model": model[:64]})

    key = f"req#{request_id}"
    day = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d")
    ledger_item = {
        "pk": {"S": f"LEDGER#{day}"},
        "sk": {"S": f"{ts}#{key}"},
        "idem": {"S": key},
        "sub": {"S": sub},
        "billing_group": {"S": est.get("billing_group", {}).get("S") or "unassigned"},
        "groups": {"SS": est.get("groups", {}).get("SS") or ["unassigned"]},
        "lane": {"S": est.get("lane", {}).get("S") or "unknown"},
        "model": {"S": model},
        "tier": {"S": tier},
        "tokens_in": {"N": str(tin)},
        "tokens_out": {"N": str(tout)},
        "tokens_cached": {"N": str(tcached)},
        "tokens_cache_write": {"N": str(twritten)},
        "rate_in": {"N": str(rin or 0)},
        "rate_out": {"N": str(rout or 0)},
        "price_map_version": {"S": price_version},
        "price_source": {"S": price_source},
        "routing": {"S": routing},
        "usd": {"N": str(usd)},
        "unpriced": {"BOOL": bool(unpriced)},
        "state": {"S": "SETTLED"},
        "source": {"S": "GATEWAY_PARTIAL" if partial else "GATEWAY"},
        "ttl": {"N": str(ts + 15 * 30 * 24 * 3600)},  # ~15 months
    }
    # the rate each cache count of this row was charged at
    if tcached:
        ledger_item["rate_cache_read"] = {"N": str(rread or 0)}
    if tshort:
        ledger_item["rate_cache_write"] = {"N": str(rwrite or 0)}
    if t1h:
        # part of tokens_cache_write
        ledger_item["tokens_cache_write_1h"] = {"N": str(t1h)}
        ledger_item["rate_cache_write_1h"] = {"N": str(r1h or 0)}
    if rate_fallback:
        # tier/routing/context substitution occurred, or a cache count was
        # charged at another direction's rate — auditable (Req 7.9)
        ledger_item["rate_fallback"] = {"BOOL": True}
        matched = res_in.matched_routing or res_out.matched_routing
        if matched and matched != routing:
            ledger_item["matched_routing"] = {"S": matched}
    # An unpriced model settles at $0 (no mantle SKU — design M3), which reads as
    # "free" in the console. Carry the interceptor's estimate so the UI can show
    # "unpriced (~$X est.)" instead of a bare $0, and flag it explicitly.
    # Non-authoritative, for display only (never summed into used_usd).
    if capped:
        ledger_item["capped"] = {"BOOL": True}
    if unpriced and est_usd > 0:
        ledger_item["usd_estimate"] = {"N": str(round(est_usd, 8))}

    ledger_put = {
        "Put": {
            "TableName": TABLE,
            "Item": ledger_item,
            "ConditionExpression": "attribute_not_exists(pk)",
        }
    }
    try:
        ddb.transact_write_items(
            TransactItems=[ledger_put, *_counter_and_estimate_updates(sub, window, ts, usd, tin, tout, est)])
    except ClientError as e:
        codes = [c.get("Code") for c in e.response.get("CancellationReasons") or []]
        if "ConditionalCheckFailed" not in codes:
            # a concurrent write or throttling, not one of our conditions:
            # nothing was read wrong, so the retry settles it whole
            raise
        # another writer closed the estimate since it was read: this usage
        # delivered twice at once, the sweeper, or a reset
        now = _read_estimate(request_id)
        if (now or {}).get("state", {}).get("S") == "OPEN":
            raise
        _not_open(request_id, now, usage)
        return

    _metric("SettledUSD", usd, "None")
    _metric("SettledCalls")
    _threshold_check(sub, window)


def _resolve_limits(sub: str) -> tuple[float, float]:
    """Policy precedence: USER# override → DEFAULT → env defaults."""
    for scope in (f"USER#{sub}", "DEFAULT"):
        item = ddb.get_item(
            TableName=TABLE, Key={"pk": {"S": f"POLICY#{scope}"}, "sk": {"S": "POLICY"}}
        ).get("Item")
        if item:
            hard = float(item.get("hard_limit_usd", {}).get("N", "0"))
            soft = float(item.get("soft_limit_usd", {}).get("N", str(hard * 0.8)))
            return hard, soft
    return float(os.environ.get("HARD_DEFAULT_USD", "5")), float(os.environ.get("SOFT_DEFAULT_USD", "4"))


# Tries of the threshold stamp: the first, and one more each time DynamoDB
# refuses it because a transaction (an admission, another settlement, the
# sweeper, a reset) holds the counter. Before each further try it waits a
# random time up to STAMP_BACKOFF_S, doubled each time (0.16 s before the
# last), as the interceptor does for its own writes.
STAMP_ATTEMPTS = 5
STAMP_BACKOFF_S = 0.02


def _stamp_counter(**update):
    """The plain write to the counter. A write refused for a transaction's
    hold is tried again; any other error, and the conflict of the last try,
    is raised."""
    for attempt in range(STAMP_ATTEMPTS):
        try:
            ddb.update_item(**update)
            return
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "TransactionConflictException" or attempt + 1 == STAMP_ATTEMPTS:
                raise
        time.sleep(random.uniform(0, STAMP_BACKOFF_S * 2 ** attempt))  # nosec B311 — jitter, not a secret


def _threshold_check(sub: str, window: str):
    """Post-settle: stamp resolved limits onto the counter (the inlet's
    single-GetItem soft-warn snapshot reads them there) + 80/100% alerts."""
    try:
        hard, soft = _resolve_limits(sub)
        item = ddb.get_item(
            TableName=TABLE,
            Key={"pk": {"S": f"USE#{sub}#{window}"}, "sk": {"S": "COUNTER"}},
        ).get("Item") or {}
        used = float(item.get("used_usd", {}).get("N", "0")) + max(0.0, float(item.get("est_usd", {}).get("N", "0")))
        stamped_hard = float(item.get("hard_limit_usd", {}).get("N", "-1"))
        already = item.get("alerted", {}).get("S", "")
        level = "" if hard <= 0 else ("100" if used >= hard else ("80" if used >= 0.8 * hard else ""))

        if abs(stamped_hard - hard) > 1e-9 or (level and level != already):
            expr = "SET hard_limit_usd = :h, soft_limit_usd = :s"
            vals = {":h": {"N": str(hard)}, ":s": {"N": str(soft)}}
            if level and level != already:
                expr += ", alerted = :l"
                vals[":l"] = {"S": level}
            _stamp_counter(
                TableName=TABLE,
                Key={"pk": {"S": f"USE#{sub}#{window}"}, "sk": {"S": "COUNTER"}},
                UpdateExpression=expr,
                ExpressionAttributeValues=vals,
            )
        if sns and level and level != already:
            sns.publish(
                TopicArn=SNS_TOPIC,
                Subject=f"Metering: user at {level}% of quota",
                Message=json.dumps({"sub": sub, "window": window, "used_usd": used, "hard_limit_usd": hard}),
            )
    except Exception as e:  # noqa: BLE001
        busy = isinstance(e, ClientError) and e.response.get("Error", {}).get("Code") == "TransactionConflictException"
        # the settlement stands either way; the stamp and the alert are
        # written by the next settlement of this user
        log.warning(f"threshold check {'found the counter busy' if busy else 'failed'} for {sub}: {e}")


def handler(event, context):
    usage = event.get("gateway_usage")
    if isinstance(usage, dict) and usage.get("request_id"):
        _settle(usage)
        return
    # An event of the metering bus, sent again by hand or out of the queue of
    # an earlier version. The application wrote it: it charges nothing.
    log.warning("no usage from the gateway in this event; nothing is settled")
