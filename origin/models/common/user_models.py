import os
import uuid

from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.db import models

from origin.services import blind_index, crypto


class CustomUserManager(BaseUserManager):
    def get_by_natural_key(self, username):
        # Sign-in (`ModelBackend.authenticate`). The email is looked up by
        # its blind index, so the match ignores case, as every other email
        # lookup already did; the default filtered on the column, which is
        # ciphertext, so the field refuses it.
        return self.get(blind_index.USER_EMAIL.matches(username))

    def with_email(self, email):
        """Users whose email is `email`, ignoring case (MIP-619).

        The one way to find a user by address: the column is encrypted,
        and the field refuses a filter on it.
        """
        return self.filter(blind_index.USER_EMAIL.matches(email))

    def create_user(self, email, username, password=None, **extra_fields):
        """Creates and returns a user with an email and username"""
        if not email:
            raise ValueError("The Email field must be set")
        email = self.normalize_email(email)
        user = self.model(email=email, username=username, **extra_fields)
        user.set_password(password)  # Hash the password
        user.save(using=self._db)
        return user

    def create_superuser(self, email, username, password=None, **extra_fields):
        """Creates and returns a superuser"""
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        return self.create_user(email, username, password, **extra_fields)


def user_profile_image_path(instance, filename):
    return os.path.join(
        "user_profiles",
        str(instance.id),
        filename,
    )


PRIMARY_AUTH_CHOICES = [
    ("email", "email"),
    ("google", "google"),
    ("github", "github"),
]


# Subscription tier. Controls usage quotas (AI asks, web search,
# per-model caps, monthly task/note creations) plus message retention
# and per-file upload size. Set via the `feature_access set-tier`
# management command; teams carry the same choices on
# `TeamMaster.plan`. Limits live in SEARCH_ENGINE["TIER_QUOTAS"].
# Resolved at request time by
# `origin.search_engine.quota.get_effective_tier` (best of the user's
# own tier and their teams' plans). "enterprise" is contact-sales
# only — never sold self-serve.
TIER_CHOICES = [
    ("free", "Free"),
    ("core", "Core"),
    ("pro", "Pro"),
    ("max", "Max"),
    ("enterprise", "Enterprise"),
]

# Provenance for the tier above (and for `TeamMaster.plan`). Records who
# LAST WROTE the value, not what anyone intended by it — that distinction
# is the whole design:
#
#   'stripe'   — billing owns this tier. A subscription that lapses must
#                reset it to free; that repair is the entire purpose of
#                `reconcile_from_stripe`.
#   'operator' — set by hand (`feature_access set-tier`): a comp, a
#                trial, a support gesture. Stripe knows nothing about it,
#                and "Stripe knows nothing" is exactly what the reconcile
#                otherwise reads as "lapsed → free".
#
# Without this column both cases are the identical string "tier is pro,
# Stripe has nothing", so protecting the comp would mean never demoting
# the lapsed subscriber.
#
# An operator pin blocks the DEMOTION only. A real subscription still
# applies and flips the source back to 'stripe' — otherwise a comped user
# who later subscribes would keep the pin and stay on a paid tier for
# free once they cancelled.
#
# NOT to be confused with the `tier_source` key in `/agent/features/`,
# which is 'personal' | 'team' and answers a different question: which
# ENTITY granted the effective tier. Hence `tier_set_by` here.
TIER_SET_BY_STRIPE = "stripe"
TIER_SET_BY_OPERATOR = "operator"
TIER_SET_BY_CHOICES = [
    (TIER_SET_BY_STRIPE, "Stripe"),
    (TIER_SET_BY_OPERATOR, "Operator"),
]


