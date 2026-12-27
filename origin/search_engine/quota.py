"""Per-tier quota helpers.

A single `ModelUsageCounter` table holds counts for every metered
dimension, distinguished by the `model_name` field which acts as a
polymorphic key:

  - `"gemini-2.5-flash"`, `"claude-sonnet-4-6"`, ...
        → per-model agent ask count (daily).
  - `LLM_ASK_KEY = "__llm_ask__"`
        → daily total of agent asks (any model).
  - `WEB_SEARCH_KEY = "__web_search__"`
        → daily total of Tavily web searches.
  - `TASK_CREATE_KEY = "__task_create__"`
        → task creations, summed over the UTC calendar month.
  - `NOTE_CREATE_KEY = "__note_create__"`
        → note creations (personal + task + chat share one cap),
          summed over the UTC calendar month.

Monthly keys still write one row per (user, key, UTC day) — the month
usage is the SUM of the month's daily rows. Creations are what's
counted: deleting a resource never refunds quota (notes hard-delete,
so a COUNT(*) over source tables couldn't even see past creations).

Tier resolution: a user's *effective* tier is the best of their own
`CustomUser.tier` and the `plan` of every team they actively belong
to (one paying team upgrades all its members). Per-tier limits live
in `settings.SEARCH_ENGINE["TIER_QUOTAS"]`; the effective tier is
cached for 60s per user (see `get_effective_tier`).

Non-counter dimensions resolved from the same table of limits:
`message_retention_days` (chat history visibility window),
`upload_max_mb` (per-file attachment ceiling) and `upload_total_mb`
(everything one person has uploaded).

Fail-open policy: quota checks and counter writes are best-effort —
an infra error (DB/Redis hiccup) must never block the user's actual
request. `check_remaining_monthly` returns "allowed" on any internal
error; `increment_usage` swallows and logs.

Race note: `(check_remaining*, increment_usage)` is not atomic. Two
concurrent requests at 9/10 both pass the pre-check and both
increment, yielding 11/10. Accepted for v1 — the over-count is at
most the worker's concurrent-request count and the next call still
gets blocked. If this matters, wrap the pair in `select_for_update`
inside `transaction.atomic`.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.core.cache import cache
from django.db.models import F, Sum
from django.utils import timezone

from origin.models.common.team_models import TeamMaster
from origin.models.common.usage_models import ModelUsageCounter
from origin.models.common.user_models import CustomUser

log = logging.getLogger(__name__)

# Sentinel keys for the cross-dimensional counters in `ModelUsageCounter`.
# Chosen with leading + trailing underscores so they can never collide
# with a real model id from `MODEL_CATALOG`.
LLM_ASK_KEY = "__llm_ask__"
WEB_SEARCH_KEY = "__web_search__"
TASK_CREATE_KEY = "__task_create__"
NOTE_CREATE_KEY = "__note_create__"

# Sentinel key → TIER_QUOTAS config key for the monthly dimensions.
_MONTHLY_CFG_KEYS = {
    TASK_CREATE_KEY: "task_create_monthly",
    NOTE_CREATE_KEY: "note_create_monthly",
}

# Tier ladder for effective-tier resolution (higher wins).
_TIER_RANK = {"free": 0, "core": 1, "pro": 2, "max": 3, "enterprise": 4}

# What a running first-month trial reads as (`origin.services.first_month_trial.TRIAL_PLAN`,
# duplicated as a literal so this module needs no import from there).
_TRIAL_TIER = "core"

_EFFECTIVE_TIER_CACHE_SECONDS = 60
_EFFECTIVE_TIER_CACHE_PREFIX = "effective_tier:"


def get_user_tier(user_id: str) -> str:
    """Return the user's own tier ('free' | 'core' | 'pro' | 'max' | 'enterprise').

    This is the PERSONAL tier only — quota resolution should almost
    always go through `get_effective_tier`, which also considers team
    plans. Falls back to 'free' if the user can't be loaded —
    defensive against bad input; never raises.
    """
    try:
        tier = CustomUser.objects.filter(id=user_id).values_list("tier", flat=True).first()
    except Exception:  # noqa: BLE001
        log.exception("get_user_tier failed for user_id=%s", user_id)
        return "free"
    return tier or "free"


def _personal_tier_and_trial_end(user_id: str):
    """`(tier, trial_ends_at, is_demo)` for the user in ONE query (the trial row is a LEFT JOIN).

    Same contract as `get_user_tier`: never raises, 'free', no trial and not demo when the user
    cannot be loaded. `is_demo` rides on the same row so telling a demo visitor apart (MIP-2341)
    costs no query of its own."""
    try:
        row = (
            CustomUser.objects.filter(id=user_id)
            .values_list("tier", "core_trial__ends_at", "is_demo")
            .first()
        )
    except Exception:  # noqa: BLE001
        log.exception("personal tier lookup failed for user_id=%s", user_id)
        return "free", None, False
    if not row:
        return "free", None, False
    return row[0] or "free", row[1], bool(row[2])


def resolve_effective_tier(user_id: str) -> dict:
    """Return `{"tier", "source", "team_name", "trial_ends_at"}` for the user.

    `tier` is the best of the user's own `CustomUser.tier`, the
    `plan` of every non-deleted team they actively belong to, and Core
    while a first-month trial (`CoreTrial`, MIP-1737) is running.
    `source` is `"personal"` or `"team"`; `team_name` names the
    granting team when `source == "team"` (else None). `trial_ends_at`
    is an ISO timestamp ONLY when the running trial is what grants the
    tier (a payer or a paying team's member gets None: the trial does
    not change what they have). A trial ends by the clock here, with
    nothing written, so a Stripe webhook cannot end it early and it
    cannot lower anyone. Cached for 60s per user (no longer than the
    trial has left) — tier changes propagate within a minute, which is
    accepted (`invalidate_effective_tier` shortens that for the CLI
    paths).
    """
    cache_key = f"{_EFFECTIVE_TIER_CACHE_PREFIX}{user_id}"
    try:
        cached = cache.get(cache_key)
    except Exception:  # noqa: BLE001 - the database below answers instead
        log.warning("effective tier cache read failed for user_id=%s", user_id, exc_info=True)
        cached = None
    # `is_demo` is part of a valid entry: an entry cached by the release before it was added is
    # read again rather than trusted as "not a demo user".
    if isinstance(cached, dict) and "tier" in cached and "is_demo" in cached:
        return cached

    best, trial_ends_at, is_demo = _personal_tier_and_trial_end(user_id)
    try:
        team_plans = list(
            TeamMaster.objects.filter(
                team_members__attendee_id=user_id,
                team_members__is_deleted=False,
                is_deleted=False,
            ).values_list("plan", "team_name")
        )
    except Exception:  # noqa: BLE001
        # Fail open to the personal tier — a team-lookup hiccup must
        # never downgrade a request to an error.
        log.exception("resolve_effective_tier team lookup failed for user_id=%s", user_id)
        team_plans = []
    resolved, ttl = _best_of(best, team_plans, trial_ends_at)
    resolved = {**resolved, "is_demo": is_demo}
    try:
        cache.set(cache_key, resolved, ttl)
    except Exception:  # noqa: BLE001
        log.warning("effective tier cache write failed for user_id=%s", user_id, exc_info=True)
    return resolved


def _best_of(personal: str, team_plans, trial_ends_at) -> tuple[dict, int]:
    """`(what resolve_effective_tier answers, for how many seconds it holds)`. `team_plans`: the
    `(plan, team name)` of each live team the person is on."""
    resolved = {"tier": personal, "source": "personal", "team_name": None, "trial_ends_at": None}
    for plan, team_name in team_plans:
        if _TIER_RANK.get(plan or "free", 0) > _TIER_RANK.get(resolved["tier"], 0):
            resolved = {
                "tier": plan,
                "source": "team",
                "team_name": team_name,
                "trial_ends_at": None,
            }
    ttl = _EFFECTIVE_TIER_CACHE_SECONDS
    if trial_ends_at is not None:
        left = (trial_ends_at - timezone.now()).total_seconds()
        # Core is one more CANDIDATE: it lifts only someone who would otherwise read lower.
        if left > 0 and _TIER_RANK[_TRIAL_TIER] > _TIER_RANK.get(resolved["tier"], 0):
            resolved = {
                "tier": _TRIAL_TIER,
                "source": "personal",
                "team_name": None,
                "trial_ends_at": trial_ends_at.isoformat(),
            }
            # Never keep an answer past the moment it stops being true.
            ttl = max(1, min(ttl, int(left)))
    return resolved, ttl


def get_effective_tier(user_id: str) -> str:
    """Best of the user's own tier and their teams' plans."""
    return resolve_effective_tier(user_id)["tier"]


def get_effective_tiers(user_ids) -> dict[str, str]:
    """`{user id: get_effective_tier(user id)}`, from the same cache, and in two queries for
    everyone it does not hold. It does not fill the cache. Raises when the database does."""
    ids = {str(uid) for uid in user_ids}
    try:
        held = cache.get_many([f"{_EFFECTIVE_TIER_CACHE_PREFIX}{uid}" for uid in ids])
    except Exception:  # noqa: BLE001 - the database below answers instead
        log.warning("effective tiers cache read failed", exc_info=True)
        held = {}
    tiers = {
        key.removeprefix(_EFFECTIVE_TIER_CACHE_PREFIX): entry["tier"]
        for key, entry in held.items()
        if isinstance(entry, dict) and "tier" in entry and "is_demo" in entry
    }
    missing = ids - tiers.keys()
    if not missing:
        return tiers
    plans: dict[str, list] = {uid: [] for uid in missing}
    for uid, plan, team_name in TeamMaster.objects.filter(
        team_members__attendee_id__in=missing,
        team_members__is_deleted=False,
        is_deleted=False,
    ).values_list("team_members__attendee_id", "plan", "team_name"):
        plans[str(uid)].append((plan, team_name))
    own = {
        str(uid): (tier or "free", trial_ends_at)
        for uid, tier, trial_ends_at in CustomUser.objects.filter(id__in=missing).values_list(
            "id", "tier", "core_trial__ends_at"
        )
    }
    for uid in missing:
        tier, trial_ends_at = own.get(uid, ("free", None))
        tiers[uid] = _best_of(tier, plans[uid], trial_ends_at)[0]["tier"]
    return tiers


def invalidate_effective_tier(user_ids) -> None:
    """Best-effort cache eviction after a tier/plan change."""
    try:
        cache.delete_many([f"{_EFFECTIVE_TIER_CACHE_PREFIX}{uid}" for uid in user_ids])
    except Exception:  # noqa: BLE001
        log.exception("invalidate_effective_tier failed")


def _tier_cfg(tier: str) -> dict:
    """Return the TIER_QUOTAS dict for `tier`, or `free`'s if missing."""
    all_tiers = settings.SEARCH_ENGINE.get("TIER_QUOTAS") or {}
    return all_tiers.get(tier) or all_tiers.get("free") or {}


