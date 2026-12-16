# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
Seed the connections for an Amazon Bedrock Gateway into the Open WebUI
database. Delivered and run only where the deployment names a gateway
(`bedrockGatewayId`, docs/AWS_DEPLOYMENT_GUIDE.md): the base sample's seeder
(pipe/seed.py) and what it seeds are not changed by this file.

Runs in the background at container start, like seed.py, and upserts:

  1. The function `bedrock_gateway_anthropic`: a front matter of its own,
     the Claude pipe's source (pipe/gateway_anthropic_pipe.py) and
     pipe/bedrock_gateway_anthropic_pipe.py after it. It lists and serves, with the signed-in person's own token,
     what the gateway's Anthropic address gives that person.

  2. One native OpenAI connection, prefix "bgw", on the Responses API
     (api_type "responses"), to the gateway's OpenAI address with auth_type
     "system_oauth" (each request carries the signed-in person's own OAuth
     token). One connection and one lane: a gateway gives the same model
     list for Chat Completions and for Responses, so a second connection
     would show each model twice. Responses, because Open WebUI sends its
     chats with function tools, and a model can refuse function tools on
     Chat Completions and name Responses as the lane that takes them.

  3. `store: false` as a default request parameter, in Open WebUI's two
     sets of defaults: the one for chats (config `models.default_params`)
     and the one for its own requests, titles and the like
     (`system_model.params`). Amazon Bedrock keeps a Responses request and
     its answer for 30 days unless the request says `store: false`
     (docs/AWS_DEPLOYMENT_GUIDE.md has the page), and Open WebUI sends the
     whole conversation at each turn, so the kept copy serves nothing. A
     connection has no setting for a field of the request body (Open WebUI
     v0.14.0, routers/openai.py), so the defaults are the one place the
     sample can say it, and they go with every model of every connection,
     not with `bgw` alone. Written only where a set does not name `store`
     yet: a value an administrator gave it, `true` too, stays.
     pipe/seed.py writes the same default by the same rule, under the same
     lock, and runs first: at a start this seeder as a rule finds it named
     and writes nothing.

Which rows are this seeder's: the function of that id, a connection whose
prefix is "bgw" AND whose address has the shape of a Bedrock Gateway's
OpenAI address, and the one key `store` in the two sets of defaults. It
writes no other row, no other connection and no other default.

Upsert semantics: a fresh install gets the whole row and the whole
connection; later runs refresh the function's `content` only and leave the
connection as an administrator has it, with two exceptions, each written in
place: where the deployment now names another gateway, the connection's
address; and where the connection is not on the Responses API (as this
seeder wrote it before it chose that lane, or as someone set it since), its
API type. `store` is put back where it is missing from the defaults.
Nothing is removed, here or when the setting is taken out again
(the guide says what an administrator deletes then). Idempotent; failure
never blocks the app.

The connection lists and the defaults are read, added to and written back in one transaction,
under the lock pipe/seed.py takes for the same lists (CONNECTIONS_LOCK): tasks
that start together, each with its seeders, add each connection once, and a
run that stops part-way leaves the lists as they were.

Environment (set by the CDK compute stack):
  BEDROCK_GATEWAY_OPENAI_URL     - https://bedrock-runtime.<region>.amazonaws.com/gateway/<id>/openai/v1
  BEDROCK_GATEWAY_ANTHROPIC_URL  - …/gateway/<id>/anthropic (read by the function, not here)
  GATEWAY_INFERENCE_URL          - the sample's own gateway: seed.py's connections are waited for
  DATABASE_URL                   - composed by the container command
