# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The opt-in connections for an Amazon Bedrock Gateway (not part of the
metering module; the tests of pipe/ are kept in this directory):

  pipe/bedrock_gateway_seed.py            what it writes, which rows it takes
                                          for its own, and that it writes no other;
                                          the lane its connection is on, and that a
                                          chat with function tools is answered there
  pipe/bedrock_gateway_anthropic_pipe.py  the function as the seeder composes it:
                                          whose request and whose token the list is
                                          made with, that it calls no host but the
                                          gateway's, and what a person the gateway
                                          refused reads

The gateway, Open WebUI and the database are doubles; nothing here opens a
connection. The gateway id and the model names are made up."""

import asyncio
import copy
import datetime
import importlib.util
import json
import logging
import pathlib
import random
import re
import sys
import types

import pytest
from test_seeders import Database, Schedule

ROOT = pathlib.Path(__file__).resolve().parents[2]
GATEWAY_ID = "gw_EXAMPLE1234567890abcd"
BASE = f"https://bedrock-runtime.us-east-1.amazonaws.com/gateway/{GATEWAY_ID}"
OPENAI_URL = f"{BASE}/openai/v1"
ANTHROPIC_URL = f"{BASE}/anthropic"
OTHER_OPENAI_URL = "https://bedrock-runtime.us-west-2.amazonaws.com/gateway/gw_OTHER1234567890abcdef/openai/v1"
SAMPLE_GATEWAY = "https://gateway.example.com/inference"
SEEDER_ENV = (
    "BEDROCK_GATEWAY_OPENAI_URL", "BEDROCK_GATEWAY_ANTHROPIC_URL", "BEDROCK_GATEWAY_BASE_PIPE_PATH",
    "BEDROCK_GATEWAY_PIPE_PATH", "GATEWAY_INFERENCE_URL", "SEED_TIMEOUT", "DATABASE_URL", "METERING_ENABLED",
)  # fmt: skip


# ── pipe/bedrock_gateway_seed.py ────────────────────────────────────────────


def _load_seeder(name, monkeypatch, **env):
    for key in SEEDER_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db.example.com:5432/owui")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", ROOT / "pipe" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _seeder(monkeypatch, db, name="bedrock_gateway_seed", **env):
    """A seeder with its database and its clock replaced."""
    env = {"BEDROCK_GATEWAY_OPENAI_URL": OPENAI_URL, "GATEWAY_INFERENCE_URL": SAMPLE_GATEWAY, **env}
    module = _load_seeder(name, monkeypatch, **{k: v for k, v in env.items() if v is not None})
    monkeypatch.setattr(module, "connect", db.connect)
    clock = {"now": 1000.0, "slept": []}

    def sleep(seconds):
        clock["slept"].append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(module.time, "sleep", sleep)
    monkeypatch.setattr(module.time, "time", lambda: clock["now"])
    if name == "bedrock_gateway_seed":
        monkeypatch.setattr(module, "BASE_PIPE_PATH", str(ROOT / "pipe" / "gateway_anthropic_pipe.py"))
        monkeypatch.setattr(module, "PIPE_PATH", str(ROOT / "pipe" / "bedrock_gateway_anthropic_pipe.py"))
    else:
        monkeypatch.setattr(module, "PIPE_PATH", str(ROOT / "pipe" / "gateway_anthropic_pipe.py"))
    return module, clock


def _base_seeded(monkeypatch, store_default=False):
    """A database as pipe/seed.py leaves it: the Claude pipe, `gw` and `gwr`,
    and (`store_default`) `store: false` in the two sets of default request
    parameters. Without `store_default` the two sets are as they are once
    `store` was taken out of them since, so that what this file's seeder
    writes there itself is seen."""
    db = Database()
    db.admins = ["admin-1"]
    module, _ = _seeder(monkeypatch, db, name="seed", BEDROCK_GATEWAY_OPENAI_URL=None)
    module.main()
    assert set(db.functions) == {"gateway_anthropic"} and len(db.config["openai.api_base_urls"]) == 2
    assert {key: db.config[key] for key in STORE_DEFAULTS} == STORE_DEFAULTS
    if not store_default:
        for key in STORE_DEFAULTS:
            del db.config[key]
        db.config_writes.clear()
    return db


def _stop_config_writes(monkeypatch, module, db, after, once=False, lose=True):
    """The module's database goes away after `after` writes to the config
    table: at each later one, or (`once`) at the next one only. `stopped`
    gets what the database holds once the connection is gone. With
    `lose=False` the connection stays and the statement alone fails;
    `then` gets the statements that connection is sent after it."""
    state = {"writes": 0, "stopped": [], "armed": True, "then": []}
    real_connect = db.connect

    def connect():
        conn = real_connect()
        real_cursor = conn.cursor

        def cursor():
            cur = real_cursor()
            real_execute = cur.execute

            def execute(sql, params=()):
                if state["stopped"] and not lose:
                    state["then"].append((" ".join(sql.split()), conn in db.locks.values()))
                if sql.lstrip().startswith("INSERT INTO config"):
                    if state["armed"] and state["writes"] >= after:
                        state["armed"] = not once
                        if lose:
                            conn.lost()
                        state["stopped"].append(copy.deepcopy(db.config))
                        raise ConnectionError("the database went away") if lose else ValueError("the statement failed")
                    state["writes"] += 1
                return real_execute(sql, params)

            cur.execute = execute
            return cur

        conn.cursor = cursor
        return conn

    monkeypatch.setattr(module, "connect", connect)
    return state


def _connections(db):
    urls = db.config.get("openai.api_base_urls", [])
    configs = db.config.get("openai.api_configs", {})
    return [(url, configs.get(str(idx))) for idx, url in enumerate(urls)]


OWN_CONNECTION = {
    "enable": True,
    "prefix_id": "bgw",
    "model_ids": [],
    "connection_type": "external",
    "auth_type": "system_oauth",
    "api_type": "responses",
    "tags": [{"name": "Bedrock Gateway"}],
}
# The connection as the seeder wrote it before it chose the Responses API:
# no `api_type`, which Open WebUI reads as Chat Completions.
EARLIER_CONNECTION = {k: v for k, v in OWN_CONNECTION.items() if k != "api_type"}
# Open WebUI's two sets of default request parameters, as the seeder leaves
# them where they were empty: for chats, and for Open WebUI's own requests.
STORE_DEFAULTS = {key: {"custom_params": {"store": False}} for key in ("models.default_params", "system_model.params")}


def test_without_the_address_the_seeder_does_nothing(monkeypatch):
    db = Database()
    module, _ = _seeder(monkeypatch, db, BEDROCK_GATEWAY_OPENAI_URL=None)
    module.main()
    assert db.connections == 0 and db.functions == {} and db.config == {}


def test_the_seeder_adds_one_function_and_one_connection_and_changes_nothing_that_was_there(monkeypatch):
    db = _base_seeded(monkeypatch)
    functions_before = copy.deepcopy(db.functions)
    config_before = copy.deepcopy(db.config)

    module, _ = _seeder(monkeypatch, db)
    module.main()

    # The function: its own row, global and active like the Claude pipe's, no valve set.
    assert set(db.functions) == {"gateway_anthropic", "bedrock_gateway_anthropic"}
    assert db.functions["gateway_anthropic"] == functions_before["gateway_anthropic"]
    row = db.functions["bedrock_gateway_anthropic"]
    assert (row["type"], row["is_active"], row["is_global"]) == ("pipe", True, True)
    assert (row["user_id"], row["name"], row["valves"]) == ("admin-1", "Bedrock Gateway (Anthropic Messages)", {})
    claude_pipe = (ROOT / "pipe" / "gateway_anthropic_pipe.py").read_text()
    own_part = (ROOT / "pipe" / "bedrock_gateway_anthropic_pipe.py").read_text()
    assert row["content"] == module.FRONT_MATTER + "\n" + claude_pipe.rstrip("\n") + "\n\n\n" + own_part

    # The connection: after the two that were there, which are as they were.
    assert _connections(db)[:2] == list(zip(config_before["openai.api_base_urls"], config_before["openai.api_configs"].values()))
    assert db.config["openai.api_configs"]["0"] == config_before["openai.api_configs"]["0"]
    assert db.config["openai.api_configs"]["1"] == config_before["openai.api_configs"]["1"]
    assert _connections(db)[2:] == [(OPENAI_URL, OWN_CONNECTION)]
    # No key: the person's token is the credential. One key for each address.
    assert db.config["openai.api_keys"] == ["", "", ""]
    assert db.config["openai.enable"] is True
    # And `store: false` in the two sets of defaults; no other key of the configuration.
    assert {key: db.config[key] for key in set(db.config) - set(config_before)} == STORE_DEFAULTS


def test_after_the_base_seeder_s_store_default_the_seeder_writes_none_and_a_chat_on_gwr_says_store_false(monkeypatch, caplog):
    """A start as it goes in a deployment: pipe/seed.py first, with its
    `store: false`, then this seeder, which finds it named and adds its
    connection alone. A chat on `gwr`, the sample's own Responses connection,
    says `store: false` with or without this seeder."""
    db = _base_seeded(monkeypatch, store_default=True)
    gateway = OpenAIGateway()
    assert _open_webui_chat(db, gateway, "gwr.example-model-a", address=f"{SAMPLE_GATEWAY}/v1") == ("reply", "hi")
    assert _open_webui_chat(db, gateway, "gwr.example-model-a", address=f"{SAMPLE_GATEWAY}/v1", own_request=True) == ("reply", "hi")
    assert [(path, body["store"]) for path, _, body in gateway.requests] == [("/responses", False)] * 2 and gateway.kept == []
    # The same connection where the defaults do not say it: the request names no `store`, and it is kept.
    without = copy.deepcopy(db)
    for key in STORE_DEFAULTS:
        del without.config[key]
    assert _open_webui_chat(without, gateway, "gwr.example-model-a", address=f"{SAMPLE_GATEWAY}/v1") == ("reply", "hi")
    assert "store" not in gateway.requests[-1][2] and len(gateway.kept) == 1

    config_before = copy.deepcopy(db.config)
    writes = len(db.config_writes)
    module, _ = _seeder(monkeypatch, db)
    caplog.clear()  # the base seeder's own lines
    with caplog.at_level(logging.INFO):
        module.main()
    assert {key: db.config[key] for key in STORE_DEFAULTS} == {key: config_before[key] for key in STORE_DEFAULTS}
    assert not {key for _, key in db.config_writes[writes:]} & set(STORE_DEFAULTS)
    assert "store: the default request parameters name it already" in caplog.text
    assert _connections(db)[2:] == [(OPENAI_URL, OWN_CONNECTION)]


def test_a_second_run_refreshes_the_function_s_content_and_leaves_what_an_administrator_set(monkeypatch):
    db = _base_seeded(monkeypatch)
    module, clock = _seeder(monkeypatch, db)
    module.main()
    # What an administrator did since: the function renamed and switched off,
    # the connection switched off and limited to two names.
    db.functions["bedrock_gateway_anthropic"].update(name="Renamed", is_active=False, valves={"EMIT_USAGE": False}, content="# old")
    db.config["openai.api_configs"]["2"].update(enable=False, model_ids=["example-model-a", "example-model-b"], tags=[])
    functions = copy.deepcopy(db.functions)
    config = copy.deepcopy(db.config)

    clock["now"] += 500
    module.main()
    assert db.config == config
    expected = {**functions["bedrock_gateway_anthropic"], "content": module.function_content(), "updated_at": 1500}
    assert db.functions == {**functions, "bedrock_gateway_anthropic": expected}


def test_another_gateway_named_the_connection_s_address_is_rewritten_in_place(monkeypatch):
    db = _base_seeded(monkeypatch)
    module, _ = _seeder(monkeypatch, db, BEDROCK_GATEWAY_OPENAI_URL=OTHER_OPENAI_URL)
    module.main()
    db.config["openai.api_configs"]["2"].update(enable=False, model_ids=["example-model-a"])
    # An administrator's own connection, added after it.
    db.config["openai.api_base_urls"].append("https://llm.example.com/v1")
    db.config["openai.api_keys"].append("their-key")
    db.config["openai.api_configs"]["3"] = {"enable": True, "prefix_id": "own"}
    before = copy.deepcopy(db.config)

    module, _ = _seeder(monkeypatch, db)
    module.main()
    assert db.config["openai.api_base_urls"] == [*before["openai.api_base_urls"][:2], OPENAI_URL, "https://llm.example.com/v1"]
    assert {k: v for k, v in db.config.items() if k != "openai.api_base_urls"} == {
        k: v for k, v in before.items() if k != "openai.api_base_urls"
    }


def _with_earlier_connection(monkeypatch, url=OPENAI_URL):
    """A deployment that has the `bgw` connection from before this lane."""
    db = _base_seeded(monkeypatch)
    db.config["openai.api_base_urls"].append(url)
    db.config["openai.api_keys"].append("")
    db.config["openai.api_configs"]["2"] = copy.deepcopy(EARLIER_CONNECTION)
    return db


def test_a_connection_from_before_the_responses_lane_is_moved_to_it_at_the_next_start_and_keeps_its_other_settings(monkeypatch, caplog):
    db = _with_earlier_connection(monkeypatch)
    # What an administrator set on it, and their own connection after it.
    theirs = dict(enable=False, model_ids=["example-model-a"], tags=[{"name": "Theirs"}], headers={"x-example": "1"})
    db.config["openai.api_configs"]["2"].update(theirs)
    db.config["openai.api_base_urls"].append("https://llm.example.com/v1")
    db.config["openai.api_keys"].append("their-key")
    db.config["openai.api_configs"]["3"] = {"enable": True, "prefix_id": "own"}
    before = copy.deepcopy(db.config)

    module, _ = _seeder(monkeypatch, db)
    with caplog.at_level(logging.INFO):
        module.main()
    assert db.config["openai.api_configs"]["2"] == {**EARLIER_CONNECTION, **theirs, "api_type": "responses"}
    # Nothing else: not the other connections, not an address, not a key.
    after = copy.deepcopy(db.config)
    del after["openai.api_configs"]["2"]["api_type"]
    assert {key: after.pop(key) for key in STORE_DEFAULTS} == STORE_DEFAULTS
    assert after == before
    assert "connection moved to the Responses API (its other settings are as they were)" in caplog.text

    # The start after that one writes nothing.
    writes = len(db.config_writes)
    moved = copy.deepcopy(db.config)
    module.main()
    assert db.config == moved and len(db.config_writes) == writes


@pytest.mark.parametrize("set_since", ["", "chat_completions", None, "Responses"])
def test_an_api_type_set_since_that_is_not_responses_is_rewritten_at_each_start(monkeypatch, set_since):
    """Open WebUI's own form removes the key for Chat Completions and keeps
    no key it does not know, so nothing an administrator can set there says
    "leave this one". Chat Completions for this gateway is a connection of
    their own under another prefix (the test above the next one)."""
    db = _base_seeded(monkeypatch)
    module, _ = _seeder(monkeypatch, db)
    module.main()
    db.config["openai.api_configs"]["2"].update(api_type=set_since, enable=False)
    module.main()
    assert db.config["openai.api_configs"]["2"] == {**OWN_CONNECTION, "enable": False}


def test_a_connection_from_before_the_lane_under_another_gateway_s_address_is_moved_to_both(monkeypatch, caplog):
    db = _with_earlier_connection(monkeypatch, url=OTHER_OPENAI_URL)
    before = copy.deepcopy(db.config)
    module, _ = _seeder(monkeypatch, db)
    with caplog.at_level(logging.INFO):
        module.main()
    assert _connections(db)[2] == (OPENAI_URL, OWN_CONNECTION)
    # The settings before the address, as for a new connection.
    assert [key for _, key in db.config_writes if key.startswith("openai.")][-2:] == ["openai.api_configs", "openai.api_base_urls"]
    assert _connections(db)[:2] == list(zip(before["openai.api_base_urls"], before["openai.api_configs"].values()))[:2]
    assert db.config["openai.api_keys"] == before["openai.api_keys"]
    assert "connection moved to the Responses API and to the gateway this deployment names now" in caplog.text


@pytest.mark.parametrize("written", [0, 1, 2, 3])
def test_a_move_stopped_between_two_of_its_writes_has_written_none(monkeypatch, written):
    db = _with_earlier_connection(monkeypatch, url=OTHER_OPENAI_URL)
    before = copy.deepcopy(db.config)
    module, _ = _seeder(monkeypatch, db)
    state = _stop_config_writes(monkeypatch, module, db, after=written, once=True)
    module.main()
    assert state["stopped"] == [before]
    assert _connections(db)[2] == (OPENAI_URL, OWN_CONNECTION) and db.locks == {}
    assert {key: db.config[key] for key in STORE_DEFAULTS} == STORE_DEFAULTS


@pytest.mark.parametrize(
    "url",
    [
        "https://llm.example.com/v1",
        # a Bedrock Gateway's shape is the whole address, not a part of one
        f"https://llm.example.com/?to={OTHER_OPENAI_URL}",
        f"{OTHER_OPENAI_URL}/extra",
        OTHER_OPENAI_URL.replace("https://", "http://"),
        OTHER_OPENAI_URL.replace(".amazonaws.com", ".amazonaws.com.example.com"),
        OTHER_OPENAI_URL.replace("/openai/v1", "/anthropic"),
    ],
)
def test_a_connection_with_the_prefix_that_is_not_a_bedrock_gateway_s_is_not_touched_and_no_second_one_is_added(monkeypatch, url, caplog):
    db = _base_seeded(monkeypatch)
    db.config["openai.api_base_urls"].append(url)
    db.config["openai.api_keys"].append("their-key")
    db.config["openai.api_configs"]["2"] = {"enable": True, "prefix_id": "bgw", "auth_type": "bearer"}
    before = copy.deepcopy(db.config)

    module, _ = _seeder(monkeypatch, db)
    with caplog.at_level(logging.INFO):
        module.main()
    assert db.config == before
    assert 'a connection with the prefix "bgw" exists and its address is not a Bedrock Gateway\'s' in caplog.text
    # The function is seeded all the same.
    assert "bedrock_gateway_anthropic" in db.functions


def test_a_bedrock_gateway_connection_under_another_prefix_is_not_the_seeder_s(monkeypatch):
    db = _base_seeded(monkeypatch)
    db.config["openai.api_base_urls"].append(OTHER_OPENAI_URL)
    db.config["openai.api_keys"].append("")
    db.config["openai.api_configs"]["2"] = {"enable": True, "prefix_id": "mine", "auth_type": "system_oauth"}
    before = copy.deepcopy(db.config)

    module, _ = _seeder(monkeypatch, db)
    module.main()
    assert _connections(db)[:3] == list(zip(before["openai.api_base_urls"], before["openai.api_configs"].values()))
    assert _connections(db)[3:] == [(OPENAI_URL, OWN_CONNECTION)]
    # Theirs stays on the lane they gave it (no `api_type`: Chat Completions), start after start.
    module.main()
    assert db.config["openai.api_configs"]["2"] == before["openai.api_configs"]["2"]


@pytest.mark.parametrize("address", ["https://llm.example.com/v1", f"{BASE}/anthropic", f"http://bedrock-runtime.us-east-1.amazonaws.com/gateway/{GATEWAY_ID}/openai/v1"])
def test_an_address_that_is_not_a_bedrock_gateway_s_seeds_no_connection(monkeypatch, address):
    db = _base_seeded(monkeypatch)
    before = copy.deepcopy(db.config)
    module, _ = _seeder(monkeypatch, db, BEDROCK_GATEWAY_OPENAI_URL=address)
    module.main()
    assert db.config == before


def test_the_seeder_waits_for_the_base_seeder_s_connections_before_it_writes_its_own(monkeypatch):
    """On a new database both seeders start together. The lock keeps both
    their connections whoever is first; this one goes second, so that the
    list reads `gw`, `gwr`, `bgw`."""
    db = Database()
    module, _ = _seeder(monkeypatch, db)
    # One `time` for both modules: the clock is the one put there last.
    base, clock = _seeder(monkeypatch, db, name="seed", BEDROCK_GATEWAY_OPENAI_URL=None)
    real_sleep = module.time.sleep
    state = {"polls": 0}

    def sleep(seconds):
        # The base seeder gets to the database after this one's third look.
        state["polls"] += 1
        if state["polls"] == 3:
            assert "openai.api_base_urls" not in db.config, "nothing written while the base seeder's are absent"
            base.main()
        real_sleep(seconds)

    monkeypatch.setattr(module.time, "sleep", sleep)
    module.main()
    assert [c["prefix_id"] for _, c in _connections(db)] == ["gw", "gwr", "bgw"]
    assert clock["slept"][:3] == [2, 2, 2]
    assert db.config["openai.api_keys"] == ["", "", ""]


@pytest.mark.parametrize("written", [1, 2, 3, 4, 5])
def test_a_base_seeder_stopped_between_two_of_its_writes_has_written_none_and_is_still_waited_for(monkeypatch, written, caplog):
    """pipe/seed.py writes the switch, the addresses, the keys, the
    settings and the two sets of defaults in one transaction: stopped
    before its end, none of them is there, and this seeder goes on waiting
    for `gw` and `gwr`."""
    db = Database()
    base, _ = _seeder(monkeypatch, db, name="seed", BEDROCK_GATEWAY_OPENAI_URL=None, SEED_TIMEOUT="30")
    state = _stop_config_writes(monkeypatch, base, db, after=written)
    base.main()
    assert state["writes"] >= written and db.config == {} and db.locks == {}

    module, _ = _seeder(monkeypatch, db, SEED_TIMEOUT="30")
    with caplog.at_level(logging.INFO):
        module.main()
    assert db.config == {} and db.locks == {}
    assert "connection_done=False" in caplog.text


def test_one_of_the_base_seeder_s_two_connections_is_not_enough(monkeypatch):
    db = _base_seeded(monkeypatch)
    # `gwr` not there (yet): the lists are not the base seeder's last word.
    db.config["openai.api_base_urls"].pop()
    db.config["openai.api_keys"].pop()
    del db.config["openai.api_configs"]["1"]
    before = copy.deepcopy(db.config)
    module, _ = _seeder(monkeypatch, db, SEED_TIMEOUT="30")
    module.main()
    assert db.config == before


@pytest.mark.parametrize("written", [0, 1, 2, 3, 4, 5])
def test_a_run_stopped_between_two_of_its_own_writes_has_written_none_and_the_next_look_writes_them_all(monkeypatch, written):
    db = _base_seeded(monkeypatch)
    before = copy.deepcopy(db.config)
    module, _ = _seeder(monkeypatch, db)
    state = _stop_config_writes(monkeypatch, module, db, after=written, once=True)
    module.main()

    # What was in the database when it stopped: what was there before the run.
    assert state["stopped"] == [before]
    # And after the same run's next look: one connection, whole, a key for each address.
    assert _connections(db)[:2] == list(zip(before["openai.api_base_urls"], before["openai.api_configs"].values()))
    assert _connections(db)[2:] == [(OPENAI_URL, OWN_CONNECTION)]
    assert sorted(db.config["openai.api_configs"]) == ["0", "1", "2"]
    assert db.config["openai.api_keys"] == ["", "", ""]
    assert db.config["openai.enable"] is True
    assert {key: db.config[key] for key in STORE_DEFAULTS} == STORE_DEFAULTS
    assert db.locks == {}


def test_an_address_with_no_key_of_its_own_is_given_its_empty_key(monkeypatch):
    """The lists as a run of this file from before its writes were one
    transaction could leave them: the connection whole, its key not written."""
    db = _base_seeded(monkeypatch)
    module, _ = _seeder(monkeypatch, db)
    module.main()
    db.config["openai.api_keys"].pop()
    before = copy.deepcopy(db.config)
    module.main()
    assert db.config == {**before, "openai.api_keys": ["", "", ""]}


def test_both_seeders_take_one_lock_and_write_the_lists_under_it(monkeypatch):
    db = Database()
    base, _ = _seeder(monkeypatch, db, name="seed", BEDROCK_GATEWAY_OPENAI_URL=None)
    base.main()
    assert db.lock_keys == {base.CONNECTIONS_LOCK} and db.locks == {}
    module, _ = _seeder(monkeypatch, db)
    module.main()
    assert module.CONNECTIONS_LOCK == base.CONNECTIONS_LOCK == int.from_bytes(b"owuiconn", "big")
    assert db.lock_keys == {base.CONNECTIONS_LOCK} and db.locks == {}
    # (The double refuses a write to the lists by a connection without the lock.)
    assert db.refused == []


def test_a_gateway_seeder_s_statement_that_fails_inside_the_transaction_is_followed_by_a_rollback_and_the_next_look_writes_all(monkeypatch):
    """The connection is still there: the seeder itself ends the
    transaction, and with it the lock, before anything else.

    test_seeders.py holds this for the base seeder, at each of its four
    writes. What this one adds is the gateway seeder, which has a
    transaction of its own, on a database the base seeder has filled: the
    base seeder's two connections are as they were when the statement
    fails, and are still there beside `bgw` afterwards."""
    db = _base_seeded(monkeypatch)
    before = copy.deepcopy(db.config)
    module, _ = _seeder(monkeypatch, db)
    state = _stop_config_writes(monkeypatch, module, db, after=2, once=True, lose=False)
    module.main()
    assert state["stopped"] == [before]
    # The first statement after the one that failed, sent while the lock was still held.
    assert state["then"][0] == ("ROLLBACK", True)
    assert state["then"][1][1] is False
    assert [conf["prefix_id"] for _, conf in _connections(db)] == ["gw", "gwr", "bgw"]
    assert db.refused == [] and db.locks == {}


def test_a_connection_is_closed_when_a_look_fails(monkeypatch):
    db = Database()
    base, _ = _seeder(monkeypatch, db, name="seed", BEDROCK_GATEWAY_OPENAI_URL=None)
    opened = []
    real_connect = db.connect

    def connect():
        opened.append(real_connect())
        return opened[-1]

    monkeypatch.setattr(db, "connect", connect)
    state = _stop_config_writes(monkeypatch, base, db, after=1, once=True, lose=False)
    base.main()
    assert state["stopped"] and len(opened) == 2 and all(conn.closed for conn in opened)


# Seeders that start at the same moment on a new database, as the tasks of a
# first deployment do: each list is the seeders, in the order their threads
# are named A, B, …
TOGETHER = {
    "two tasks of the base sample": ["seed", "seed"],
    "one task with a Bedrock Gateway": ["seed", "bedrock_gateway_seed"],
    "a task's gateway seeder and another task's base seeder": ["seed", "bedrock_gateway_seed", "seed"],
    "two tasks with a Bedrock Gateway": ["seed", "bedrock_gateway_seed", "seed", "bedrock_gateway_seed"],
}


def _orders(names, count=120):
    """Orders of turns, the same at every run: a seeder gets one to six
    statements, then another does."""
    rng = random.Random(239)
    for _ in range(count):
        order = []
        while len(order) < 150:
            order += [rng.choice(names)] * rng.randint(1, 6)
        yield order


def _run_together(monkeypatch, seeders, order):
    db = Database()
    db.admins = ["admin-1"]
    names = "ABCD"[: len(seeders)]
    modules = [_seeder(monkeypatch, db, name=name, BEDROCK_GATEWAY_OPENAI_URL=None if name == "seed" else OPENAI_URL)[0] for name in seeders]
    schedule = Schedule(db, order)
    schedule.run({name: module.main for name, module in zip(names, modules)})
    return db, schedule


@pytest.mark.parametrize("case", TOGETHER)
def test_seeders_that_start_together_with_their_reads_and_writes_interleaved_lose_no_connection_and_double_none(monkeypatch, case):
    seeders = TOGETHER[case]
    expected = [(f"{SAMPLE_GATEWAY}/v1", "gw"), (f"{SAMPLE_GATEWAY}/v1", "gwr")]
    if "bedrock_gateway_seed" in seeders:
        expected.append((OPENAI_URL, "bgw"))
    waited = 0
    for number, order in enumerate(_orders("ABCD"[: len(seeders)])):
        db, schedule = _run_together(monkeypatch, seeders, list(order))
        where = f"order {number}: {''.join(order[:60])}"
        assert schedule.errors == [] and db.refused == [], where
        # Each connection once, each address with its own settings and its own key.
        assert [(url, conf and conf.get("prefix_id")) for url, conf in _connections(db)] == expected, where
        assert sorted(db.config["openai.api_configs"]) == [str(i) for i in range(len(expected))], where
        assert all(conf["auth_type"] == "system_oauth" for _, conf in _connections(db)), where
        assert db.config["openai.api_keys"] == [""] * len(expected), where
        assert db.config["openai.enable"] is True and db.locks == {}, where
        # `store: false` in each set of defaults, written once, whichever seeder held the lock first.
        assert {key: db.config[key] for key in STORE_DEFAULTS} == STORE_DEFAULTS, where
        assert sorted(key for _, key in db.config_writes if key in STORE_DEFAULTS) == sorted(STORE_DEFAULTS), where
        assert set(db.functions) == {"gateway_anthropic" if name == "seed" else "bedrock_gateway_anthropic" for name in seeders}, where
        waited += schedule.waited_for_the_lock
    # The orders are not all one seeder after another: in some, a seeder asked for the lock while another held it.
    assert waited > 0


def test_two_gateway_seeders_with_their_reads_interleaved_add_one_bgw_connection(monkeypatch):
    """Each of two tasks has its own gateway seeder; the second to hold the
    lock reads the first one's connection and adds none."""
    for number, order in enumerate(_orders("AB", count=60)):
        db = _base_seeded(monkeypatch)
        modules = [_seeder(monkeypatch, db)[0] for _ in "AB"]
        schedule = Schedule(db, list(order))
        schedule.run({name: module.main for name, module in zip("AB", modules)})
        where = f"order {number}: {''.join(order[:60])}"
        assert schedule.errors == [] and db.refused == [], where
        assert [conf["prefix_id"] for _, conf in _connections(db)] == ["gw", "gwr", "bgw"], where
        assert db.config["openai.api_keys"] == ["", "", ""] and sorted(db.config["openai.api_configs"]) == ["0", "1", "2"], where
        assert len({name for name, _ in db.config_writes if name in "AB"}) == 1, where


