# SPDX-FileCopyrightText: 2026 CERN.
# SPDX-License-Identifier: MIT

"""Ownership transfer request for records and communities."""

from flask import current_app
from invenio_access.permissions import system_identity
from invenio_accounts.proxies import current_datastore
from invenio_communities.members.records.api import Member
from invenio_communities.members.records.models import MemberModel
from invenio_communities.proxies import current_communities
from invenio_drafts_resources.services.records.uow import ParentRecordCommitOp
from invenio_i18n import gettext
from invenio_i18n import lazy_gettext as _
from invenio_records_resources.services.uow import (
    IndexRefreshOp,
    RecordCommitOp,
    RecordIndexOp,
)
from invenio_requests.customizations import actions
from invenio_requests.proxies import current_requests_service
from invenio_search.api import dsl
from marshmallow import ValidationError

from invenio_rdm_records.proxies import current_rdm_records_service as records_service
from invenio_rdm_records.requests.base import BaseRequest


def _receiver_user_id(request):
    """Return the receiver user id as string, or None."""
    receiver = request.get("receiver") or {}
    return receiver.get("user")


def _user_accepts_ownership_transfers(user_id):
    """Return True if transfer requests may target the user.

    Requires both the ``accept_ownership_transfers`` opt-in and a public
    profile visibility. Hidden profiles cannot be targeted, so legacy
    hidden + opt-in combinations are treated as not accepting.
    """
    try:
        user = current_datastore.get_user_by_id(int(user_id))
    except (ValueError, TypeError):
        return False
    if user is None:
        return False
    prefs = getattr(user, "preferences", {}) or {}
    # `preferences` may be a dict-like; default to opt-out.
    try:
        return bool(prefs.get("accept_ownership_transfers", False)) and (
            prefs.get("visibility", "restricted") == "public"
        )
    except AttributeError:
        return False


def _is_record_topic(topic):
    """Return True if the resolved topic looks like an RDM record/draft."""
    return hasattr(topic, "parent") and hasattr(topic.parent, "access")


def _topic_title(topic):
    """Best-effort title for request titles."""
    try:
        metadata = getattr(topic, "metadata", {}) or {}
        if isinstance(metadata, dict):
            title = metadata.get("title")
            if title:
                return title
    except Exception:
        pass
    return None


def _existing_open_requests(topic_pid, topic_key):
    """Return open ownership-transfer requests for the given topic."""
    return current_requests_service.search(
        system_identity,
        extra_filter=dsl.Q(
            "bool",
            must=[
                dsl.Q("term", **{f"topic.{topic_key}": topic_pid}),
                dsl.Q("term", **{"type": OwnershipTransfer.type_id}),
                dsl.Q("term", **{"is_open": True}),
            ],
        ),
    )


class CreateAction(actions.CreateAction):
    """Create action with opt-in and ownership checks."""

    def execute(self, identity, uow):
        """Verify preconditions and create the request."""
        if not current_app.config.get("RDM_OWNERSHIP_TRANSFER_ENABLED", False):
            raise ValidationError(_("Ownership transfers are disabled."))

        receiver_id = _receiver_user_id(self.request)
        if not receiver_id:
            raise ValidationError(_("A receiving user is required."))

        # Prevent self-transfer.
        if str(receiver_id) == str(identity.id):
            raise ValidationError(
                _("You cannot transfer ownership to yourself.")
            )

        # Enforce receiver opt-in (off by default, public profile required)
        # to avoid transfers to random or hidden users. The toggle controls
        # whether a request can be created targeting the user in the first
        # place.
        if not _user_accepts_ownership_transfers(receiver_id):
            raise ValidationError(
                _(
                    "The selected user does not allow ownership transfer "
                    "requests. The user must have a public profile and enable "
                    "'Allow ownership transfer requests' in their profile "
                    "preferences before a request can be created targeting "
                    "them."
                )
            )

        topic = self.request.topic.resolve()

        if _is_record_topic(topic):
            # Only the current record owner can create a transfer.
            try:
                owner_id = topic.parent.access.owned_by.owner_id
            except Exception:
                owner_id = None
            if owner_id is None or str(owner_id) != str(identity.id):
                raise ValidationError(
                    _("Only the record owner can transfer ownership.")
                )

            topic_pid = topic.pid.pid_value if hasattr(topic, "pid") else None
            if topic_pid:
                existing = _existing_open_requests(topic_pid, "record")
                if existing.total > 0:
                    raise ValidationError(
                        _(
                            "An ownership transfer request for this record "
                            "already exists."
                        )
                    )

            title = _topic_title(topic)
            if title:
                self.request["title"] = gettext(
                    'Ownership transfer request for "%(record_title)s"',
                    record_title=title,
                )
            else:
                self.request["title"] = gettext("Ownership transfer request")
        else:
            # Assume community topic. Only a community owner can transfer.
            # Membership check is done via the model to avoid service
            # permission coupling here.
            try:
                community_id = getattr(topic, "id", None)
                is_owner = False
                if community_id is not None:
                    count = (
                        MemberModel.query.filter_by(
                            community_id=community_id,
                            user_id=int(identity.id),
                            active=True,
                            role="owner",
                        ).count()
                    )
                    is_owner = count > 0
            except Exception:
                is_owner = False

            if not is_owner:
                raise ValidationError(
                    _("Only a community owner can transfer ownership.")
                )

            topic_pid = str(getattr(topic, "id", ""))
            if topic_pid:
                existing = _existing_open_requests(topic_pid, "community")
                if existing.total > 0:
                    raise ValidationError(
                        _(
                            "An ownership transfer request for this community "
                            "already exists."
                        )
                    )

            title = _topic_title(topic)
            if title:
                self.request["title"] = gettext(
                    'Ownership transfer request for "%(community_title)s"',
                    community_title=title,
                )
            else:
                self.request["title"] = gettext("Ownership transfer request")

        super().execute(identity, uow)