"""

import contextlib
import json
import logging
import os
import re
import time
import urllib.parse

logging.basicConfig(level=logging.INFO, format="bedrock-gateway-connections-seeder: %(message)s")
log = logging.getLogger(__name__)

BASE_PIPE_PATH = os.environ.get("BEDROCK_GATEWAY_BASE_PIPE_PATH", "/tmp/bedrock_gateway_base_pipe.py")
PIPE_PATH = os.environ.get("BEDROCK_GATEWAY_PIPE_PATH", "/tmp/bedrock_gateway_anthropic_pipe.py")
FUNCTION_ID = "bedrock_gateway_anthropic"
FUNCTION_NAME = "Bedrock Gateway (Anthropic Messages)"
PREFIX = "bgw"
TAG = "Bedrock Gateway"
# The lane of the connection, as Open WebUI names it in a connection's
# settings (routers/openai.py at v0.14.0: `api_type` "responses" sends a chat
# to <address>/responses; without the key it goes to <address>/chat/completions).
API_TYPE = "responses"
# Open WebUI's two sets of default request parameters (v0.14.0): main.py
# merges `models.default_params` into each chat's `params`, and
# routers/system_model.py gives `system_model.params` to the requests Open
# WebUI makes itself (title, tags, follow-ups, queries, autocomplete,
# compaction). utils/payload.py, apply_params_to_form_data, then puts each
# key of `custom_params` into the request body.
STORE_DEFAULTS = ("models.default_params", "system_model.params")
WAIT_SECONDS = int(os.environ.get("SEED_TIMEOUT", "600"))
OPENAI_URL = os.environ.get("BEDROCK_GATEWAY_OPENAI_URL", "").strip().rstrip("/")
GATEWAY_INFERENCE_URL = os.environ.get("GATEWAY_INFERENCE_URL", "").strip()

# The function's own front matter, the first lines of its content: Open WebUI
# reads a front matter only where the content begins with it, so the Claude
# pipe's (title, id, description), which follows, is read as none.
FRONT_MATTER = f'''"""
title: {FUNCTION_NAME}
id: {FUNCTION_ID}
description: Anthropic Messages models of an Amazon Bedrock Gateway, listed and called with each person's own sign-in token.
version: 1.2.1
license: MIT-0
"""
'''

# The shape of a Bedrock Gateway's OpenAI address: with the prefix, what makes
# a connection this seeder's. The whole string (fullmatch), to its last character.
GATEWAY_OPENAI_URL = re.compile(r"https://bedrock-runtime\.[a-z0-9-]+\.amazonaws\.com/gateway/gw_[A-Za-z0-9]+/openai/v1")

# The key of the PostgreSQL advisory lock under which a seeder of this sample
# reads and writes Open WebUI's connection lists: pipe/seed.py's number, which
# a test holds equal. An advisory lock and not a lock on the rows, because on
# a new database the rows are not there yet to be locked.
CONNECTIONS_LOCK = 8032017555938831982


def connect():
    import psycopg2

    parsed = urllib.parse.urlparse(os.environ["DATABASE_URL"])
    return psycopg2.connect(
        host=parsed.hostname,
        port=parsed.port or 5432,
        user=urllib.parse.unquote(parsed.username or ""),
        password=urllib.parse.unquote(parsed.password or ""),
        dbname=parsed.path.lstrip("/"),
    )


def table_exists(cur, name) -> bool:
    cur.execute("SELECT to_regclass(%s)", (f"public.{name}",))
    return cur.fetchone()[0] is not None


def function_content() -> str:
    """Its front matter, the Claude pipe's source, then the part that is this function's."""
    with open(BASE_PIPE_PATH) as base, open(PIPE_PATH) as own:
        return FRONT_MATTER + "\n" + base.read().rstrip("\n") + "\n\n\n" + own.read()


def upsert_function(cur, content) -> str:
    now = int(time.time())
    meta = {
        "description": "Anthropic Messages models of an Amazon Bedrock Gateway, listed and called with each person's own sign-in token.",
        "manifest": {},
    }
    cur.execute("SELECT 1 FROM function WHERE id = %s", (FUNCTION_ID,))
    if cur.fetchone():
        cur.execute("UPDATE function SET content = %s, updated_at = %s WHERE id = %s", (content, now, FUNCTION_ID))
        return "function updated (content only)"
    # Owner as seed.py chooses it: the first admin, else a placeholder.
    cur.execute("SELECT id FROM \"user\" WHERE role = 'admin' ORDER BY created_at LIMIT 1")
    row = cur.fetchone()
    owner = row[0] if row else "system"
    cur.execute(
        """INSERT INTO function (id, user_id, name, type, content, meta, created_at,
                                 updated_at, valves, is_active, is_global)
           VALUES (%s, %s, %s, 'pipe', %s, %s, %s, %s, %s, true, true)""",
        (FUNCTION_ID, owner, FUNCTION_NAME, content, json.dumps(meta), now, now, json.dumps({})),
    )
    return f"function inserted (owner={owner})"


def _cfg_get(cur, key, default):
    # Per-key config table (key TEXT PK, value JSON).
    cur.execute("SELECT value FROM config WHERE key = %s", (key,))
    row = cur.fetchone()
    return row[0] if row else default


def _cfg_set(cur, key, value):
    now = int(time.time())
    cur.execute(
        """INSERT INTO config (key, value, updated_at) VALUES (%s, %s, %s)
           ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at""",
        (key, json.dumps(value), now),
    )


@contextlib.contextmanager
def connections_transaction(cur):
    """One transaction for the statements inside, begun by taking the lock.
    As in pipe/seed.py: the connection is in autocommit, so the transaction
    is opened and closed here in words; READ COMMITTED, so each read inside
    sees what the seeder that held the lock before this one committed."""
    cur.execute("BEGIN ISOLATION LEVEL READ COMMITTED")
    try:
        # A holder whose connection hangs is not waited for without end: the caller looks again.
        cur.execute("SET LOCAL lock_timeout = '30s'")
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (CONNECTIONS_LOCK,))
        yield
        cur.execute("COMMIT")
    except BaseException:
        try:
            cur.execute("ROLLBACK")
        except Exception:  # noqa: BLE001  (a connection that is gone has rolled back)
            pass
        raise


def _config_of(configs, idx) -> dict:
    conf = configs.get(str(idx)) if isinstance(configs, dict) else None
    return conf if isinstance(conf, dict) else {}


def base_connections_present(cur) -> bool:
    """seed.py has written its two connections, or has none to write.

    Read inside connections_transaction, with the lists this file then
    adds to. The lock alone keeps both seeders' connections; going second
    keeps their order in the list: `gw`, `gwr`, then `bgw`.
    """
    if not GATEWAY_INFERENCE_URL:
        return True
    gw_url = f"{GATEWAY_INFERENCE_URL.rstrip('/')}/v1"
    urls = _cfg_get(cur, "openai.api_base_urls", [])
    configs = _cfg_get(cur, "openai.api_configs", {})
    found = {_config_of(configs, idx).get("prefix_id") for idx, url in enumerate(urls) if url == gw_url}
    return {"gw", "gwr"} <= found


def seed_connection(cur) -> str:
    """Add the gateway's connection, or move it to the gateway now named
    and to the Responses API. No other connection is read for more than its
    address and its prefix, and none is written. Called inside
    connections_transaction."""
    if not GATEWAY_OPENAI_URL.fullmatch(OPENAI_URL):
        return "connection skipped (BEDROCK_GATEWAY_OPENAI_URL is not a Bedrock Gateway's OpenAI address)"

    urls = _cfg_get(cur, "openai.api_base_urls", [])
    keys = _cfg_get(cur, "openai.api_keys", [])
    configs = _cfg_get(cur, "openai.api_configs", {})

    for idx, url in enumerate(urls):
        if _config_of(configs, idx).get("prefix_id") != PREFIX:
            continue
        if not (isinstance(url, str) and GATEWAY_OPENAI_URL.fullmatch(url.rstrip("/"))):
            # Someone's own connection under the same prefix. A second "bgw"
            # would give two connections the same model ids.
            return (
                f'connection skipped: a connection with the prefix "{PREFIX}" exists and its address is not a '
                "Bedrock Gateway's; it is left as it is. Rename its prefix in Admin Panel, Settings, Connections, "
                "and start the task again"
            )
        moved = []
        if configs[str(idx)].get("api_type") != API_TYPE:
            # The connection as this seeder wrote it before it chose the
            # Responses API (no `api_type`: Chat Completions), or as someone
            # set it since. The one setting that is rewritten at each start;
            # the settings still go before the address.
            configs[str(idx)]["api_type"] = API_TYPE
            _cfg_set(cur, "openai.api_configs", configs)
            moved.append("to the Responses API")
        if url.rstrip("/") != OPENAI_URL:
            urls[idx] = OPENAI_URL
            _cfg_set(cur, "openai.api_base_urls", urls)
            moved.append("to the gateway this deployment names now")
        if len(keys) <= idx:
            # Fewer keys than addresses, as a run of this file from before
            # its writes were one transaction could leave them.
            keys.extend([""] * (idx + 1 - len(keys)))
            _cfg_set(cur, "openai.api_keys", keys)
        if moved:
            return f"connection moved {' and '.join(moved)} (its other settings are as they were)"
        return "connection already present"

    while len(keys) < len(urls):
        keys.append("")
    urls.append(OPENAI_URL)
    keys.append("")
    configs[str(len(urls) - 1)] = {
        "enable": True,
        "prefix_id": PREFIX,
        "model_ids": [],
        "connection_type": "external",
        "auth_type": "system_oauth",
        "api_type": API_TYPE,
        "tags": [{"name": TAG}],
    }
    # Four rows, one transaction (the caller's): all of them or none. The
    # settings still go before the address.
    _cfg_set(cur, "openai.enable", True)
    _cfg_set(cur, "openai.api_configs", configs)
    _cfg_set(cur, "openai.api_base_urls", urls)
    _cfg_set(cur, "openai.api_keys", keys)
    return f"connection added: {PREFIX}/{API_TYPE}"


def seed_store_default(cur) -> str:
    """`store: false` in Open WebUI's two sets of default request
    parameters, where neither `custom_params` nor the set itself names
    `store` yet. Every other default is left as it is. Called inside
    connections_transaction, with the connection: both or neither."""
    written = []
    for key in STORE_DEFAULTS:
        params = _cfg_get(cur, key, None)
        if params is None:  # no row, or a row that holds null: no defaults yet
            params = {}
        if not isinstance(params, dict) or "store" in params:
            continue
        custom = params.get("custom_params") or {}
        if not isinstance(custom, dict) or "store" in custom:
            continue
        params["custom_params"] = {**custom, "store": False}
        _cfg_set(cur, key, params)
        written.append(key)
    if written:
        return f"store: false set as a default request parameter ({', '.join(written)})"
    return "store: the default request parameters name it already, or are not a set this seeder can add to; left as they are"


def main():
    if not OPENAI_URL:
        log.info("BEDROCK_GATEWAY_OPENAI_URL is not set; nothing to do")
        return
    content = function_content()
    deadline = time.time() + WAIT_SECONDS
    function_done = False
    connection_done = False
    while time.time() < deadline:
        pause = 10
        try:
            # Closed whichever way the look ends: a connection left open would keep its lock.
            with contextlib.closing(connect()) as conn:
                conn.autocommit = True
                with conn.cursor() as cur:
                    if not table_exists(cur, "function"):
                        log.info("waiting for migrations (function table)")
                        conn.close()
                        time.sleep(pause)
                        continue

                    if not function_done:
                        log.info(upsert_function(cur, content))
                        function_done = True

                    if not connection_done and table_exists(cur, "config"):
                        store = None
                        with connections_transaction(cur):
                            outcome = seed_connection(cur) if base_connections_present(cur) else None
                            if outcome is not None and not outcome.startswith("connection skipped"):
                                store = seed_store_default(cur)
                        if outcome is None:
                            pause = 2
                        else:
                            log.info(outcome)
                            if store:
                                log.info(store)
                            connection_done = True

            if function_done and connection_done:
                log.info("seeding complete")
                return
        except Exception as e:  # noqa: BLE001
            log.info(f"waiting for database ({e.__class__.__name__}: {e})")
        time.sleep(pause)
    waited_for = ""
    if function_done and not connection_done:
        waited_for = (
            ' the connection waits for the base seeder\'s connections "gw" and "gwr" (pipe/seed.py, log lines '
            'that start with "bedrock-gateway-seeder:"), which did not come;'
        )
    log.warning(
        f"gave up after {WAIT_SECONDS}s (function_done={function_done}, connection_done={connection_done});{waited_for} "
        "see 'Connections for an Amazon Bedrock Gateway' in docs/AWS_DEPLOYMENT_GUIDE.md"
    )


if __name__ == "__main__":
    main()
