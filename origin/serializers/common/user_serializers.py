import hashlib
import uuid
import zoneinfo

from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import ErrorDetail
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer

from origin.models.common import user_models
from origin.models.common.invite_models import TeamInvite
from origin.services import crypto, password_policy

# Ceiling on `about_me`. Generous for a profile blurb and small enough that
# a roster of a few hundred people stays a sensible response — this field
# is embedded in every team-member row, so the cap is a payload budget as
# much as a UI one.
ABOUT_ME_MAX_LENGTH = 500


class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = user_models.CustomUser
        fields = [
            "id",
            "username",
            "email",
            "profile_image_url",
            "profile_image_file_name",
            "is_offline_forced",
            "custom_status",
            "custom_status_expiry",
            "role",
            "timezone",
            "current_location",
            # Opt-out for showing the two zones above to other people. Writable
            # here so the profile editor's toggle flips it; rides into the
            # sign-in payload like the other profile fields so the client
            # hydrates the current value. See CustomUser.location_shared.
            "location_shared",
            "about_me",
            "last_seen",
            "ts_created_at",
            "ts_updated_at",
            "ts_last_login_at",
            "groups",
            "user_permissions",
            "is_active",
            "is_staff",
            # A demo account (visitor sandbox). Read-only: the client gates
            # demo-only UI on it (MIP-837) instead of a localStorage flag
            # that outlives the session.
            "is_demo",
            # A team-internal or test account (MIP-2653). Read-only: the client sends no
            # analytics for it. Only the operator command sets it.
            "is_internal",
        ]

        read_only_fields = [
            "id",
            "last_seen",
            # Browser-derived and owned by `PATCH /user/preferences/timezone/`.
            # Exposed here so a profile read can show someone's local time
            # without a second request, but not writable on this path: the
            # user-chosen equivalent is `current_location`, and letting both
            # be set here would make "which one did the client mean" a
            # question the server can't answer.
            "timezone",
            "ts_created_at",
            "ts_updated_at",
            "ts_last_login_at",
            # Account and privilege fields: shown in a profile read and the
            # sign-in payload, never set from one (MIP-742). An email
            # change needs proof of the new address; the rest belong to
            # an admin or the account-deletion flow. `UserProfileView`
            # refuses them by name before they get here; this is the
            # second lock, for any other path that writes through here.
            "email",
            "is_active",
            "is_staff",
            "groups",
            "user_permissions",
            # The avatar path other people's browsers load. Only the
            # upload endpoint sets it, directly, from the stored file.
            "profile_image_file_name",
            # Set when the demo account is provisioned, never from a request.
            "is_demo",
            "is_internal",
        ]

    def validate_current_location(self, value):
        """An IANA zone name, or empty to clear it.

        Validated against the system's zone database rather than a list we
        maintain, so it accepts exactly what `zoneinfo.ZoneInfo` will later
        accept. Storing a name that doesn't resolve would fail at render
        time instead — on whoever happened to open the profile.
        """
        if value in (None, ""):
            return value
        if value not in zoneinfo.available_timezones():
            raise serializers.ValidationError(f"'{value}' is not a known IANA timezone name.")
        return value

    def validate_about_me(self, value):
        if value is None:
            return value
        # Trailing whitespace is invisible but still counts against the
        # cap, so trim before measuring — otherwise a user pasting text
        # with a trailing newline gets rejected for a character they can't
        # see and can't find.
        cleaned = value.strip()
        if len(cleaned) > ABOUT_ME_MAX_LENGTH:
            raise serializers.ValidationError(
                f"Keep this under {ABOUT_ME_MAX_LENGTH} characters (currently {len(cleaned)})."
            )
        return cleaned