class CustomUser(blind_index.BlindIndexMixin, AbstractBaseUser, PermissionsMixin):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    username = models.CharField(max_length=50, unique=False)
    # PII, encrypted at rest (MIP-619). Never filter or order by these:
    # every write has a fresh IV, so a filter matches nothing and raises
    # nothing. Find a user by address with `CustomUser.objects.with_email`.
    email = crypto.EncryptedEmailField()
    # HMAC of the lowercased email (`blind_index.USER_EMAIL`), kept current
    # by `save()`. Unique, so two accounts can't share an address in any
    # case; it is what makes `email` the USERNAME_FIELD (`origin.E001`).
    # NULL only on a row the previous release wrote mid-deploy;
    # `rotate_field_keys` fills it in.
    email_hash = models.CharField(max_length=64, unique=True, null=True, editable=False)
    profile_image_url = models.FileField(upload_to=user_profile_image_path)
    # Bytes of the stored file, set at upload (MIP-1962); 0 until the backfill reads old rows.
    profile_image_size_bytes = models.BigIntegerField(default=0, db_default=0, editable=False)
    profile_image_file_name = models.CharField(blank=True, null=True)
    is_offline_forced = models.BooleanField(default=False)
    # Raised to end the sessions already open (`services/session_tokens`, MIP-3093).
    token_version = models.PositiveIntegerField(default=0, db_default=0, editable=False)
    # The login family that stayed signed in through the last raise, or "".
    token_version_kept_family = models.CharField(
        max_length=64, blank=True, default="", db_default="", editable=False
    )
    custom_status = models.CharField(max_length=50, blank=True, null=True)
    # Absolute UTC instant at which the custom status auto-clears — Slack's
    # "clear status after". NULL = never expires. A PAST value means expired:
    # the status is treated as cleared on read (masked client-side), and the
    # owner's own client PUT-clears both custom_status and this to null so the
    # DB converges. Deliberately no server-side tick to reset it — every reader
    # evaluates validity lazily, mirroring how NotificationPreference.snooze_*
    # is honoured at read time by the delivery gates.
    custom_status_expiry = models.DateTimeField(null=True, blank=True)
    role = models.CharField(max_length=50, blank=True, null=True)
    # IANA timezone name ("Asia/Tokyo"), captured from the browser.
    #
    # NULL means UNKNOWN, and that is deliberately not the same as "chose
    # UTC": `settings.TIME_ZONE` is the fallback for date-boundary math
    # (see `services/user_time.py`), but a digest that has to fire "at 8am
    # local" needs to know whether it actually knows where someone is. A
    # `default="UTC"` would erase that distinction for every existing row
    # at migration time and it could never be recovered.
    #
    # Storage stays UTC — `settings.TIME_ZONE` is unchanged. This field only
    # affects which calendar day a moment falls in.
    timezone = models.CharField(max_length=64, blank=True, null=True)
    # Where the user SAYS they are, as an IANA zone name picked from the
    # profile editor. NULL means they never picked one.
    #
    # Deliberately a separate column from `timezone` above rather than a
    # writable path into it. `timezone` is browser-derived and rewritten on
    # every boot, so a manual value stored there would survive exactly
    # until the user's laptop next disagreed with it. Keeping the two apart
    # lets the implicit signal stay implicit and the explicit one win:
    # readers resolve local time as `current_location or timezone`.
    #
    # A zone rather than free text because it has to answer two questions
    # at once — where someone is, and what time it is there — and a zone
    # answers both exactly. The city component is the display label. If
    # this ever needs to hold prose ("Remote, travelling"), widen the
    # validation in `UserSerializer` and give local time its own column.
    current_location = crypto.EncryptedCharField(max_length=64, blank=True, null=True)
    # Whether this user's location (`current_location`/`timezone`) is shown
    # to OTHER people. Default True: the field exists to answer "don't call
    # me at 3am", which only works if it's shared, so the useful default is
    # on and this is an opt-OUT. When False, the roster endpoints blank both
    # zones for every reader EXCEPT the owner (you always see your own card),
    # so a colleague's profile shows no location/local-time row rather than a
    # stale or guessed one. Only the display is gated — the stored zones are
    # untouched, so server-side date-boundary math (digests "at 8am local")
    # still works, and flipping the toggle back on restores the rows
    # immediately with no data to re-collect.
    location_shared = models.BooleanField(default=True)
    # Free-text self-introduction rendered as markdown, shown on the
    # profile card. NULL / "" means the section is hidden entirely rather
    # than showing an empty box. Length is capped in the serializer, not
    # here: this rides along in every team-roster row, so the cap is about
    # payload size and it belongs where the error message can say so.
    about_me = crypto.EncryptedPIITextField(blank=True, null=True)
    # UI language ("en", "ja"), captured from the app's active locale the
    # same way `timezone` is captured from the browser: reported by the
    # client at boot, never typed by the user, unknown values stored as
    # NULL rather than rejected. NULL means UNKNOWN — server-side
    # consumers (currently the notification email templates) fall back to
    # English. Deliberately a primary subtag, not a full BCP-47 tag: the
    # frontend locale set is the vocabulary ("en", "ja", "zh", "ar",
    # "hi", "fr", "es").
    language = models.CharField(max_length=16, blank=True, null=True)
    # RETIRED (MIP-1968): the proactive AI digest was decommissioned. The
    # two columns stay only so old rows keep loading (no migration, no
    # data deleted); nothing reads or writes them any more.
    digest_enabled = models.BooleanField(default=True)
    digest_last_sent_at = models.DateTimeField(blank=True, null=True)
    # RETIRED (MIP-1979): the daily email summary was decommissioned. Same
    # as above: the columns stay (no migration, no data deleted); nothing
    # reads them, and only an old "digest"-scope unsubscribe link still
    # writes `email_digest_enabled` (harmless; the link must keep working).
    email_digest_enabled = models.BooleanField(default=True)
    email_digest_last_sent_at = models.DateTimeField(blank=True, null=True)
    last_seen = models.DateTimeField(auto_now=True)
    is_deleted = models.BooleanField(default=False)
    ts_created_at = models.DateTimeField(auto_now_add=True)
    ts_updated_at = models.DateTimeField(auto_now=True)

    is_system_user = models.BooleanField(default=False)

    # Auth method picked at signup. Immutable: "email" means the user
    # has a password and signs in via the email/password form; "google"
    # / "github" mean they sign in via OAuth and their password field
    # is unusable (`set_unusable_password()`). Combined with the
    # unique-email constraint above, a given email always maps to one
    # account whose signup method is fixed for the account's lifetime.
    primary_auth_provider = models.CharField(
        max_length=16, choices=PRIMARY_AUTH_CHOICES, default="email"
    )

    # Password reset. We store the SHA-256 hash of the URL token, not the
    # token itself. (The old plaintext `token` / `token_expiration` columns
    # left the model in MIP-618 and the table in MIP-757, migration 0206.)
    password_reset_token_hash = models.CharField(
        max_length=64, null=True, blank=True, db_index=True
    )
    password_reset_token_expires_at = models.DateTimeField(null=True, blank=True)
    # Email verification: gates email/password sign-in until the user
    # clicks the verification link sent to their inbox at signup.
    # OAuth signups skip this because the provider already verified.
    is_email_verified = models.BooleanField(default=False)
    email_verification_token_hash = models.CharField(
        max_length=64, null=True, blank=True, db_index=True
    )
    email_verification_token_expires_at = models.DateTimeField(null=True, blank=True)
    ts_last_login_at = models.DateTimeField(null=True, auto_now=True)
    # Avoid conflicts with Django's default User model
    groups = models.ManyToManyField(
        "auth.Group",
        related_name="customuser_groups",
        blank=True,  # Unique related name
    )
    user_permissions = models.ManyToManyField(
        "auth.Permission",
        related_name="customuser_permissions",
        blank=True,  # Unique related name
    )

    # Evidence that the person agreed to the Terms of Service and the Privacy
    # Policy when they created the account: when, and which text (the
    # server's `TERMS_VERSION` at that moment, never a client value). Set by
    # the email signup view and by the OAuth first-sign-in; NULL means no
    # acceptance was recorded, which is every account made before the
    # consent checkbox shipped and every account made by the server itself
    # (demo, system users, management commands).
    terms_accepted_at = models.DateTimeField(null=True, blank=True)
    terms_version = models.CharField(max_length=32, null=True, blank=True)

    is_demo = models.BooleanField(default=False, db_index=True)

    # A team-internal or test account (MIP-2653). It changes nothing the account can do: usage and
    # funnel reports leave it out, AI cost reports show it on its own line (its spend is real
    # money), and the web client sends no analytics for it. Set only by the
    # `mark_internal_account` operator command, never from a request. Not `is_demo`, which
    # changes behaviour.
    is_internal = models.BooleanField(default=False, db_default=False)

    # When True, the GitHub PR-merge webhook will auto-close tasks
    # assigned to this user that this PR head branch references via the
    # task's display ID (e.g. branch `feature/GEN-42-foo` closes task
    # `GEN-42` for its assignee when the PR merges). ON by default for NEW
    # accounts since MIP-2340 (connecting GitHub is already the opt-in; the
    # close waits for every linked PR). Existing rows keep their stored value:
    # changing a Django default never rewrites rows. Toggle: Settings → Tasks.
    auto_close_on_pr_merge = models.BooleanField(default=True)

    # When True, tasks assigned to this user with a `due_date` are
    # auto-synced to their Google Calendar as all-day events. Toggled
    # from Settings → Tasks. OFF by default. Sync is one-way (App →
    # Google) — deletions or edits on Google never propagate back; if
    # the user deletes the upstream event the link is cleared on the
    # next 404 and never re-created. Requires a connected Google
    # account (see `ConnectedAccount`); without one, the signal exits
    # cleanly without error.
    auto_sync_tasks_to_calendar = models.BooleanField(default=False)

    # When True, Spotlight's agent is offered the `search_web` (Tavily)
    # tool. OFF by default — web browsing adds latency + metered external
    # calls, so it's opt-in per user from Settings → Spotlight. Persisted
    # per-account (not just browser localStorage) so the choice follows
    # the user across devices/sessions; the Spotlight client reads it and
    # forwards `allow_web_search` on each agent ask.
    spotlight_web_search_enabled = models.BooleanField(default=False)

    # Free-form bag of cross-device UI preferences (theme, locale, chat
    # bubble style, sidebar item visibility, …). Persisted per-account so
    # these follow the user across devices/sessions, unlike the many
    # device-local settings that stay in browser localStorage (auth
    # mirrors, drafts, last-opened nav state). The frontend's
    # `useUiSettings` provider owns the key vocabulary; the API stays
    # schemaless and only shallow-merges posted keys, so a new synced
    # preference is a frontend-only change (no migration). A single flat
    # object of JSON-serialisable scalars — see the PATCH view for the
    # value-type guard.
    ui_settings = models.JSONField(default=dict, blank=True)

    # Subscription tier. Free is the default; admins move users to
    # 'pro' or 'max' via `manage.py feature_access set-tier`.
    tier = models.CharField(
        max_length=16,
        choices=TIER_CHOICES,
        default="free",
        db_index=True,
    )

    # Who last wrote `tier` — see TIER_SET_BY_CHOICES. 'operator' means
    # Stripe may not take the tier away; it does NOT mean Stripe is
    # locked out, since a real subscription hands the account back.
    tier_set_by = models.CharField(
        max_length=16,
        choices=TIER_SET_BY_CHOICES,
        default=TIER_SET_BY_STRIPE,
    )

    # Stripe customer id ("cus_..."), set the first time the user starts
    # a checkout (or by the webhook on completion). The webhook resolves
    # subscription events back to a user through this column, and its
    # presence gates the "Manage billing" (customer portal) button.
    # Never cleared on cancellation — the Stripe customer keeps existing
    # and is reused for re-subscribes.
    stripe_customer_id = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        db_index=True,
    )

    # User-selected LLM provider + model id. Empty string means "fall
    # back to the server default" (SEARCH_ENGINE["LLM_PROVIDER"] /
    # GEMINI_MODEL / CLAUDE_MODEL). Validated against
    # SEARCH_ENGINE["MODEL_CATALOG"] at request time by
    # `origin.search_engine.llm.choice.resolve_user_choice`; an unknown
    # value falls back to the server default with a warning rather
    # than failing the request.
    preferred_llm_provider = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text="'gemini', 'claude', 'openai', or '' to use the server default.",
    )
    preferred_llm_model = models.CharField(
        max_length=128,
        blank=True,
        default="",
        help_text="Model id within the chosen provider; '' = provider default.",
    )
    # Effort level (AGENT_EFFORT_LEVELS). Replaces model-picking as the
    # user-facing choice: (provider, effort) resolves to a model via
    # apis/llm_models.yaml. Empty = derive from the legacy
    # preferred_llm_model's rung at read time (llm.choice), else the
    # default effort — so existing users migrate lazily, with no data
    # migration and no write to either legacy field (they stay intact
    # as the rollback substrate).
    preferred_llm_effort = models.CharField(
        max_length=16,
        blank=True,
        default="",
        help_text="'low', 'medium', 'high', or '' to derive from the legacy model pref.",
    )
    # How much CONTENT Genos writes for this member (MIP-905): task, milestone and note
    # bodies and plans. Not part of effort. 'standard' is today's behaviour and the default;
    # '' is read as 'standard'. The in-app agent only acts on it while
    # SEARCH_ENGINE["AGENT_CONTENT_LENGTH"] is on (agent/content_length.py); the value is
    # stored and returned by the preferences API whatever that flag says.
    preferred_content_length = models.CharField(
        max_length=16,
        blank=True,
        default="standard",
        help_text="'short', 'standard' or 'long': how much content the in-app agent writes.",
    )

    # "Let my answers help teammates." When True (the default, and what
    # every account did before this existed), a completed Spotlight answer
    # of this user may be collected into the team-shared `spotlight_answer`
    # lane (chunkers/spotlight_answer_chunker.py; ACL = the intersection of
    # its sources' audiences, shown ANONYMOUSLY as a "Previous answer").
    # When False the chunker collects none of their runs and the ones
    # already collected are purged at the moment of the change. Turning it
    # back on (false -> true, in ShareAnswersPreferenceView) re-collects their
    # newest answers right away, in the background
    # (shared_answers.reshare_team_lane_for_user, bounded); runs beyond that
    # bound come back on the next full reindex, since an incremental pass only
    # sees recent runs.
    # OFF by default for NEW accounts since MIP-2340 (the asker's intent is
    # visible to teammates, so sharing is opt-in); existing rows keep their value.
    share_answers_with_team = models.BooleanField(default=False)

    # Genos notes WHICH items (task, note, project, ...) the member's connected AI apps
    # open or change over MCP (`MemberEvent`, MIP-1143), and the changes of their own that
    # nothing else saves (collaborators, dependencies, to-do edits, note shares: MIP-1085):
    # references only, never text, visible only to this member, kept 180 days. ON by default; Settings turns it off,
    # which also deletes everything noted. `db_default` because the MCP write reads it
    # in SQL, so a row inserted without the column still counts as on.
    member_events_enabled = models.BooleanField(default=True, db_default=True)

    # Django Auth Fields
    is_active = models.BooleanField(default=True)  # Can be disabled
    is_staff = models.BooleanField(default=False)  # Access to admin panel

    objects = CustomUserManager()
    blind_indexes = (blind_index.USER_EMAIL,)

    USERNAME_FIELD = "email"  # Use email as the unique identifier
    REQUIRED_FIELDS = ["username"]

    def save(self, *args, **kwargs):
        """A full save never writes the token version: an instance loaded before a raise
        (`services/session_tokens`) would put the old one back. Only that service changes it."""
        if (
            self._state.adding
            or self.pk is None
            or kwargs.get("update_fields") is not None
            or kwargs.get("force_insert")
        ):
            return super().save(*args, **kwargs)
        held = {
            name: self.__dict__[name]
            for name in ("token_version", "token_version_kept_family")
            if name in self.__dict__
        }
        for name in held:
            setattr(self, name, models.F(name))
        try:
            return super().save(*args, **kwargs)
        finally:
            self.__dict__.update(held)


