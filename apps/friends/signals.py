"""Neighborhood handlers for account deletion."""

from __future__ import annotations

from django.db.models.signals import pre_delete
from django.dispatch import receiver

from apps.tenants.models import Tenant

from .models import ContentReport


@receiver(pre_delete, sender=Tenant)
def erase_report_words_on_tenant_delete(sender, instance: Tenant, **kwargs) -> None:
    """A report outlives its reporter, but the words they typed do not.

    ``reporter_tenant`` is SET_NULL, so the row stays for moderation. ``reason`` is
    the reporter's own free text, which account deletion promises to erase. This is
    a signal so every path that deletes a Tenant (account deletion, admin, a direct
    ORM delete) is covered. It runs in the deletion's own transaction, before the
    link to the reporter is cleared, and it deliberately does not swallow errors:
    the account must not go while its words silently stay.
    """
    ContentReport.objects.using(kwargs.get("using")).filter(reporter_tenant_id=instance.pk).update(reason="")