def _user_cfg(user_id: str) -> dict:
    return _tier_cfg(get_effective_tier(user_id))


def get_quota(user_id: str, key: str) -> int | None:
    """Return the quota for this user + counter key.

    Returns `None` to mean "no quota applies" (treated as unlimited at
    enforcement sites).

    Dispatch:
      - `LLM_ASK_KEY`     → `tier_cfg["llm_ask_daily"]`.
      - `WEB_SEARCH_KEY`  → `tier_cfg["web_search_daily"]`.
      - `TASK_CREATE_KEY` → `tier_cfg["task_create_monthly"]`.
      - `NOTE_CREATE_KEY` → `tier_cfg["note_create_monthly"]`.
      - any model id      → `tier_cfg["model_daily"].get(key)`.
    """
    cfg = _user_cfg(user_id)
    if key == LLM_ASK_KEY:
        v = cfg.get("llm_ask_daily")
    elif key == WEB_SEARCH_KEY:
        v = cfg.get("web_search_daily")
    elif key in _MONTHLY_CFG_KEYS:
        v = cfg.get(_MONTHLY_CFG_KEYS[key])
    else:
        v = (cfg.get("model_daily") or {}).get(key)
    if v is None:
        return None
    return int(v)


def get_used_today(user_id: str, key: str) -> int:
    """Today's (UTC) count for this user + key. 0 if no row yet."""
    today = timezone.now().date()
    row = (
        ModelUsageCounter.objects.filter(user_id=user_id, model_name=key, usage_date=today)
        .only("count")
        .first()
    )
    return int(row.count) if row else 0


