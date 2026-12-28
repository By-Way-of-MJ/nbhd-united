"""Production settings (Azure)."""

from .base import *  # noqa: F401,F403
from .base import DATABASES, env

DEBUG = False

# Database — transaction-mode pooling compatibility.
#
# Production runs Django against Supabase via Supavisor. Setting the
# DATABASE_URL env var to the transaction-mode pooler endpoint (port 6543)
# is what actually swaps the connection mode; this setting is the
# Django-side companion that disables server-side cursors so QuerySet
# .iterator() doesn't fall over.
#
# Background: in transaction-mode pooling Postgres backend connections
# are released per transaction, not per client socket. Django's default
# .iterator() opens a named server-side cursor and consumes it across
# multiple transactions, which doesn't survive the connection swap.
# DISABLE_SERVER_SIDE_CURSORS=True makes .iterator() materialize the
# queryset client-side instead. Safe here because the only production
# .iterator() caller (apps/insights/tasks.py — finance-eligible tenants)
# is a tiny set; the others are migrations and ops commands.
#
# Why this matters: 2026-05-15 we observed Supavisor pool exhaustion
# (`EMAXCONNSESSION max clients reached in session mode - pool_size: 15`).
# All 15 backend conns were idle-but-pinned by Django sockets that
# session-mode pooling refused to release. Transaction mode + this
# setting is the canonical Django-on-Supabase pattern.
DATABASES["default"]["DISABLE_SERVER_SIDE_CURSORS"] = True

# Persistent client connections to the Supavisor pooler.
#
# With Django's default CONN_MAX_AGE=0, every request opened a fresh
# psycopg connection to the cross-region pooler: TCP + TLS + SCRAM is
# 5-6 round trips ≈ 600-900ms — measured 2026-06-10 as the bulk of a
# fixed ~1.4s server-side TTFB floor on even 401/404 responses.
#
# Safe with transaction-mode pooling: a persistent CLIENT socket does
# not pin a BACKEND connection (backends are leased per transaction).
# This is the opposite of the 2026-05-15 EMAXCONNSESSION incident,
# which was session-mode pinning. Upper bound on client sockets is
# gunicorn workers × threads + poller, well under Supavisor's client
# limit. Health checks recycle sockets the pooler silently dropped.
DATABASES["default"]["CONN_MAX_AGE"] = env.int("DB_CONN_MAX_AGE", default=600)
DATABASES["default"]["CONN_HEALTH_CHECKS"] = True

# Disable psycopg3 client-side prepared statements under transaction-mode
# pooling. In transaction mode (port 6543) Supavisor leases a different
# backend per transaction, so a statement PREPAREd on backend A is not
# guaranteed to exist when the next execution lands on backend B —
# psycopg3's default (prepare a query after 5 executions) would then raise
# `prepared statement "_pg3_N" does not exist`. Setting prepare_threshold
# to None turns off auto-preparation entirely; the per-statement cost is
# negligible and it makes the 5432→6543 cutover safe. Harmless on the
# direct/session connection too (it just never prepares), and on local/CI
# (psycopg3 there as well). The EMAXCONNSESSION incidents (2026-05-15,
# 2026-06-12 silent Telegram drops) traced to the secret being pointed at
# the SESSION pooler (5432) instead of 6543 — once corrected, this guard
# keeps transaction mode from surfacing a prepared-statement regression.
DATABASES["default"].setdefault("OPTIONS", {})
DATABASES["default"]["OPTIONS"]["prepare_threshold"] = None