class UserCreateSerializer(serializers.ModelSerializer):
    """Serializer for user registration"""

    password = serializers.CharField(write_only=True, min_length=8)
    # Optional team-invite token. When present it must be a live invite
    # whose invited_email matches this signup's email — validated up front
    # (in validate) so a bad/mismatched token rejects the request before
    # any user row is created, avoiding orphan accounts. The view consumes
    # the invite after save.
    invite_token = serializers.CharField(write_only=True, required=False, allow_blank=True)

    class Meta:
        model = user_models.CustomUser
        fields = ["id", "username", "email", "password", "is_system_user", "invite_token"]
        # The column is encrypted (MIP-619), so uniqueness is the blind
        # index's: `validate_email` asks it, and so ignores case as sign-in
        # does. Listing validators replaces the model field's, so its
        # lookalike check is listed again.
        extra_kwargs = {"email": {"validators": [crypto.refuse_ciphertext_lookalike]}}

    def validate_email(self, value):
        # The signup view answers a registered address like a new one (MIP-2232) and says so here.
        if self.context.get("allow_existing_email"):
            return value
        if user_models.CustomUser.objects.with_email(value).exists():
            raise serializers.ValidationError(
                "custom user with this email already exists.", code="unique"
            )
        return value

    def validate_is_system_user(self, value):
        # A project's system user is made by the server with the project
        # (MIP-1031). This endpoint is open to anyone, so a system user made
        # here was an account anyone could mint, at any address they chose.
        if value:
            raise serializers.ValidationError("System users are created with their project.")
        return value

    def validate(self, attrs):
        # Django's validators, as the reset flow already runs them (MIP-2238): common and
        # numeric-only passwords, one like the username or email, and (switch on) a breached
        # one. Each refusal keeps its code so the client can answer in the member's language.
        refusals = password_policy.check_password_policy(
            attrs.get("password") or "",
            user=user_models.CustomUser(
                username=attrs.get("username") or "", email=attrs.get("email") or ""
            ),
        )
        if refusals:
            raise serializers.ValidationError(
                {"password": [ErrorDetail(text, code=code) for code, text in refusals]}
            )
        token = (attrs.get("invite_token") or "").strip()
        if token:
            token_hash = hashlib.sha256(token.encode()).hexdigest()
            invite = TeamInvite.objects.filter(token_hash=token_hash).first()
            if invite is None or invite.status != "pending" or invite.expires_at <= timezone.now():
                raise serializers.ValidationError(
                    {"invite_token": "This invitation is invalid or has expired."}
                )
            if invite.invited_email.lower() != (attrs.get("email") or "").lower():
                raise serializers.ValidationError(
                    {"invite_token": "This invitation is for a different email address."}
                )
        return attrs

    def create(self, validated_data):
        """Override create method to hash password"""
        validated_data.pop("invite_token", None)
        user = user_models.CustomUser.objects.create_user(
            email=validated_data["email"],
            username=validated_data["username"],
            password=validated_data["password"],
            # The signup view passes the consent record through `save()`, so
            # it lands in the same INSERT as the account. Never a request field.
            terms_accepted_at=validated_data.get("terms_accepted_at"),
            terms_version=validated_data.get("terms_version"),
        )
        return user


class PasswordResetRequestSerializer(serializers.Serializer):
    """Request body for POST /password-reset/request/."""

    email = serializers.EmailField()


class ResendVerificationSerializer(serializers.Serializer):
    """Request body for POST /verify-email/resend/."""

    email = serializers.EmailField()


class PasswordResetConfirmSerializer(serializers.Serializer):
    """Request body for POST /password-reset/confirm/.

    `min_length=8` mirrors UserCreateSerializer above; the view also runs
    Django's full AUTH_PASSWORD_VALIDATORS chain before saving.
    """

    token = serializers.CharField()
    new_password = serializers.CharField(write_only=True, min_length=8)


class CustomTokenObtainPairSerializer(TokenObtainPairSerializer):
    """Custom JWT Login Serializer to include user data"""

    @classmethod
    def get_token(cls, user):
        token = super().get_token(user)
        token["username"] = user.username  # Add username to JWT payload
        # Family id of this login session (MIP-1907): copied by every rotation, so signout can
        # revoke the siblings a grace-window replay minted.
        token["fam"] = uuid.uuid4().hex
        # No `email` claim (MIP-619): a JWT is readable by anyone holding
        # it, it outlives sign-out in `token_blacklist_outstandingtoken`,
        # and nothing reads the claim.
        token["profile_image_file_name"] = (
            user.profile_image_file_name
        )  # Add profile image file name
        return token

    def validate(self, attrs):
        data = super().validate(attrs)

        user = self.user
        user_data = UserSerializer(user).data

        data.update(
            {
                "user": user_data,
                "access": data["access"],
                "refresh": data["refresh"],
            }
        )

        return data
