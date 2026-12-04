# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The Projects provisioner against a faked Projects endpoint (no AWS).

The fake stands where `_urlopen_https` is, so the handler's own request
building, signing and response parsing run as they do in the Lambda.
"""

import importlib.util
import io
import json
import logging
import pathlib
import sys
import urllib.error
import urllib.parse

import pytest

HERE = pathlib.Path(__file__).resolve().parent
PREFIX = "dev-owui-metering-"
REGION = "us-east-1"


def _load():
    spec = importlib.util.spec_from_file_location(
        "projects_provisioner", HERE.parent / "projects-provisioner" / "index.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["projects_provisioner"] = mod
    spec.loader.exec_module(mod)
    return mod


prov = _load()


class _Response:
    def __init__(self, body: dict):
        self.status = 200
        self._raw = json.dumps(body).encode()

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeProjects:
    """In-memory Projects API: list, create, archive. Names are not unique."""

    def __init__(self):
        self.projects: list[dict] = []
        self.calls: list[tuple[str, str]] = []
        self.fail: dict[tuple[str, str], int | Exception] = {}

    def add(self, name: str, status: str = "active") -> str:
        pid = f"proj_{len(self.projects) + 1}"
        self.projects.append({"id": pid, "name": name, "status": status})
        return pid

    def status_of(self, pid: str) -> str:
        return next(p["status"] for p in self.projects if p["id"] == pid)

    def active(self) -> set[str]:
        return {p["name"] for p in self.projects if p["status"] == "active"}

    def by_name(self, name: str) -> list[dict]:
        return [p for p in self.projects if p["name"] == name]

    def created(self) -> int:
        return sum(1 for m, p in self.calls if m == "POST" and p == "/v1/organization/projects")

    def urlopen(self, req, timeout):
        parts = urllib.parse.urlsplit(req.full_url)
        assert parts.scheme == "https" and parts.hostname == f"bedrock-mantle.{REGION}.api.aws"
        assert req.get_header("Authorization", "").startswith("AWS4-HMAC-SHA256")
        method, path = req.get_method(), parts.path
        self.calls.append((method, path))
        failure = self.fail.get((method, path))
        if isinstance(failure, Exception):
            raise failure
        if failure:
            raise urllib.error.HTTPError(
                req.full_url, failure, "error", {}, io.BytesIO(b'{"error": {"message": "refused"}}')
            )
        if method == "GET" and path == "/v1/organization/projects":
            return _Response({"object": "list", "data": [dict(p) for p in self.projects]})
        if method == "POST" and path == "/v1/organization/projects":
            body = json.loads(req.data)
            pid = self.add(body["name"])
            self.projects[-1]["tags"] = body["tags"]
            return _Response(dict(self.projects[-1], id=pid))
        if method == "POST" and path.endswith("/archive"):
            pid = path.split("/")[-2]
            for p in self.projects:
                if p["id"] == pid:
                    p["status"] = "archived"
                    return _Response(dict(p))
        raise AssertionError(f"unexpected call {method} {path}")


@pytest.fixture
def api(monkeypatch):
    fake = FakeProjects()
    monkeypatch.setattr(prov, "_urlopen_https", fake.urlopen)
    return fake


def _props(groups, prefix=PREFIX):
    return {"Groups": json.dumps(groups), "NamePrefix": prefix, "Region": REGION, "AppTag": "open-webui-sample"}


def _event(request_type, groups, *, old_groups=None, prefix=PREFIX, old_prefix=None):
    event = {"RequestType": request_type, "ResourceProperties": _props(groups, prefix)}
    if request_type != "Create":
        event["PhysicalResourceId"] = f"metering-projects-{prefix}"
    if old_groups is not None:
        event["OldResourceProperties"] = _props(old_groups, old_prefix or prefix)
    return event


def _mapping(result):
    return json.loads(result["Data"]["ProjectMapJson"])


def test_create_makes_one_project_per_group_and_the_catch_all(api):
    result = prov.handler(_event("Create", ["admins", "basic-users"]), None)

    assert result["PhysicalResourceId"] == f"metering-projects-{PREFIX}"
    mapping = _mapping(result)
    assert list(mapping) == ["admins", "basic-users", "*"]
    assert {p["id"]: p["name"] for p in api.projects} == {
        mapping["admins"]: f"{PREFIX}admins",
        mapping["basic-users"]: f"{PREFIX}basic-users",
        mapping["*"]: f"{PREFIX}unassigned",
    }
    assert api.by_name(f"{PREFIX}admins")[0]["tags"] == {"App": "open-webui-sample", "CostCenter": "admins"}
    assert api.by_name(f"{PREFIX}unassigned")[0]["tags"]["CostCenter"] == "unassigned"


def test_a_second_create_finds_the_projects_and_makes_none(api):
    first = _mapping(prov.handler(_event("Create", ["admins", "basic-users"]), None))
    made = api.created()

    second = _mapping(prov.handler(_event("Create", ["admins", "basic-users"]), None))

    assert second == first
    assert api.created() == made == 3
    assert len(api.projects) == 3


def test_create_reuses_the_active_project_when_an_archived_one_has_its_name(api):
    # Listed after the active one: the archived project must not shadow it.
    live = api.add(f"{PREFIX}admins")
    api.add(f"{PREFIX}admins", status="archived")

    mapping = _mapping(prov.handler(_event("Create", ["admins"]), None))

    assert mapping["admins"] == live
    assert len(api.by_name(f"{PREFIX}admins")) == 2


def test_create_makes_a_new_project_when_the_name_is_only_archived(api):
    old = api.add(f"{PREFIX}admins", status="archived")

    mapping = _mapping(prov.handler(_event("Create", ["admins"]), None))

    assert mapping["admins"] != old
    assert api.status_of(mapping["admins"]) == "active"
    assert api.status_of(old) == "archived"


def test_create_fails_when_the_list_or_a_create_is_refused(api):
    api.fail[("GET", "/v1/organization/projects")] = 403
    with pytest.raises(RuntimeError, match="list projects failed: 403"):
        prov.handler(_event("Create", ["admins"]), None)

    api.fail = {("POST", "/v1/organization/projects"): 400}
    with pytest.raises(RuntimeError, match=f"create project {PREFIX}admins failed: 400"):
        prov.handler(_event("Create", ["admins"]), None)


def test_update_adds_a_group_and_leaves_a_removed_groups_project_active(api, caplog):
    before = _mapping(prov.handler(_event("Create", ["admins", "basic-users"]), None))

    with caplog.at_level(logging.WARNING):
        result = prov.handler(
            _event("Update", ["admins", "power-users"], old_groups=["admins", "basic-users"]), None
        )

    after = _mapping(result)
    assert result["PhysicalResourceId"] == f"metering-projects-{PREFIX}"
    assert list(after) == ["admins", "power-users", "*"]
    assert after["admins"] == before["admins"] and after["*"] == before["*"]
    assert api.status_of(after["power-users"]) == "active"
    # The removed group's project is out of the map, still active, and named.
    assert before["basic-users"] not in after.values()
    assert api.status_of(before["basic-users"]) == "active"
    assert not any(path.endswith("/archive") for _, path in api.calls)
    left = [r.getMessage() for r in caplog.records if "left the configuration" in r.getMessage()]
    assert len(left) == 1 and f"{PREFIX}basic-users" in left[0]


def test_update_with_the_same_groups_warns_of_nothing(api, caplog):
    prov.handler(_event("Create", ["admins"]), None)
    with caplog.at_level(logging.WARNING):
        prov.handler(_event("Update", ["admins"], old_groups=["admins"]), None)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_delete_archives_its_own_projects_and_no_other_of_the_same_prefix(api):
    mapping = _mapping(prov.handler(_event("Create", ["admins", "basic-users"]), None))
    foreign = [
        api.add(f"{PREFIX}finance"),  # made by hand, same prefix
        api.add(f"{PREFIX}admins-eu"),  # extends one of this resource's names
        api.add(f"{PREFIX}blue-owui-metering-admins"),  # a deployment whose prefix extends this one
        api.add("owui-metering-admins"),  # a deployment with no environment prefix
    ]

    result = prov.handler(_event("Delete", ["admins", "basic-users"]), None)

    assert result == {"PhysicalResourceId": f"metering-projects-{PREFIX}"}
    assert [api.status_of(pid) for pid in mapping.values()] == ["archived"] * 3
    assert [api.status_of(pid) for pid in foreign] == ["active"] * 4
    archived = [path for method, path in api.calls if path.endswith("/archive")]
    assert sorted(archived) == sorted(f"/v1/organization/projects/{pid}/archive" for pid in mapping.values())


def test_delete_leaves_the_project_of_a_group_removed_by_an_earlier_update(api):
    before = _mapping(prov.handler(_event("Create", ["admins", "basic-users"]), None))
    prov.handler(_event("Update", ["admins"], old_groups=["admins", "basic-users"]), None)

    prov.handler(_event("Delete", ["admins"]), None)

    assert api.active() == {f"{PREFIX}basic-users"}
    assert api.status_of(before["admins"]) == "archived"


def test_delete_of_an_old_prefix_archives_that_prefixs_projects_only(api):
    # A changed prefix is a new physical id: CloudFormation then deletes the
    # old resource with the old properties.
    old = _mapping(prov.handler(_event("Create", ["admins"], prefix="a-owui-metering-"), None))
    new = _mapping(
        prov.handler(
            _event("Update", ["admins"], old_groups=["admins"], prefix="b-owui-metering-",
                   old_prefix="a-owui-metering-"),
            None,
        )
    )
    assert set(new.values()).isdisjoint(old.values())

    event = _event("Delete", ["admins"], prefix="a-owui-metering-")
    assert prov.handler(event, None) == {"PhysicalResourceId": "metering-projects-a-owui-metering-"}

    assert [api.status_of(pid) for pid in old.values()] == ["archived"] * 2
    assert [api.status_of(pid) for pid in new.values()] == ["active"] * 2


def test_delete_does_not_archive_twice(api):
    mapping = _mapping(prov.handler(_event("Create", ["admins"]), None))
    prov.handler(_event("Delete", ["admins"]), None)
    api.calls.clear()

    prov.handler(_event("Delete", ["admins"]), None)

    assert api.calls == [("GET", "/v1/organization/projects")]
    assert [api.status_of(pid) for pid in mapping.values()] == ["archived"] * 2


def test_delete_ends_when_the_list_fails_and_names_what_it_left(api, caplog):
    mapping = _mapping(prov.handler(_event("Create", ["admins"]), None))
    api.fail[("GET", "/v1/organization/projects")] = 500

    with caplog.at_level(logging.WARNING):
        result = prov.handler(_event("Delete", ["admins"]), None)

    assert result == {"PhysicalResourceId": f"metering-projects-{PREFIX}"}
    assert [api.status_of(pid) for pid in mapping.values()] == ["active"] * 2
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert f"{PREFIX}admins" in text and f"{PREFIX}unassigned" in text and "500" in text


@pytest.mark.parametrize("failure", [403, TimeoutError("timed out")])
def test_delete_ends_when_an_archive_fails_and_still_archives_the_rest(api, caplog, failure):
    mapping = _mapping(prov.handler(_event("Create", ["admins", "basic-users"]), None))
    api.fail[("POST", f"/v1/organization/projects/{mapping['admins']}/archive")] = failure

    with caplog.at_level(logging.WARNING):
        result = prov.handler(_event("Delete", ["admins", "basic-users"]), None)

    assert result == {"PhysicalResourceId": f"metering-projects-{PREFIX}"}
    assert api.status_of(mapping["admins"]) == "active"
    assert api.status_of(mapping["basic-users"]) == "archived"
    assert api.status_of(mapping["*"]) == "archived"
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert f"{PREFIX}admins" in warnings[0] and mapping["admins"] in warnings[0]


def test_an_unknown_request_type_is_refused(api):
    with pytest.raises(ValueError, match="unexpected RequestType"):
        prov.handler(_event("Replace", ["admins"]), None)
    assert api.calls == []