CONNECTED_PROVIDER_CHOICES = [
    ("google", "google"),
    ("github", "github"),
    # The GitHub App's user-to-server token (MIP-2086): repository access, never a sign-in.
    ("github_app", "github_app"),
]


# Providers a user may connect more than one account for. Google is
# multi-account because people routinely keep a work and a personal
# calendar under separate Google identities and want both visible in
# one place. Every other provider stays capped at one account per user
# (enforced by the conditional constraint below) — nothing in the
# GitHub integration is written to disambiguate between two accounts.
MULTI_ACCOUNT_PROVIDERS = ("google",)


class ConnectedAccount(models.Model):
    """A user's OAuth grant for a third-party provider.

    Two roles in one table:
      1. Login identity — the row created at signup, flagged by
         `is_login_identity`. Signing in with that provider again finds
         the user via the (provider, provider_user_id) lookup. Cannot be
         disconnected while the account exists.
      2. Pure API connection — a row that exists only so we can call the
         provider's APIs on behalf of the user (Calendar events, GitHub
         PRs). Can be freely connected and disconnected.

    A user may hold several rows for the same provider when that
    provider is in `MULTI_ACCOUNT_PROVIDERS` — at most one of them is
    the login identity. Note that "is this the login identity" is NOT
    derivable from `provider == user.primary_auth_provider`: a user who
    signed up with Google and then connected a second, personal Google
    account has two google rows, only one of which they're able to sign
    in with. Read the flag, never compare the provider string.

    The UniqueConstraints below enforce: (a) each provider identity
    (e.g. each Google account) maps to at most one of our users,
    (b) a single user has at most one connection per single-account
    provider, and (c) a user has at most one login identity overall.

    Access / refresh tokens are stored encrypted with Fernet — never
    write the plaintext token to the DB directly.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        CustomUser, on_delete=models.CASCADE, related_name="connected_accounts"
    )
    provider = models.CharField(max_length=16, choices=CONNECTED_PROVIDER_CHOICES)
    provider_user_id = models.CharField(max_length=255)
    # The provider's address for this account, shown to tell a work Google
    # account from a personal one. Never looked up by value, so it needs
    # no blind index (MIP-619).
    provider_email = crypto.EncryptedEmailField(blank=True, null=True)
    scopes = models.JSONField(default=list)
    access_token_encrypted = models.TextField()
    refresh_token_encrypted = models.TextField(blank=True, null=True)
    access_token_expires_at = models.DateTimeField(blank=True, null=True)
    # True only for the row this user signs in with. Set by the OAuth
    # `login` flow at signup; connect-intent rows are always False.
    # Disconnecting this row is refused — it would lock the user out.
    is_login_identity = models.BooleanField(default=False)
    ts_created_at = models.DateTimeField(auto_now_add=True)
    ts_updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "provider_user_id"],
                name="connected_account_unique_per_provider_id",
            ),
            models.UniqueConstraint(
                fields=["user", "provider"],
                condition=~models.Q(provider__in=MULTI_ACCOUNT_PROVIDERS),
                name="connected_account_unique_per_user_single_provider",
            ),
            models.UniqueConstraint(
                fields=["user"],
                condition=models.Q(is_login_identity=True),
                name="connected_account_one_login_identity_per_user",
            ),
        ]
        # Load-bearing, not cosmetic. DO NOT REMOVE without first fixing
        # every bare `.first()` on this model.
        #
        # Several call sites resolve "the user's Google account" with an
        # unfiltered `.filter(user=..., provider="google").first()`. Now
        # that a user can hold several, such a queryset has no defined
        # winner in Postgres without an ORDER BY — so the same task could
        # sync to a different account run to run, PATCH an event id the
        # account has never seen, take the 404 branch in
        # `sync_task_event`, and permanently clear the task's link.
        #
        # Django applies this ordering to every unordered queryset on the
        # model, which is what makes those call sites safe as written
        # (notably `search_engine.agent.calendar`, deliberately left
        # untouched so this change doesn't drag the agent eval suite in).
        # `origin.services.oauth.accounts` restates the same ordering
        # explicitly for the paths that shouldn't depend on it implicitly.
        #
        # Login identity first, then oldest, then id as a final tiebreak.
        ordering = ["-is_login_identity", "ts_created_at", "id"]

    def __str__(self) -> str:
        return f"{self.provider}:{self.provider_email or self.provider_user_id} → {self.user_id}"

    @property
    def label(self) -> str:
        """Human-facing name for this account. `provider_email` is how a
        user tells their work account from their personal one, so it's
        the label everywhere in the UI; fall back to the opaque provider
        id only when Google didn't return an email."""
        return self.provider_email or self.provider_user_id