# TCP keepalives on the client→Supavisor socket.
#
# The DB is in Supabase us-west-1 while Django runs in Azure westus2, ~28ms per
# round trip (2026-12). When this was written the DB was in Sydney at ~152ms, so a
# fresh psycopg connect (TCP + TLS + SCRAM ≈ 5-6 round trips) cost ~900ms. CONN_MAX_AGE
# is meant to amortize that across a connection's 600s life, but it only pays off
# if the socket survives between requests. With gthread (2×8 = up to 16
# thread-local connections) and bursty/low single-client traffic (e.g. the iOS
# chat poll every ~30s), any given thread's socket sits idle for minutes — long
# enough for an intermediate NAT/load-balancer (Azure outbound SNAT idle ~4min)
# to silently reap it. CONN_HEALTH_CHECKS then finds a dead socket and reconnects,
# charging the ~900ms handshake to that request's FIRST query (the JWT auth user
# lookup) — which is exactly the >1s "Slow DB Query" Sentry flagged on
# /api/v1/chat/messages/ (2026-06-24). Postgres' own keepalive is server→client
# (tcp_keepalives_idle=1800) and doesn't keep the client socket warm.
#
# Client-side keepalives send a probe after 30s of idleness, resetting the NAT
# idle timer so the persistent connection actually persists and CONN_MAX_AGE
# delivers reuse. libpq params, passed straight through by psycopg3.
DATABASES["default"]["OPTIONS"]["keepalives"] = 1
DATABASES["default"]["OPTIONS"]["keepalives_idle"] = 30
DATABASES["default"]["OPTIONS"]["keepalives_interval"] = 10
DATABASES["default"]["OPTIONS"]["keepalives_count"] = 5

# Skip the health check's ``SELECT 1`` round trip when the socket shows locally
# that a recently used connection is still open. See config/db_backend/base.py.
# Must stay under Azure's ~4 min SNAT idle timeout; set to 0 to always ping.
DATABASES["default"]["ENGINE"] = "config.db_backend"
DB_HEALTH_CHECK_MAX_IDLE_S = env.int("DB_HEALTH_CHECK_MAX_IDLE_S", default=180)

# Security
SECURE_SSL_REDIRECT = True
SECURE_HSTS_SECONDS = 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Email — Mailgun via SMTP. Credentials come from the Mailgun dashboard
# under Sending → Domain settings → SMTP credentials (login is usually
# postmaster@<MAILGUN_SENDER_DOMAIN>). If EMAIL_HOST_USER is unset we
# fall back to the console backend so misconfiguration is loud rather
# than silently dropping mail.
if env("EMAIL_HOST_USER", default=""):
    EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    EMAIL_HOST = env("EMAIL_HOST", default="smtp.mailgun.org")
    EMAIL_PORT = env.int("EMAIL_PORT", default=587)
    EMAIL_USE_TLS = env.bool("EMAIL_USE_TLS", default=True)
    EMAIL_HOST_USER = env("EMAIL_HOST_USER")
    EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD")
    EMAIL_TIMEOUT = env.int("EMAIL_TIMEOUT", default=10)
else:
    EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"

DEFAULT_FROM_EMAIL = env(
    "DEFAULT_FROM_EMAIL",
    default="NBHD United <noreply@neighborhoodunited.org>",
)

# Steward's daily digest is the default eval-health surface. Set this to true/1
# to restore legacy per-run failure and reaper emails without a deploy.
EVAL_EMAIL_ALERTS_ENABLED = env.bool("EVAL_EMAIL_ALERTS_ENABLED", default=False)

# Steward smoke detector. These names intentionally mirror the Azure Container
# App env vars verbatim (invariant §10). Empty ingest secret is fail-closed at
# the endpoints; empty alert-email/dead-man values disable those optional paths.
STEWARD_INGEST_SECRET = env("STEWARD_INGEST_SECRET", default="")
OWNER_STATUS_KEY = env("OWNER_STATUS_KEY", default="")
# Legacy rollout settings; Steward no longer reads these Telegram values.
STEWARD_TELEGRAM_BOT_TOKEN = env("STEWARD_TELEGRAM_BOT_TOKEN", default="")
STEWARD_TELEGRAM_CHAT_ID = env("STEWARD_TELEGRAM_CHAT_ID", default="")
STEWARD_ALERT_EMAIL = env("STEWARD_ALERT_EMAIL", default="")
STEWARD_DEADMAN_URL = env("STEWARD_DEADMAN_URL", default="")
# Read-only GitHub keys: one per owner (MJ's own repos, then By-Way-of-MJ's).
STEWARD_GITHUB_TOKEN = env("STEWARD_GITHUB_TOKEN", default="")
STEWARD_GITHUB_ORG_TOKEN = env("STEWARD_GITHUB_ORG_TOKEN", default="")
STEWARD_ASC_KEY_ID = env("STEWARD_ASC_KEY_ID", default="")
STEWARD_ASC_ISSUER_ID = env("STEWARD_ASC_ISSUER_ID", default="")
STEWARD_ASC_PRIVATE_KEY = env("STEWARD_ASC_PRIVATE_KEY", default="").replace("\\n", "\n")
STEWARD_OPENROUTER_MGMT_KEY = env("STEWARD_OPENROUTER_MGMT_KEY", default="")
STEWARD_OPENROUTER_CANARY_TENANT_ID = env(
    "STEWARD_OPENROUTER_CANARY_TENANT_ID",
    default="",
)