def get_used_month(user_id: str, key: str) -> int:
    """This UTC calendar month's total for this user + key."""
    month_start = timezone.now().date().replace(day=1)
    agg = ModelUsageCounter.objects.filter(
        user_id=user_id, model_name=key, usage_date__gte=month_start
    ).aggregate(total=Sum("count"))
    return int(agg["total"] or 0)


def check_remaining(user_id: str, key: str) -> tuple[bool, int, int | None]:
    """Return (allowed, used_today, limit_or_None) for a DAILY key.

    - `allowed=True` when no quota applies (limit is None) or
      `used_today < limit`.
    - `allowed=False` when the quota is exhausted.
    """
    limit = get_quota(user_id, key)
    used = get_used_today(user_id, key)
    if limit is None:
        return True, used, None
    return used < limit, used, limit


def check_remaining_monthly(user_id: str, key: str, n: int = 1) -> tuple[bool, int, int | None]:
    """Return (allowed, used_this_month, limit_or_None) for a MONTHLY key.

    `n` is how many units the caller is about to consume — bulk
    creators (e.g. the create_task_plan agent tool) pass the batch
    size so a plan can't blow past the cap one approval at a time.

    Fail-open: any internal error returns (True, 0, None) — a counter
    outage must never block the user's write.
    """
    try:
        limit = get_quota(user_id, key)
        used = get_used_month(user_id, key)
        if limit is None:
            return True, used, None
        return used + n <= limit, used, limit
    except Exception:  # noqa: BLE001
        log.exception("check_remaining_monthly failed for user=%s key=%s", user_id, key)
        return True, 0, None


