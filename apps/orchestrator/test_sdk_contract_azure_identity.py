"""Real-SDK guards for the 2026-08-24 azure-mgmt-storage incident.

If you add a new call into this SDK, extend this file.
"""

import inspect

from azure.identity import DefaultAzureCredential, ManagedIdentityCredential
from django.test import SimpleTestCase


class AzureIdentitySdkContractTest(SimpleTestCase):
    def test_credential_constructors_accept_our_calls_without_authenticating(self):
        inspect.signature(DefaultAzureCredential).bind()
        inspect.signature(ManagedIdentityCredential).bind(client_id="managed-identity-client-id")

        default = DefaultAzureCredential()
        managed = ManagedIdentityCredential(client_id="managed-identity-client-id")
        self.assertTrue(callable(default.get_token))
        self.assertTrue(callable(managed.get_token))

    def test_bounded_revision_read_owns_and_closes_its_credential(self):
        options = dict(connection_timeout=7, read_timeout=7, retry_total=0)
        for credential in (DefaultAzureCredential(**options), ManagedIdentityCredential(client_id="id", **options)):
            with credential as opened:
                inspect.signature(opened.get_token).bind("https://management.azure.com/.default")