# Task-hygiene cron canary gate — mirror of the base.py name so the deploy's
# Azure Container App env vars are documented here. Comma-separated tenant
# UUIDs. UNSET (the state at deploy time) means the cron seeds for nobody;
# add the canary's id to the Container App to open it for that tenant only.
TASK_HYGIENE_TENANT_IDS = env("TASK_HYGIENE_TENANT_IDS", default="")

# Meditation trend signals canary gate — comma-separated tenant UUIDs or "*";
# EMPTY MEANS NOBODY (raw words/stars/goals stay in the prompt when unset).
MEDITATION_TRENDS_TENANT_IDS = env("MEDITATION_TRENDS_TENANT_IDS", default="")

# Lost cron-wake re-booking gate — mirror of the base.py name (must match the
# Azure Container App env var). Comma-separated tenant UUIDs or "*"; unset = nobody.
CRON_WAKE_REARM_TENANT_IDS = env("CRON_WAKE_REARM_TENANT_IDS", default="")

# Evening Check-in tomorrow-prep step — mirror of the base.py name so the
# deploy's Azure Container App env vars are documented here. Comma-separated
# tenant UUIDs or "*"; empty/unset means nobody.
EVENING_TOMORROW_PREP_TENANT_IDS = env("EVENING_TOMORROW_PREP_TENANT_IDS", default="")
TAINT_CARRY_TENANT_IDS = env("TAINT_CARRY_TENANT_IDS", default="")
HEARTBEAT_NUDGE_DEDUP_TENANT_IDS = env("HEARTBEAT_NUDGE_DEDUP_TENANT_IDS", default="")
ONE_QUESTION_TENANT_IDS = env("ONE_QUESTION_TENANT_IDS", default="")
SEND_TEST_TENANT_IDS = env("SEND_TEST_TENANT_IDS", default="")
# Enable only after the running journal-tools manifest includes attentionHoldsEnabled.
ATTENTION_HOLD_TENANT_IDS = env("ATTENTION_HOLD_TENANT_IDS", default="")
KEEP_CHATTING_TENANT_IDS = env("KEEP_CHATTING_TENANT_IDS", default="")
# A2UI surfaces in chat (rollout gate; comma-separated tenant UUIDs or *; empty = nobody)
CHAT_SURFACES_TENANT_IDS = env("CHAT_SURFACES_TENANT_IDS", default="")
CHAT_STEPS_TENANT_IDS = env("CHAT_STEPS_TENANT_IDS", default="")

# iOS paywall gate — mirror of the base.py name so the Container App env var is
# documented here. Comma-separated tenant UUIDs or "*"; UNSET (the state at
# deploy time) means nobody is refused. Only paused tenants on paywall>=2 iOS
# builds are ever affected.
IOS_PAYWALL_ENFORCE_TENANT_IDS = env("IOS_PAYWALL_ENFORCE_TENANT_IDS", default="")

# Hourly Jev "worth a message?" SHADOW check — mirror of the base.py name so
# the Container App env vars are documented here. Comma-separated tenant UUIDs
# or "*"; empty/unset means nobody. Logs Jev's decision only — never sends.
JEV_HEARTBEAT_SHADOW_TENANT_IDS = env("JEV_HEARTBEAT_SHADOW_TENANT_IDS", default="")
# Proactive calendar heads-ups canary gate ("notice things for me"). Comma-separated
# tenant UUIDs, "*" = all; EMPTY MEANS NOBODY. Also needs Tenant.proactive_signals_enabled.
PROACTIVE_SIGNALS_TENANT_IDS = env("PROACTIVE_SIGNALS_TENANT_IDS", default="")
# Always-on Phase 1 spike (apps/orchestrator/timer_spike.py): tenants allowed to receive
# Django-fired test turns. EMPTY MEANS NOBODY. Temporary — remove with the spike module.
TIMER_SPIKE_TENANT_IDS = env("TIMER_SPIKE_TENANT_IDS", default="")

