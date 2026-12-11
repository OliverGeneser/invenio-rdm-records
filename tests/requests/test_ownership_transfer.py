# SPDX-FileCopyrightText: 2026 CERN.
# SPDX-License-Identifier: MIT

"""Tests for ownership transfer requests."""

import pytest
from invenio_access.permissions import system_identity
from invenio_access.utils import get_identity
from invenio_requests.proxies import current_requests_service
from marshmallow import ValidationError

from invenio_rdm_records.requests import OwnershipTransfer


def _get_owner_identity(record):
    """Get owner identity for a record."""
    user = record.parent.access.owned_by.resolve()
    return get_identity(user)


@pytest.fixture()
def receiver_user(UserFixture, app, db):
    """Receiver that opts in to ownership transfers (public profile)."""
    u = UserFixture(
        email="receiver@inveniosoftware.org",
        password="receiver",
        preferences={
            "visibility": "public",
            "email_visibility": "restricted",
            "accept_ownership_transfers": True,
            "notifications": {"enabled": True},
        },
        active=True,
        confirmed=True,
    )
    u.create(app, db)
    return u


@pytest.fixture()
def hidden_optin_user(UserFixture, app, db):
    """Hidden profile user (opt-in must stay off)."""
    u = UserFixture(
        email="hiddenoptin@inveniosoftware.org",
        password="hiddenoptin",
        preferences={
            "visibility": "restricted",
            "email_visibility": "restricted",
            "accept_ownership_transfers": False,
            "notifications": {"enabled": True},
        },
        active=True,
        confirmed=True,
    )
    u.create(app, db)
    return u


def test_hidden_profile_cannot_opt_in(app, db, hidden_optin_user):
    """Hidden profiles auto-clear the opt-in toggle instead of erroring."""
    user = hidden_optin_user.user
    user.preferences = {**user.preferences, "accept_ownership_transfers": True}
    assert (
        hidden_optin_user.user.preferences.get("accept_ownership_transfers")
        is False
    )


def test_setting_profile_hidden_disables_toggle(app, db, receiver_user):
    """Disabling + hiding at the same time succeeds with toggle off."""
    user = receiver_user.user
    assert user.preferences.get("accept_ownership_transfers") is True
    user.preferences = {**user.preferences, "visibility": "restricted"}
    assert receiver_user.user.preferences.get("visibility") == "restricted"
    assert (
        receiver_user.user.preferences.get("accept_ownership_transfers")
        is False
    )


def test_ownership_transfer_requires_public_profile(
    app, minimal_record, record_factory, hidden_optin_user
):
    """Creation is rejected when receiver profile is hidden."""
    app.config["RDM_OWNERSHIP_TRANSFER_ENABLED"] = True
    record = record_factory.create_record(minimal_record)
    identity = _get_owner_identity(record)

    with pytest.raises(ValidationError):
        current_requests_service.create(
            system_identity,
            request_type=OwnershipTransfer,
            topic=record,
            creator=identity.user,
            receiver=hidden_optin_user.user,
            data={},
        )


@pytest.fixture()
def optout_user(UserFixture, app, db):
    """Receiver that does NOT opt in (default off)."""
    u = UserFixture(
        email="optout@inveniosoftware.org",
        password="optout",
        active=True,
        confirmed=True,
    )
    u.create(app, db)
    return u


def test_ownership_transfer_disabled_by_default(
    app, minimal_record, record_factory, receiver_user
):
    """Creation is rejected when the feature flag is off."""
    # Flag defaults to False; ensure off.
    app.config["RDM_OWNERSHIP_TRANSFER_ENABLED"] = False
    record = record_factory.create_record(minimal_record)
    identity = _get_owner_identity(record)

    with pytest.raises(ValidationError):
        current_requests_service.create(
            system_identity,
            request_type=OwnershipTransfer,
            topic=record,
            creator=identity.user,
            receiver=receiver_user.user,
            data={},
        )


def test_ownership_transfer_requires_optin(
    app, minimal_record, record_factory, optout_user
):
    """Creation is rejected when receiver has not opted in."""
    app.config["RDM_OWNERSHIP_TRANSFER_ENABLED"] = True
    record = record_factory.create_record(minimal_record)
    identity = _get_owner_identity(record)

    # Default must be opt-out.
    assert optout_user.user.preferences.get("accept_ownership_transfers", False) is False

    with pytest.raises(ValidationError):
        current_requests_service.create(
            system_identity,
            request_type=OwnershipTransfer,
            topic=record,
            creator=identity.user,
            receiver=optout_user.user,
            data={},
        )


def test_ownership_transfer_record_flow(
    app, minimal_record, record_factory, receiver_user
):
    """Create, submit and accept a record ownership transfer."""
    app.config["RDM_OWNERSHIP_TRANSFER_ENABLED"] = True
    record = record_factory.create_record(minimal_record)
    identity = _get_owner_identity(record)
    old_owner_id = record.parent.access.owned_by.owner_id

    assert str(old_owner_id) != str(receiver_user.user.id)

    req = current_requests_service.create(
        system_identity,
        request_type=OwnershipTransfer,
        topic=record,
        creator=identity.user,
        receiver=receiver_user.user,
        data={},
    )._record
    assert req.status == "created"

    req = current_requests_service.execute_action(
        identity, req.id, "submit"
    )._record
    assert req.status == "submitted"

    # Receiver accepts.
    receiver_identity = get_identity(receiver_user.user)
    req = current_requests_service.execute_action(
        receiver_identity, req.id, "accept"
    )._record
    assert req.status == "accepted"

    # Ownership was transferred.
    updated = req.topic.resolve()
    assert str(updated.parent.access.owned_by.owner_id) == str(
        receiver_user.user.id
    )