def test_keys_fewer_than_addresses_are_filled_so_that_the_new_connection_s_key_is_its_own(monkeypatch):
    db = _base_seeded(monkeypatch)
    db.config["openai.api_base_urls"].append("https://llm.example.com/v1")
    db.config["openai.api_configs"]["2"] = {"enable": True, "prefix_id": "own"}
    db.config["openai.api_keys"] = ["their-key"]
    module, _ = _seeder(monkeypatch, db)
    module.main()
    assert db.config["openai.api_base_urls"][3] == OPENAI_URL
    assert db.config["openai.api_keys"] == ["their-key", "", "", ""]


def test_a_new_database_with_no_base_connections_to_wait_for_gets_the_switch_too(monkeypatch):
    db = Database()
    module, _ = _seeder(monkeypatch, db, GATEWAY_INFERENCE_URL=None)
    module.main()
    assert db.config == {
        "openai.enable": True,
        "openai.api_base_urls": [OPENAI_URL],
        "openai.api_keys": [""],
        "openai.api_configs": {"0": OWN_CONNECTION},
        **STORE_DEFAULTS,
    }


@pytest.mark.parametrize("end", ["\n", "/\n", " x"])
def test_an_address_is_a_bedrock_gateway_s_to_its_last_character(monkeypatch, end):
    db = _base_seeded(monkeypatch)
    db.config["openai.api_base_urls"].append(OTHER_OPENAI_URL + end)
    db.config["openai.api_keys"].append("their-key")
    db.config["openai.api_configs"]["2"] = {"enable": True, "prefix_id": "bgw"}
    before = copy.deepcopy(db.config)
    module, _ = _seeder(monkeypatch, db)
    module.main()
    assert db.config == before