# Nothing reads this any more (the GitHub App delivers the events); a later release drops the table.
class GithubWebhookRegistration(models.Model):
    """Tracks which GitHub repos we've already auto-registered our PR
    webhook on, so the task-save hot path doesn't re-call GitHub's
    `POST /repos/{owner}/{repo}/hooks` every time a user pastes a PR
    URL from the same repo.

    `registered_by` is informational — the row is owned by the *repo*,
    not the user. If user A's token registered the hook and user A
    later leaves the team, the webhook stays alive; we don't tear it
    down because anyone else's task is probably still linked.

    Never filter by `secret`: it's stored encrypted, so an equality
    lookup compares ciphertext and never matches.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.CharField(max_length=255)
    repo = models.CharField(max_length=255)
    # GitHub's hook id, returned by POST /repos/.../hooks. Used if we
    # ever want to delete the hook programmatically.
    hook_id = models.BigIntegerField()
    registered_by = models.ForeignKey(
        CustomUser, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    ts_created_at = models.DateTimeField(auto_now_add=True)
    # The secret GitHub signs this repo's deliveries with (MIP-618), so a
    # leaked one forges events for one repo rather than all of them.
    # NULL on a row registered before that, or by the previous release
    # mid-deploy, which inserts without either column.
    secret = crypto.EncryptedTextField(null=True, blank=True)
    # Whether a delivery signed with the secret all repos once shared was
    # accepted. `db_default` so the previous release's inserts get it.
    accepts_shared_secret = models.BooleanField(default=True, db_default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["owner", "repo"],
                name="github_webhook_unique_per_repo",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.owner}/{self.repo} (hook#{self.hook_id})"


# Nothing reads this any more (the GitHub App delivers the events); a later release drops the table.
class GithubUnregisteredDelivery(models.Model):
    """A repo that sends Genos webhook events but has no registration (MIP-755).

    A hook added by hand in GitHub's settings, signed with the shared secret,
    answers 200 and writes nothing: the registration row is what says which
    teams its events may write into, and a webhook alone cannot say. This
    remembers that such a repo exists, so the integrations page can offer to
    register it instead of leaving the PRs silently unlinked.

    One row per repo (`repo_key` is `owner/repo`, lowercased: GitHub names are
    case-insensitive), counting deliveries. Only a delivery whose signature
    verified is recorded. It holds no payload, no tenant and no user: who may
    SEE a row is decided at read time by whether their own GitHub token can
    reach the repo.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    repo_key = models.CharField(max_length=512, unique=True)
    owner = models.CharField(max_length=255)
    repo = models.CharField(max_length=255)
    event_count = models.BigIntegerField(default=1)
    last_event = models.CharField(max_length=64, blank=True, default="")
    ts_first_seen_at = models.DateTimeField(auto_now_add=True)
    ts_last_seen_at = models.DateTimeField()

    class Meta:
        indexes = [models.Index(fields=["-ts_last_seen_at"], name="gh_unreg_delivery_recent")]

    def __str__(self) -> str:
        return f"{self.owner}/{self.repo} ({self.event_count} deliveries)"