def increment_usage(user_id: str, key: str, amount: int = 1) -> None:
    """Atomically add `amount` to today's counter for (user, key).

    Failures are swallowed and logged — a counter write must never
    block the user's actual request.
    """
    today = timezone.now().date()
    try:
        obj, created = ModelUsageCounter.objects.get_or_create(
            user_id=user_id,
            model_name=key,
            usage_date=today,
            defaults={"count": amount},
        )
        if not created:
            ModelUsageCounter.objects.filter(pk=obj.pk).update(count=F("count") + amount)
    except Exception:  # noqa: BLE001
        log.exception("increment_usage failed for user=%s key=%s", user_id, key)


def get_message_retention_days(user_id: str) -> int | None:
    """Chat-history window (days) for the VIEWING user, or None = unlimited.

    Fail-open: errors return None (full history) — never hide data
    because of an infra hiccup.
    """
    try:
        v = _user_cfg(user_id).get("message_retention_days")
        return int(v) if v is not None else None
    except Exception:  # noqa: BLE001
        log.exception("get_message_retention_days failed for user=%s", user_id)
        return None


def get_message_retention_days_of(user_ids) -> dict[str, int | None]:
    """`get_message_retention_days` for many people, in at most two queries. Fail-open like it."""
    ids = {str(uid) for uid in user_ids}
    try:
        days = {
            uid: _tier_cfg(tier).get("message_retention_days")
            for uid, tier in get_effective_tiers(ids).items()
        }
        return {uid: int(v) if v is not None else None for uid, v in days.items()}
    except Exception:  # noqa: BLE001
        log.exception("get_message_retention_days_of failed for %d users", len(ids))
        return dict.fromkeys(ids)