def test_where_the_base_seeder_s_connections_never_come_the_seeder_gives_up_and_says_so(monkeypatch, caplog):
    db = Database()
    module, clock = _seeder(monkeypatch, db, SEED_TIMEOUT="30")
    with caplog.at_level(logging.INFO):
        module.main()
    assert "bedrock_gateway_anthropic" in db.functions and db.config == {}
    assert "gave up after 30s (function_done=True, connection_done=False)" in caplog.text
    assert 'waits for the base seeder\'s connections "gw" and "gwr"' in caplog.text


def test_the_seeder_waits_for_the_tables(monkeypatch):
    db = Database(tables=())
    db.fail_connects = 2
    module, clock = _seeder(monkeypatch, db, GATEWAY_INFERENCE_URL=None)
    real_sleep = module.time.sleep

    def sleep(seconds):
        if len(clock["slept"]) == 3:
            db.tables.update({"function", "config", "user"})
        real_sleep(seconds)

    monkeypatch.setattr(module.time, "sleep", sleep)
    module.main()
    assert set(db.functions) == {"bedrock_gateway_anthropic"} and _connections(db) == [(OPENAI_URL, OWN_CONNECTION)]


# ── a chat over the connection, against a stub of the gateway ───────────────

TOOL = {"type": "function", "function": {"name": "get_time", "description": "The time.", "parameters": {"type": "object", "properties": {}}}}
TOOLS_REFUSED = "Function tools with reasoning_effort are not supported for {model} in /v1/chat/completions. To use function tools, use /v1/responses"


