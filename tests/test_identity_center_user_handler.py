# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The Identity Center demo-user custom resource deletes only its own user
(audit 04/#9).

The handler used to call DeleteUser on whatever PhysicalResourceId the event
named, so anything able to invoke the function could delete any user in the
identity store. It now looks up the fixed demo user name and deletes that
user only when its id is the one recorded at create time; a user that
already existed is adopted and never deleted. Run against the inline handler
source with a fake boto3 (no AWS calls).
"""
from __future__ import annotations

import sys
import types

import pytest

from stacks.adt_identity_center_stack import ADOPTED_PREFIX, DEMO_USERNAME, ADTIdentityCenterStack

_ENV = {"IDENTITY_STORE_ID": "d-1111111111",
        "INSTANCE_ARN": "arn:aws:sso:::instance/ssoins-1111111111111111",
        "ACCOUNT_ID": "111122223333",
        "PERMISSION_SET_ARN": "arn:aws:sso:::permissionSet/ssoins-1/ps-1"}


class _NotFound(Exception):
    pass


class _FakeIdentityStore:
    def __init__(self, users: dict[str, str]):
        self.users = dict(users)  # user name -> user id
        self.deleted: list[str] = []
        self.exceptions = types.SimpleNamespace(ResourceNotFoundException=_NotFound)

    def list_users(self, IdentityStoreId, Filters):
        name = Filters[0]["AttributeValue"]
        return {"Users": [{"UserId": self.users[name]}] if name in self.users else []}

    def create_user(self, IdentityStoreId, UserName, **_):
        self.users[UserName] = f"created-{UserName}"
        return {"UserId": self.users[UserName]}

    def delete_user(self, IdentityStoreId, UserId):
        self.deleted.append(UserId)


class _FakeSsoAdmin:
    def __init__(self):
        self.exceptions = types.SimpleNamespace(ConflictException=type("Conflict", (Exception,), {}))
        self.assigned: list[str] = []

    def create_account_assignment(self, PrincipalId, **_):
        self.assigned.append(PrincipalId)


def _handler(monkeypatch, store: _FakeIdentityStore):
    admin = _FakeSsoAdmin()
    fake = types.ModuleType("boto3")
    fake.client = lambda name: store if name == "identitystore" else admin
    monkeypatch.setitem(sys.modules, "boto3", fake)
    for key, value in _ENV.items():
        monkeypatch.setenv(key, value)
    namespace: dict = {}
    code = ADTIdentityCenterStack._get_user_lambda_code(None)
    exec(compile(code, "identity_center_user_handler", "exec"), namespace)  # nosec B102 - our own inline handler source
    return namespace["handler"], admin


def test_delete_never_deletes_a_user_the_event_names(monkeypatch):
    store = _FakeIdentityStore({DEMO_USERNAME: "u-demo", "alice": "u-alice"})
    handler, _ = _handler(monkeypatch, store)
    handler({"RequestType": "Delete", "PhysicalResourceId": "u-alice"}, None)
    assert store.deleted == []


def test_delete_removes_the_user_it_created(monkeypatch):
    store = _FakeIdentityStore({})
    handler, admin = _handler(monkeypatch, store)
    created = handler({"RequestType": "Create", "ResourceProperties": {}}, None)
    assert created["PhysicalResourceId"] == f"created-{DEMO_USERNAME}"
    assert admin.assigned == [f"created-{DEMO_USERNAME}"]
    handler({"RequestType": "Delete", "PhysicalResourceId": created["PhysicalResourceId"]}, None)
    assert store.deleted == [f"created-{DEMO_USERNAME}"]


def test_an_existing_user_is_adopted_and_kept(monkeypatch):
    store = _FakeIdentityStore({DEMO_USERNAME: "u-preexisting"})
    handler, admin = _handler(monkeypatch, store)
    created = handler({"RequestType": "Create", "ResourceProperties": {}}, None)
    assert created["PhysicalResourceId"] == ADOPTED_PREFIX + "u-preexisting"
    assert admin.assigned == ["u-preexisting"]
    handler({"RequestType": "Delete", "PhysicalResourceId": created["PhysicalResourceId"]}, None)
    assert store.deleted == []


def test_update_keeps_the_physical_id(monkeypatch):
    """A changed physical id makes CloudFormation delete the old one."""
    store = _FakeIdentityStore({DEMO_USERNAME: "u-demo"})
    handler, _ = _handler(monkeypatch, store)
    updated = handler({"RequestType": "Update", "PhysicalResourceId": "u-demo",
                       "ResourceProperties": {}}, None)
    assert updated["PhysicalResourceId"] == "u-demo"


def test_the_event_cannot_choose_the_user_name(monkeypatch):
    store = _FakeIdentityStore({"alice": "u-alice"})
    handler, admin = _handler(monkeypatch, store)
    handler({"RequestType": "Create", "ResourceProperties": {"Username": "alice"}}, None)
    assert admin.assigned == [f"created-{DEMO_USERNAME}"]


@pytest.mark.parametrize("deleted_name", [DEMO_USERNAME])
def test_a_replaced_user_is_not_deleted_by_the_old_id(monkeypatch, deleted_name):
    """The demo user was recreated out of band: the old id is not the
    current user's, so nothing is deleted."""
    store = _FakeIdentityStore({deleted_name: "u-new"})
    handler, _ = _handler(monkeypatch, store)
    handler({"RequestType": "Delete", "PhysicalResourceId": "u-old"}, None)
    assert store.deleted == []
