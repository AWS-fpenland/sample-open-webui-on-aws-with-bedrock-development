# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""pipe/seed.py and pipe/metering_seed.py: a second run changes nothing an
administrator set, and what each writes the first time.

The seeders write Open WebUI's `function` and `config` tables through
psycopg2. The double below is that database: it answers exactly the
statements the seeders send and refuses any other, so a statement changed
in a seeder fails here until the double is taught what it does. It knows a
transaction, the advisory lock the seeders take for the connection lists,
and refuses a write to `config` by a connection that does not hold it."""

import importlib.util
import json
import pathlib
import sys
import threading
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
GATEWAY = "https://gateway.example.com/inference"


def _load(name, monkeypatch, **env):
    for key in ("METERING_ENABLED", "GATEWAY_INFERENCE_URL", "SEED_TIMEOUT", "DATABASE_URL"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", ROOT / "pipe" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class UniqueViolation(Exception):
    """psycopg2.errors.UniqueViolation: a second row with a primary key."""


class Database:
    """Open WebUI's tables as the seeders see them.

    `config` and `functions` hold what is committed. A connection inside a
    transaction keeps its writes to `config` to itself until COMMIT, and
    reads them back before what is committed (READ COMMITTED). An advisory
    lock is held by one connection at a time for each key, to the end of
    its transaction.
    """

    def __init__(self, tables=("function", "config", "user")):
        self.tables = set(tables)
        self.functions = {}  # id -> row
        self.config = {}  # key -> value (parsed JSON, as psycopg2 returns a JSON column)
        self.admins = []  # ids, oldest first
        self.connections = 0
        self.fail_connects = 0
        self.locks = {}  # an advisory lock's key -> the connection that holds it
        self.lock_keys = set()  # every key a lock was asked for with
        self.config_writes = []  # (thread name, key) of each write to the config table
        self.refused = []  # what the double refused: a seeder's main() catches every exception
        self.schedule = None  # a Schedule, where seeders run as threads

    def connect(self):
        if self.fail_connects:
            self.fail_connects -= 1
            raise ConnectionError("database not up")
        self.connections += 1
        return Connection(self)


class Connection:
    def __init__(self, db):
        self.db = db
        self.autocommit = False
        self.closed = False
        self.pending = None  # inside a transaction: the config rows it wrote, not yet committed
        self.lock_timeout = False  # SET LOCAL: for the transaction it is set in

    def cursor(self):
        assert self.autocommit, "the seeders rely on autocommit: nothing commits"
        return Cursor(self)

    def end(self, commit):
        """The end of a transaction, if one is open: its rows are kept or dropped, its lock is given up."""
        if commit and self.pending:
            self.db.config.update(self.pending)
        self.pending = None
        self.lock_timeout = False
        for key in [key for key, holder in self.db.locks.items() if holder is self]:
            del self.db.locks[key]

    def lost(self):
        """The server's side of a connection that went away: an open transaction is rolled back."""
        self.end(commit=False)
        self.closed = True

    def close(self):
        self.lost()