class OpenAIGateway:
    """A gateway's OpenAI address: one model list for both lanes, and models
    that refuse function tools on Chat Completions with a 400 that names
    Responses. Which models do is the gateway's to say; the sample has no
    list of them."""

    def __init__(self):
        self.models = {
            "example-model-a": None,
            "example-reasoning-b": TOOLS_REFUSED,
            "example-reasoning-c": TOOLS_REFUSED + " or set reasoning_effort to 'none'",
        }
        self.requests = []  # (path, headers, body)
        # The Responses requests the gateway's account now holds for 30 days:
        # each one that did not say `store: false` (`store` is true by default).
        self.kept = []

    def get(self, path):
        assert path == "/models"
        return 200, {"object": "list", "data": [{"id": name, "object": "model"} for name in self.models]}

    def post(self, path, headers, body):
        self.requests.append((path, headers, copy.deepcopy(body)))
        model = body.get("model")
        if model not in self.models:
            return 404, {"error": {"message": f"The model {model} does not exist.", "type": "invalid_request_error"}}
        if path == "/chat/completions":
            assert "messages" in body and "input" not in body
            if body.get("tools") and self.models[model]:
                return 400, {"error": {"message": self.models[model].format(model=model), "type": "invalid_request_error", "param": None, "code": None}}
            message = {"role": "assistant", "content": "hi"}
            if body.get("tools"):
                call = {"name": body["tools"][0]["function"]["name"], "arguments": "{}"}
                message = {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function", "function": call}]}
            return 200, {"object": "chat.completion", "model": model, "choices": [{"index": 0, "message": message}]}
        assert path == "/responses"
        # The Responses API's own form: `input`, and a tool's name beside its type.
        if "messages" in body or not isinstance(body.get("input"), list) or any("function" in tool for tool in body.get("tools") or []):
            return 400, {"error": {"message": "not a Responses request", "type": "invalid_request_error"}}
        if body.get("store", True) is not False:
            self.kept.append(copy.deepcopy(body))
        output = [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hi"}]}]
        if body.get("tools"):
            output = [{"type": "function_call", "call_id": "call_1", "name": body["tools"][0]["name"], "arguments": "{}"}]
        return 200, {"object": "response", "model": model, "status": "completed", "output": output}


def _open_webui_chat(db, gateway, model, tools=None, token="token-of-a", own_request=False, address=OPENAI_URL):
    """A chat on a model of a native connection, as open_webui/routers/openai.py
    sends it at v0.14.0 (generate_chat_completion): the connection is the one
    whose prefix the model's name carries; its `api_type` "responses" sends
    the chat, converted, to <address>/responses, and anything else sends it
    to <address>/chat/completions. `system_oauth` is the person's token as
    the bearer. Returns what the person gets: ("reply", text or tool calls)
    or ("error", the text Open WebUI shows, which is the answer's
    `error.message` as get_response_error_detail of utils/misc.py reads it).

    The default request parameters go into the body as
    apply_params_to_form_data of utils/payload.py puts them: each key, and
    each key of `custom_params` over it, where the request has no such key
    and the value is not None. A chat takes `models.default_params`
    (main.py); a request Open WebUI makes itself (`own_request`: a title,
    tags, follow-ups) takes `system_model.params` (routers/system_model.py)."""
    prefix, _, name = model.partition(".")
    [(idx, conf)] = [(idx, conf) for idx, conf in db.config["openai.api_configs"].items() if conf.get("prefix_id") == prefix]
    url = db.config["openai.api_base_urls"][int(idx)]
    assert url == address and conf["enable"] and conf["auth_type"] == "system_oauth" and db.config["openai.api_keys"][int(idx)] == ""
    payload = {"model": name, "messages": [{"role": "user", "content": "What time is it?"}], "stream": False}
    if tools:
        # Open WebUI's default for a chat with tools: the tools go to the model as function tools.
        payload["tools"] = copy.deepcopy(tools)
    params = copy.deepcopy(db.config.get("system_model.params" if own_request else "models.default_params") or {})
    custom = params.pop("custom_params", None) or {}
    for key, value in {**params, **custom}.items():
        if value is not None and key not in payload:
            payload[key] = value
    is_responses = conf.get("api_type") == "responses"
    if is_responses:
        # convert_to_responses_payload, for a first message and function tools.
        messages = payload.pop("messages")
        payload["input"] = [{"type": "message", "role": m["role"], "content": [{"type": "input_text", "text": m["content"]}]} for m in messages]
        if "tools" in payload:
            payload["tools"] = [{"type": t["type"], **t["function"], "strict": t["function"].get("strict", False)} for t in payload["tools"]]
    path = "/responses" if is_responses else "/chat/completions"
    status, answer = gateway.post(path, {"Authorization": f"Bearer {token}"}, payload)
    if status >= 400:
        detail = answer
        while isinstance(detail, dict):
            detail = next((detail[key] for key in ("error", "message", "detail") if key in detail), str(detail))
        return "error", detail
    if is_responses:
        # convert_responses_result
        calls = [{"id": o["call_id"], "function": {"name": o["name"], "arguments": o["arguments"]}} for o in answer["output"] if o["type"] == "function_call"]
        text = "".join(part["text"] for o in answer["output"] if o["type"] == "message" for part in o["content"])
        return "reply", calls or text
    message = answer["choices"][0]["message"]
    return "reply", [{"id": c["id"], "function": c["function"]} for c in message.get("tool_calls") or []] or message["content"]


CALLED = [{"id": "call_1", "function": {"name": "get_time", "arguments": "{}"}}]


@pytest.mark.parametrize("earlier", [False, True])
def test_every_model_the_gateway_lists_answers_a_chat_with_and_without_function_tools_over_the_seeded_connection(monkeypatch, earlier):
    """A new deployment, and one that had the connection from before."""
    db = _with_earlier_connection(monkeypatch) if earlier else _base_seeded(monkeypatch)
    module, _ = _seeder(monkeypatch, db)
    module.main()
    gateway = OpenAIGateway()
    _, listed = gateway.get("/models")
    for model in [m["id"] for m in listed["data"]]:
        assert _open_webui_chat(db, gateway, f"bgw.{model}") == ("reply", "hi")
        assert _open_webui_chat(db, gateway, f"bgw.{model}", tools=[TOOL]) == ("reply", CALLED)
    # One lane, the person's own token, the name as the gateway listed it.
    assert {path for path, _, _ in gateway.requests} == {"/responses"}
    assert {headers["Authorization"] for _, headers, _ in gateway.requests} == {"Bearer token-of-a"}
    assert {body["model"] for _, _, body in gateway.requests} == set(gateway.models)
    # Each of them said `store: false`: the gateway's account keeps none.
    assert [body["store"] for _, _, body in gateway.requests] == [False] * len(gateway.requests) and gateway.kept == []
    # Each model once in the picker: one connection to the gateway, not one for each lane.
    assert [url for url, _ in _connections(db)].count(OPENAI_URL) == 1


def test_the_connection_from_before_the_lane_is_the_one_that_gave_no_reply(monkeypatch):
    """What the move is for, on the same stub: on Chat Completions a model
    that refuses function tools there answers Open WebUI's chat with its
    400, and the person reads that instead of a reply."""
    db = _with_earlier_connection(monkeypatch)
    gateway = OpenAIGateway()
    assert _open_webui_chat(db, gateway, "bgw.example-model-a", tools=[TOOL]) == ("reply", CALLED)
    assert _open_webui_chat(db, gateway, "bgw.example-reasoning-b") == ("reply", "hi")
    assert _open_webui_chat(db, gateway, "bgw.example-reasoning-b", tools=[TOOL]) == (
        "error",
        "Function tools with reasoning_effort are not supported for example-reasoning-b in /v1/chat/completions. "
        "To use function tools, use /v1/responses",
    )
    kind, shown = _open_webui_chat(db, gateway, "bgw.example-reasoning-c", tools=[TOOL])
    assert kind == "error" and shown.endswith("To use function tools, use /v1/responses or set reasoning_effort to 'none'")
    assert {path for path, _, _ in gateway.requests} == {"/chat/completions"}

    # The seeder's next start, and the same chats.
    module, _ = _seeder(monkeypatch, db)
    module.main()
    for model in ("example-reasoning-b", "example-reasoning-c"):
        assert _open_webui_chat(db, gateway, f"bgw.{model}", tools=[TOOL]) == ("reply", CALLED)
    # The same start that moved the chats to the lane that keeps them said not to keep them.
    assert gateway.kept == []


def test_a_chat_and_open_webui_s_own_request_over_the_seeded_connection_say_store_false_and_none_is_kept(monkeypatch):
    """The Responses lane keeps a request and its answer unless the request
    says `store: false`. The stub keeps as the public page says the service
    does, which is the rule the sample plans by; the one real gateway
    measured kept less (docs/AWS_DEPLOYMENT_GUIDE.md, "Measured against
    one gateway")."""
    db = _base_seeded(monkeypatch)
    gateway = OpenAIGateway()

    # What the seeder's defaults are for: the same connection without them.
    module, _ = _seeder(monkeypatch, db)
    module.main()
    without = copy.deepcopy(db)
    for key in STORE_DEFAULTS:
        del without.config[key]
    assert _open_webui_chat(without, gateway, "bgw.example-model-a") == ("reply", "hi")
    assert [body["input"][0]["content"][0]["text"] for body in gateway.kept] == ["What time is it?"]

    gateway.kept.clear()
    assert _open_webui_chat(db, gateway, "bgw.example-model-a", tools=[TOOL]) == ("reply", CALLED)
    assert _open_webui_chat(db, gateway, "bgw.example-reasoning-b", own_request=True) == ("reply", "hi")
    assert [(path, body["store"]) for path, _, body in gateway.requests[1:]] == [("/responses", False)] * 2
    assert gateway.kept == []


def test_the_store_default_is_added_to_the_defaults_an_administrator_has_and_every_other_default_is_kept(monkeypatch, caplog):
    db = _base_seeded(monkeypatch)
    db.config["models.default_params"] = {"temperature": 0.2, "function_calling": "native", "custom_params": {"reasoning_effort": "low"}}
    db.config["system_model.params"] = {"max_tokens": 200}
    module, _ = _seeder(monkeypatch, db)
    with caplog.at_level(logging.INFO):
        module.main()
    assert db.config["models.default_params"] == {
        "temperature": 0.2,
        "function_calling": "native",
        "custom_params": {"reasoning_effort": "low", "store": False},
    }
    assert db.config["system_model.params"] == {"max_tokens": 200, "custom_params": {"store": False}}
    assert "store: false set as a default request parameter (models.default_params, system_model.params)" in caplog.text

    # Taken out since (the form saved without it): the next start puts it back, there alone.
    del db.config["models.default_params"]["custom_params"]["store"]
    writes = len(db.config_writes)
    module.main()
    assert db.config["models.default_params"]["custom_params"] == {"reasoning_effort": "low", "store": False}
    assert [key for _, key in db.config_writes[writes:]] == ["models.default_params"]


@pytest.mark.parametrize(
    "theirs",
    [
        {"custom_params": {"store": True}},
        {"custom_params": {"store": "true"}},
        {"custom_params": {"store": None}},
        {"store": True},
        {"custom_params": "store=true"},
        ["store"],
        "store",
        [],
        "",
        0,
        False,
    ],
)
def test_a_store_an_administrator_named_and_defaults_that_are_no_set_are_left_as_they_are(monkeypatch, theirs, caplog):
    """`true` is how an administrator keeps the stored responses: the seeder
    adds `store` only where nothing names it. Defaults in a form the seeder
    does not know are not rewritten into one it does."""
    db = _base_seeded(monkeypatch)
    for key in STORE_DEFAULTS:
        db.config[key] = copy.deepcopy(theirs)
    module, _ = _seeder(monkeypatch, db)
    caplog.clear()  # the base seeder's own lines
    with caplog.at_level(logging.INFO):
        module.main()
    assert {key: db.config[key] for key in STORE_DEFAULTS} == {key: theirs for key in STORE_DEFAULTS}
    assert _connections(db)[2:] == [(OPENAI_URL, OWN_CONNECTION)]
    assert "store: the default request parameters name it already" in caplog.text
    assert "store: false set" not in caplog.text
    if theirs in ({"custom_params": {"store": True}}, {"store": True}):
        gateway = OpenAIGateway()
        assert _open_webui_chat(db, gateway, "bgw.example-model-a") == ("reply", "hi")
        assert len(gateway.kept) == 1


def test_one_set_of_defaults_that_names_store_does_not_keep_it_from_the_other(monkeypatch):
    db = _base_seeded(monkeypatch)
    db.config["system_model.params"] = {"custom_params": {"store": True}}
    module, _ = _seeder(monkeypatch, db)
    module.main()
    assert db.config["models.default_params"] == {"custom_params": {"store": False}}
    assert db.config["system_model.params"] == {"custom_params": {"store": True}}


# ── the function, as the seeder composes it ─────────────────────────────────

TOKENS = {"user-a": "token-of-a", "user-b": "token-of-b"}
LISTS = {
    "token-of-a": [{"id": "example-model-a", "display_name": "Example Model A"}, {"id": "vendor.example-model-b"}],
    "token-of-b": [{"id": "example-model-c", "display_name": "Example Model C"}],
}


class StarletteRequest:
    """starlette.requests.Request, which Open WebUI's image has and the tests do not."""

    def __init__(self, user_id=None):
        self.state = types.SimpleNamespace()
        if user_id:
            self.state.user = types.SimpleNamespace(id=user_id)
        self.cookies = {}


def _client_errors(connection_timeout=True):
    """aiohttp's error classes that a request can end in before any answer,
    each on the classes it has in aiohttp 3.14.5 (the HTTP client is Open
    WebUI's own and not a test requirement). Without `connection_timeout`,
    as an aiohttp from before that class had it."""

    class ClientError(Exception): ...
    class ClientConnectionError(ClientError): ...
    class ClientOSError(ClientConnectionError, OSError): ...
    class ClientConnectorError(ClientOSError): ...
    class ClientConnectorDNSError(ClientConnectorError): ...
    class ClientSSLError(ClientConnectorError): ...
    class ClientConnectorSSLError(ClientSSLError): ...
    class ServerConnectionError(ClientConnectionError): ...
    class ServerDisconnectedError(ServerConnectionError): ...
    class ServerTimeoutError(ServerConnectionError, asyncio.TimeoutError): ...
    class ConnectionTimeoutError(ServerTimeoutError): ...
    class InvalidURL(ClientError, ValueError): ...

    found = {name: value for name, value in locals().items() if isinstance(value, type)}
    if not connection_timeout:
        del found["ConnectionTimeoutError"]
    return types.SimpleNamespace(**found)


CLIENT_ERRORS = _client_errors()


class Gateway:
    """Every request the function makes, and the gateway's answers."""

    def __init__(self):
        self.requests = []  # (method, url, headers, body)
        self.status = 200
        self.events = []
        self.answer = {"content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn", "usage": {"input_tokens": 3, "output_tokens": 2}}
        self.headers = {}  # of the answer to a POST
        self.delay = 0
        self.fail = None  # an exception the gateway's answer raises
        self.timeouts = []
        self.open = 0
        self.lines = None  # the lines of a streamed answer, where they are not `events`
        self.hang = False  # a POST is read and never answered
        self.stall = False  # a streamed answer's lines are sent and no more comes
        self.let_go = 0  # answers to a POST that were closed
        self.no_answer = None  # given the address of a POST, the error that POST ends in
        self.client_errors = CLIENT_ERRORS

    def aiohttp(self):
        gateway = self

        class NotJson(Exception):
            """aiohttp's ContentTypeError as its text is: the status, the reason, the request's address."""

        class Response:
            def __init__(self, status, answer, events=(), headers=None, url=""):
                self.status = status
                self.headers = dict(headers or {})
                self._answer = answer
                self._url = url
                self._lines = [f"data: {json.dumps(e)}\n".encode() for e in events]
                if url and gateway.lines is not None:
                    self._lines = list(gateway.lines)

            async def json(self):
                if isinstance(self._answer, str):
                    raise NotJson(f"200, message='Attempt to decode JSON with unexpected mimetype: text/html', url='{self._url}'")
                return self._answer

            def close(self):
                gateway.let_go += 1

            async def text(self):
                return self._answer if isinstance(self._answer, str) else json.dumps(self._answer)

            @property
            def content(self):
                async def lines():
                    for line in self._lines:
                        yield line
                    if gateway.stall:
                        await asyncio.Event().wait()

                return lines()

        class Session:
            def __init__(self, timeout=None, **kwargs):
                assert not kwargs
                gateway.timeouts.append(timeout)
                gateway.open += 1

            async def get(self, url, headers=None, allow_redirects=True):
                assert allow_redirects is False, "an answer that points to another host is not followed"
                gateway.requests.append(("GET", url, dict(headers or {}), None))
                if gateway.fail:
                    raise gateway.fail
                if gateway.delay:
                    await asyncio.sleep(gateway.delay)
                token = (headers or {}).get("Authorization", "").removeprefix("Bearer ")
                if gateway.status != 200 or token not in LISTS:
                    return Response(gateway.status if gateway.status != 200 else 401, {"message": "no"})
                return Response(200, {"data": LISTS[token], "has_more": False})

            async def post(self, url, data=None, headers=None, allow_redirects=True):
                # (The Claude pipe, which one test runs beside the function, calls the sample's own gateway.)
                assert allow_redirects is False or not url.startswith(BASE), "an answer that points to another host is not followed"
                gateway.requests.append(("POST", url, dict(headers or {}), json.loads(data)))
                if gateway.hang:
                    await asyncio.Event().wait()
                if gateway.no_answer:
                    raise gateway.no_answer(url)
                return Response(gateway.status, gateway.answer, gateway.events, gateway.headers, url)

            async def close(self):
                gateway.open -= 1

        return types.SimpleNamespace(ClientSession=Session, ClientTimeout=lambda **k: k, **vars(gateway.client_errors))


FORBIDDEN_USED = []


def _forbidden(what):
    """A stand-in for a way to another host or to the task role. The Claude
    pipe catches what its list raises, so the use is written down too."""

    def call(*args, **kwargs):
        FORBIDDEN_USED.append(what)
        raise AssertionError(f"the function used {what}")

    return call


def _front_matter_as_open_webui_reads_it(content):
    """extract_frontmatter of open_webui/utils/plugin.py at v0.14.0: a front
    matter is read only where the content's first line is the three quotes."""
    found = {}
    lines = content.splitlines()
    if len(lines) < 1 or lines[0].strip() != '"""':
        return {}
    for line in lines[1:]:
        if '"""' in line:
            break
        match = re.match(r"^\s*([a-z_]+):\s*(.*)\s*$", line, re.IGNORECASE)
        if match:
            found[match.group(1).strip()] = match.group(2).strip()
    return found


def test_the_function_s_content_begins_with_a_front_matter_of_its_own(monkeypatch):
    seeder, _ = _seeder(monkeypatch, Database())
    content = seeder.function_content()
    assert _front_matter_as_open_webui_reads_it(content) == {
        "title": "Bedrock Gateway (Anthropic Messages)",
        "id": "bedrock_gateway_anthropic",
        "description": "Anthropic Messages models of an Amazon Bedrock Gateway, listed and called with each person's "
        "own sign-in token.",
        "version": "1.2.1",
        "license": "MIT-0",
    }
    # No `requirements`: Open WebUI installs what a front matter asks for.
    # The Claude pipe's source follows whole, and its own title with it,
    # which comes after and so is not what Open WebUI reads.
    base = (ROOT / "pipe" / "gateway_anthropic_pipe.py").read_text()
    assert "requirements" not in content.split('"""', 2)[1]
    assert "title: Claude via AgentCore Gateway" in base
    # The pipe says its own version twice, and the function's is the same.
    assert "\nversion: 1.2.1\n" in base and '\n__pipe_version__ = "1.2.1"\n' in base
    assert content.index("title: Bedrock Gateway (Anthropic Messages)") < content.index("title: Claude via AgentCore Gateway")
    assert content.split('"""\n', 2)[2].lstrip("\n").startswith(base.rstrip("\n"))
    # The name the row is given on a fresh install is the title.
    assert seeder.FUNCTION_NAME == "Bedrock Gateway (Anthropic Messages)"


@pytest.fixture
def function(monkeypatch, tmp_path):
    """The function's module as Open WebUI loads it: the content the seeder
    writes, executed as one module. Returns (module, gateway)."""
    seeder, _ = _seeder(monkeypatch, Database())
    monkeypatch.setenv("BEDROCK_GATEWAY_ANTHROPIC_URL", ANTHROPIC_URL)
    # The Claude pipe's own valves read these when its class is made.
    monkeypatch.setenv("GATEWAY_INFERENCE_URL", SAMPLE_GATEWAY)
    monkeypatch.setenv("MANTLE_REGION", "us-east-1")
    starlette = types.ModuleType("starlette")
    starlette.requests = types.ModuleType("starlette.requests")
    starlette.requests.Request = StarletteRequest
    monkeypatch.setitem(sys.modules, "starlette", starlette)
    monkeypatch.setitem(sys.modules, "starlette.requests", starlette.requests)
    if "aiohttp" not in sys.modules:
        monkeypatch.setitem(sys.modules, "aiohttp", types.ModuleType("aiohttp"))

    path = tmp_path / "function_bedrock_gateway_anthropic.py"
    path.write_text(seeder.function_content())
    spec = importlib.util.spec_from_file_location("function_bedrock_gateway_anthropic", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    gateway = Gateway()
    monkeypatch.setattr(module, "aiohttp", gateway.aiohttp())
    FORBIDDEN_USED.clear()
    # Everything the Claude pipe reaches another host with.
    monkeypatch.setattr(module, "requests", types.SimpleNamespace(get=_forbidden("requests"), post=_forbidden("requests")))
    monkeypatch.setattr(module, "boto3", types.SimpleNamespace(Session=_forbidden("boto3"), client=_forbidden("boto3")))
    monkeypatch.setattr(module, "SigV4Auth", _forbidden("SigV4Auth"))
    monkeypatch.setattr(module, "AWSRequest", _forbidden("AWSRequest"))
    return module, gateway


def _pipe(module, tokens=TOKENS):
    pipe = module.Pipe()
    seen = []

    async def bearer(user, request):
        # Open WebUI's token store: the person's id and the request, as the chat path gives them.
        seen.append((user.get("id"), request))
        await asyncio.sleep(0)
        return tokens.get(user.get("id"))

    pipe._user_bearer = bearer
    pipe.bearer_calls = seen
    return pipe


def _open_webui(tmp_path, function_name="get_function_models", directory="open_webui", file="functions.py", local="request"):
    """Open WebUI's listing function, as its file has it at v0.14.0: the
    request is a local, pipes() is awaited with no argument."""
    package = tmp_path / directory
    package.mkdir(exist_ok=True)
    path = package / file
    path.write_text(
        "import asyncio\n"
        f"async def {function_name}({local}, function_module):\n"
        "    sub_pipes = []\n"
        "    if asyncio.iscoroutinefunction(function_module.pipes):\n"
        "        sub_pipes = await function_module.pipes()\n"
        "    else:\n"
        "        sub_pipes = function_module.pipes()\n"
        "    return [{'id': p['id'], 'name': f'{function_module.name}{p[\"name\"]}'} for p in sub_pipes]\n"
    )
    spec = importlib.util.spec_from_file_location(f"listing_{function_name}_{directory}_{file[:-3]}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return getattr(module, function_name)


def test_the_function_is_a_manifold_with_an_async_list_and_no_valve_of_the_claude_pipe_s_routes(function):
    module, _ = function
    pipe = module.Pipe()
    assert asyncio.iscoroutinefunction(pipe.pipes)
    assert pipe.name == "Bedrock Gateway: "
    assert sorted(module.Pipe.Valves.model_fields) == ["EMIT_USAGE", "MAX_TOKENS_DEFAULT"]
    # What an administrator stored under the Claude pipe's names is not taken up.
    stored = module.Pipe.Valves(SIGV4_FALLBACK=True, GATEWAY_INFERENCE_URL="https://other.example.com", MANTLE_REGION="us-west-2", TARGET_PREFIX="x/")
    assert sorted(stored.model_dump()) == ["EMIT_USAGE", "MAX_TOKENS_DEFAULT"]


def test_each_person_s_list_is_the_gateway_s_answer_to_their_own_token_under_asyncio_gather(function, tmp_path):
    module, gateway = function
    pipe = _pipe(module)
    get_function_models = _open_webui(tmp_path)
    request_a, request_b = StarletteRequest("user-a"), StarletteRequest("user-b")

    async def go():
        # As utils/models.py runs it, and two people at the same moment on one instance of the function.
        return await asyncio.gather(
            asyncio.gather(get_function_models(request_a, pipe)),
            asyncio.gather(get_function_models(request_b, pipe)),
            get_function_models(request_a, pipe),
        )

    (of_a,), (of_b,), again = asyncio.run(go())
    # Names as the gateway gives them: its display name, else the id; no filter.
    assert of_a == again == [
        {"id": "example-model-a", "name": "Bedrock Gateway: Example Model A"},
        {"id": "vendor.example-model-b", "name": "Bedrock Gateway: vendor.example-model-b"},
    ]
    assert of_b == [{"id": "example-model-c", "name": "Bedrock Gateway: Example Model C"}]
    # The token is asked for with the person of the request and that request.
    assert sorted(pipe.bearer_calls, key=lambda c: c[0]) == sorted(
        [("user-a", request_a), ("user-b", request_b), ("user-a", request_a)], key=lambda c: c[0]
    )
    # Three lists, three requests: nothing kept from one person for another.
    assert sorted((m, u, h["Authorization"]) for m, u, h, _ in gateway.requests) == sorted(
        [
            ("GET", f"{ANTHROPIC_URL}/v1/models", "Bearer token-of-a"),
            ("GET", f"{ANTHROPIC_URL}/v1/models", "Bearer token-of-b"),
            ("GET", f"{ANTHROPIC_URL}/v1/models", "Bearer token-of-a"),
        ]
    )
    assert all(h["anthropic-version"] == "2023-06-01" for _, _, h, _ in gateway.requests)
    assert gateway.timeouts == [{"total": 10}] * 3
    assert gateway.open == 0


def test_nothing_of_one_person_s_list_or_token_is_kept_for_the_next(function, tmp_path):
    """One after another on one instance, where something kept would show."""
    module, gateway = function
    pipe = _pipe(module)
    get_function_models = _open_webui(tmp_path)

    def listed(user):
        return asyncio.run(get_function_models(StarletteRequest(user), pipe))

    of_a = listed("user-a")
    assert [m["id"] for m in of_a] == ["example-model-a", "vendor.example-model-b"]
    # The next person's list is their own, and a person with no token has none.
    assert [m["id"] for m in listed("user-b")] == ["example-model-c"]
    assert listed("user-with-a-local-password") == []
    assert asyncio.run(get_function_models(StarletteRequest(), pipe)) == []
    assert listed("user-a") == of_a
    assert [h["Authorization"] for _, _, h, _ in gateway.requests] == ["Bearer token-of-a", "Bearer token-of-b", "Bearer token-of-a"]

    # A chat by a person with no token, after others listed and chatted: refused, nothing sent.
    _chat(pipe, user="user-b")
    sent = len(gateway.requests)
    with pytest.raises(Exception, match="sign in with SSO"):
        _chat(pipe, user="user-with-a-local-password")
    with pytest.raises(Exception, match="sign in with SSO"):
        _chat(pipe, user="user-b", request=None)
    assert len(gateway.requests) == sent
    assert gateway.requests[-1][2]["Authorization"] == "Bearer token-of-b"
    assert FORBIDDEN_USED == []


@pytest.mark.parametrize(
    "listing",
    [
        dict(function_name="get_all_function_models"),  # the caller renamed
        dict(directory="open_webui_fork"),  # the name, in another package
        dict(file="function_models.py"),  # the name, in another file
        dict(local="req"),  # the caller, with its request under another name
    ],
)
def test_a_caller_that_is_not_open_webui_s_listing_function_gets_an_empty_list_and_one_log_line(function, tmp_path, caplog, listing):
    module, gateway = function
    pipe = _pipe(module)
    listing_function = _open_webui(tmp_path, **listing)

    async def go():
        return await asyncio.gather(listing_function(StarletteRequest("user-a"), pipe))

    with caplog.at_level(logging.INFO):
        assert asyncio.run(go()) == [[]]
    assert gateway.requests == [] and pipe.bearer_calls == []
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 1
    assert lines[0].startswith("bedrock_gateway_anthropic: no models listed: pipes() was called by ")
    assert "not by get_function_models in open_webui/functions.py with its request" in lines[0]
    assert not any(token in caplog.text for token in TOKENS.values())


def test_a_request_that_is_not_starlette_s_or_a_call_from_no_listing_at_all_lists_nothing(function, tmp_path, caplog):
    module, gateway = function
    pipe = _pipe(module)
    get_function_models = _open_webui(tmp_path)

    async def direct():
        return await pipe.pipes()

    look_alike = types.SimpleNamespace(state=types.SimpleNamespace(user=types.SimpleNamespace(id="user-a")), cookies={})
    with caplog.at_level(logging.INFO):
        assert asyncio.run(get_function_models(look_alike, pipe)) == []
        assert asyncio.run(direct()) == []
    assert gateway.requests == [] and pipe.bearer_calls == []
    assert len(caplog.records) == 2


@pytest.mark.parametrize(
    "case",
    [
        "no session", "no user on the request", "the gateway refuses", "the gateway is slow", "the request fails",
        "no address", "an address that is not the gateway's",
    ],
)  # fmt: skip
def test_no_token_no_user_or_no_answer_is_an_empty_list_and_never_an_entry_that_reports_an_error(function, tmp_path, monkeypatch, caplog, case):
    module, gateway = function
    pipe = _pipe(module)
    get_function_models = _open_webui(tmp_path)
    request = StarletteRequest("user-a")
    expected_requests = 0
    if case == "no session":
        request = StarletteRequest("user-with-a-local-password")
    elif case == "no user on the request":
        request = StarletteRequest()
    elif case == "the gateway refuses":
        gateway.status = 403
        expected_requests = 1
    elif case == "the gateway is slow":
        gateway.delay = 5
        monkeypatch.setattr(module, "_LIST_SECONDS", 0.05)
        expected_requests = 1
    elif case == "the request fails":
        # An exception whose text holds the header: the log line gets its class and no more.
        gateway.fail = RuntimeError("could not send Authorization: Bearer token-of-a")
        expected_requests = 1
    elif case == "no address":
        monkeypatch.delenv("BEDROCK_GATEWAY_ANTHROPIC_URL")
    else:
        monkeypatch.setenv("BEDROCK_GATEWAY_ANTHROPIC_URL", "https://llm.example.com/anthropic")

    with caplog.at_level(logging.INFO):
        assert asyncio.run(get_function_models(request, pipe)) == []
    assert len(gateway.requests) == expected_requests
    assert not any(token in caplog.text for token in TOKENS.values())
    if case == "the request fails":
        assert "bedrock_gateway_anthropic: no models listed (RuntimeError)" in caplog.text
    assert gateway.open == 0 and FORBIDDEN_USED == []


NOT_THE_GATEWAY = [
    "https://llm.example.com/anthropic",
    ANTHROPIC_URL.replace("https://", "http://"),
    ANTHROPIC_URL.replace(".amazonaws.com", ".amazonaws.com.example.com"),
    ANTHROPIC_URL.replace("bedrock-runtime.us-east-1.amazonaws.com", "bedrock-runtime.other.example"),
    ANTHROPIC_URL.replace("bedrock-runtime.us-east-1", "bedrock-runtime.us-east-1.other.example"),
    ANTHROPIC_URL.replace("https://", "https://bedrock-runtime.us-east-1.amazonaws.com@other.example.com/?"),
    ANTHROPIC_URL.replace("https://", "https://other.example.com/"),
    f"{ANTHROPIC_URL}/../../other",
    f"{ANTHROPIC_URL}?to=https://other.example.com",
    f"{ANTHROPIC_URL}\n/x",
    f"{BASE}/openai/v1",
]


@pytest.mark.parametrize("address", NOT_THE_GATEWAY)
def test_an_address_in_the_task_that_is_not_a_bedrock_gateway_s_anthropic_address_gets_no_request_and_no_token(
    function, tmp_path, monkeypatch, address
):
    module, gateway = function
    pipe = _pipe(module)
    monkeypatch.setenv("BEDROCK_GATEWAY_ANTHROPIC_URL", address)
    assert module._bedrock_gateway_address() == ""
    assert asyncio.run(_open_webui(tmp_path)(StarletteRequest("user-a"), pipe)) == []
    for stream in (False, True):
        with pytest.raises(Exception, match="names no Amazon Bedrock Gateway"):
            _chat(pipe, stream=stream)
    assert gateway.requests == [] and pipe.bearer_calls == [] and FORBIDDEN_USED == []


def test_the_list_takes_no_longer_than_open_webui_gives_its_own_connections(function, monkeypatch):
    module, _ = function

    def with_theirs(value):
        env = types.ModuleType("open_webui.env")
        if value != "absent":
            env.AIOHTTP_CLIENT_TIMEOUT_MODEL_LIST = value
        monkeypatch.setitem(sys.modules, "open_webui", types.ModuleType("open_webui"))
        monkeypatch.setitem(sys.modules, "open_webui.env", env)
        return module._list_seconds()

    assert module._list_seconds() == 10  # no Open WebUI to ask
    assert with_theirs(3) == 3
    assert with_theirs(10) == 10
    assert with_theirs(300) == 10
    for unusable in (None, 0, -1, "5", True, "absent"):
        assert with_theirs(unusable) == 10


BODY = {"model": "bedrock_gateway_anthropic.vendor.example-model-b", "messages": [{"role": "user", "content": "hello"}]}
EVENTS = [
    {"type": "message_start", "message": {"usage": {"input_tokens": 3}}},
    {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hi"}},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}},
    {"type": "message_stop"},
]


def _chat(pipe, stream=False, user="user-a", request="a request", **body):
    async def go():
        out = await pipe.pipe({**BODY, "stream": stream, **body}, __user__={"id": user}, __request__=request)
        if not stream:
            return out
        return [chunk async for chunk in out]

    return asyncio.run(go())


def test_a_chat_is_a_messages_request_to_the_gateway_with_the_person_s_token_and_the_id_as_the_gateway_listed_it(function):
    module, gateway = function
    pipe = _pipe(module)
    out = _chat(pipe)
    assert out["choices"][0]["message"] == {"role": "assistant", "content": "hi"}
    assert out["usage"]["prompt_tokens"] == 3 and out["usage"]["completion_tokens"] == 2
    [(method, url, headers, sent)] = gateway.requests
    assert (method, url) == ("POST", f"{ANTHROPIC_URL}/v1/messages")
    assert headers == {"Content-Type": "application/json", "Authorization": "Bearer token-of-a", "anthropic-version": "2023-06-01"}
    # The id without the function's own prefix and with no other: not the Claude pipe's `bedrock/`.
    assert sent["model"] == "vendor.example-model-b"
    # The version is the header's; the body's field is the other gateway's.
    assert "anthropic_version" not in sent
    assert sent["messages"] == [{"role": "user", "content": [{"type": "text", "text": "hello"}]}]
    assert gateway.timeouts == [{"total": 600, "connect": 15}]
    assert gateway.open == 0


def test_a_streamed_chat_gives_the_claude_pipe_s_chunks(function, monkeypatch):
    module, gateway = function
    gateway.events = EVENTS
    ours = _chat(_pipe(module), stream=True)
    assert gateway.open == 0

    # The same events through the Claude pipe's own pipe().
    claude = module._BedrockMantlePipe()
    claude.valves.GATEWAY_INFERENCE_URL = SAMPLE_GATEWAY

    async def bearer(user, request):
        return "token-of-a"

    claude._user_bearer = bearer
    theirs = _chat(claude, stream=True)

    def shape(chunks):
        return [{k: v for k, v in c.items() if k not in ("id", "created")} for c in chunks]

    assert shape(ours) == shape(theirs)
    assert [c["choices"][0]["delta"].get("content") for c in ours if c["choices"]] == ["", "hi", None]
    assert ours[-1]["usage"]["prompt_tokens"] == 3 and ours[-1]["usage"]["completion_tokens"] == 2


def test_without_the_person_s_token_a_chat_is_refused_and_nothing_is_sent(function):
    module, gateway = function
    pipe = _pipe(module)
    with pytest.raises(Exception, match="sign in with SSO"):
        _chat(pipe, user="user-with-a-local-password")
    with pytest.raises(Exception, match="sign in with SSO"):
        _chat(pipe, request=None)
    assert gateway.requests == []


def test_the_gateway_s_refusal_is_the_chat_s_error(function):
    module, gateway = function
    gateway.status = 403
    gateway.answer = {"message": "not allowed"}
    with pytest.raises(Exception, match="Bedrock Gateway error 403"):
        _chat(_pipe(module))
    assert gateway.open == 0


# A limit's refusal as AWS's guide for the gateway gives it ("Set spend and
# rate limits", "What happens when a limit is reached"); the account id is a
# placeholder and the limit's name is made up.
NOW = datetime.datetime(2026, 6, 28, 9, 30, 12, tzinfo=datetime.timezone.utc).timestamp()
WINDOW_END = datetime.datetime(2026, 7, 1, tzinfo=datetime.timezone.utc).timestamp()
GATEWAY_ARN = f"arn:aws:bedrock:us-east-1:123456789012:gateway/{GATEWAY_ID}"
LIMIT_MESSAGE = (
    f"gateway_spending_limit_exceeded: The request exceeds spending limit example-monthly-per-person of gateway {GATEWAY_ARN}; "
    "retry after 2026-07-01T00:00:00Z."
)
LIMIT_ANSWER = {"type": "error", "error": {"type": "rate_limit_error", "message": LIMIT_MESSAGE}, "request_id": "req_example"}
LIMIT_HEADERS = {
    "x-amzn-gateway-refusal": "gateway_spending_limit_exceeded",
    "x-amzn-gateway-limit-name": "example-monthly-per-person",
    "x-amzn-gateway-limit-reset-at": str(int(WINDOW_END)),
    "x-amzn-gateway-arn": GATEWAY_ARN,
    "x-amzn-RequestId": "example-request-id",
    "retry-after": str(int(WINDOW_END - NOW)),
    "x-should-retry": "false",
    "x-amzn-example-other": "not the gateway's",
    "content-type": "application/json",
}
LIMIT_REACHED = "Your usage limit for this Amazon Bedrock Gateway is reached."
NOTHING_OF_THE_OWNER = re.compile(r"arn:|\d{12}|gw_|example-monthly")


def _refused(module, gateway, monkeypatch, caplog, status, answer, headers=None, stream=False):
    """The text of the chat's error (what Open WebUI puts on the page for a
    function's exception) and what the function logged."""
    gateway.status, gateway.answer, gateway.headers = status, answer, headers or {}
    monkeypatch.setattr(module.time, "time", lambda: NOW)
    caplog.clear()
    with caplog.at_level(logging.INFO), pytest.raises(Exception) as raised:
        _chat(_pipe(module), stream=stream)
    assert gateway.open == 0
    return str(raised.value), [r.getMessage() for r in caplog.records]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "case, headers, answer, expected",
    [
        ("the guide's headers and message", LIMIT_HEADERS, LIMIT_ANSWER, f"{LIMIT_REACHED} It ends at 2026-07-01 00:00 UTC."),
        ("no header: the code and the time of the message", {}, LIMIT_ANSWER, f"{LIMIT_REACHED} It ends at 2026-07-01 00:00 UTC."),
        (
            "the answer in OpenAI's shape: the code beside the message",
            {},
            {"error": {"message": LIMIT_MESSAGE.split(": ", 1)[1], "type": "rate_limit_error", "code": "gateway_spending_limit_exceeded"}},
            f"{LIMIT_REACHED} It ends at 2026-07-01 00:00 UTC.",
        ),
        (
            # A part of a second is the whole second: 10:00:00.001 is not yet over at 10:00.
            "a time with a part of a second, written with a capital",
            {},
            {"type": "error", "error": {"type": "rate_limit_error", "message": "gateway_spending_limit_exceeded: Retry after 2026-06-28T10:00:00.001Z."}},
            f"{LIMIT_REACHED} It ends at 2026-06-28 10:01 UTC.",
        ),
        (
            "Retry-After as a date, before the window's end",
            {**LIMIT_HEADERS, "retry-after": "Sun, 28 Jun 2026 10:00:00 GMT"},
            "",
            f"{LIMIT_REACHED} It ends at 2026-06-28 10:00 UTC.",
        ),
        (
            "a time more than 400 days off is not one; the next is taken",
            {"x-amzn-gateway-refusal": "gateway_spending_limit_exceeded", "retry-after": str(401 * 86400), "x-amzn-gateway-limit-reset-at": str(int(WINDOW_END))},
            "",
            f"{LIMIT_REACHED} It ends at 2026-07-01 00:00 UTC.",
        ),
        (
            # A window that ends between two minutes: the minute after, never the one before.
            "the header alone, as a caller from another account gets the message",
            {"x-amzn-gateway-refusal": "gateway_spending_limit_exceeded", "x-amzn-gateway-limit-reset-at": str(int(NOW) + 3 * 3600 + 1)},
            {"type": "error", "error": {"type": "rate_limit_error", "message": "gateway_spending_limit_exceeded: The request exceeds a limit"}},
            f"{LIMIT_REACHED} It ends at 2026-06-28 12:31 UTC.",
        ),
        (
            # A cap that refills all the time: sooner than its window's end, and that is the time given.
            "the message's time and Retry-After before the window's end",
            {**LIMIT_HEADERS, "retry-after": "900"},
            {"type": "error", "error": {"type": "rate_limit_error", "message": LIMIT_MESSAGE.replace("2026-07-01T00:00:00Z", "2026-06-28T09:45:12.500Z")}},
            f"{LIMIT_REACHED} It ends at 2026-06-28 09:46 UTC.",
        ),
        (
            "Retry-After before the window's end, no time in the message",
            {**LIMIT_HEADERS, "retry-after": "900"},
            "",
            f"{LIMIT_REACHED} It ends at 2026-06-28 09:46 UTC.",
        ),
        (
            "a limit of requests: Retry-After alone, a few seconds",
            {"x-amzn-gateway-refusal": "gateway_spending_limit_exceeded", "Retry-After": "7"},
            {"type": "error", "error": {"type": "rate_limit_error", "message": f"gateway_spending_limit_exceeded: of gateway {GATEWAY_ARN}"}},
            f"{LIMIT_REACHED} It ends within two minutes.",
        ),
        (
            "Retry-After alone, an hour",
            {"x-amzn-gateway-refusal": "gateway_spending_limit_exceeded", "retry-after": "3600"},
            "",
            f"{LIMIT_REACHED} It ends at 2026-06-28 10:31 UTC.",
        ),
        (
            "no time anywhere",
            {},
            {"type": "error", "error": {"type": "rate_limit_error", "message": f"gateway_spending_limit_exceeded: of gateway {GATEWAY_ARN}"}},
            f"{LIMIT_REACHED} Try again later.",
        ),
        (
            "times that are not times: one that has passed, one that is no number",
            {"x-amzn-gateway-refusal": "gateway_spending_limit_exceeded", "x-amzn-gateway-limit-reset-at": "12", "retry-after": "soon"},
            {"type": "error", "error": {"type": "rate_limit_error", "message": LIMIT_MESSAGE.replace("2026-07-01", "2026-02-31")}},
            f"{LIMIT_REACHED} Try again later.",
        ),
    ],
)
def test_a_person_a_limit_of_the_gateway_refused_reads_one_sentence_with_the_time_it_ends_and_the_log_has_the_answer(
    function, monkeypatch, caplog, stream, case, headers, answer, expected
):
    module, gateway = function
    shown, logged = _refused(module, gateway, monkeypatch, caplog, 429, answer, headers, stream)
    assert shown == expected
    assert not NOTHING_OF_THE_OWNER.search(shown)
    # The log: one line, the gateway's answer as it came and the headers that say which limit.
    [line] = logged
    assert line.startswith("bedrock_gateway_anthropic: the gateway answered 429: ")
    assert (answer if isinstance(answer, str) else json.dumps(answer)) in line
    for name, value in headers.items():
        if name.lower().startswith(("x-amzn-gateway-", "x-amzn-requestid")) or name.lower() == "retry-after":
            assert f'"{name.lower()}": "{value}"' in line
    assert "content-type" not in line and "x-should-retry" not in line and "x-amzn-example-other" not in line
    assert not any(token in line for token in TOKENS.values())


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "status, headers, answer, expected",
    [
        # The gateway's own throttle and a model's: 429, and not a person's limit.
        (
            429,
            {"x-amzn-gateway-refusal": "gateway_throttled", "retry-after": "1"},
            {"type": "error", "error": {"type": "rate_limit_error", "message": f"gateway_throttled: gateway {GATEWAY_ARN} is throttled"}},
            "Bedrock Gateway error 429: gateway_throttled: gateway [ARN] is throttled",
        ),
        (
            429,
            {"retry-after": "1"},
            {"type": "error", "error": {"type": "rate_limit_error", "message": "Too many requests"}},
            "Bedrock Gateway error 429: Too many requests",
        ),
        # The code of a limit under another status is not taken for a limit.
        (
            403,
            {"x-amzn-gateway-refusal": "gateway_spending_limit_exceeded", "x-amzn-gateway-limit-reset-at": str(int(WINDOW_END))},
            LIMIT_ANSWER,
            "Bedrock Gateway error 403: gateway_spending_limit_exceeded: The request exceeds spending limit "
            "example-monthly-per-person of gateway [ARN]; retry after 2026-07-01T00:00:00Z.",
        ),
        (
            503,
            {"x-amzn-gateway-refusal": "admission_unavailable"},
            {"type": "error", "error": {"type": "api_error", "message": f"admission_unavailable: {GATEWAY_ARN}."}},
            "Bedrock Gateway error 503: admission_unavailable: [ARN].",
        ),
        (
            403,
            {},
            {
                "message": "User: arn:aws:sts::123456789012:assumed-role/example-role/a-person is not authorized to perform: "
                f"bedrock:InvokeGateway on resource: {GATEWAY_ARN} (account 123456789012)"
            },
            "Bedrock Gateway error 403: User: [ARN] is not authorized to perform: bedrock:InvokeGateway on resource: [ARN] "
            "(account [account id])",
        ),
        # An ARN of another partition, in quotes, at a sentence's end; an answer that is not JSON.
        (
            400,
            {},
            'no such model in "arn:aws-us-gov:bedrock:us-gov-west-1:000000000000:gateway/gw_OTHER1234567890abcdef".',
            'Bedrock Gateway error 400: no such model in "[ARN]".',
        ),
        (500, {}, "", "Bedrock Gateway error 500."),
        # ARNs as they are not usually written, and what stands beside one.
        (400, {}, {"message": f"no {GATEWAY_ARN.upper()} here"}, "Bedrock Gateway error 400: no [ARN] here"),
        (400, {}, {"message": "role arn:aws:iam::123456789012:role/a,b/c, or (arn:aws:sts::123456789012:assumed-role/a/b@example.com)."},
         "Bedrock Gateway error 400: role [ARN], or ([ARN])."),
        (400, {}, {"message": "of arn:*:bedrock:us-east-1:123456789012:gateway/'gw_x'"}, "Bedrock Gateway error 400: of [ARN]'"),
        # An account id beside a letter, an underscore, a hyphen.
        (400, {}, {"message": "account123456789012 denied, role_123456789012 and 123456789012abc, a-123456789012-b"},
         "Bedrock Gateway error 400: account[account id] denied, role_[account id] and [account id]abc, a-[account id]-b"),
        # A word that ends like the start of an ARN is a word.
        (400, {}, {"message": "warn: the barn:door is open"}, "Bedrock Gateway error 400: warn: the barn:door is open"),
        # Where one could be left, nothing of the message: an ARN with its
        # colons written another way, a longer run of digits, an answer
        # whose sentence is not where a sentence is.
        (400, {}, {"message": "path /x?r=arn%3Aaws%3Abedrock%3Aus-east-1%3A000000000000%3Agateway%2Fgw_x"}, "Bedrock Gateway error 400."),
        (400, {}, {"message": "of arn\\u003aaws\\u003abedrock"}, "Bedrock Gateway error 400."),
        (400, {}, {"message": "request 1234567890123456 failed"}, "Bedrock Gateway error 400."),
        (400, {}, {"Code": "x", "Detail": {"Text": f"of {GATEWAY_ARN}"}}, "Bedrock Gateway error 400."),
        (400, {}, [f"of {GATEWAY_ARN}"], "Bedrock Gateway error 400."),
        (400, {}, {"Message": f"of {GATEWAY_ARN}"}, "Bedrock Gateway error 400: of [ARN]"),
        # Replaced first, cut after: a cut never makes an id one that is not seen.
        (400, {}, {"message": "x" * 390 + " 123456789012"}, "Bedrock Gateway error 400: " + "x" * 390 + " [account "),
        (400, {}, {"type": "error", "error": {"type": "invalid_request_error", "message": "max_tokens: 5000000 > 64000"}},
         "Bedrock Gateway error 400: max_tokens: 5000000 > 64000"),
    ],
)  # fmt: skip
def test_any_other_answer_of_the_gateway_is_shown_without_an_arn_or_an_account_id_and_logged_whole(
    function, monkeypatch, caplog, stream, status, headers, answer, expected
):
    module, gateway = function
    shown, logged = _refused(module, gateway, monkeypatch, caplog, status, answer, headers, stream)
    assert shown == expected
    assert not re.search(r"(?<![a-z])arn:|\d{12}", shown, re.IGNORECASE) and LIMIT_REACHED not in shown
    [line] = logged
    assert (answer if isinstance(answer, str) else json.dumps(answer)) in line


def test_a_long_answer_is_shown_and_logged_in_part(function, monkeypatch, caplog):
    module, gateway = function
    shown, [line] = _refused(module, gateway, monkeypatch, caplog, 400, {"message": f"{GATEWAY_ARN} " * 200})
    assert shown.startswith("Bedrock Gateway error 400: [ARN] [ARN] ") and len(shown) <= 430 and "arn:" not in shown
    assert 4000 < len(line) < 4200
    # An answer that is JSON too deep to read is its own text, and not the reader's error.
    shown, _ = _refused(module, gateway, monkeypatch, caplog, 400, "[" * 100000)
    assert shown == "Bedrock Gateway error 400: " + "[" * 400


def test_an_answer_that_cannot_be_read_is_still_a_sentence(function, monkeypatch, caplog):
    module, gateway = function
    gateway.answer = object()  # json.dumps of it raises, as a body that ends early does
    gateway.status = 502
    with caplog.at_level(logging.INFO), pytest.raises(Exception) as raised:
        _chat(_pipe(module))
    assert str(raised.value) == "Bedrock Gateway error 502: (the answer could not be read: TypeError)"
    assert gateway.open == 0


# ── both functions: a chat that is cancelled, a 200 that is no reply, an
#    error event inside a stream. The Claude pipe is the function's first
#    half, so each case runs for the two. ──────────────────────────────────

FUNCTIONS = ["bedrock_gateway_anthropic", "gateway_anthropic"]
SAYS = {
    "bedrock_gateway_anthropic": ("Bedrock Gateway error 200", "the Amazon Bedrock Gateway", ANTHROPIC_URL),
    "gateway_anthropic": ("Claude gateway error 200", "the gateway", SAMPLE_GATEWAY),
}
NOT_A_REPLY = "the answer was not a reply of the Messages API."
# Nothing of where the request went: the address, the gateway's id, its Region, an ARN, an account id.
NOTHING_OF_THE_ADDRESS = re.compile(r"https?:|amazonaws|example\.com|gw_|us-east-1|arn:|\d{12}")


def _either(module, name):
    """The function, or the Claude pipe it is made on, with a person's token."""
    if name == "bedrock_gateway_anthropic":
        return _pipe(module)
    claude = module._BedrockMantlePipe()
    claude.valves.GATEWAY_INFERENCE_URL = SAMPLE_GATEWAY

    async def bearer(user, request):
        return "token-of-a"

    claude._user_bearer = bearer
    return claude


def _call(pipe, stream):
    return pipe.pipe({**BODY, "stream": stream}, __user__={"id": "user-a"}, __request__="a request")


async def _cancel(task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("name", FUNCTIONS)
def test_a_chat_cancelled_before_the_gateway_s_first_byte_leaves_no_session_open(function, name, stream):
    module, gateway = function
    gateway.hang = True

    async def go():
        task = asyncio.ensure_future(_call(_either(module, name), stream))
        while not gateway.requests:
            await asyncio.sleep(0)
        assert gateway.open == 1
        await _cancel(task)

    asyncio.run(go())
    assert gateway.open == 0


@pytest.mark.parametrize("name", FUNCTIONS)
def test_a_stream_whose_reader_stops_or_is_cancelled_lets_go_of_the_answer_and_closes_the_session(function, name):
    module, gateway = function
    gateway.events, gateway.stall = EVENTS, True

    async def stops():
        chunks = await _call(_either(module, name), True)
        assert [(await chunks.__anext__())["choices"][0]["delta"].get("content") for _ in range(2)] == ["", "hi"]
        assert gateway.open == 1
        await chunks.aclose()

    asyncio.run(stops())
    assert (gateway.open, gateway.let_go) == (0, 1)

    async def cancelled():
        read = []

        async def reader():
            async for chunk in await _call(_either(module, name), True):
                read.append(chunk)

        task = asyncio.ensure_future(reader())
        while len(read) < 3:  # every chunk the gateway sent before it stalled
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert gateway.open == 1
        await _cancel(task)

    asyncio.run(cancelled())
    assert (gateway.open, gateway.let_go) == (0, 2)


NO_REPLY = [
    "<html><body>503 Service Unavailable</body></html>",  # not JSON: aiohttp's own error names the address
    '{"content": [',  # JSON that ends early
    ["not", "an", "answer"],
    {"message": f"no model answered for {GATEWAY_ARN}"},  # JSON with no content
    {"content": "hi"},  # content that is no list of blocks
    {"content": ["hi", 5]},
]


@pytest.mark.parametrize("answer", NO_REPLY)
@pytest.mark.parametrize("name", FUNCTIONS)
def test_a_200_that_is_no_reply_is_the_function_s_sentence_with_no_address_and_its_start_is_logged(function, caplog, name, answer):
    module, gateway = function
    start, _, address = SAYS[name]
    gateway.answer = answer
    with caplog.at_level(logging.INFO), pytest.raises(Exception) as raised:
        _chat(_either(module, name))
    assert str(raised.value) == f"{start}: {NOT_A_REPLY}"
    assert not NOTHING_OF_THE_ADDRESS.search(str(raised.value))
    assert gateway.open == 0
    # The request did go to the address that must not be shown.
    assert gateway.requests[0][1] == f"{address}/v1/messages"
    [line] = [r.getMessage() for r in caplog.records if "no reply of the Messages API" in r.getMessage()]
    assert line.startswith(f"{name}: the gateway answered 200 with no reply of the Messages API: ")
    assert (answer if isinstance(answer, str) else json.dumps(answer)) in line
    assert "token-of-a" not in caplog.text


@pytest.mark.parametrize("name", FUNCTIONS)
def test_a_long_200_that_is_no_reply_is_logged_in_part(function, caplog, name):
    module, gateway = function
    gateway.answer = "x" * 9000
    with caplog.at_level(logging.INFO), pytest.raises(Exception, match="error 200: the answer was not a reply"):
        _chat(_either(module, name))
    [line] = [r.getMessage() for r in caplog.records if "no reply of the Messages API" in r.getMessage()]
    assert 4000 < len(line) < 4200


@pytest.mark.parametrize(
    "lines",
    [
        [b"<html><body>503 Service Unavailable</body></html>\n"],
        [b'{"content": [{"type": "text", "text": "an answer that is whole where a stream was asked for"}]}\n'],
        [b"data: [DONE]\n", b"data: 5\n", b'data: "text"\n', b"\n"],
        # Objects that are no event of the Messages API: none has a `type`.
        [b'data: {"message": "Internal server error"}\n', b'data: {"type": 5}\n'],
        [],
    ],
)
@pytest.mark.parametrize("name", FUNCTIONS)
def test_a_streamed_200_with_no_event_in_it_is_the_function_s_sentence_and_its_start_is_logged(function, caplog, name, lines):
    module, gateway = function
    start, _, _ = SAYS[name]
    gateway.lines = lines
    with caplog.at_level(logging.INFO):
        chunks = _chat(_either(module, name), stream=True)
    assert [c["choices"][0]["delta"].get("content") for c in chunks] == ["", f"{start}: {NOT_A_REPLY}"]
    assert gateway.open == 0
    [line] = [r.getMessage() for r in caplog.records if "no event of the Messages API" in r.getMessage()]
    assert line.startswith(f"{name}: the gateway answered 200 with no event of the Messages API: ")
    for sent in lines:
        assert sent.decode().strip() in line


ERROR_EVENT = {"type": "error", "error": {"type": "overloaded_error", "message": f"Overloaded: {GATEWAY_ARN}"}}


@pytest.mark.parametrize(
    "before, error, reads",
    [
        (EVENTS[:2], ERROR_EVENT, "hi\n\nThe reply was cut off: {gateway} reported an error while it was being written (overloaded_error)."),
        ([], ERROR_EVENT, "The reply was cut off: {gateway} reported an error while it was being written (overloaded_error)."),
        (EVENTS[:1], ERROR_EVENT, "The reply was cut off: {gateway} reported an error while it was being written (overloaded_error)."),
        # A kind that is not one plain word is not shown: it is the gateway's text, as the message is.
        (EVENTS[:2], {"type": "error", "error": {"type": GATEWAY_ARN, "message": "no"}},
         "hi\n\nThe reply was cut off: {gateway} reported an error while it was being written."),
        (EVENTS[:2], {"type": "error", "error": f"limit of {GATEWAY_ARN}"},
         "hi\n\nThe reply was cut off: {gateway} reported an error while it was being written."),
    ],
)  # fmt: skip
@pytest.mark.parametrize("name", FUNCTIONS)
def test_an_error_event_inside_a_stream_is_the_text_so_far_then_the_function_s_sentence_and_the_event_is_logged(
    function, caplog, name, before, error, reads
):
    module, gateway = function
    _, called, _ = SAYS[name]
    # What follows the error event is not read.
    gateway.events = before + [error] + EVENTS[1:]
    with caplog.at_level(logging.INFO):
        chunks = _chat(_either(module, name), stream=True)
    text = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks if c["choices"])
    assert text == reads.format(gateway=called)
    assert not NOTHING_OF_THE_ADDRESS.search(text)
    assert not any("usage" in c for c in chunks) and not any(c["choices"][0]["finish_reason"] for c in chunks)
    assert (gateway.open, gateway.let_go) == (0, 1)
    [line] = [r.getMessage() for r in caplog.records if "cut off" in r.getMessage()]
    assert line == f"{name}: the reply was cut off by an error event: data: {json.dumps(error)}"


# What aiohttp 3.14.5 raises for a POST that gets no answer, with the text it
# gave against local listeners (the port and the address are the request's),
# and the function's sentence for it.
NOT_REACHED = "the gateway could not be reached."
NOT_IN_TIME = "the gateway did not answer in time."
NO_ANSWER_CAME = "the request to the gateway failed."


def _host(url):
    return url.split("/")[2]


NO_ANSWER = {
    "nothing listens on the port": (
        lambda e, url: e.ClientConnectorError(f"Cannot connect to host {_host(url)}:443 ssl:default [Connect call failed ('192.0.2.1', 443)]"),
        NOT_REACHED,
    ),
    "the name does not resolve": (
        lambda e, url: e.ClientConnectorDNSError(f"Cannot connect to host {_host(url)}:443 ssl:default [Name or service not known]"),
        NOT_REACHED,
    ),
    # The one whose text is the whole address: the gateway's id and Region.
    "connect timeout": (lambda e, url: e.ConnectionTimeoutError(f"Connection timeout to host {url}"), NOT_REACHED),
    "TLS fails": (
        lambda e, url: e.ClientConnectorSSLError(
            f"Cannot connect to host {_host(url)}:443 ssl:default [[SSL: WRONG_VERSION_NUMBER] wrong version number (_ssl.c:992)]"
        ),
        NOT_REACHED,
    ),
    # No text at all: Open WebUI shows its own "Error submitting message" for it.
    "connected, no answer in time": (lambda e, url: asyncio.TimeoutError(), NOT_IN_TIME),
    "the server closes at once": (lambda e, url: e.ServerDisconnectedError("Server disconnected"), NO_ANSWER_CAME),
    # Not measured, and the text is made up: a timeout of the client's that is not the connection's.
    "a timeout of the server's that is not of the connection": (
        lambda e, url: e.ServerTimeoutError(f"Timeout on reading data from socket of {url}"),
        NOT_IN_TIME,
    ),
    # A connection that was made and then lost is not one that could not be made.
    "the connection is reset": (lambda e, url: e.ClientOSError(104, "Connection reset by peer"), NO_ANSWER_CAME),
    "any other error of the client's": (lambda e, url: e.InvalidURL(url), NO_ANSWER_CAME),
}
NOTHING_OF_WHERE_IT_WENT = re.compile(r"https?:|amazonaws|example\.com|gw_|us-east-1|arn:|\d{12}|:\d|/|192\.0\.2\.1|Cannot connect|ssl")


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("case", NO_ANSWER)
@pytest.mark.parametrize("name", FUNCTIONS)
def test_a_post_that_gets_no_answer_is_the_function_s_sentence_with_nothing_of_the_address_and_the_error_is_logged(
    function, caplog, name, case, stream
):
    module, gateway = function
    start, _, address = SAYS[name]
    error, sentence = NO_ANSWER[case]
    raised_by_the_client = []

    def no_answer(url):
        raised_by_the_client.append(error(gateway.client_errors, url))
        return raised_by_the_client[-1]

    gateway.no_answer = no_answer
    with caplog.at_level(logging.INFO), pytest.raises(Exception) as raised:
        _chat(_either(module, name), stream=stream)
    assert type(raised.value) is Exception
    assert str(raised.value) == f"{start.removesuffix(' 200')}: {sentence}"
    assert not NOTHING_OF_WHERE_IT_WENT.search(str(raised.value))
    # Nor does the chat's error hold the client's, for a caller that prints an error with what led to it.
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert gateway.open == 0
    # The request did go to the address that must not be shown.
    assert gateway.requests[0][1] == f"{address}/v1/messages"
    [theirs] = raised_by_the_client
    [record] = [r for r in caplog.records if "got no answer" in r.getMessage()]
    assert record.getMessage() == f"{name}: the request got no answer: {type(theirs).__name__}: {theirs}"
    assert record.levelno == logging.WARNING
    assert "token-of-a" not in caplog.text


@pytest.mark.parametrize("name", FUNCTIONS)
def test_with_an_aiohttp_that_has_no_class_for_a_connect_timeout_a_timeout_is_still_the_function_s_sentence(function, monkeypatch, name):
    module, gateway = function
    gateway.client_errors = _client_errors(connection_timeout=False)
    monkeypatch.setattr(module, "aiohttp", gateway.aiohttp())
    gateway.no_answer = lambda url: gateway.client_errors.ServerTimeoutError(f"Connection timeout to host {url}")
    with pytest.raises(Exception) as raised:
        _chat(_either(module, name))
    assert str(raised.value) == f"{SAYS[name][0].removesuffix(' 200')}: {NOT_IN_TIME}"
    assert gateway.open == 0


@pytest.mark.parametrize("theirs", [RuntimeError("not the HTTP client's"), ConnectionResetError(104, "not the HTTP client's")])
@pytest.mark.parametrize("name", FUNCTIONS)
def test_an_error_of_the_post_that_is_neither_the_client_s_nor_a_timeout_is_raised_as_it_is_and_the_session_is_closed(function, name, theirs):
    module, gateway = function

    def no_answer(url):
        raise theirs

    gateway.no_answer = no_answer
    with pytest.raises(type(theirs)) as raised:
        _chat(_either(module, name))
    assert raised.value is theirs
    assert gateway.open == 0


MANTLE_MODELS = "https://bedrock-mantle.us-east-1.api.aws/v1/models"


def _requests_error(name, text):
    """An error of requests by its name and text (requests is the Claude pipe's own and a double here)."""
    return type(name, (OSError,), {})(text)


class _Refused:
    def raise_for_status(self):
        raise _requests_error("HTTPError", f"403 Client Error: Forbidden for url: {MANTLE_MODELS}")


@pytest.mark.parametrize(
    "get, shown",
    [
        (
            lambda url, **k: (_ for _ in ()).throw(
                _requests_error(
                    "ConnectionError",
                    "HTTPSConnectionPool(host='bedrock-mantle.us-east-1.api.aws', port=443): Max retries exceeded with url: /v1/models",
                )
            ),
            "ConnectionError",
        ),
        (lambda url, **k: _Refused(), "HTTPError"),
    ],
)
def test_a_discovery_of_the_claude_pipe_that_fails_names_the_class_of_the_error_and_its_text_goes_to_the_log(function, monkeypatch, caplog, get, shown):
    module, _ = function
    asked = []

    def got(url, **k):
        asked.append(url)
        return get(url, **k)

    credentials = types.SimpleNamespace(get_credentials=lambda: types.SimpleNamespace(get_frozen_credentials=lambda: None))
    monkeypatch.setattr(module, "boto3", types.SimpleNamespace(Session=lambda: credentials))
    monkeypatch.setattr(module, "AWSRequest", lambda **k: types.SimpleNamespace(headers={}))
    monkeypatch.setattr(module, "SigV4Auth", lambda *a: types.SimpleNamespace(add_auth=lambda request: None))
    monkeypatch.setattr(module, "requests", types.SimpleNamespace(get=got))
    with caplog.at_level(logging.INFO):
        listed = module._BedrockMantlePipe().pipes()
    assert asked == [MANTLE_MODELS]
    assert listed == [{"id": "error", "name": f"Claude gateway discovery failed ({shown})"}]
    assert not NOTHING_OF_WHERE_IT_WENT.search(listed[0]["name"])
    [line] = [r.getMessage() for r in caplog.records if "discovery failed" in r.getMessage()]
    assert line.startswith("gateway_anthropic: discovery failed: ") and "bedrock-mantle.us-east-1.api.aws" in line


# Every valve the function has and every valve of the Claude pipe, each with
# values that send the Claude pipe somewhere else or to the task role.
VALVES = [
    {},
    {"SIGV4_FALLBACK": True},
    {"SIGV4_FALLBACK": "true", "MANTLE_REGION": "us-west-2"},
    {"GATEWAY_INFERENCE_URL": "https://other.example.com/inference"},
    {"GATEWAY_INFERENCE_URL": ""},
    {"TARGET_PREFIX": "https://other.example.com/"},
    {"MANTLE_REGION": "other.example.com/"},
    {"MODEL_FILTER": "example-model-a"},
    {"MAX_TOKENS_DEFAULT": 1, "EMIT_USAGE": False},
    {"BEDROCK_GATEWAY_ANTHROPIC_URL": "https://other.example.com", "BEDROCK_GATEWAY_OPENAI_URL": "https://other.example.com"},
]


@pytest.mark.parametrize("stored", VALVES)
@pytest.mark.parametrize("set_after", [False, True])
def test_no_valve_value_makes_the_function_call_any_host_but_the_gateway_s(function, tmp_path, stored, set_after):
    module, gateway = function
    gateway.events = EVENTS
    get_function_models = _open_webui(tmp_path)
    for user in ("user-a", "user-with-a-local-password"):
        pipe = _pipe(module)
        if set_after:
            # A value put on the object past the model's own fields.
            for name, value in stored.items():
                object.__setattr__(pipe.valves, name, value)
        else:
            # As Open WebUI does it: the stored valves through the function's Valves.
            pipe.valves = module.Pipe.Valves(**stored)
        listed = asyncio.run(get_function_models(StarletteRequest(user), pipe))
        if user == "user-a":
            # The gateway's list and nothing else: no entry the Claude pipe's own list would make.
            assert [m["id"] for m in listed] == ["example-model-a", "vendor.example-model-b"]
        else:
            assert listed == []
        for stream in (False, True):
            if user == "user-a":
                _chat(pipe, stream=stream, user=user)
            else:
                with pytest.raises(Exception, match="sign in with SSO"):
                    _chat(pipe, stream=stream, user=user)
    # No use of requests, boto3 or a signature, caught by the Claude pipe or not.
    assert FORBIDDEN_USED == []
    assert len(gateway.requests) == 3, "the signed-in person was served, the other sent nothing"
    assert {url for _, url, _, _ in gateway.requests} == {f"{ANTHROPIC_URL}/v1/models", f"{ANTHROPIC_URL}/v1/messages"}
    assert {h["Authorization"] for _, _, h, _ in gateway.requests} == {"Bearer token-of-a"}


def test_the_function_never_signs_a_request(function):
    module, _ = function
    with pytest.raises(RuntimeError, match="no request of this function is signed with the task role"):
        module.Pipe()._sigv4_headers("https://other.example.com", b"{}")
