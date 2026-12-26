"""The assistant reads only direct and circle chats."""

from __future__ import annotations

import json
from unittest import mock

from django.test import TestCase, override_settings

from apps.tenants.models import Tenant, User

from . import access, circles, envelope, services
from .models import (
    AbsorbedItem,
    FriendMessage,
    Friendship,
    FriendThread,
    FriendThreadMembership,
    NeighborProfile,
    SharedGoal,
)

PROJECT_TEXT = "PROJECT_ONLY_TEXT_9f3a"


def _tenant(username, *, friends_enabled=True, status="active"):
    user = User.objects.create_user(username=username, password="pass", display_name=username.title())
    return Tenant.objects.create(user=user, status=status, friends_enabled=friends_enabled)


def _profile(tenant, handle):
    return NeighborProfile.objects.create(tenant=tenant, handle=handle, display_name=handle.title())


def _edge(a, b, status=Friendship.Status.ACCEPTED):
    return Friendship.objects.create(requester=a, addressee=b, status=status)


def _message(thread, sender, client_msg_id, text):
    return FriendMessage.objects.create(
        thread=thread,
        sender_tenant=sender,
        sender_user=sender.user,
        client_msg_id=client_msg_id,
        text=text,
    )


def _other_kind_thread(sender, reader, kind, *, text):
    shared_goal = SharedGoal.objects.create(title="Garden", created_by=sender) if kind == "project" else None
    thread = FriendThread.objects.create(kind=kind, created_by=sender, shared_goal=shared_goal)
    FriendThreadMembership.objects.create(thread=thread, tenant=sender, user=sender.user, agent_absorb_enabled=True)
    reader_membership = FriendThreadMembership.objects.create(
        thread=thread, tenant=reader, user=reader.user, agent_absorb_enabled=True
    )
    message = _message(thread, sender, f"{kind}-1", text)
    return thread, reader_membership, message


