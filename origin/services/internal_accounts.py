"""Team-internal and test accounts (`CustomUser.is_internal`, MIP-2653).

The mark changes nothing the account can do. It only says which accounts are not customers:
usage and funnel reports leave them out, AI cost reports show them on their own line (the money
is real), and the web client sends no analytics for them. Set by `mark_internal_account`.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model


def internal_user_ids() -> set[str]:
    """The marked accounts' ids, as the strings the AI ledger and run tables store."""
    ids = get_user_model()._default_manager.filter(is_internal=True).values_list("pk", flat=True)
    return {str(pk) for pk in ids}
