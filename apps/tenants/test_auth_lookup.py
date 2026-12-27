"""The one-round-trip auth lookup: fresh name lists, right RLS context, few trips."""

from unittest import mock

from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed

from apps.tenants import auth_lookup
from apps.tenants.authentication import JWTAuthenticationWithRLS, PersonalAccessTokenAuthentication
from apps.tenants.middleware import _tenant_context, reset_rls_context
from apps.tenants.models import Tenant, User
from apps.tenants.pat_models import PersonalAccessToken, generate_pat
from apps.tenants.serializers import EmailTokenObtainPairSerializer


def _guc(name):
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_setting(%s, true)", [name])
        return cursor.fetchone()[0]


class AuthLookupTest(TestCase):
    def setUp(self):
        auth_lookup.clear_name_lists()
        self.addCleanup(auth_lookup.clear_name_lists)
        self.addCleanup(lambda: reset_rls_context(force=True))
        self.user, self.tenant = self._account("owner")

    def _account(self, name):
        user = User.objects.create_user(username=f"{name}@t.com", email=f"{name}@t.com", password="pw-1234-abc")
        tenant = Tenant.objects.create(
            user=user,
            pii_entity_map={"[PERSON_1]": f"{name} é", "[PERSON_2]": {"name": "Ann", "notes": "x"}},
            pii_denylist={"goal": {}},
        )
        return user, tenant

    def _jwt(self, user):
        token = str(EmailTokenObtainPairSerializer.get_token(user).access_token)
        return RequestFactory().get("/", HTTP_AUTHORIZATION=f"Bearer {token}")

    def _pat(self, user):
        raw, prefix, hashed = generate_pat()
        PersonalAccessToken.objects.create(
            user=user, name="t", token_prefix=prefix, token_hash=hashed, last_used_at=timezone.now()
        )
        return RequestFactory().get("/", HTTP_AUTHORIZATION=f"Bearer {raw}")

    def _cases(self, user):
        return (
            (JWTAuthenticationWithRLS(), self._jwt(user)),
            (PersonalAccessTokenAuthentication(), self._pat(user)),
        )

    def test_warm_lookup_is_one_query_without_the_name_lists(self):
        for auth, request in self._cases(self.user):
            with self.subTest(auth=type(auth).__name__):
                auth_lookup.clear_name_lists()
                auth.authenticate(request)
                with CaptureQueriesContext(
                    connection,
                ) as queries:
                    user, _token = auth.authenticate(request)
                    self.assertEqual(user.tenant.pii_entity_map, self.tenant.pii_entity_map)
                    self.assertEqual(user.tenant.pii_denylist, self.tenant.pii_denylist)
                self.assertEqual(len(queries), 1)

    def test_sets_all_three_rls_variables_and_drops_stale_service_privilege(self):
        for auth, request in self._cases(self.user):
            with self.subTest(auth=type(auth).__name__):
                with connection.cursor() as cursor:
                    cursor.execute("SELECT set_config('app.service_role', 'true', true)")
                    cursor.execute("SELECT set_config('app.tenant_id', 'stale', true)")
                _tenant_context.rls_dirty = False
                auth.authenticate(request)
                self.assertEqual(_guc("app.tenant_id"), str(self.tenant.id))
                self.assertEqual(_guc("app.user_id"), str(self.user.id))
                self.assertEqual(_guc("app.service_role"), "")
                self.assertTrue(_tenant_context.rls_dirty)  # the response will clear it

    def test_change_by_another_process_is_seen_by_the_next_request(self):
        for auth, request in self._cases(self.user):
            for field, value in (("pii_entity_map", {"[PERSON_9]": "New"}), ("pii_denylist", {"new": {}})):
                with self.subTest(auth=type(auth).__name__, field=field):
                    auth.authenticate(request)
                    # .update() sends no signal, like a cron or another worker.
                    Tenant.objects.filter(pk=self.tenant.pk).update(**{field: value})
                    user, _token = auth.authenticate(request)
                    self.assertEqual(getattr(user.tenant, field), value)

    def test_in_place_mutation_does_not_leak_into_the_next_request(self):
        auth, request = JWTAuthenticationWithRLS(), self._jwt(self.user)
        user, _token = auth.authenticate(request)
        user.tenant.pii_entity_map["[PERSON_2]"]["name"] = "changed"
        user.tenant.pii_denylist["leak"] = {}
        user, _token = auth.authenticate(request)
        self.assertEqual(user.tenant.pii_entity_map, self.tenant.pii_entity_map)
        self.assertEqual(user.tenant.pii_denylist, {"goal": {}})

    def test_accounts_never_share_lists(self):
        other, other_tenant = self._account("other")
        auth = JWTAuthenticationWithRLS()
        for _ in range(2):
            for user, tenant in ((self.user, self.tenant), (other, other_tenant)):
                found, _token = auth.authenticate(self._jwt(user))
                self.assertEqual(found.tenant.pii_entity_map, tenant.pii_entity_map)
                self.assertEqual(_guc("app.tenant_id"), str(tenant.id))

    def test_user_without_tenant_gets_blank_context(self):
        user = User.objects.create_user(username="n@t.com", email="n@t.com", password="pw-1234-abc")
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('app.tenant_id', %s, true)", [str(self.tenant.id)])
        found, _token = JWTAuthenticationWithRLS().authenticate(self._jwt(user))
        self.assertIsNone(getattr(found, "tenant", None))
        self.assertEqual(_guc("app.tenant_id"), "")

    def test_rejected_user_is_marked_for_cleanup(self):
        request = self._jwt(self.user)
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        _tenant_context.rls_dirty = False
        with self.assertRaises(AuthenticationFailed):
            JWTAuthenticationWithRLS().authenticate(request)
        self.assertTrue(_tenant_context.rls_dirty)

    def test_response_clears_the_context(self):
        response = self.client.get(
            "/api/v1/tenants/me/", HTTP_AUTHORIZATION=self._jwt(self.user).META["HTTP_AUTHORIZATION"]
        )
        self.assertEqual(response.status_code, 200)
        for name in ("app.tenant_id", "app.user_id", "app.service_role"):
            self.assertEqual(_guc(name), "")

    def test_saving_the_authenticated_tenant_keeps_every_column(self):
        user, _token = JWTAuthenticationWithRLS().authenticate(self._jwt(self.user))
        user.tenant.save()
        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.pii_entity_map, user.tenant.pii_entity_map)

    def test_memory_is_bounded_and_expires(self):
        with mock.patch.object(auth_lookup, "_MAX_TENANTS", 2):
            for key in "abc":
                auth_lookup._store(key, "{}", "{}")
        self.assertEqual(list(auth_lookup._name_lists), ["b", "c"])
        md5 = auth_lookup._md5("{}")
        self.assertIsNotNone(auth_lookup._cached("b", md5, md5))
        with mock.patch.object(auth_lookup.time, "monotonic", return_value=float("inf")):
            self.assertIsNone(auth_lookup._cached("b", md5, md5))
        self.assertEqual(len(auth_lookup._name_lists), 0)
