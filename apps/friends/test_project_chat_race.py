"""Real two-connection races between project chat and project actions."""

from __future__ import annotations

import threading
import time

from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings
from rest_framework.exceptions import NotFound

from . import circles, project_services, services
from .models import ContentReport, FriendMessage, FriendThreadMembership
from .test_pr6 import _profile, _tenant
from .test_project_chat import SETTINGS, _http, member, project_of


@override_settings(**SETTINGS)
class ProjectChatRaceTest(TransactionTestCase):
    def person(self, name):
        tenant = _tenant(f"race_{name}")
        _profile(tenant, name)
        return tenant

    def _run_race(self, a_action, b_action):
        a_ready = threading.Event()
        b_started = threading.Event()
        b_done = threading.Event()
        release_a = threading.Event()
        pids = {}
        errors = []

        def backend_pid():
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                return cursor.fetchone()[0]

        def holder():
            try:
                pids["a"] = backend_pid()
                with transaction.atomic():
                    a_action()
                    a_ready.set()
                    if not release_a.wait(timeout=60):
                        transaction.set_rollback(True)
                        errors.append("A: release timed out")
                        return
            except Exception as exc:  # noqa: BLE001  (test plumbing only)
                errors.append(f"A: {type(exc).__name__}")
                a_ready.set()
            finally:
                connection.close()

        def actor():
            try:
                pids["b"] = backend_pid()
                b_started.set()
                if not a_ready.wait(timeout=60):
                    errors.append("B: A never ready")
                    return
                with transaction.atomic():
                    b_action()
            except NotFound:
                errors.append("NotFound")
            except Exception as exc:  # noqa: BLE001  (test plumbing only)
                errors.append(f"B: {type(exc).__name__}")
            finally:
                b_done.set()
                connection.close()

        holder_thread = threading.Thread(target=holder)
        actor_thread = threading.Thread(target=actor)
        holder_thread.start()
        actor_thread.start()

        def finish():
            release_a.set()
            holder_thread.join(timeout=60)
            actor_thread.join(timeout=60)

        if not a_ready.wait(timeout=60):
            finish()
            self.fail("A never reached its lock")
        if not b_started.wait(timeout=60):
            finish()
            self.fail("B never started")
        if errors:
            finish()
            self.fail(f"A failed before the race: {errors}")

        deadline = time.monotonic() + 60
        blocked = False
        while time.monotonic() < deadline:
            if b_done.is_set():
                break
            with connection.cursor() as cursor:
                cursor.execute("SELECT %s = ANY(pg_blocking_pids(%s))", [pids["a"], pids["b"]])
                if cursor.fetchone()[0]:
                    blocked = True
                    break
            if b_done.is_set():
                break
        if not blocked:
            finish()
            reason = "B finished without waiting for A" if b_done.is_set() else "B never blocked on A"
            self.fail(reason)

        finish()
        self.assertFalse(holder_thread.is_alive())
        self.assertFalse(actor_thread.is_alive())
        return errors

    def test_removal_first_then_send_is_refused(self):
        owner, person = self.person("removal_owner"), self.person("removal_member")
        project = project_of(owner)
        member(project, owner, role="owner")
        person_membership = member(project, person)
        thread = project_services.open_project_chat(owner, project.id)
        project.refresh_from_db()
        client_msg_id = "race-removal-send"

        errors = self._run_race(
            lambda: project_services.change_member(
                owner,
                owner.user,
                project.id,
                person_membership.id,
                {"version": project.version},
            ),
            lambda: services.send_friend_message(person, person.user, str(thread.id), client_msg_id, "Late message"),
        )
        self.assertEqual(errors, ["NotFound"])
        self.assertFalse(FriendMessage.objects.filter(client_msg_id=client_msg_id).exists())
        row = FriendThreadMembership.objects.get(thread=thread, tenant=person)
        self.assertIsNotNone(row.left_at)

    def test_send_first_then_removal_waits_and_closes_the_chat(self):
        owner, person = self.person("send_owner"), self.person("send_member")
        project = project_of(owner)
        member(project, owner, role="owner")
        person_membership = member(project, person)
        thread = project_services.open_project_chat(owner, project.id)
        project.refresh_from_db()

        errors = self._run_race(
            lambda: services.send_friend_message(
                person, person.user, str(thread.id), "race-send-removal", "From member"
            ),
            lambda: project_services.change_member(
                owner,
                owner.user,
                project.id,
                person_membership.id,
                {"version": project.version},
            ),
        )
        self.assertEqual(errors, [])
        rows = list(FriendMessage.objects.filter(thread=thread))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].text, "From member")
        row = FriendThreadMembership.objects.get(thread=thread, tenant=person)
        self.assertIsNotNone(row.left_at)
        with self.assertRaises(NotFound):
            services.get_thread_messages(person, str(thread.id), None, 50)
        response = _http(owner).get(f"/api/v1/friends/threads/{thread.id}/messages/?limit=50")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["text"] for item in response.json()["messages"]], ["From member"])

    def test_report_first_then_delete_keeps_the_text(self):
        owner, sender = self.person("report_owner"), self.person("report_sender")
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, sender)
        thread = project_services.open_project_chat(owner, project.id)
        with transaction.atomic():
            message, _ = services.send_friend_message(
                sender, sender.user, str(thread.id), "race-report-delete", "Reported text"
            )

        errors = self._run_race(
            lambda: circles.report_content(
                owner,
                owner.user,
                target_kind="friend_message",
                target_id=str(message.public_id),
                reason="spam",
            ),
            lambda: services.delete_friend_message(sender, str(thread.id), str(message.public_id)),
        )
        self.assertEqual(errors, [])
        row = FriendMessage.objects.get(pk=message.pk)
        self.assertIsNotNone(row.deleted_at)
        self.assertEqual(row.text, "Reported text")
        self.assertEqual(ContentReport.objects.filter(friend_message=message).count(), 1)

    def test_delete_first_then_report_is_refused(self):
        owner, sender = self.person("delete_owner"), self.person("delete_sender")
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, sender)
        thread = project_services.open_project_chat(owner, project.id)
        with transaction.atomic():
            message, _ = services.send_friend_message(sender, sender.user, str(thread.id), "race-delete-report", "Gone")

        errors = self._run_race(
            lambda: services.delete_friend_message(sender, str(thread.id), str(message.public_id)),
            lambda: circles.report_content(
                owner,
                owner.user,
                target_kind="friend_message",
                target_id=str(message.public_id),
                reason="spam",
            ),
        )
        self.assertEqual(errors, ["NotFound"])
        self.assertEqual(ContentReport.objects.filter(friend_message=message).count(), 0)
        row = FriendMessage.objects.get(pk=message.pk)
        self.assertEqual(row.text, "")
        self.assertIsNotNone(row.deleted_at)