class Schedule:
    """Seeders as threads that take turns: one statement, then the next
    thread named in `order` (one letter for each turn; once it is used up,
    whoever has had the fewest turns). A thread whose turn it is not waits
    at its next statement, so a run is the same every time. A thread that
    asks for a lock while another connection holds it gets no turn until
    that lock is free."""

    def __init__(self, db, order):
        self.db = db
        self.order = list(order)
        self.changed = threading.Condition()
        self.waiting = {}  # thread name -> "turn", or the key of the lock it waits for
        self.live = set()
        self.current = None
        self.turns = {}
        self.errors = []
        self.stuck = False
        self.waited_for_the_lock = 0  # times a thread asked for the lock while another connection held it
        db.schedule = self

    def run(self, seeders):
        """`seeders`: thread name -> the function it runs. Returns once all have ended."""
        self.live = set(seeders)
        self.turns = dict.fromkeys(seeders, 0)
        threads = [threading.Thread(target=self._thread, args=(name, run), name=name, daemon=True) for name, run in seeders.items()]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        assert not any(thread.is_alive() for thread in threads), "a seeder did not end"
        assert not self.stuck, "every seeder waited for a lock"

    def _thread(self, name, run):
        try:
            run()
        except BaseException as error:  # noqa: BLE001
            self.errors.append((name, error))
        finally:
            with self.changed:
                self.live.discard(name)
                if self.current == name:
                    self.current = None
                self._pick()

    def _pick(self):
        if self.current is not None or not self.live or not self.live <= set(self.waiting):
            return
        able = sorted(n for n in self.live if self.waiting[n] == "turn" or self.waiting[n] not in self.db.locks)
        if not able:
            self.stuck = True
        else:
            while self.order and self.order[0] not in able:
                self.order.pop(0)
            self.current = self.order.pop(0) if self.order else min(able, key=lambda n: self.turns[n])
            self.turns[self.current] += 1
        self.changed.notify_all()

    def turn(self, state="turn"):
        """Called by a seeder's thread before each statement: the turn it had is over, wait for the next."""
        name = threading.current_thread().name
        with self.changed:
            if self.current == name:
                self.current = None
            self.waiting[name] = state
            self._pick()
            if not self.changed.wait_for(lambda: self.current == name or self.stuck, timeout=30) or self.stuck:
                raise RuntimeError("the schedule stopped")
            del self.waiting[name]


class Cursor:
    def __init__(self, conn):
        self.conn = conn
        self.db = conn.db
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def execute(self, sql, params=()):
        if self.db.schedule and threading.current_thread().name in self.db.schedule.live:
            self.db.schedule.turn()
        if self.conn.closed:
            raise ConnectionError("the connection is closed")
        try:
            self._execute(" ".join(sql.split()), params)
        except AssertionError as refused:
            self.db.refused.append(str(refused))
            raise

    def _execute(self, text, params):
        db, conn = self.db, self.conn
        if text == "SELECT to_regclass(%s)":
            name = params[0].removeprefix("public.")
            self.rows = [(name if name in db.tables else None,)]
        elif text == "SELECT 1 FROM function WHERE id = %s":
            self.rows = [(1,)] if params[0] in db.functions else []
        elif text == "UPDATE function SET content = %s, updated_at = %s WHERE id = %s":
            content, now, function_id = params
            db.functions[function_id].update(content=content, updated_at=now)
        elif text == "SELECT id FROM \"user\" WHERE role = 'admin' ORDER BY created_at LIMIT 1":
            self.rows = [(db.admins[0],)] if db.admins else []
        elif text.startswith(
            "INSERT INTO function (id, user_id, name, type, content, meta, created_at, updated_at, valves, is_active, is_global) VALUES (%s, %s, %s, '"
        ):
            kind = text.split("VALUES (%s, %s, %s, '", 1)[1].split("'", 1)[0]
            assert text.endswith(", %s, %s, %s, %s, %s, true, true)")
            function_id, owner, name, content, meta, created, updated, valves = params
            if function_id in db.functions:
                raise UniqueViolation("function_pkey")
            db.functions[function_id] = dict(
                user_id=owner, name=name, type=kind, content=content, meta=json.loads(meta),
                created_at=created, updated_at=updated, valves=json.loads(valves), is_active=True, is_global=True,
            )  # fmt: skip
        elif text == "BEGIN ISOLATION LEVEL READ COMMITTED":
            assert conn.pending is None, "a transaction inside a transaction"
            conn.pending = {}
        elif text == "SET LOCAL lock_timeout = '30s'":
            assert conn.pending is not None, "SET LOCAL outside a transaction sets nothing"
            conn.lock_timeout = True
        elif text == "SELECT pg_advisory_xact_lock(%s)":
            assert conn.pending is not None, "outside a transaction the lock ends with its own statement"
            assert conn.lock_timeout, "a wait for the lock with no end"
            db.lock_keys.add(params[0])
            key = params[0]
            if db.locks.get(key, conn) is not conn:
                assert db.schedule, "another connection holds the lock and nothing here would end its transaction"
                db.schedule.waited_for_the_lock += 1
                while key in db.locks:
                    db.schedule.turn(key)
            db.locks[key] = conn
        elif text == "COMMIT":
            assert conn.pending is not None, "nothing to commit"
            conn.end(commit=True)
        elif text == "ROLLBACK":
            conn.end(commit=False)
        elif text == "SELECT value FROM config WHERE key = %s":
            assert conn in db.locks.values(), f"{params[0]} read by a connection that holds no lock"
            rows = {**db.config, **(conn.pending or {})}
            self.rows = [(json.loads(json.dumps(rows[params[0]])),)] if params[0] in rows else []
        elif text == (
            "INSERT INTO config (key, value, updated_at) VALUES (%s, %s, %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at"
        ):
            assert conn in db.locks.values(), f"{params[0]} written by a connection that holds no lock"
            db.config_writes.append((threading.current_thread().name, params[0]))
            conn.pending[params[0]] = json.loads(params[1])
        else:
            raise AssertionError(f"a statement the double does not know: {text}")


