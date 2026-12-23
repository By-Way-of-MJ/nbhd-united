# Sources, checked 2026-12-08. Never add a number without an official source here.
# US 988 (call/text 24/7, free; Spanish: "marque 988 y presione 2"): https://988lifeline.org/ , https://988lifeline.org/es/servicios-de-traduccion/servicios-en-espanol/
# US 911 emergency: https://findahelpline.com/countries/us ("Emergency Services" -> tel:911)
# JP #いのちSOS 0120-061-338 (24h, free), よりそいホットライン 0120-279-338 (24h, free): https://www.mhlw.go.jp/mamorouyokokoro/soudan/tel/
# JP TELL Lifeline 0800-300-8355 (English, toll free): https://telljp.com/lifeline/
# JP 119 ambulance: https://www.fdma.go.jp/publication/portal/items/portal002_english.pdf ("Dial 119 to call an ambulance")
# Everywhere else: https://findahelpline.com (ThroughLine)
# Time zones: zone.tab (tzdata 2026f), rows for US and JP.

from __future__ import annotations

import logging
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

JP_TZ = frozenset({"Asia/Tokyo"})

US_TZ = frozenset(
    {
        "America/New_York",
        "America/Detroit",
        "America/Kentucky/Louisville",
        "America/Kentucky/Monticello",
        "America/Indiana/Indianapolis",
        "America/Indiana/Vincennes",
        "America/Indiana/Winamac",
        "America/Indiana/Marengo",
        "America/Indiana/Petersburg",
        "America/Indiana/Vevay",
        "America/Chicago",
        "America/Indiana/Tell_City",
        "America/Indiana/Knox",
        "America/Menominee",
        "America/North_Dakota/Center",
        "America/North_Dakota/New_Salem",
        "America/North_Dakota/Beulah",
        "America/Denver",
        "America/Boise",
        "America/Phoenix",
        "America/Los_Angeles",
        "America/Anchorage",
        "America/Juneau",
        "America/Sitka",
        "America/Metlakatla",
        "America/Yakutat",
        "America/Nome",
        "America/Adak",
        "Pacific/Honolulu",
    }
)


def tz_country(tz: str | None) -> str | None:
    if tz in JP_TZ:
        return "JP"
    if tz in US_TZ:
        return "US"
    return None


