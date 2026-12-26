"""Registry-driven authoring and owner-read glue for row-shaped stores."""

from __future__ import annotations

import logging
from typing import Any

from apps.pii.alerts import batch_live_write_outcomes
from apps.pii.authoring import WriterClass, author_json_paths, author_text, resolve_receipt_values
from apps.pii.store_registry import registered_store, rewrite_json_path

logger = logging.getLogger(__name__)


def prepare_store_checks(tenant, rows: list[dict[str, Any]], *, model_label: str) -> None:
    """Have the checker read a save's short texts together before they are authored.

    Purely a head start. Authoring below checks every text exactly as it would
    without this, and finds most answers already waiting. The text is predicted
    with the same known-name pass and placeholder masking that authoring uses; a
    wrong prediction costs one unused answer and changes nothing.
    """
    from apps.pii.engine import get_pii_pipeline
    from apps.pii.hygiene import mask_placeholders
    from apps.pii.redactor import redact_known_entities
    from apps.pii.shared_client import SharedPiiPipeline

    if not getattr(tenant, "layer1_placeholder_writes", False) or not getattr(tenant, "pk", None):
        return
    try:
        pipeline = get_pii_pipeline()
        if not isinstance(pipeline, SharedPiiPipeline):
            return
        store = registered_store(model_label)
        texts: list[str] = []

        def collect(text: str) -> str:
            texts.append(text)
            return text

        for row in rows:
            for field in store.flat_fields:
                if isinstance(row.get(field), str):
                    collect(row[field])
            for field in store.json_fields:
                for path in store.nested_json_paths(field):
                    rewrite_json_path(row.get(field), path, collect, exclude_paths=store.nested_json_exclusions(field))
        unique = [text for text in dict.fromkeys(texts) if text.strip()]
        if len(unique) > 1:
            pipeline.prepare(
                [mask_placeholders(redact_known_entities(tenant, text)) for text in unique], scope=str(tenant.pk)
            )
    except Exception as exc:
        logger.warning("pii_prepare_checks_failed model=%s exception=%s", model_label, type(exc).__name__)


@batch_live_write_outcomes()
def author_store_fields(
    tenant,
    data: dict[str, Any],
    *,
    model_label: str,
    seam: str,
    writer: WriterClass,
    receipts: Any = None,
    flag_off_legacy_redaction: bool = False,
    defer_detection: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Author supplied registered fields, preserving receipts for omitted ones."""
    if writer == "owner" and not defer_detection:
        prepare_store_checks(tenant, [data], model_label=model_label)
    store = registered_store(model_label)
    authored_data = dict(data)
    next_receipts = dict(receipts or {})

    for field in store.flat_fields:
        value = authored_data.get(field)
        if not isinstance(value, str):
            continue
        authored = author_text(
            tenant,
            value,
            seam=f"{seam}.{field}",
            writer=writer,
            field=field,
            model_label=model_label,
            flag_off_legacy_redaction=flag_off_legacy_redaction,
            defer_detection=defer_detection,
        )
        authored_data[field] = authored.text
        next_receipts[field] = authored.receipt

    for field in store.json_fields:
        if field not in authored_data:
            continue
        authored = author_json_paths(
            tenant,
            authored_data[field],
            paths=store.nested_json_paths(field),
            seam=f"{seam}.{field}",
            writer=writer,
            field=field,
            model_label=model_label,
            flag_off_legacy_redaction=flag_off_legacy_redaction,
            defer_detection=defer_detection,
        )
        authored_data[field] = authored.value
        next_receipts[field] = authored.receipt

    return authored_data, next_receipts


def owner_store_representation(instance, tenant, data: dict[str, Any], *, model_label: str) -> dict[str, Any]:
    """Rehydrate registered fields and resolve their receipts at an owner read."""
    from apps.pii.redactor import rehydrate_for_tenant

    store = registered_store(model_label)
    represented = dict(data)
    for field in store.flat_fields:
        if isinstance(represented.get(field), str):
            represented[field] = rehydrate_for_tenant(tenant, represented[field])
    for field in store.json_fields:
        if field not in represented:
            continue
        value = represented[field]
        for path in store.nested_json_paths(field):
            value, _changed = rewrite_json_path(
                value,
                path,
                lambda text: rehydrate_for_tenant(tenant, text),
                exclude_paths=store.nested_json_exclusions(field),
            )
        represented[field] = value
    if "pii_receipts" in represented:
        represented["pii_receipts"] = resolve_receipt_values(
            getattr(instance, store.receipts_field, {}) or {},
            getattr(tenant, "pii_entity_map", None),
        )
    return represented


class OwnerStoreSerializerMixin:
    """Opt-in owner representation for DRF model serializers.

    Callers must provide ``context={"tenant": tenant, "rehydrate": True}``.
    Runtime serializers intentionally omit that marker and therefore remain in
    placeholder space without receipts.
    """

    pii_model_label: str

    def to_representation(self, instance):
        represented = super().to_representation(instance)
        tenant = self.context.get("tenant")
        if tenant is None or not self.context.get("rehydrate"):
            represented.pop("pii_receipts", None)
            return represented
        return owner_store_representation(
            instance,
            tenant,
            represented,
            model_label=self.pii_model_label,
        )
