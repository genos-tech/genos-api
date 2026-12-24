"""The words a team may use although the word filter knows them (MIP-3627). The team's owner and
editors read and change the list."""

from __future__ import annotations

import unicodedata

from django.db import transaction

from origin.models.common.content_report_models import TeamAllowedWord
from origin.models.common.team_models import TeamMaster
from origin.services.member_roles import can_manage, resolve_team_role
from origin.services.report_and_block import NotFound, Refused
from origin.views.utils.scope_guards import is_team_member

MAX_WORDS = 200
MAX_WORD_CHARS = 64


def managed_team(user, team_id) -> TeamMaster:
    """The live team, when `user` is its owner or an editor. Somebody outside gets the answer of a
    team that does not exist."""
    team = TeamMaster.objects.filter(team_id=team_id, is_deleted=False).first()
    if team is None or not is_team_member(team_id, user.pk):
        raise NotFound
    if not can_manage(resolve_team_role(team, user.pk)):
        raise Refused(
            "Only the team's owner and editors can do this.", status=403, code="managers_only"
        )
    return team


def normalise(text: str) -> str:
    """The form in which a word is stored and compared: no difference of width, case or spacing."""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def list_words(team: TeamMaster) -> list[TeamAllowedWord]:
    return list(TeamAllowedWord.objects.filter(team=team).order_by("word"))


def add_word(user, team: TeamMaster, text) -> tuple[TeamAllowedWord, bool]:
    """`(row, created)`. A word that is there already is returned as it is."""
    if not isinstance(text, str):
        raise Refused("`word` must be text.")
    word = normalise(text)
    if not word:
        raise Refused("Type a word.")
    if len(word) > MAX_WORD_CHARS:
        raise Refused(f"A word may be at most {MAX_WORD_CHARS} characters.")
    if any(unicodedata.category(char) == "Cc" for char in word):
        raise Refused("The word has a character that cannot be used.")
    with transaction.atomic():
        TeamMaster.objects.select_for_update(no_key=True).get(pk=team.pk)
        words = TeamAllowedWord.objects.filter(team=team)
        existing = words.filter(word=word).first()
        if existing is not None:
            return existing, False
        if words.count() >= MAX_WORDS:
            raise Refused(
                f"A team can allow at most {MAX_WORDS} words.", status=409, code="word_limit"
            )
        return TeamAllowedWord.objects.create(team=team, word=word, added_by=user), True


def remove_word(team: TeamMaster, word_id: int) -> None:
    if not TeamAllowedWord.objects.filter(team=team, pk=word_id).delete()[0]:
        raise NotFound
