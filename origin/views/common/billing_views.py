"""Billing endpoints — Stripe checkout / portal / webhook.

Thin HTTP layer over `origin.services.stripe_billing`; every tier
decision lives in the service. The webhook view copies the
`GithubAppWebhookView` pattern (csrf-exempt, unauthenticated, verifies a
signature over the RAW body before touching the payload).
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apis.request_id import error_response
from origin.models.common.team_models import TeamMaster
from origin.search_engine import credit_ledger, quota
from origin.services import (
    first_month_trial,
    html_note_limits,
    schedules,
    stripe_billing,
    task_repeats,
)
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.request_validators import (
    as_uuid,
    body_object,
    refuse_non_object_body,
    refuse_non_string_fields,
)

logger = logging.getLogger(__name__)


def _billing_unavailable(what: str, e: stripe_billing.BillingError):
    """503 with the BillingError's message, which is ours and shown to the
    user. Stripe's own text is its cause, and only reaches the log
    (MIP-622)."""
    return error_response(what, e, status=503, message=str(e), level=logging.WARNING)


class BillingConfigView(AuthenticatedAPIView):
    """GET /api/v2/billing/config/

    What the Plan & Usage tab needs to decide which billing buttons to
    render:
        {
          "enabled": bool,           # Stripe configured server-side
          "plans": ["pro", "max"],   # purchasable (price id configured)
          "personal_tier": "free",   # the user's OWN tier (a team plan
                                      # may still lift their effective tier)
          "has_billing_account": bool  # Stripe customer exists → portal works
        }
    """

    def get(self, request):
        return Response(
            {
                "enabled": stripe_billing.billing_enabled(),
                "plans": stripe_billing.purchasable_plans(_requested_currency(request)),
                "currency": _requested_currency(request),
                "supported_currencies": stripe_billing.supported_currencies(),
                "personal_tier": request.user.tier or "free",
                "has_billing_account": bool(request.user.stripe_customer_id),
            }
        )


def _requested_currency(request) -> str:
    """The currency this request should be priced in.

    Explicit `currency` wins (the pricing page passes what the visitor
    picked); otherwise the configured default. Anything we have no
    prices for falls back to the default rather than 404ing — a bad
    query string should show a pricing page, not break one.

    Deliberately NOT geo-inferred. Guessing from an IP shows a
    travelling customer the wrong currency and, worse, quietly changes
    what they are about to be billed in.
    """
    raw = ""
    if request.method == "GET":
        raw = (request.query_params.get("currency") or "").strip().lower()
    else:
        raw = str(body_object(request).get("currency") or "").strip().lower()
    supported = stripe_billing.supported_currencies()
    return raw if raw in supported else stripe_billing.default_currency()


class BillingCheckoutView(AuthenticatedAPIView):
    """POST /api/v2/billing/checkout/   body: {"plan": "pro" | "max"}

    Returns `{"url": ...}` — the frontend redirects the browser there.
    The tier is NOT changed here; only the verified webhook does that.
    """

    def post(self, request):
        plan = body_object(request).get("plan") or ""
        if plan not in stripe_billing.PURCHASABLE_PLANS:
            return Response(
                {"error": f"Unknown plan {plan!r}."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            url = stripe_billing.create_checkout_session(
                request.user, plan, _requested_currency(request)
            )
        except stripe_billing.BillingError as e:
            return _billing_unavailable(f"billing checkout failed for user={request.user.pk}", e)
        return Response({"url": url})


def _credit_packs_available_for(user) -> tuple[bool, str]:
    """May this user buy credit packs? Returns (allowed, reason-if-not).

    Two refusals, both of which would otherwise sell something inert:

    * **Credits are not the enforced limit.** In shadow mode the balance
      binds nobody, so a pack buys literally nothing.
    * **The plan is unlimited.** `balance_breakdown` returns None before
      it reads the ledger for an unlimited plan, so purchased credits
      would be invisible and unspendable.

    The EFFECTIVE tier, not `user.tier` — a team plan lifts its members,
    so someone can be on enterprise without their own row saying so, and
    they are exactly who must not be sold a pack.
    """
    from origin.search_engine import credit_ledger  # noqa: PLC0415
    from origin.search_engine.quota import get_effective_tier  # noqa: PLC0415

    if not credit_ledger.credits_authoritative():
        return False, "AI credits are not currently enforced on this deployment."
    tier = get_effective_tier(str(user.id))
    if credit_ledger.entitlement_milli(tier) is None:
        return False, "Your plan already includes unlimited AI credits."
    return True, ""


class BillingCreditPacksView(AuthenticatedAPIView):
    """GET /api/v2/billing/credit-packs/ → what is on sale, and to whom.

    Authenticated rather than public, unlike `/billing/plans/`: the
    `available` flag depends on the caller's effective tier, which is
    per-user data and must not land on an `AllowAny` view.
    """

    def get(self, request):
        currency = _requested_currency(request)
        allowed, reason = _credit_packs_available_for(request.user)
        packs = []
        for pack in stripe_billing.purchasable_credit_packs(currency):
            packs.append(
                {
                    "pack": pack,
                    "credits": stripe_billing.credit_pack_credits_milli(pack) // 1000,
                    "price": stripe_billing.credit_pack_price_display(pack, currency),
                }
            )
        return Response(
            {
                "packs": packs,
                "currency": currency,
                "available": allowed,
                "unavailable_reason": reason,
            }
        )


class BillingCreditPackCheckoutView(AuthenticatedAPIView):
    """POST /api/v2/billing/credit-packs/checkout/  body: {"pack": "pack_100"}

    Returns `{"url": ...}`. No credits are granted here — only the
    verified webhook (or the reconcile behind it) posts to the ledger.
    """

    def post(self, request):
        # Not `body_object`: with no `pack` this answers 503 ("Unknown credit pack"), which
        # would put a client's mistake on the server-error counters, so a body that is not an
        # object is refused here as a 400 instead.
        refusal = refuse_non_object_body(request)
        if refusal:
            return refusal
        data = body_object(request)
        pack = data.get("pack") or ""
        allowed, reason = _credit_packs_available_for(request.user)
        if not allowed:
            return Response({"error": reason}, status=status.HTTP_400_BAD_REQUEST)
        # `pack` is looked up by the service; a list or an object there is unhashable.
        refusal = refuse_non_string_fields(data, "pack")
        if refusal:
            return refusal
        try:
            url = stripe_billing.create_credit_pack_checkout_session(
                request.user, pack, _requested_currency(request)
            )
        except stripe_billing.BillingError as e:
            return _billing_unavailable(
                f"credit pack checkout failed for user={request.user.pk}", e
            )
        return Response({"url": url})


def _portal_flow_or_error(data):
    """Validate the optional `flow` / `plan` deep-link params.

    `data` is the request body as a dict (`body_object`). Returns
    `((flow, plan), None)` or `(None, Response)`. An absent flow is valid and
    means the portal home. Each is refused if it is not text (`.strip()` below
    is an AttributeError for a number or a list), just ahead of the read, so
    no other answer moves.
    """
    refusal = refuse_non_string_fields(data, "flow")
    if refusal:
        return None, refusal
    flow = (data.get("flow") or "").strip() or None
    if flow is not None and flow not in stripe_billing.PORTAL_FLOWS:
        return None, Response(
            {"error": f"Unknown portal flow {flow!r}."}, status=status.HTTP_400_BAD_REQUEST
        )
    refusal = refuse_non_string_fields(data, "plan")
    if refusal:
        return None, refusal
    plan = (data.get("plan") or "").strip() or None
    if flow == "update" and plan not in stripe_billing.PURCHASABLE_PLANS:
        return None, Response(
            {"error": f"Unknown plan {plan!r}."}, status=status.HTTP_400_BAD_REQUEST
        )
    return (flow, plan), None


class BillingPortalView(AuthenticatedAPIView):
    """POST /api/v2/billing/portal/ → {"url": ...}

    Body (all optional):
        {"flow": "update", "plan": "max"}  → confirm-the-switch screen
        {"flow": "cancel"}                 → cancel screen
        {}                                 → portal home

    Stripe customer portal: plan changes, cancellation, payment method,
    invoice history. Available once a customer exists. The deep-link
    flows are what the plans page's per-tier buttons use — an existing
    subscriber must never be sent back through Checkout, which would
    open a SECOND parallel subscription rather than change the one they
    have.
    """

    def post(self, request):
        # An empty body is the portal home, so a body that is not an object is refused,
        # not read as an empty one: it must not open a Stripe portal session.
        refusal = refuse_non_object_body(request)
        if refusal:
            return refusal
        parsed, err = _portal_flow_or_error(body_object(request))
        if err:
            return err
        flow, plan = parsed
        try:
            url = stripe_billing.create_portal_session(request.user, flow=flow, plan=plan)
        except stripe_billing.BillingError as e:
            return _billing_unavailable(f"billing portal failed for user={request.user.pk}", e)
        return Response({"url": url})


# The dimensions the plans page compares. Deliberately excludes
# `model_daily` — per-model caps churn with the model catalog; the page
# carries a static "per-model caps apply" footnote instead.
#
# The UX-pillar capability keys below the classic six are TIER CONFIG,
# not user data — this view is public (AllowAny), and that is the line
# that keeps it safe. Never add a per-user value here.
_PLAN_LIMIT_KEYS = (
    "llm_ask_daily",
    "web_search_daily",
    "task_create_monthly",
    "note_create_monthly",
    "message_retention_days",
    "upload_max_mb",
    "upload_total_mb",
    "agent_tool_level",
    "max_effort",
    "auto_effort",
    "agent_memory",
    "agent_history_retention_days",
    "integrations",
    "mcp_enabled",
    "schedules_enabled",
    # Tier plan v2 (MIP-1614, MIP-1960): the webhook and scheduled-report counts and the MCP volume
    # limits, so the pricing page and Settings > Compare plans read the SAME numbers the server
    # enforces (the tier table here is the only source; the pages used to show none of them).
    "webhooks_max",
    "schedules_max",
    "mcp_calls_per_min",
    "mcp_calls_per_day",
    "mcp_max_api_keys",
    "mcp_max_connections",
    "mcp_bulk_max_tasks",
    "mcp_bulk_max_plan_tasks",
    "mcp_list_page_max",
)


class BillingPlansView(AuthenticatedAPIView):
    """GET /api/v2/billing/plans/ — the tier comparison the plans page renders.

    Limits come straight from `SEARCH_ENGINE["TIER_QUOTAS"]` — the
    enforcement table — so the page can never advertise a limit the
    quota engine doesn't apply. Prices come from Stripe (cached,
    fail-soft null). Enterprise is contact-sales: no price, never
    purchasable.

    Public (AllowAny): the marketing pricing page renders this while
    logged out. Safe because the response is user-agnostic — tier
    limits and public Stripe prices only, no request.user access, and
    the Stripe price lookup is process-cached (1h) so it can't be
    flooded into a per-request Stripe call.
    """

    permission_classes = [permissions.AllowAny]
    authentication_classes: list = []

    def get(self, request):
        quotas = settings.SEARCH_ENGINE.get("TIER_QUOTAS") or {}
        currency = _requested_currency(request)
        purchasable = stripe_billing.purchasable_plans(currency)
        credits_on = credit_ledger.credits_authoritative()
        tiers = []
        for tier in ("free", "core", "pro", "max", "enterprise"):
            cfg = quotas.get(tier)
            if cfg is None:
                continue
            if tier == "free":
                # Free is free in every currency, but the CODE still has
                # to be right: the client formats with Intl and would
                # render "¥0" to a dollar visitor otherwise.
                price = {"amount": 0, "currency": currency, "interval": "month"}
            elif tier in stripe_billing.PURCHASABLE_PLANS:
                price = stripe_billing.price_display(tier, currency)
            else:
                price = None
            limits = {k: cfg.get(k) for k in _PLAN_LIMIT_KEYS}
            # The two counts the server resolves with a tier default (a TIER_QUOTAS table that predates a key
            # must not read "unlimited" here while the server enforces the default), and a schedule cap of
            # None is enforced as the old per-member ceiling (`schedules.schedule_limit`), so say that.
            limits["webhooks_max"] = quota.get_webhooks_max(tier)
            schedules_cap = quota.get_tier_schedules_max(tier)
            limits["schedules_max"] = (
                schedules.MAX_SCHEDULES_PER_MEMBER if schedules_cap is None else schedules_cap
            )
            # Starting a huddle, and the minutes a month in those one starts (MIP-4071, MIP-4074), with the
            # same tier default; joining one is on every plan.
            # Left out while huddles are off, so that the page does not offer what is not there.
            # Also while only some teams have huddles: this view does not know who is looking.
            if settings.HUDDLES_ENABLED and settings.HUDDLES_ONLY_TEAMS is None:
                minutes = quota.get_tier_huddle_minutes(tier)
                limits["huddle_start_enabled"] = minutes != 0
                limits["huddle_minutes_month"] = minutes
            # Repeating project tasks (MIP-4106): the active repeats a project may have, 0 on a plan without
            # them. The plans that have scheduled reports have these too (`task_repeats.plan_allows`). Left out
            # while the switch is off, so that the page does not offer what is not there.
            if task_repeats.enabled():
                limits["repeats_per_project_max"] = (
                    0
                    if tier in schedules.tiers_without_schedules()
                    else task_repeats.MAX_ACTIVE_PER_PROJECT
                )
            # HTML pages (MIP-2362): read off `html_note_limits.HTML_NOTE_LIMITS`, the one table the
            # save path enforces, so the comparison can never show a number the server does not apply.
            # `None` = the plan has no HTML pages (Free). The number of pages is not limited, so
            # there is no count; the storage quota and page size (bytes) and the saves per hour are
            # never "unlimited". The key is `html_pages`, not the older `html_notes` (MIP-2453):
            # a web client built for the old shape reads `max_notes` and would break on its
            # absence, while a missing `html_notes` only leaves its rows out.
            html_row = html_note_limits.limits_for_tier(tier)
            limits["html_pages"] = (
                None
                if html_row is None
                else {
                    "max_storage_bytes": html_row.max_storage_bytes,
                    "max_bytes": html_row.max_bytes,
                    "saves_per_hour": html_row.saves_per_hour,
                }
            )
            # The plan's monthly AI credits, present ONLY when credits
            # are the limit the server actually enforces. Its presence is
            # the client's render switch — the same payload-shape
            # convention `credits` uses on /agent/features/ — so the
            # comparison table can never advertise a limit the quota
            # engine has stopped applying, in either direction, without
            # a coordinated deploy.
            if credits_on:
                ent = credit_ledger.entitlement_milli(tier)
                # None = unlimited (enterprise); milli -> whole credits.
                limits["monthly_ai_credits"] = None if ent is None else ent // 1000
            tiers.append(
                {
                    "tier": tier,
                    "price": price,
                    "purchasable": tier in purchasable,
                    "contact_sales": tier == "enterprise",
                    "limits": limits,
                }
            )
        return Response(
            {
                "billing_enabled": stripe_billing.billing_enabled(),
                # Public, user-agnostic: whether the first-month Core offer is switched
                # on (FIRST_MONTH_CORE_TRIAL). The pricing page shows the offer's copy only
                # when this is true, so the page can never advertise an offer that is off.
                "first_month_offer": first_month_trial.offer_is_open(),
                "currency": currency,
                "supported_currencies": stripe_billing.supported_currencies(),
                "tiers": tiers,
            }
        )


class BillingSubscriptionView(AuthenticatedAPIView):
    """GET /api/v2/billing/subscription/ → {"subscription": {...} | null}

    Renewal/expiry state for the Plan & Usage tab: which plan the
    user's live subscription is on, when the current period ends, and
    whether a cancellation is scheduled. Null when there is nothing to
    show (no billing account, billing disabled, no live subscription).
    """

    def get(self, request):
        try:
            overview = stripe_billing.subscription_overview(request.user)
        except stripe_billing.BillingError as e:
            return _billing_unavailable(
                f"billing subscription lookup failed for user={request.user.pk}", e
            )
        return Response({"subscription": overview})


class BillingRefreshView(AuthenticatedAPIView):
    """POST /api/v2/billing/refresh/ → {"detail": ..., "personal_tier": ...}

    Pull-based reconcile: re-reads the user's subscriptions from Stripe
    and rewrites the tier (`stripe_billing.reconcile_from_stripe`),
    plus the plan of every team the user OWNS with a billing account.
    The frontend fires this when the browser returns from checkout or
    the customer portal, so tiers are correct even when the webhook was
    lost or simply hasn't arrived yet.
    """

    def post(self, request):
        try:
            summary = stripe_billing.reconcile_from_stripe(request.user)
            # Separate call, deliberately NOT folded into the function
            # above: that one early-returns for an enterprise tier and
            # for a missing customer id, so a pack would silently never
            # reconcile for some of the users most likely to need it.
            # Idempotent on the session id, so running it every time is
            # free.
            granted = stripe_billing.reconcile_credit_packs(request.user)
            if granted:
                summary = f"{summary}; granted {granted} credit pack(s)"
            for team in (
                TeamMaster.objects.filter(owner=request.user, is_deleted=False)
                .exclude(stripe_customer_id__isnull=True)
                .exclude(stripe_customer_id="")
            ):
                stripe_billing.reconcile_team_from_stripe(team)
        except stripe_billing.BillingError as e:
            return _billing_unavailable(f"billing refresh failed for user={request.user.pk}", e)
        logger.info("billing refresh for user=%s: %s", request.user.pk, summary)
        return Response({"detail": summary, "personal_tier": request.user.tier or "free"})


def _owned_team_or_error(request, team_id):
    """Resolve a team the requester OWNS, or the error Response.

    Non-owners get the same 404 as a nonexistent team — membership in
    someone else's billing is not a thing to confirm or deny. So does an id
    that is not a UUID at all (MIP-1014), which names no team either and
    used to be a 500.
    """
    if not team_id:
        return None, Response({"error": "team_id is required."}, status=status.HTTP_400_BAD_REQUEST)
    team_uuid = as_uuid(team_id)
    if team_uuid is None:
        return None, Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)
    team = TeamMaster.objects.filter(
        team_id=team_uuid, owner=request.user, is_deleted=False
    ).first()
    if team is None:
        return None, Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)
    return team, None


class TeamBillingConfigView(AuthenticatedAPIView):
    """GET /api/v2/billing/team/config/ → {"teams": [...]}

    The teams the requester OWNS, shaped for the team-billing UI:
        [{"team_id", "team_name", "plan", "seats", "has_billing_account"}]
    Empty list for non-owners — the UI simply shows no team section.
    """

    def get(self, request):
        teams = [
            {
                "team_id": str(t.team_id),
                "team_name": t.team_name,
                "plan": t.plan or "free",
                "seats": stripe_billing.team_seats(t.team_id),
                "has_billing_account": bool(t.stripe_customer_id),
            }
            for t in TeamMaster.objects.filter(owner=request.user, is_deleted=False)
        ]
        return Response({"enabled": stripe_billing.billing_enabled(), "teams": teams})


class TeamBillingCheckoutView(AuthenticatedAPIView):
    """POST /api/v2/billing/team/checkout/  {"team_id", "plan"} → {"url"}

    Owner-only (one payer). Quantity = the team's current seats; the
    seat-sync signal keeps it true afterwards.
    """

    def post(self, request):
        data = body_object(request)
        plan = data.get("plan") or ""
        if plan not in stripe_billing.PURCHASABLE_PLANS:
            return Response(
                {"error": f"Unknown plan {plan!r}."}, status=status.HTTP_400_BAD_REQUEST
            )
        team, err = _owned_team_or_error(request, data.get("team_id"))
        if err:
            return err
        try:
            url = stripe_billing.create_team_checkout_session(
                team, plan, _requested_currency(request)
            )
        except stripe_billing.BillingError as e:
            return _billing_unavailable(
                f"team billing checkout failed for user={request.user.pk} team={team.team_id}", e
            )
        return Response({"url": url})


class TeamBillingPortalView(AuthenticatedAPIView):
    """POST /api/v2/billing/team/portal/ {"team_id", "flow"?, "plan"?} → {"url"}

    Owner-only. Same optional deep-link flows as the personal portal.
    """

    def post(self, request):
        data = body_object(request)
        parsed, err = _portal_flow_or_error(data)
        if err:
            return err
        flow, plan = parsed
        team, err = _owned_team_or_error(request, data.get("team_id"))
        if err:
            return err
        try:
            url = stripe_billing.create_team_portal_session(team, flow=flow, plan=plan)
        except stripe_billing.BillingError as e:
            return _billing_unavailable(
                f"team billing portal failed for user={request.user.pk} team={team.team_id}", e
            )
        return Response({"url": url})


@method_decorator(csrf_exempt, name="dispatch")
class StripeWebhookView(APIView):
    """POST /api/v2/billing/stripe/webhook/

    Stripe's server calls this — no JWT, no CSRF; authenticity comes
    from the `Stripe-Signature` verification over the raw body.
    Signature failures get 400 (Stripe surfaces these in the dashboard);
    verified events are always acknowledged 200, including ones we
    ignore — retries would never change the outcome.
    """

    permission_classes = [permissions.AllowAny]
    authentication_classes: list = []

    def post(self, request):
        try:
            event = stripe_billing.verify_webhook(
                request.body,
                request.headers.get("Stripe-Signature")
                or request.META.get("HTTP_STRIPE_SIGNATURE"),
            )
        except stripe_billing.BillingError as e:
            logger.warning("stripe webhook rejected: %s", e)
            return Response({"detail": "invalid_signature"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            summary = stripe_billing.handle_event(event)
        except Exception:  # noqa: BLE001 — ack anyway, but loudly
            # A handler bug must not make Stripe retry forever against
            # the same crash; log with the event id for replay via the
            # dashboard once fixed. The id lookup is deliberately
            # defensive: this ran while already handling a failure, and
            # an id extraction that itself raises would mask the real
            # traceback (it did exactly that once — `.get` on a
            # StripeObject).
            event_id = event.get("id") if isinstance(event, dict) else None
            logger.exception("stripe webhook handler crashed for event %s", event_id)
            return Response({"detail": "handler_error"}, status=status.HTTP_200_OK)

        logger.info("stripe webhook %s (%s): %s", event.get("id"), event.get("type"), summary)
        return Response({"detail": summary}, status=status.HTTP_200_OK)
