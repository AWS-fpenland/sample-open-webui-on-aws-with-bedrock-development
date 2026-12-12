# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The opt-in connections for an Amazon Bedrock Gateway (not part of the
metering module; the tests of pipe/ are kept in this directory):

  pipe/bedrock_gateway_seed.py            what it writes, which rows it takes
                                          for its own, and that it writes no other
  pipe/bedrock_gateway_anthropic_pipe.py  the function as the seeder composes it:
                                          whose request and whose token the list is
                                          made with, and that it calls no host but
                                          the gateway's

The gateway, Open WebUI and the database are doubles; nothing here opens a
connection. The gateway id and the model names are made up."""

import asyncio
import copy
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


def _base_seeded(monkeypatch):
    """A database as pipe/seed.py leaves it: the Claude pipe, `gw` and `gwr`."""
    db = Database()
    db.admins = ["admin-1"]
    module, _ = _seeder(monkeypatch, db, name="seed", BEDROCK_GATEWAY_OPENAI_URL=None)
    module.main()
    assert set(db.functions) == {"gateway_anthropic"} and len(db.config["openai.api_base_urls"]) == 2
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
    "tags": [{"name": "Bedrock Gateway"}],
}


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
    assert set(db.config) == set(config_before)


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


@pytest.mark.parametrize("written", [1, 2, 3])
def test_a_base_seeder_stopped_between_two_of_its_writes_has_written_none_and_is_still_waited_for(monkeypatch, written, caplog):
    """pipe/seed.py writes the switch, the addresses, the keys and the
    settings in one transaction: stopped before its end, none of them is
    there, and this seeder goes on waiting for `gw` and `gwr`."""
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


@pytest.mark.parametrize("written", [0, 1, 2, 3])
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


# Seeders that start at the same moment on a new database, as the tasks of a
# first deployment do: each list is the seeders, in the order their threads
# are named A, B, …
@pytest.mark.parametrize("name", ["seed", "bedrock_gateway_seed"])
def test_a_statement_that_fails_inside_the_transaction_is_followed_by_a_rollback_and_the_next_look_writes_all(monkeypatch, name):
    """The connection is still there: the seeder itself ends the
    transaction, and with it the lock, before anything else."""
    db = _base_seeded(monkeypatch) if name == "bedrock_gateway_seed" else Database()
    before = copy.deepcopy(db.config)
    module, _ = _seeder(monkeypatch, db, name=name, BEDROCK_GATEWAY_OPENAI_URL=None if name == "seed" else OPENAI_URL)
    state = _stop_config_writes(monkeypatch, module, db, after=2, once=True, lose=False)
    module.main()
    assert state["stopped"] == [before]
    # The first statement after the one that failed, sent while the lock was still held.
    assert state["then"][0] == ("ROLLBACK", True)
    assert state["then"][1][1] is False
    assert [conf["prefix_id"] for _, conf in _connections(db)] == (["gw", "gwr", "bgw"] if name == "bedrock_gateway_seed" else ["gw", "gwr"])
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
        assert set(db.functions) == {"gateway_anthropic" if name == "seed" else "bedrock_gateway_anthropic" for name in seeders}, where
        waited += schedule.waited_for_the_lock
    # The orders are not all one seeder after another: in some, a seeder asked for the lock while another held it.
    assert waited > 0


def test_a_seeder_that_asks_for_the_lock_while_another_holds_it_reads_what_that_one_wrote(monkeypatch):
    """One order by hand: A reads the three lists and stops before its
    writes; B gets as far as it can; then each in turn."""
    seeders = ["seed", "seed"]
    # A's first ten statements: the function table, the function (three), the config table, BEGIN, the lock, three reads.
    db, schedule = _run_together(monkeypatch, seeders, ["A"] * 10 + ["B"] * 40)
    assert schedule.errors == [] and db.refused == []
    assert schedule.waited_for_the_lock == 1
    assert [conf["prefix_id"] for _, conf in _connections(db)] == ["gw", "gwr"]
    assert db.config["openai.api_keys"] == ["", ""]
    # B found both connections there: every write is A's.
    assert [name for name, _ in db.config_writes] == ["A"] * 4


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


class Gateway:
    """Every request the function makes, and the gateway's answers."""

    def __init__(self):
        self.requests = []  # (method, url, headers, body)
        self.status = 200
        self.events = []
        self.answer = {"content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn", "usage": {"input_tokens": 3, "output_tokens": 2}}
        self.delay = 0
        self.fail = None  # an exception the gateway's answer raises
        self.timeouts = []
        self.open = 0

    def aiohttp(self):
        gateway = self

        class Response:
            def __init__(self, status, answer, events=()):
                self.status = status
                self._answer = answer
                self._lines = [f"data: {json.dumps(e)}\n".encode() for e in events]

            async def json(self):
                return self._answer

            async def text(self):
                return json.dumps(self._answer)

            @property
            def content(self):
                async def lines():
                    for line in self._lines:
                        yield line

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
                return Response(gateway.status, gateway.answer, gateway.events)

            async def close(self):
                gateway.open -= 1

        return types.SimpleNamespace(ClientSession=Session, ClientTimeout=lambda **k: k)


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
        "version": "1.0.0",
        "license": "MIT-0",
    }
    # No `requirements`: Open WebUI installs what a front matter asks for.
    # The Claude pipe's source follows whole, and its own title with it,
    # which comes after and so is not what Open WebUI reads.
    base = (ROOT / "pipe" / "gateway_anthropic_pipe.py").read_text()
    assert "requirements" not in content.split('"""', 2)[1]
    assert "title: Claude via AgentCore Gateway" in base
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