def get_upload_max_bytes(user_id: str) -> int | None:
    """Per-file upload ceiling in bytes, or None = no tier-specific limit.

    Callers fall back to their own absolute ceiling when None.
    Fail-open: errors return None.
    """
    try:
        v = _user_cfg(user_id).get("upload_max_mb")
        return int(v) * 1024 * 1024 if v is not None else None
    except Exception:  # noqa: BLE001
        log.exception("get_upload_max_bytes failed for user=%s", user_id)
        return None


def get_upload_total_bytes(user_id: str) -> int | None:
    """How much one person may have uploaded in all, in bytes, or None = no limit.
    Fail-open: errors return None."""
    try:
        v = _user_cfg(user_id).get("upload_total_mb")
        return int(v) * 1024 * 1024 if v is not None else None
    except Exception:  # noqa: BLE001
        log.exception("get_upload_total_bytes failed for user=%s", user_id)
        return None


# --- UX-pillar capability dimensions ---------------------------------
#
# The tier model's experience ladder (genos-docs
# operations/UX_TIER_MODEL_PLAN.md): what the agent may do, how deeply
# it thinks, what it remembers, what it can see, and whether it comes
# to you. Two contracts every accessor below honours:
#
#   * Fail-open: an infra error, a MISSING key (e.g. a
#     TIER_QUOTAS_JSON override written before the key existed), or an
#     unrecognized value all resolve to the PERMISSIVE default — a
#     Redis hiccup or a stale ops override must never silently
#     downgrade someone.
#   * Normalization: enforcement sites only ever see values from the
#     declared vocabulary; anything else is logged and replaced.

_AGENT_TOOL_LEVELS = ("read", "act", "organize")
_EFFORT_LEVELS = ("low", "medium", "high")
_AGENT_MEMORY_LEVELS = ("none", "own", "team")
_ALL_INTEGRATIONS = ("web", "google_calendar", "github")


def _capability(user_id: str, key: str, default):
    """`_user_cfg` lookup under the fail-open contract above."""
    try:
        v = _user_cfg(user_id).get(key)
        return default if v is None else v
    except Exception:  # noqa: BLE001
        log.exception("capability lookup failed for user=%s key=%s", user_id, key)
        return default


def _enum_capability(user_id: str, key: str, allowed: tuple, default: str) -> str:
    v = _capability(user_id, key, default)
    if v not in allowed:
        log.warning("TIER_QUOTAS %s=%r not in %s; using %r", key, v, allowed, default)
        return default
    return v


def get_agent_tool_level(user_id: str) -> str:
    """Agency ladder: 'read' (answers) | 'act' (single writes) |
    'organize' (composite writes). Permissive default: 'organize'."""
    return _enum_capability(user_id, "agent_tool_level", _AGENT_TOOL_LEVELS, "organize")


def get_max_effort(user_id: str) -> str:
    """Ceiling on the effort ladder: 'low' | 'medium' | 'high'.

    Enforcement CLAMPS a saved preference down to this — it never
    rejects the request (the preference outlives the subscription).
    Permissive default: 'high'. A demo visitor is held to the default effort
    (`DEMO_AI_MAX_EFFORT`, MIP-2341) whatever their team's plan says, so every ask, skill
    and report that clamps to this ceiling runs on the default model.
    """
    from origin.services.demo_ai_limits import DEMO_AI_MAX_EFFORT, is_demo_user  # noqa: PLC0415

    if is_demo_user(user_id):
        return DEMO_AI_MAX_EFFORT
    return _enum_capability(user_id, "max_effort", _EFFORT_LEVELS, "high")


def get_auto_effort(user_id: str) -> bool:
    """Whether the tier may use the 'auto' (adaptive) effort router. Never for a demo visitor."""
    from origin.services.demo_ai_limits import is_demo_user  # noqa: PLC0415

    if is_demo_user(user_id):
        return False
    return bool(_capability(user_id, "auto_effort", True))