def _seeder(name, monkeypatch, tmp_path, db, content="# first version\n", **env):
    """The module with its file, its database and its clock replaced."""
    module = _load(name, monkeypatch, DATABASE_URL="postgresql://u:p@db.example.com:5432/owui", **env)
    source = tmp_path / f"{name}.txt"
    source.write_text(content)
    monkeypatch.setattr(module, "PIPE_PATH" if name == "seed" else "FILTER_PATH", str(source))
    monkeypatch.setattr(module, "connect", db.connect)
    clock = {"now": 1000.0, "slept": []}

    def sleep(seconds):
        clock["slept"].append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(module.time, "sleep", sleep)
    monkeypatch.setattr(module.time, "time", lambda: clock["now"])
    return module, source, clock


# ── pipe/metering_seed.py ───────────────────────────────────────────────────


def test_the_metering_seeder_does_nothing_unless_metering_is_on(monkeypatch, tmp_path):
    for value in (None, "false", ""):
        db = Database()
        env = {} if value is None else {"METERING_ENABLED": value}
        module, _, _ = _seeder("metering_seed", monkeypatch, tmp_path, db, **env)
        module.main()
        assert db.connections == 0 and db.functions == {}


def test_the_metering_seeder_installs_a_global_active_filter(monkeypatch, tmp_path):
    db = Database()
    db.admins = ["admin-1", "admin-2"]
    module, _, _ = _seeder("metering_seed", monkeypatch, tmp_path, db, METERING_ENABLED="true")
    module.main()
    assert set(db.functions) == {"metering"}
    row = db.functions["metering"]
    assert (row["type"], row["is_active"], row["is_global"]) == ("filter", True, True)
    assert (row["user_id"], row["name"], row["content"], row["valves"]) == ("admin-1", "Usage Metering", "# first version\n", {})


def test_the_metering_seeder_owner_is_system_before_any_admin_exists(monkeypatch, tmp_path):
    db = Database()
    module, _, _ = _seeder("metering_seed", monkeypatch, tmp_path, db, METERING_ENABLED="True")
    module.main()
    assert db.functions["metering"]["user_id"] == "system"


def test_a_second_metering_seed_changes_the_content_and_nothing_an_admin_set(monkeypatch, tmp_path):
    db = Database()
    module, source, clock = _seeder("metering_seed", monkeypatch, tmp_path, db, METERING_ENABLED="true")
    module.main()
    row = db.functions["metering"]
    # what an administrator did since
    row.update(valves={"WARN_SNOOZE_SECONDS": 60}, is_active=False, name="Renamed", user_id="admin-7")
    before = dict(row)

    clock["now"] += 500
    module.main()  # the same file again: only the row's time moves
    assert db.functions == {"metering": {**before, "updated_at": before["updated_at"] + 500}}

    source.write_text("# second version\n")
    clock["now"] += 500
    module.main()
    assert db.functions == {
        "metering": {**before, "content": "# second version\n", "updated_at": before["updated_at"] + 1000}
    }


def test_the_metering_seeder_logs_the_hash_of_what_it_installs(monkeypatch, tmp_path, caplog):
    import hashlib
    import logging

    db = Database()
    module, _, _ = _seeder("metering_seed", monkeypatch, tmp_path, db, METERING_ENABLED="true")
    with caplog.at_level(logging.INFO):
        module.main()
    digest = hashlib.sha256(db.functions["metering"]["content"].encode()).hexdigest()
    assert f"filter content sha256={digest}" in [r.getMessage() for r in caplog.records]


