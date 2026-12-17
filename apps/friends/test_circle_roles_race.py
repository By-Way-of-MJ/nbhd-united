"""Real-concurrency regression test for the last-host hand-off during leave."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime

from django.db import connection, transaction
from django.test import TransactionTestCase
from rest_framework.exceptions import NotFound

from apps.tenants.models import Tenant, User

from . import circles
from .models import Circle, CircleMembership, Friendship, NeighborProfile


def _tenant(username):
    user = User.objects.create_user(username=username, password="pass", display_name=username.title())
    return Tenant.objects.create(user=user, status="active", friends_enabled=True)


def _accepted(a, b):
    return Friendship.objects.create(requester=a, addressee=b, status=Friendship.Status.ACCEPTED)


class CircleRolesRaceTest(TransactionTestCase):
    def setUp(self):
        self.maple = _tenant("maple")
        self.cedar = _tenant("cedar")
        self.birch = _tenant("birch")
        _accepted(self.maple, self.cedar)
        _accepted(self.maple, self.birch)
        self.circle = circles.create_circle(self.maple, self.maple.user, name="Study")
        for tenant in (self.cedar, self.birch):
            circles.join_circle(tenant, tenant.user, self.circle.invite_code)
        for tenant, joined_at in (
            (self.maple, datetime(2026, 1, 1, 9, 0, tzinfo=UTC)),
            (self.cedar, datetime(2026, 1, 1, 9, 1, tzinfo=UTC)),
            (self.birch, datetime(2026, 1, 1, 9, 2, tzinfo=UTC)),
        ):
            CircleMembership.objects.filter(circle=self.circle, tenant=tenant).update(joined_at=joined_at)
        CircleMembership.objects.filter(circle=self.circle, tenant=self.maple).update(status="left")

    def test_leaver_promoted_while_waiting_for_lock_still_hands_on(self):
        # Real race: a second connection holds the circle lock and promotes cedar while cedar's leave waits on it.
        locked = threading.Event()
        go = threading.Event()
        errors = []

        def holder():  # plays "host A's leave" committing a promotion of cedar
            try:
                with transaction.atomic():
                    Circle.objects.select_for_update().get(id=self.circle.id)
                    locked.set()
                    if not go.wait(timeout=10):
                        errors.append("holder: go never set")
                        return
                    CircleMembership.objects.filter(circle=self.circle, tenant=self.cedar).update(role="admin")
            except Exception as exc:  # noqa: BLE001  (test plumbing only)
                errors.append(f"holder: {type(exc).__name__}")
            finally:
                connection.close()

        def leaver():  # cedar leaves; reads membership (member), then blocks on the circle lock
            try:
                if not locked.wait(timeout=10):
                    errors.append("leaver: lock never taken")
                    return
                circles.leave_circle(self.cedar, self.circle.id)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"leaver: {type(exc).__name__}")
            finally:
                connection.close()

        holder_thread = threading.Thread(target=holder)
        leaver_thread = threading.Thread(target=leaver)
        holder_thread.start()
        leaver_thread.start()

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock' "
                    "AND pid <> pg_backend_pid()"
                )
                blocked = cursor.fetchone()[0]
            if blocked >= 1:
                break
            time.sleep(0.05)
        else:
            go.set()
            self.fail("leaver never blocked on the circle lock")

        go.set()
        holder_thread.join(timeout=15)
        leaver_thread.join(timeout=15)
        self.assertEqual(errors, [])
        self.assertEqual(
            CircleMembership.objects.get(circle=self.circle, tenant=self.birch).role,
            "admin",
        )
        self.assertEqual(
            CircleMembership.objects.get(circle=self.circle, tenant=self.cedar).status,
            "left",
        )

    def _run_while_locked(self, holder_write, action):
        locked = threading.Event()
        go = threading.Event()
        errors = []

        def holder():
            try:
                with transaction.atomic():
                    Circle.objects.select_for_update().get(id=self.circle.id)
                    locked.set()
                    if not go.wait(timeout=10):
                        errors.append("holder: go never set")
                        return
                    holder_write()
            except Exception as exc:  # noqa: BLE001  (test plumbing only)
                errors.append(type(exc).__name__)
            finally:
                connection.close()

        def actor():
            try:
                if not locked.wait(timeout=10):
                    errors.append("actor: lock never taken")
                    return
                action()
            except NotFound:
                errors.append("NotFound")
            except Exception as exc:  # noqa: BLE001  (test plumbing only)
                errors.append(type(exc).__name__)
            finally:
                connection.close()

        holder_thread = threading.Thread(target=holder)
        actor_thread = threading.Thread(target=actor)
        holder_thread.start()
        actor_thread.start()

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock' "
                    "AND pid <> pg_backend_pid()"
                )
                blocked = cursor.fetchone()[0]
            if blocked >= 1:
                break
            time.sleep(0.05)
        else:
            go.set()
            holder_thread.join(timeout=15)
            actor_thread.join(timeout=15)
            self.fail("action never blocked on the circle lock")

        go.set()
        holder_thread.join(timeout=15)
        actor_thread.join(timeout=15)
        self.assertFalse(holder_thread.is_alive())
        self.assertFalse(actor_thread.is_alive())
        return errors

    def test_removal_waits_for_the_circle_lock(self):
        CircleMembership.objects.filter(circle=self.circle, tenant=self.cedar).update(role="admin")
        NeighborProfile.objects.create(tenant=self.birch, handle="birch", display_name="Birch")
        errors = self._run_while_locked(
            lambda: None,
            lambda: circles.remove_circle_member(self.cedar, self.circle.id, "birch"),
        )
        self.assertEqual(errors, [])
        self.assertEqual(
            CircleMembership.objects.get(circle=self.circle, tenant=self.birch).status,
            "removed",
        )

    def test_leave_does_not_overwrite_a_removal_that_landed_first(self):
        errors = self._run_while_locked(
            lambda: CircleMembership.objects.filter(circle=self.circle, tenant=self.cedar).update(status="removed"),
            lambda: circles.leave_circle(self.cedar, self.circle.id),
        )
        self.assertEqual(errors, ["NotFound"])
        self.assertEqual(
            CircleMembership.objects.get(circle=self.circle, tenant=self.cedar).status,
            "removed",
        )

    def test_add_by_someone_removed_during_the_wait_is_refused(self):
        CircleMembership.objects.filter(circle=self.circle, tenant=self.cedar).update(role="admin")
        oak = _tenant("oak")
        NeighborProfile.objects.create(tenant=oak, handle="oak", display_name="Oak")
        _accepted(self.birch, oak)
        errors = self._run_while_locked(
            lambda: CircleMembership.objects.filter(circle=self.circle, tenant=self.birch).update(status="removed"),
            lambda: circles.add_circle_member(self.birch, self.birch.user, self.circle.id, "oak"),
        )
        self.assertEqual(errors, ["NotFound"])
        self.assertFalse(
            CircleMembership.objects.filter(circle=self.circle, tenant=oak, status="active").exists(),
        )

    def test_remover_removed_during_the_wait_gets_not_found(self):
        CircleMembership.objects.filter(circle=self.circle, tenant=self.cedar).update(role="admin")
        NeighborProfile.objects.create(tenant=self.birch, handle="birch", display_name="Birch")
        errors = self._run_while_locked(
            lambda: CircleMembership.objects.filter(circle=self.circle, tenant=self.cedar).update(status="removed"),
            lambda: circles.remove_circle_member(self.cedar, self.circle.id, "birch"),
        )
        self.assertEqual(errors, ["NotFound"])
        self.assertEqual(
            CircleMembership.objects.get(circle=self.circle, tenant=self.birch).status,
            "active",
        )

    def test_remover_demoted_during_the_wait_is_refused(self):
        CircleMembership.objects.filter(circle=self.circle, tenant=self.cedar).update(role="admin")
        NeighborProfile.objects.create(tenant=self.birch, handle="birch", display_name="Birch")
        errors = self._run_while_locked(
            lambda: CircleMembership.objects.filter(circle=self.circle, tenant=self.cedar).update(role="member"),
            lambda: circles.remove_circle_member(self.cedar, self.circle.id, "birch"),
        )
        self.assertEqual(errors, ["PermissionDenied"])
        self.assertEqual(
            CircleMembership.objects.get(circle=self.circle, tenant=self.birch).status,
            "active",
        )

    def test_regenerate_code_waits_for_the_lock_and_rechecks_the_host(self):
        CircleMembership.objects.filter(circle=self.circle, tenant=self.cedar).update(role="admin")
        old = self.circle.invite_code
        errors = self._run_while_locked(
            lambda: CircleMembership.objects.filter(circle=self.circle, tenant=self.cedar).update(role="member"),
            lambda: circles.regenerate_invite_code(self.cedar, self.circle.id),
        )
        self.assertEqual(errors, ["PermissionDenied"])
        self.assertEqual(Circle.objects.get(id=self.circle.id).invite_code, old)

    def test_join_through_the_current_host_waits_for_the_lock(self):
        CircleMembership.objects.filter(circle=self.circle, tenant=self.cedar).update(role="admin")
        oak = _tenant("oak")
        _accepted(self.cedar, oak)
        errors = self._run_while_locked(
            lambda: None,
            lambda: circles.join_circle(oak, oak.user, self.circle.invite_code),
        )
        self.assertEqual(errors, [])
        oak_membership = CircleMembership.objects.get(circle=self.circle, tenant=oak)
        self.assertEqual(oak_membership.status, "active")
        self.assertEqual(oak_membership.role, "member")

    def test_old_invite_code_is_refused_when_the_code_is_regenerated_during_the_wait(self):
        CircleMembership.objects.filter(circle=self.circle, tenant=self.cedar).update(role="admin")
        oak = _tenant("oak")
        _accepted(self.cedar, oak)
        old = self.circle.invite_code
        errors = self._run_while_locked(
            lambda: Circle.objects.filter(id=self.circle.id).update(invite_code="regenerated-during-wait"),
            lambda: circles.join_circle(oak, oak.user, old),
        )
        self.assertEqual(errors, ["NotFound"])
        self.assertFalse(
            CircleMembership.objects.filter(circle=self.circle, tenant=oak).exists(),
        )

    def test_add_is_refused_when_the_friendship_ends_during_the_wait(self):
        CircleMembership.objects.filter(circle=self.circle, tenant=self.cedar).update(role="admin")
        oak = _tenant("oak")
        NeighborProfile.objects.create(tenant=oak, handle="oak", display_name="Oak")
        _accepted(self.birch, oak)
        errors = self._run_while_locked(
            lambda: Friendship.objects.filter(requester=self.birch, addressee=oak).delete(),
            lambda: circles.add_circle_member(self.birch, self.birch.user, self.circle.id, "oak"),
        )
        self.assertEqual(errors, ["PermissionDenied"])
        self.assertFalse(
            CircleMembership.objects.filter(circle=self.circle, tenant=oak, status="active").exists(),
        )

    def test_join_is_refused_when_the_host_is_demoted_during_the_wait(self):
        CircleMembership.objects.filter(circle=self.circle, tenant=self.cedar).update(role="admin")
        oak = _tenant("oak")
        _accepted(self.cedar, oak)

        def holder_write():
            CircleMembership.objects.filter(circle=self.circle, tenant=self.cedar).update(role="member")
            CircleMembership.objects.filter(circle=self.circle, tenant=self.birch).update(role="admin")

        errors = self._run_while_locked(
            holder_write,
            lambda: circles.join_circle(oak, oak.user, self.circle.invite_code),
        )
        self.assertEqual(errors, ["PermissionDenied"])
        self.assertFalse(
            CircleMembership.objects.filter(circle=self.circle, tenant=oak).exists(),
        )
