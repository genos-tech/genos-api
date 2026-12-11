"""`python manage.py operator_mfa_reset` — turn a person's two-factor off, with an audit row (MIP-2239).

The support path for someone who has lost both their phone and their recovery codes
(AUTH_SECURITY_PLAN §4.5). Resetting two-factor hands an account to whoever asks, so the
policy is a person's decision, not this command's: it only does the reset and records who
did it and why. Proof of identity, per the runbook, comes BEFORE running it.

Usage:
    python manage.py operator_mfa_reset <user_id> --reason "<why, and how identity was checked>" [--passkeys | --passkeys-only] [--dry-run]

It deletes the secret and every recovery code, so the person signs in with the password alone
and can set two-factor up again from Settings > Security. Sessions are left alone (this is
not a cut-off: use `operator_cutoff` for that). Idempotent: an account without two-factor
writes nothing.

`--passkeys` also removes every passkey of the person (MIP-2980): for someone who lost the
device a passkey lives on and every other way in. Same identity rule, same audit row (it
records how many passkeys went). Without the flag passkeys are not touched.

`--passkeys-only` removes every passkey and leaves two-factor and the recovery codes as they
are (MIP-3030): for someone who still has the authenticator app. Same identity rule; the
audit row says `passkeys_only`. It cannot be combined with `--passkeys`.

**No audit row, no reset.** The change and its `SecurityEvent` commit together.
Prints ids and counts only.
"""

from __future__ import annotations

import getpass
import uuid

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from origin.models.common.mfa_models import MFARecoveryCode, UserMFA
from origin.models.common.passkey_models import UserPasskey, WebAuthnUserHandle
from origin.models.common.security_event_models import SecurityAction, SecuritySource
from origin.services.security_events import record_security_event
from origin.services.session_tokens import end_other_sessions

User = get_user_model()
_REASON_MAX = 1000


class Command(BaseCommand):
    help = "Support: turn a user's two-factor sign-in off and write an operator SecurityEvent."

    def add_arguments(self, parser):
        parser.add_argument("user_id", help="The user's id (UUID).")
        parser.add_argument("--reason", required=True, help="Why. Recorded in the audit row.")
        parser.add_argument(
            "--passkeys", action="store_true", help="Also remove every passkey of the person."
        )
        parser.add_argument(
            "--passkeys-only",
            action="store_true",
            help="Remove every passkey and leave two-factor as it is.",
        )
        parser.add_argument("--dry-run", action="store_true", help="Change and record nothing.")

    def handle(self, *args, **opts):
        reason = (opts["reason"] or "").strip()[:_REASON_MAX]
        if not reason:
            raise CommandError("--reason must not be blank.")
        if "@" in reason:
            # Free text typed at a shell lands in the audit row as written: no address in it.
            raise CommandError("--reason must not contain an email address.")
        try:
            user_id = uuid.UUID(str(opts["user_id"]).strip())
        except ValueError:
            raise CommandError("user_id must be a UUID.") from None
        user = User._default_manager.filter(pk=user_id).first()
        if user is None:
            raise CommandError(f"No user with id {user_id}.")
        passkeys_only = bool(opts["passkeys_only"])
        if passkeys_only and opts["passkeys"]:
            raise CommandError("Use --passkeys or --passkeys-only, not both.")
        with_passkeys = passkeys_only or bool(opts["passkeys"])
        # None with --passkeys-only: two-factor is then neither read, reported nor deleted.
        mfa = None if passkeys_only else UserMFA.objects.filter(user_id=user_id).first()
        passkey_count = UserPasskey.objects.filter(user_id=user_id).count() if with_passkeys else 0
        if mfa is None and passkey_count == 0:
            if passkeys_only:
                what = "there are no passkeys"
            elif with_passkeys:
                what = "two-factor is not set up and there are no passkeys"
            else:
                what = "two-factor is not set up"
            self.stdout.write(f"user {user_id}: {what}; nothing to do.")
            return
        codes = MFARecoveryCode.objects.filter(user_id=user_id).count() if mfa else 0
        prefix = "[dry-run] " if opts["dry_run"] else ""
        parts = []
        if mfa is not None:
            parts.append(f"delete the secret and {codes} recovery code(s)")
        if with_passkeys:
            parts.append(f"remove {passkey_count} passkey(s)")
        kept = "; two-factor is left as it is" if passkeys_only else ""
        self.stdout.write(f"{prefix}user {user_id}: {' and '.join(parts)}{kept}.")
        if opts["dry_run"]:
            return
        operator = getpass.getuser()
        with transaction.atomic():
            if not passkeys_only:
                MFARecoveryCode.objects.filter(user_id=user_id).delete()
                UserMFA.objects.filter(user_id=user_id).delete()
            if with_passkeys:
                UserPasskey.objects.filter(user_id=user_id).delete()
                WebAuthnUserHandle.objects.filter(user_id=user_id).delete()
            metadata = {"reason": reason, "operator": operator}
            if passkeys_only:
                metadata["passkeys_only"] = True
            else:
                metadata["was_enabled"] = bool(mfa and mfa.is_enabled)
                metadata["recovery_codes_deleted"] = codes
            if with_passkeys:
                metadata["passkeys_deleted"] = passkey_count
            end_other_sessions(user)
            event = record_security_event(
                SecurityAction.OPERATOR_MFA_RESET,
                actor_label=f"operator:{operator}",
                force_source=SecuritySource.OPERATOR,
                target_type="user",
                target_id=user_id,
                metadata=metadata,
            )
            if event is None:
                raise CommandError(
                    "The audit row could not be written, so nothing was changed. "
                    "Check the logs for 'security.event write failed' and run it again."
                )
        self.stdout.write(f"  recorded as security event {event.event_id}.")