def test_the_metering_seeder_waits_for_the_database_and_the_migrations(monkeypatch, tmp_path):
    db = Database(tables=())
    db.fail_connects = 2
    module, _, clock = _seeder("metering_seed", monkeypatch, tmp_path, db, METERING_ENABLED="true")
    real_sleep = module.time.sleep

    def sleep(seconds):
        real_sleep(seconds)
        if len(clock["slept"]) == 4:
            db.tables.add("function")
            db.tables.add("user")

    monkeypatch.setattr(module.time, "sleep", sleep)
    module.main()
    assert clock["slept"] == [10, 10, 10, 10]  # two refused connections, two looks at a database with no table
    assert set(db.functions) == {"metering"}


def test_the_metering_seeder_gives_up_without_raising(monkeypatch, tmp_path):
    db = Database()
    db.fail_connects = 10**6
    module, _, clock = _seeder("metering_seed", monkeypatch, tmp_path, db, METERING_ENABLED="true")
    module.main()
    assert db.functions == {}
    assert sum(clock["slept"]) == module.WAIT_SECONDS == 600


# ── pipe/seed.py ────────────────────────────────────────────────────────────


def _gateway_connections(db):
    urls = db.config["openai.api_base_urls"]
    configs = db.config["openai.api_configs"]
    return [(i, configs[str(i)]) for i, url in enumerate(urls) if url == f"{GATEWAY}/v1"]


def test_the_seeder_installs_the_pipe_and_the_two_connections(monkeypatch, tmp_path):
    db = Database()
    module, _, _ = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY + "/")
    module.main()
    row = db.functions["gateway_anthropic"]
    assert (row["type"], row["is_active"], row["is_global"], row["user_id"]) == ("pipe", True, True, "system")
    assert row["content"] == "# first version\n"
    assert db.config["openai.enable"] is True
    assert db.config["openai.api_base_urls"] == [f"{GATEWAY}/v1"] * 2
    assert db.config["openai.api_keys"] == ["", ""]
    chat, responses = (conf for _, conf in _gateway_connections(db))
    assert (chat["prefix_id"], chat["auth_type"], chat["headers"]) == ("gw", "system_oauth", {"x-models-flavor": "chat_completions"})
    assert "api_type" not in chat
    assert (responses["prefix_id"], responses["auth_type"], responses["api_type"], responses["headers"]) == (
        "gwr", "system_oauth", "responses", {"x-models-flavor": "responses"},
    )  # fmt: skip


def test_a_second_seed_adds_no_connection_and_keeps_what_an_admin_set(monkeypatch, tmp_path):
    db = Database()
    module, source, clock = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY)
    module.main()
    # what an administrator did since: a model list on one connection, a valve, the pipe switched off
    db.config["openai.api_configs"]["0"]["model_ids"] = ["only-this"]
    db.functions["gateway_anthropic"].update(valves={"MODEL_FILTER": "x"}, is_active=False)
    config_before = json.loads(json.dumps(db.config))
    function_before = dict(db.functions["gateway_anthropic"])

    clock["now"] += 500
    module.main()  # the same file again: only the row's time moves
    assert db.config == config_before
    assert db.functions == {"gateway_anthropic": {**function_before, "updated_at": function_before["updated_at"] + 500}}

    source.write_text("# second version\n")
    module.main()
    assert db.config == config_before
    assert db.functions["gateway_anthropic"] == {
        **function_before, "content": "# second version\n", "updated_at": function_before["updated_at"] + 500,
    }  # fmt: skip


def test_the_seeder_adds_its_connections_after_the_admins_own(monkeypatch, tmp_path):
    db = Database()
    db.config = {
        "openai.api_base_urls": ["https://other.example.com/v1"],
        "openai.api_keys": ["k"],
        "openai.api_configs": {"0": {"enable": True, "prefix_id": "other"}},
    }
    module, _, _ = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY)
    module.main()
    module.main()
    assert db.config["openai.api_base_urls"] == ["https://other.example.com/v1", f"{GATEWAY}/v1", f"{GATEWAY}/v1"]
    assert db.config["openai.api_keys"] == ["k", "", ""]
    assert db.config["openai.api_configs"]["0"] == {"enable": True, "prefix_id": "other"}
    assert [(i, conf["prefix_id"]) for i, conf in _gateway_connections(db)] == [(1, "gw"), (2, "gwr")]