def clean_region(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().upper()
    return cleaned if re.fullmatch(r"[A-Z]{2}", cleaned) else None


def resolve_region(
    *,
    payload_region: object,
    device_tz: str | None,
    profile_tz: str | None,
) -> tuple[str | None, bool]:
    pr = clean_region(payload_region)
    tzc = tz_country(device_tz) or tz_country(profile_tz)
    if pr and tzc and pr != tzc:
        return (tzc, True)
    if pr and tzc is None:
        # A real, non-UTC device/profile zone of an unmapped country means the
        # payload country may be wrong; keep its resources but add the global line.
        tz = device_tz or profile_tz
        if tz and tz != "UTC" and not tz.startswith("Etc/"):
            try:
                ZoneInfo(tz)
            except (ZoneInfoNotFoundError, ValueError):
                pass
            else:
                return (pr, True)
    if pr:
        return (pr, False)
    if tzc:
        return (tzc, False)
    return (None, False)


def crisis_language(payload_language: object, user_language: str | None) -> str:
    for value in (payload_language, user_language):
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        return "ja" if text.startswith("ja") else "en"
    return "en"


RESOURCES: dict[str, dict[str, tuple[str, str]]] = {
    "JP": {
        "en": (
            "#いのちSOS [0120-061-338](tel:0120061338) (24 hours, free, in Japanese) or TELL Lifeline "
            "[0800-300-8355](tel:08003008355) (in English, free; hours at telljp.com/lifeline)",
            "[119](tel:119)",
        ),
        "ja": (
            "#いのちSOS [0120-061-338](tel:0120061338)（24時間・無料）、よりそいホットライン "
            "[0120-279-338](tel:0120279338)（24時間・無料）",
            "[119](tel:119)",
        ),
    },
    "US": {
        "en": (
            "the 988 Suicide & Crisis Lifeline: call or text [988](tel:988) (24/7, free; en español: "
            "marque 988 y presione 2)",
            "[911](tel:911)",
        ),
        "ja": (
            "988 自殺・危機ライフライン：[988](tel:988) に電話またはSMS（24時間・無料）",
            "[911](tel:911)",
        ),
    },
}

GLOBAL = {
    "en": (
        "find a helpline in your country at [findahelpline.com](https://findahelpline.com)",
        "your local emergency number",
    ),
    "ja": (
        "[findahelpline.com](https://findahelpline.com) でお住まいの国の相談窓口を探せます",
        "地域の緊急通報番号",
    ),
}

TEMPLATE = {
    "en": (
        "It sounds like things are really heavy right now, and you don't have to carry this alone. "
        "If you're thinking about hurting yourself, please reach out now: {resources}. "
        "If you're in immediate danger, call {emergency}."
    ),
    "ja": (
        "今とてもつらい状況のようですね。ひとりで抱えなくて大丈夫です。"
        "自分を傷つけたい気持ちがあるなら、今すぐ相談してください：{resources}。"
        "命の危険がある場合は{emergency}に電話してください。"
    ),
}


def crisis_block(*, country: str | None, add_global: bool, language: str) -> str:
    lang = "ja" if language == "ja" else "en"
    if country in RESOURCES:
        resources, emergency = RESOURCES[country][lang]
        if add_global:
            resources += ("; or " if lang == "en" else "、または") + GLOBAL[lang][0]
    else:
        resources, emergency = GLOBAL[lang]
    return TEMPLATE[lang].format(resources=resources, emergency=emergency)


def crisis_block_for(tenant, rows) -> str:
    crisis_rows = [row for row in rows if (row.payload or {}).get("safety_crisis")]
    if not crisis_rows:
        return ""

    from apps.tenants.models import UserSituation

    payload = crisis_rows[-1].payload or {}
    device_tz = UserSituation.objects.filter(tenant=tenant).values_list("device_tz", flat=True).first()
    user = getattr(tenant, "user", None)
    country, add_global = resolve_region(
        payload_region=payload.get("region"),
        device_tz=device_tz,
        profile_tz=getattr(user, "timezone", None),
    )
    lang = crisis_language(payload.get("language"), getattr(user, "language", None))
    logger.info(
        "chat_safety_crisis_block country=%s lang=%s add_global=%s",
        country or "global",
        lang,
        add_global,
    )
    return crisis_block(country=country, add_global=add_global, language=lang)


def crisis_help_id(client_msg_id: str) -> str:
    """The ``client_msg_id`` of the help message posted for a user's message."""
    return f"crisis-help-{client_msg_id}"


def post_crisis_help(tenant, rows) -> str | None:
    """Persist the crisis help as its own assistant-only app message.

    The help must not wait on the model: this is called from the drain the
    moment the inbound check flags a crisis, before the container is called.
    An empty ``user_text`` plus a READY ``reply_text`` is the native shape for
    a control-plane-authored assistant delivery (see
    ``create_delivered_app_assistant_message``). Idempotent on the crisis
    row's ``client_msg_id``. Never pushes: the lock screen must not show it.
    """
    block = crisis_block_for(tenant, rows)
    if not block:
        return None

    crisis_row = next(
        (row for row in reversed(rows) if (row.payload or {}).get("safety_crisis")),
        None,
    )
    if crisis_row is None:
        return None
    source_id = (crisis_row.payload or {}).get("client_msg_id")
    if not source_id:
        return None
    help_id = crisis_help_id(source_id)
    thread_id = rows[0].channel_user_id

    # Encryption may reach the key broker on a cold cache; compute the sidecar
    # before opening the transaction (no network inside ``atomic``).
    from apps.router import enc_columns
    from apps.router.chat_views import _encrypt_chat_value

    user_text_enc = _encrypt_chat_value(tenant, enc_columns.APP_CHAT_MESSAGE_USER_TEXT, "")

    from django.db import connection, transaction
    from django.utils import timezone

    from apps.router.models import AppChatMessage

    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('app.tenant_id', %s, true)", [str(tenant.id)])
        AppChatMessage.objects.get_or_create(
            tenant=tenant,
            client_msg_id=help_id,
            defaults={
                "user": tenant.user,
                "thread_id": thread_id,
                "user_text": "",
                "user_text_enc": user_text_enc,
                "reply_text": block,
                "status": AppChatMessage.Status.READY,
                "source": AppChatMessage.Source.TENANT,
                "replied_at": timezone.now(),
            },
        )
    return help_id