class AssistantChatKindsTest(TestCase):
    def setUp(self):
        self.sender = _tenant("ak_sender")
        self.reader = _tenant("ak_reader")
        _profile(self.sender, "sender")
        _profile(self.reader, "reader")
        self.edge = _edge(self.sender, self.reader)

        self.direct_thread = services.open_thread(self.sender, str(self.edge.id))
        self.direct_message = _message(self.direct_thread, self.sender, "direct-1", "DIRECT_CHAT_TEXT")
        self.direct_membership = FriendThreadMembership.objects.get(thread=self.direct_thread, tenant=self.reader)

        self.circle = circles.create_circle(self.sender, self.sender.user, name="Kinds Circle")
        circles.join_circle(self.reader, self.reader.user, self.circle.invite_code)
        self.circle_thread = FriendThread.objects.get(circle=self.circle, kind=FriendThread.Kind.CIRCLE)
        self.circle_message = _message(self.circle_thread, self.sender, "circle-1", "CIRCLE_CHAT_TEXT")
        self.circle_membership = FriendThreadMembership.objects.get(thread=self.circle_thread, tenant=self.reader)

        self.project_thread, self.project_membership, self.project_message = _other_kind_thread(
            self.sender, self.reader, "project", text=PROJECT_TEXT
        )

    def _context(self, tenant):
        # The real redactor loads a large model; patch only that boundary.
        seen = {}

        from apps.pii.redactor import RedactionOutcome

        def fake(text, tenant, **kwargs):
            seen.update(kwargs)
            return RedactionOutcome(text=f"[red]{text}", confirmed=self.redaction_confirmed, reason="test")

        with mock.patch("apps.pii.redactor.redact_user_message_checked", side_effect=fake):
            ctx = services.neighborhood_context(tenant)
        self.redact_kwargs = seen
        return ctx

    redaction_confirmed = True

    def test_pending_counts_only_direct_and_circle(self):
        counts = access.chat_absorb_pending_counts(self.reader)
        self.assertEqual(
            {row["thread_id"] for row in counts},
            {str(self.direct_thread.id), str(self.circle_thread.id)},
        )

    def test_absorb_pending_chat_only_direct_and_circle(self):
        entries = access.absorb_pending_chat(self.reader)
        self.assertEqual(
            {row["thread_id"] for row in entries},
            {str(self.direct_thread.id), str(self.circle_thread.id)},
        )

    def test_claim_absorbed_chat_rejects_project_thread(self):
        project_entry = {
            "membership_id": self.project_membership.id,
            "last_absorbed_seq": 0,
            "messages": [self.project_message],
        }
        self.assertEqual(access.claim_absorbed_chat(self.reader, project_entry), [])
        self.project_membership.refresh_from_db()
        self.assertEqual(self.project_membership.last_absorbed_seq, 0)

        direct_entry = {
            "membership_id": self.direct_membership.id,
            "last_absorbed_seq": 0,
            "messages": [self.direct_message],
        }
        self.assertEqual(access.claim_absorbed_chat(self.reader, direct_entry), [self.direct_message])
        self.direct_membership.refresh_from_db()
        self.assertEqual(self.direct_membership.last_absorbed_seq, self.direct_message.seq)

    def test_neighborhood_context_only_direct_and_circle(self):
        ctx = self._context(self.reader)
        self.assertEqual(
            {row["thread_id"] for row in ctx["chat"]},
            {str(self.direct_thread.id), str(self.circle_thread.id)},
        )
        self.assertNotIn(PROJECT_TEXT, json.dumps(ctx, default=str))
        source_ids = set(
            AbsorbedItem.objects.filter(
                tenant=self.reader, source_kind=AbsorbedItem.SourceKind.FRIEND_MESSAGE
            ).values_list("source_id", flat=True)
        )
        self.assertEqual(source_ids, {self.direct_message.public_id, self.circle_message.public_id})

    def test_unknown_thread_kind_is_not_absorbed(self):
        future_thread, _membership, _message = _other_kind_thread(
            self.sender, self.reader, "future", text="FUTURE_CHAT_TEXT"
        )
        entries = access.absorb_pending_chat(self.reader)
        self.assertEqual(
            {row["thread_id"] for row in entries},
            {str(self.direct_thread.id), str(self.circle_thread.id)},
        )
        self.assertNotIn(str(future_thread.id), {row["thread_id"] for row in entries})

    @override_settings(NBHD_DISABLE_BACKGROUND_THREADS=True)
    def test_user_md_refresh_only_direct_and_circle(self):
        with mock.patch("apps.orchestrator.workspace_envelope.push_user_md") as push:
            with self.captureOnCommitCallbacks(execute=True):
                _message(self.project_thread, self.sender, "project-refresh", "PROJECT_CHAT_TEXT")
            push.assert_not_called()

            with self.captureOnCommitCallbacks(execute=True):
                _message(self.direct_thread, self.sender, "direct-refresh", "DIRECT_CHAT_TEXT")
            self.assertEqual([call.args[0] for call in push.call_args_list], [str(self.reader.id)])

            push.reset_mock()
            with self.captureOnCommitCallbacks(execute=True):
                _message(self.circle_thread, self.sender, "circle-refresh", "CIRCLE_CHAT_TEXT")
            self.assertEqual([call.args[0] for call in push.call_args_list], [str(self.reader.id)])


class ProjectOnlyEnvelopeTest(TestCase):
    def setUp(self):
        self.sender = _tenant("po_sender")
        self.reader = _tenant("po_reader")
        _profile(self.sender, "sender")
        _profile(self.reader, "reader")
        self.edge = _edge(self.sender, self.reader)
        shared_goal = SharedGoal.objects.create(title="Garden", created_by=self.sender)
        self.project_thread = FriendThread.objects.create(
            kind="project", created_by=self.sender, shared_goal=shared_goal
        )
        FriendThreadMembership.objects.create(
            thread=self.project_thread, tenant=self.sender, user=self.sender.user, agent_absorb_enabled=True
        )
        FriendThreadMembership.objects.create(
            thread=self.project_thread, tenant=self.reader, user=self.reader.user, agent_absorb_enabled=True
        )

    def test_envelope_ignores_project_only_waiting_message(self):
        before = envelope.render_neighborhood(self.reader)
        _message(self.project_thread, self.sender, "project-only-1", "PROJECT_WAITING_TEXT")
        after = envelope.render_neighborhood(self.reader)
        self.assertEqual(before, after)
        self.assertEqual(after, "Neighbors: @sender")

    def test_envelope_counts_the_direct_message_but_not_the_project_message(self):
        direct_thread = services.open_thread(self.sender, str(self.edge.id))
        _message(direct_thread, self.sender, "direct-waiting-1", "DIRECT_WAITING_TEXT")
        _message(self.project_thread, self.sender, "project-waiting-1", "PROJECT_WAITING_TEXT")
        self.assertEqual(
            envelope.render_neighborhood(self.reader),
            "Neighbors: @sender\n"
            "New neighborhood messages (call nbhd_neighborhood_context to read them):\n"
            "- 1 new from @sender",
        )