# Storage key cache canary gate. Container App env var names MUST match;
# empty keeps the existing per-operation listKeys behavior.
AZURE_STORAGE_KEY_CACHE_TENANT_IDS = env("AZURE_STORAGE_KEY_CACHE_TENANT_IDS", default="")
AZURE_STORAGE_KEY_CACHE_TTL_SECONDS = env("AZURE_STORAGE_KEY_CACHE_TTL_SECONDS", default="300")
# Which storage account key nbhd uses: "0" = key1, "1" = key2 (rotation 2026-10).
AZURE_STORAGE_KEY_INDEX = env("AZURE_STORAGE_KEY_INDEX", default="1")

# USER.md skip-unchanged canary gate. Container App env var name MUST match.
USER_MD_SKIP_UNCHANGED_TENANT_IDS = env("USER_MD_SKIP_UNCHANGED_TENANT_IDS", default="")

# Morning Briefing programmatic-weather canary gate (nbhd_weather_briefing
# tool). Container App env var name MUST match. EMPTY MEANS NOBODY; open a
# tenant only once its running OpenClaw image ships the tool.
BRIEFING_WEATHER_TOOL_TENANT_IDS = env("BRIEFING_WEATHER_TOOL_TENANT_IDS", default="")

# Brave "LLM Context" search mode (web_search returns page excerpts, not one-line
# descriptions). Comma-separated tenant UUIDs or ``*``; EMPTY MEANS NOBODY. Only
# applied to tenants on the 9.4 config shape. Container App env var name MUST match.
BRAVE_LLM_CONTEXT_TENANT_IDS = env("BRAVE_LLM_CONTEXT_TENANT_IDS", default="")

# OpenClaw image auto-roll allowlist. Container App env var name MUST match.
# EMPTY MEANS NOBODY: a deploy bumps OPENCLAW_IMAGE_TAG but apply_pending_configs
# + wake refresh only move a tenant onto it if listed here (comma-separated
# UUIDs) or if "*". Staged rollout for 2026.9.4: set the canary UUID, then widen.
OPENCLAW_IMAGE_ROLLOUT_TENANT_IDS = env("OPENCLAW_IMAGE_ROLLOUT_TENANT_IDS", default="")

# Automatic 5.28 -> 9.4 upgrade at idle time (apps/orchestrator/openclaw_auto_upgrade.py).
# OFF unless OPENCLAW_AUTO_UPGRADE_ENABLED is true. The allowlist works like the
# image rollout one: EMPTY MEANS NOBODY, "*" means every 5.28 tenant. The tag
# defaults to OPENCLAW_IMAGE_TAG and must be an immutable 2026.9.4-<sha>. Jev
# only breaks ties on unrecognised failures, behind its own flag. Container App
# env var names MUST match.
OPENCLAW_AUTO_UPGRADE_ENABLED = env.bool("OPENCLAW_AUTO_UPGRADE_ENABLED", default=False)
OPENCLAW_AUTO_UPGRADE_TENANT_IDS = env("OPENCLAW_AUTO_UPGRADE_TENANT_IDS", default="")
OPENCLAW_AUTO_UPGRADE_TAG = env("OPENCLAW_AUTO_UPGRADE_TAG", default="")
OPENCLAW_AUTO_UPGRADE_JEV_ENABLED = env.bool("OPENCLAW_AUTO_UPGRADE_JEV_ENABLED", default=False)

# Dropped-turn retry canary gate. The Azure Container App env var name MUST
# match RETRY_DROPPED_TENANT_IDS exactly. Comma-separated tenant UUIDs; empty
# means nobody, preserving the standard error notification path for the fleet.
RETRY_DROPPED_TENANT_IDS = env("RETRY_DROPPED_TENANT_IDS", default="")

# W4 historical migration/demotion commit allowlist. The Azure Container App
# env var name MUST match W4_MIGRATION_TENANT_IDS exactly. Comma-separated
# tenant UUIDs; empty means no production content or receipt writes.
W4_MIGRATION_TENANT_IDS = env("W4_MIGRATION_TENANT_IDS", default="")