def get_agent_memory(user_id: str) -> str:
    """Memory lanes the agent may recall from: 'none' | 'own' (the
    user's past conversations) | 'team' (+ collected team answers).
    Permissive default: 'team'."""
    return _enum_capability(user_id, "agent_memory", _AGENT_MEMORY_LEVELS, "team")


def get_agent_history_retention_days(user_id: str) -> int | None:
    """Agent session history window (days), or None = unlimited.

    Windows are session-anchored (`last_active_at`) and HIDE, never
    delete — an upgrade restores full history. Fail-open: None.
    """
    try:
        v = _user_cfg(user_id).get("agent_history_retention_days")
        return int(v) if v is not None else None
    except Exception:  # noqa: BLE001
        log.exception("get_agent_history_retention_days failed for user=%s", user_id)
        return None


def get_integrations(user_id: str) -> list[str]:
    """Integration allowlist ('web' | 'google_calendar' | 'github').

    An explicit [] is a real restriction (Free); only a MISSING key or
    an error resolves to the full permissive list. Unknown names are
    kept — enforcement maps known names to tools, so they are inert.
    """
    v = _capability(user_id, "integrations", list(_ALL_INTEGRATIONS))
    if not isinstance(v, (list, tuple)):
        log.warning("TIER_QUOTAS integrations=%r is not a list; using all", v)
        return list(_ALL_INTEGRATIONS)
    return [str(x) for x in v]


def get_mcp_enabled(user_id: str) -> bool:
    """May this user connect an outside AI agent over MCP? (Core and up; not Free.)

    Permissive default `True`, deliberately, and it is worth saying why
    since this one gates a PAID feature: the fail-open contract exists
    because a Redis hiccup or a `TIER_QUOTAS_JSON` override written
    before this key existed must never silently downgrade someone. The
    asymmetry decides it — a paying user whose coding agent dies mid-task
    files a support ticket and loses work in progress; a Free user who
    briefly reaches MCP during an incident costs us a few tool calls.
    """
    v = _capability(user_id, "mcp_enabled", True)
    if not isinstance(v, bool):
        log.warning("TIER_QUOTAS mcp_enabled=%r is not a bool; allowing", v)
        return True
    return v


def get_schedules_enabled(user_id: str) -> bool:
    """May this user have scheduled jobs and Genos reports? (Core and up; not Free; MIP-1213.)

    The EFFECTIVE tier decides, like every other capability: the best of the member's own tier
    and their teams' plans. Fail-open like `get_mcp_enabled` for an infrastructure error, for the
    same reason: this gates a paid feature, and a Redis hiccup must never pause a paying member's
    reports.

    A MISSING (or malformed) value is not "allow" but "the tier's own default": Core and up yes,
    Free no. `TIER_QUOTAS_JSON` is a FULL replace, so a production override written before this
    key existed has no `schedules_enabled` on Free, and a blanket permissive default would leave
    the gate doing nothing there. Reading Free's missing key as "no" cannot pause a paying member.
    """
    try:
        paid = get_effective_tier(user_id) != "free"
    except Exception:  # noqa: BLE001
        log.exception("schedules_enabled: tier lookup failed for user=%s", user_id)
        return True
    v = _capability(user_id, "schedules_enabled", paid)
    if not isinstance(v, bool):
        log.warning("TIER_QUOTAS schedules_enabled=%r is not a bool; using the tier default", v)
        return paid
    return v


# --- Tier plan v2 counts (MIP-1960) ------------------------------------
#
# Webhook endpoints per TEAM and scheduled reports per PERSON. A cap only ever refuses NEW rows:
# what exists is kept and keeps working. In `TIER_QUOTAS` a present key is the value (an integer, or
# None = unlimited); a MISSING or malformed key reads as the tier's own default below, because a
# `TIER_QUOTAS_JSON` override is a FULL replace and one written before these keys existed must not
# turn a Free team's cap into "unlimited" or a paying member's into zero.