class AcceptAction(actions.AcceptAction):
    """Accept action transferring ownership."""

    def execute(self, identity, uow, **kwargs):
        """Transfer ownership to the receiver."""
        if not current_app.config.get("RDM_OWNERSHIP_TRANSFER_ENABLED", False):
            raise ValidationError(_("Ownership transfers are disabled."))

        receiver_id = _receiver_user_id(self.request)
        if not receiver_id:
            raise ValidationError(_("A receiving user is required."))

        if not _user_accepts_ownership_transfers(receiver_id):
            raise ValidationError(
                _(
                    "The receiving user does not allow ownership transfer "
                    "requests."
                )
            )

        topic = self.request.topic.resolve()

        if _is_record_topic(topic):
            # Transfer record (parent) ownership. This covers all versions
            # since ownership lives on the parent.
            topic.parent.access.owned_by = {"user": int(receiver_id)}
            uow.register(
                ParentRecordCommitOp(
                    topic.parent, indexer_context=dict(service=records_service)
                )
            )
            uow.register(
                RecordIndexOp(
                    topic, indexer=records_service.indexer, index_refresh=True
                )
            )
        else:
            # Transfer community ownership by ensuring the receiver is an
            # active owner. Existing membership is upgraded, otherwise a new
            # owner membership is created.
            community = topic
            members_service = current_communities.service.members
            existing = Member.get_members(
                community.id,
                members=[{"type": "user", "id": str(receiver_id)}],
            )
            if existing:
                member = existing[0]
                member.role = "owner"
                # Ensure active (e.g. previously invited but not accepted).
                try:
                    member.active = True
                except Exception:
                    pass
                uow.register(RecordCommitOp(member, indexer=members_service.indexer))
            else:
                member = Member.create(
                    {},
                    community_id=community.id,
                    role="owner",
                    visible=False,
                    active=True,
                    user_id=int(receiver_id),
                )
                uow.register(
                    RecordCommitOp(member, indexer=members_service.indexer)
                )
            # Refresh member index so new ownership is searchable immediately.
            try:
                uow.register(IndexRefreshOp(indexer=members_service.indexer))
            except Exception:
                pass

        super().execute(identity, uow)


class OwnershipTransfer(BaseRequest):
    """Request type for record/community ownership transfer."""

    type_id = "ownership-transfer"
    name = _("Ownership transfer")

    creator_can_be_none = False
    topic_can_be_none = False
    receiver_can_be_none = False
    allowed_creator_ref_types = ["user"]
    allowed_receiver_ref_types = ["user"]
    allowed_topic_ref_types = ["record", "community"]
    needs_context = {
        "record_permission": "preview",
        "community_roles": ["owner"],
    }
    resolve_topic_needs = True

    available_actions = {
        "create": CreateAction,
        "submit": actions.SubmitAction,
        "delete": actions.DeleteAction,
        "accept": AcceptAction,
        "decline": actions.DeclineAction,
        "cancel": actions.CancelAction,
        "expire": actions.ExpireAction,
    }


def get_request_type(app):
    """Return the ownership transfer request type from config.

    This function is only used to register the request type via the
    `invenio_requests.types` entrypoint, and allow to customize the request type
    class via the `RDM_OWNERSHIP_TRANSFER_REQUEST_CLS` application config.

    The type is always registered; creation/acceptance is gated by the
    ``RDM_OWNERSHIP_TRANSFER_ENABLED`` config checked in the actions, so
    instances can opt in behind a feature flag.
    """
    if not app:
        return
    return app.config.get(
        "RDM_OWNERSHIP_TRANSFER_REQUEST_CLS", OwnershipTransfer
    ) or OwnershipTransfer