def test_the_seeder_puts_back_only_the_connection_that_is_missing(monkeypatch, tmp_path):
    db = Database()
    module, _, _ = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY)
    module.main()
    # an administrator removed the Responses connection
    db.config["openai.api_base_urls"].pop()
    db.config["openai.api_keys"].pop()
    del db.config["openai.api_configs"]["1"]
    module.main()
    assert [(i, conf["prefix_id"]) for i, conf in _gateway_connections(db)] == [(0, "gw"), (1, "gwr")]


def test_without_a_gateway_url_the_seeder_installs_the_pipe_alone(monkeypatch, tmp_path):
    db = Database()
    module, _, _ = _seeder("seed", monkeypatch, tmp_path, db)
    module.main()
    assert set(db.functions) == {"gateway_anthropic"} and db.config == {}


def test_the_seeder_waits_for_the_config_table_without_writing_the_pipe_twice(monkeypatch, tmp_path):
    db = Database(tables=("function", "user"))
    module, _, clock = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY)
    real_sleep = module.time.sleep
    updated = []

    def sleep(seconds):
        updated.append(db.functions["gateway_anthropic"]["updated_at"])
        real_sleep(seconds)
        if len(clock["slept"]) == 3:
            db.tables.add("config")

    monkeypatch.setattr(module.time, "sleep", sleep)
    module.main()
    assert clock["slept"] == [10, 10, 10]
    assert db.functions["gateway_anthropic"]["updated_at"] == updated[0] == 1000  # written once, on the first look
    assert len(_gateway_connections(db)) == 2


def test_the_seeder_gives_up_without_raising(monkeypatch, tmp_path):
    db = Database(tables=())
    module, _, clock = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY)
    module.main()
    assert db.functions == {} and db.config == {}
    assert sum(clock["slept"]) == 600


@pytest.mark.parametrize("name", ["seed", "metering_seed"])
def test_each_seeder_closes_every_connection_it_opens(name, monkeypatch, tmp_path):
    db = Database(tables=("user",))
    opened = []
    module, _, clock = _seeder(name, monkeypatch, tmp_path, db, METERING_ENABLED="true")
    real_sleep = module.time.sleep

    def connect():
        opened.append(db.connect())
        return opened[-1]

    def sleep(seconds):
        real_sleep(seconds)
        db.tables.update({"function", "config"})

    monkeypatch.setattr(module, "connect", connect)
    monkeypatch.setattr(module.time, "sleep", sleep)
    module.main()
    assert len(opened) == 2 and all(connection.closed for connection in opened)


@pytest.mark.parametrize("name", ["seed", "metering_seed"])
@pytest.mark.parametrize(
    "url, expected",
    [
        (
            "postgresql://owui:p%40ss%2Fw%3Ard@db.example.com:6432/openwebui",
            dict(host="db.example.com", port=6432, user="owui", password="p@ss/w:rd", dbname="openwebui"),
        ),
        (
            "postgresql://us%20er:pw@db.example.com/owui",
            dict(host="db.example.com", port=5432, user="us er", password="pw", dbname="owui"),
        ),
    ],
)
def test_each_seeder_connects_with_what_the_database_url_says(name, url, expected, monkeypatch):
    asked = []
    psycopg2 = types.ModuleType("psycopg2")
    psycopg2.connect = lambda **kwargs: asked.append(kwargs) or "connection"
    monkeypatch.setitem(sys.modules, "psycopg2", psycopg2)
    module = _load(name, monkeypatch, DATABASE_URL=url)
    assert module.connect() == "connection"
    assert asked == [expected]


def test_the_double_refuses_a_statement_it_does_not_know():
    with pytest.raises(AssertionError):
        Cursor(Connection(Database())).execute("DELETE FROM function")