WEBHOOKS_MAX_KEY = "webhooks_max"
SCHEDULES_MAX_KEY = "schedules_max"
HUDDLE_MINUTES_KEY = "huddle_minutes_month"
_WEBHOOKS_MAX_DEFAULT: dict[str, int | None] = {
    "free": 0,
    "core": 3,
    "pro": 10,
    "max": 25,
    "enterprise": None,
}
_SCHEDULES_MAX_DEFAULT: dict[str, int | None] = {
    "free": 0,
    "core": 5,
    "pro": 20,
    "max": 20,
    "enterprise": 20,
}
_HUDDLE_MINUTES_DEFAULT: dict[str, int | None] = {
    "free": 0,
    "core": 800,
    "pro": 1500,
    "max": 3000,
    "enterprise": 3000,
}


def _tier_count_cap(tier: str, key: str, defaults: dict[str, int | None]) -> int | None:
    """The count cap of `key` for `tier`; None = unlimited."""
    tier = tier if tier in _TIER_RANK else "free"
    cfg = _tier_cfg(tier)
    if key not in cfg:
        return defaults[tier]
    v = cfg[key]
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        log.warning("TIER_QUOTAS %s=%r is not a count; using the tier default", key, v)
        return defaults[tier]
    return v


def better_tier(a: str, b: str) -> str:
    """The higher of two tier names (an unknown name reads as free)."""
    return a if _TIER_RANK.get(a, 0) >= _TIER_RANK.get(b, 0) else b


def get_team_tier(team) -> str:
    """The plan a team is on: the better of the team's own plan and its OWNER's effective tier (their
    own plan, a paying team of theirs, or the first-month trial: MIP-1969). So a team on trial, or one
    whose owner pays personally, is not left with Free. No other member's tier counts."""
    tier = team.plan or "free"
    if team.owner_id:  # SET_NULL: an ownerless team has only its own plan
        tier = better_tier(tier, resolve_effective_tier(str(team.owner_id))["tier"])
    return tier


def get_webhooks_max(tier: str) -> int | None:
    """Webhook endpoints a team on `tier` may have (Free 0, Core 3, Pro 10, Max 25, Enterprise
    unlimited); None = unlimited."""
    return _tier_count_cap(tier, WEBHOOKS_MAX_KEY, _WEBHOOKS_MAX_DEFAULT)


def get_tier_huddle_minutes(tier: str) -> int | None:
    """Minutes a month in the huddles a person on `tier` starts (MIP-4074); 0 = they start none, None =
    unlimited. A missing or malformed value is the tier's own default, so an old table opens nothing."""
    return _tier_count_cap(tier, HUDDLE_MINUTES_KEY, _HUDDLE_MINUTES_DEFAULT)


def get_huddle_minutes(user_id: str) -> int | None:
    """The same for a person, by their EFFECTIVE tier: their own plan, a paying team of theirs, or the
    first-month trial."""
    return get_tier_huddle_minutes(get_effective_tier(user_id))


def get_tier_schedules_max(tier: str) -> int | None:
    """Scheduled reports a member on `tier` may keep (the plan's own value, with the tier default
    for a table that predates the key); None = unlimited. For the public plans payload, which
    describes a tier rather than a member."""
    return _tier_count_cap(tier, SCHEDULES_MAX_KEY, _SCHEDULES_MAX_DEFAULT)


def get_schedules_max(user_id: str) -> int | None:
    """Scheduled reports this member may keep, by their EFFECTIVE tier (Free 0, Core 5, Pro 20,
    Max 20, Enterprise 20); None = unlimited. Fail-open on an infrastructure error, like the
    other gates of a paid feature: the plan's own cap, never a blocked member."""
    try:
        tier = get_effective_tier(user_id)
    except Exception:  # noqa: BLE001
        log.exception("schedules_max: tier lookup failed for user=%s", user_id)
        return None
    return _tier_count_cap(tier, SCHEDULES_MAX_KEY, _SCHEDULES_MAX_DEFAULT)