# YardTalk one-time purchase + validation. The Price id is a Container App
# config value; the HMAC key is a Key Vault-backed secretref.
YARDTALK_STRIPE_PRICE_ID = env("YARDTALK_STRIPE_PRICE_ID", default="")
YARDTALK_LICENSE_RECEIPT_SECRET = env("YARDTALK_LICENSE_RECEIPT_SECRET", default="")

# Eval journey canaries (Wave B) — mirror of the base.py names so the deploy's
# Azure Container App env vars are documented here. EVAL_JOURNEY_TENANT_ID +
# EVAL_JOURNEY_PAT must be set for the journey probes; EVAL_BEHAVIOR_TENANT_ID is
# plumbed now but only used from Wave D. The probes target the synthetic tenant
# by id — never a hardcoded UUID.
EVAL_JOURNEY_TENANT_ID = env("EVAL_JOURNEY_TENANT_ID", default="")
EVAL_BEHAVIOR_TENANT_ID = env("EVAL_BEHAVIOR_TENANT_ID", default="")
EVAL_JOURNEY_PAT = env("EVAL_JOURNEY_PAT", default="")
# Wave D behavior suite PAT (secretref eval-behavior-pat on the Container App).
# Mirrors the eval-journey-pat wiring; provisioned as an ops step. See base.py.
EVAL_BEHAVIOR_PAT = env("EVAL_BEHAVIOR_PAT", default="")

# sautai Phase 0 M2M bridge (docs/sautai-phase0-contract.md). Both names MUST
# match the Azure Container App env vars exactly (invariant §10). No default
# host/secret ON PURPOSE: an unset value makes the runtime proxy + QStash worker
# fail loud ("sautai integration is not configured") rather than silently POST a
# user's email to the wrong host. SAUTAI_PLATFORM_SECRET is platform-level
# (control-plane to control-plane) and is NEVER delivered to a tenant container.
SAUTAI_M2M_BASE_URL = env("SAUTAI_M2M_BASE_URL", default="")
SAUTAI_PLATFORM_SECRET = env("SAUTAI_PLATFORM_SECRET", default="")

# Cron ghost-sweep rollout gate. The Azure Container App env var name MUST
# match CRON_GHOST_SWEEP_TENANTS exactly (invariant §10).
CRON_GHOST_SWEEP_TENANTS = env("CRON_GHOST_SWEEP_TENANTS", default="")

# Proactive-delivery retry-suppression rollout gate. The Azure Container App
# env var name MUST match NBHD_DELIVERY_DEDUP_TENANTS exactly (invariant §10).
NBHD_DELIVERY_DEDUP_TENANTS = env("NBHD_DELIVERY_DEDUP_TENANTS", default="")

# CORS — production uses the explicit allowlist from CORS_ALLOWED_ORIGINS in base.py.
# Do NOT set CORS_ALLOW_ALL_ORIGINS here (that is dev-only).

# Logging — stdout/stderr goes to Container Apps Log Analytics.
# The `redact_byo_paste_body` filter is a defensive backstop to keep
# BYO subscription tokens out of access logs (primary defense lives in
# the BYO views — they never log request bodies).
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {name} {message}",
            "style": "{",
        },
    },
    "filters": {
        "redact_byo_paste_body": {
            "()": "apps.byo_models.logging_filters.RedactBYOPasteBody",
        },
        # Scrubs the shared Telegram bot token out of every record on its way to
        # stdout. httpx logs each outbound Bot API request at INFO with the token
        # embedded in the URL path; without this it streams into Log Analytics.
        "redact_telegram_token": {
            "()": "apps.router.logging_filters.RedactTelegramToken",
        },
        # Strips query strings from httpx request lines. Queries can carry user
        # data (e.g. geocode place names in ?name=<city>); host, path, and
        # status are kept.
        "redact_httpx_query": {
            "()": "apps.router.logging_filters.RedactHttpxQuery",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose",
            "filters": ["redact_byo_paste_body", "redact_telegram_token", "redact_httpx_query"],
        },
    },
    "loggers": {
        "azure": {"level": "WARNING"},
    },
    "root": {
        "handlers": ["console"],
        "level": "INFO",
    },
}
