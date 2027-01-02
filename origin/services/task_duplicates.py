"""Which task is very likely the same work as a title (MIP-4096), by words only.

No model, no network, no credits. The rule is strict on purpose: a wrong "this is a duplicate" costs
the reader more than a missed one. It finds the same words said again or reordered (English,
Japanese, and the two mixed), and it does NOT find the same job said in other words ("2FA" against
"two-factor sign-in").

Three layers, for the callers to come:

* `title_key(title)` and `same_work(a, b)`: pure, no database. A weekly report compares a
  project's tasks with each other; a hint while typing compares one title with many.
* `find_same_work(...)`: one title, or several, against one project's open and recently closed
  tasks and milestones.

The rule, on two titles:

1. A title is a bag of words with weights. Latin words count 1. Japanese is not separated by
   spaces, so kanji and katakana runs become character pairs that together weigh about what the
   run's words would; hiragana is grammar here and is left out.
2. Two numbers that differ ("Release 1.4" / "Release 1.5") are two jobs, and so are two kinds of
   work ("Add X" / "Fix X" / "Remove X", "X" / "tests for X") and two opposites (import / export).
   So is a numbered follow-up and the one before it ("Follow-ups 3" / "Follow-ups", "Phase 2" /
   "Phase 1"): a title with no number in its series is the first of it.
3. What is shared must be at least `MIN_SHARED` words' worth, and must cover `MIN_SCORE` of the two
   titles (weighted Dice). The bar is `MIN_SCORE_SWAP` when EACH title has a word the other lacks
   ("settings screen" / "calendar screen", a swap), and when little is shared at all.
4. A task made minutes ago (`just_made`, MIP-4232) needs no swap bar when `MIN_SHARED_JUST_MADE`
   words' worth is shared and one title has two words or more of its own: two sessions that file
   one job at the same time word it differently. One word swapped for one ("on iPhone" /
   "on Android") stays two jobs: that is how a series of tasks is filed.

Two titles that read the same once normalized always match, however short.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone

from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import TaskMaster
from origin.services.task_status_values import FINISHED_STATUSES

#: The share of the two titles that must be the same words (weighted Dice, 0 to 1).
MIN_SCORE = 0.72
#: The same, when each title also has a word of its own: one thing was swapped for another.
MIN_SCORE_SWAP = 0.85
#: Words' worth that must be shared. One word in common is a coincidence.
MIN_SHARED = 1.5
#: Below this much in common the titles are short, and one extra word changes the job ("Checkout
#: redesign" / "Checkout redesign launch"): they need the swap bar.
_SHORT = 2.25
#: What one side must have of its own, in words' worth, to count towards a swap. A Latin word is 1;
#: the odd character pair across two Japanese words is less than this.
_OWN_WORD = 0.75
#: For a task made within `JUST_MADE`: this much shared is enough for the lower bar, when one title
#: has at least `_REWORDED` of its own (more than one thing swapped for another).
MIN_SHARED_JUST_MADE = 4.0
_REWORDED = 2.0
JUST_MADE = timedelta(minutes=30)
#: A task closed this long ago or less can still be named.
CLOSED_DAYS = 30
#: Rows read after the database has dropped the titles that share no telling word. Most recently
#: touched first, so a very big project is matched against its recent work.
SCAN_LIMIT = 1500
#: Words of one title sent to the database to drop rows. A plan of 20 tasks sends at most 20 times this.
_PROBES_PER_TITLE = 6

_NUMBER = re.compile(r"\d+(?:\.\d+)*")
#: Which one of a series a title is: "Phase 2", "Part 3", "第2弾", "フェーズ2", "その2".
_SERIES_WORD = re.compile(
    r"(?:\b(?:phase|part|step|round|stage|batch|wave|volume|vol|sprint|week|iteration|chapter)"
    r"[ .#]*|フェーズ *|パート *|ステップ *|ラウンド *|その *|第 *)(\d{1,3})(?![\d.])"
)
#: The same said by a small number that ends the title: "Follow-ups 3", "フォローアップ（2）",
#: "Secretary v2". Never the end of a version ("1.4"), a date ("12/27") or a code ("Q3").
_SERIES_END = re.compile(
    r"(?:(?<=[^\W\d_] )|(?<=[^\W\d_] #)|(?<=[(（\[「【])|(?<= v)|(?<=[ぁ-ヿ㐀-鿿]))"
    r"(\d{1,2})[\s)\]」』）】.。!！?？]*$"
)
#: A small number after one of these is a release or a day, not a place in a series.
_NUMBERED_NAMES = frozenset(
    "jan january feb february mar march apr april may jun june jul july aug august sep sept "
    "september oct october nov november dec december ios ipados macos android windows watchos "
    "ubuntu debian python node django react java postgres".split()
)
#: A bigger number at the end is a version or a year, not a place in a series.
_SERIES_MOST = 20
_KATAKANA = r"ァ-ヺー"
_KANJI = r"㐀-鿿豈-﫿々"
_HANGUL = r"가-힯"
_HIRAGANA = r"ぁ-ゟ"
#: A word in any script that puts spaces between words (Latin with its accents, Cyrillic, Greek).
_WORD = re.compile(rf"[^\W_{_HIRAGANA}{_KATAKANA}{_KANJI}{_HANGUL}]+(?:'[^\W\d_]+)?")
#: "Sign up" and "sign in" are one word each, and two different ones.
_PHRASAL = re.compile(r"\b(sign|log|check|opt)[ -](up|in|out|off|on)\b")
#: Spellings `_read` writes one way, and how the database may hold them.
_STORED_AS = {"email": ("e-mail",), "cpp": ("c++",), "csharp": ("c#",)}
#: One title saying "not" and the other not saying it is two jobs.
_NEGATIONS = frozenset("not no never without don doesn won can cannot couldn isn aren".split())
#: One script at a time: the change of script is where Japanese words usually part.
_RUN = re.compile(f"[{_KATAKANA}]+|[{_KANJI}]+|[{_HANGUL}]+")
_SEPARATORS = re.compile(r"[^\w]+")
#: Full-width letters and half-width katakana. Such a title may hold a word the database cannot see,
#: so it is always read.
_WIDE_FORMS = "[\uff00-\uffef]"

#: Words that say nothing about which job this is.
_STOP = frozenset(
    "a an and are aren as at be been but by can cannot could couldn do does doesn don for from get "
    "gets had has have how i if in into is isn it its me my need needs never no not of on onto or "
    "our out should so some than that the their them then there these they this to too up use via "
    "was we were when where which will with without won would you your task tasks".split()
)
#: The same in Japanese, cut out of the text before it is split: "make", "support", "feature".
_STOP_JA = ("対応", "実装", "作成", "作る", "改善", "機能", "処理")

#: What sort of job a title asks for. Words here are not compared as words: "add" says nothing about
#: the topic, but "add" against "remove" says these are two jobs. English forms are matched after
#: `_stem`, Japanese ones anywhere in the title.
_INTENTS: dict[str, tuple[frozenset[str], tuple[str, ...]]] = {
    "add": (
        frozenset("add create implement build introduce new support make".split()),
        ("追加", "新規", "導入", "作る", "作成"),
    ),
    "fix": (frozenset("fix bug broken repair".split()), ("修正", "バグ", "不具合")),
    "remove": (
        frozenset("remove delete disable drop hide revert stop".split()),
        ("削除", "廃止", "無効", "非表示", "停止", "撤去"),
    ),
}
#: Work ABOUT a thing is not the thing: one title asking for it and the other not is two jobs.
_ABOUT: dict[str, tuple[frozenset[str], tuple[str, ...]]] = {
    "test": (frozenset(("test",)), ("テスト",)),
    "docs": (frozenset("doc document documentation".split()), ("ドキュメント", "資料", "手順書")),
    "design": (frozenset(("design",)), ("デザイン", "設計")),
    "research": (frozenset("investigate investigation research spike".split()), ("調査", "検討")),
    "review": (frozenset(("review",)), ("レビュー",)),
}
#: Opposite directions: one title on each side is two jobs, however long the rest they share.
_OPPOSITES = (
    ("import", "export"),
    ("upload", "download"),
    ("send", "receive"),
    ("login", "logout"),
    ("signin", "signup"),
    ("signin", "signout"),
    ("signup", "signout"),
    ("checkin", "checkout"),
    ("optin", "optout"),
    ("インポート", "エクスポート"),
    ("アップロード", "ダウンロード"),
    ("送信", "受信"),
    ("ログイン", "ログアウト"),
)


@dataclass(frozen=True)
class TitleKey:
    """A title made ready to compare. `weights` is word (or character pair) to weight."""

    plain: str
    weights: dict[str, float]
    total: float
    numbers: frozenset[str]
    #: Which one of a numbered series the title names; 1 when it names none.
    series: int
    intents: frozenset[str]
    about: frozenset[str]
    #: (pair number, side) for each of `_OPPOSITES` the title holds.
    sides: frozenset[tuple[int, int]]
    negated: bool


def _stem(word: str) -> str:
    """Plural, -ing and a final "e" off, so "uploading images" meets "upload image" and
    "refusing" meets "refuses". Only ever cuts a suffix: the result is still a substring of the
    word, which `_probes` relies on."""
    if len(word) > 5 and word.endswith("ing"):
        word = word[:-3]
    if len(word) > 4 and word.endswith(("sses", "shes", "ches", "xes")) and word != "caches":
        word = word[:-2]
    elif len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    # "refuse" and what is left of "refusing" ("refu") meet. Not "theme", which would become
    # "them" and be dropped, and not a short word: "note" is not "not".
    if len(word) > 4 and word.endswith("e") and word != "theme":
        word = word[:-1]
        if word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
    return word


def _stems(words: Iterable[str]) -> frozenset[str]:
    """A word list as `_stem` leaves the words of a title."""
    return frozenset(_stem(w) for w in words)


_STOP_STEMS = _stems(_STOP)
_INTENT_STEMS = {name: (_stems(words), ja) for name, (words, ja) in _INTENTS.items()}
_ABOUT_STEMS = {name: (_stems(words), ja) for name, (words, ja) in _ABOUT.items()}
_KIND_WORDS = frozenset().union(*(words for words, _ja in _INTENT_STEMS.values()))


def _run_weights(run: str) -> Iterable[tuple[str, float]]:
    """Character pairs of one kanji, katakana or Hangul run. A kanji word is about two characters
    and a loanword about four, and the pairs of a run together weigh that many words."""
    if "ァ" <= run[0] <= "ー":
        # "ユーザー" and "ユーザ" are one word.
        if len(run) > 3:
            run = run.rstrip("ー")
        words = max(1.0, len(run) / 4)
    else:
        words = max(0.5, len(run) / 2)
    if len(run) == 1:
        yield run, words
        return
    for i in range(len(run) - 1):
        yield run[i : i + 2], words / (len(run) - 1)


def _read(title: str) -> str:
    """The title as it is compared: full-width letters and half-width katakana made ordinary, lower
    case, "e-mail" as "email", "C++" and "C#" as words, and "log in" as "login"."""
    title = title or ""
    # Plain ASCII needs none of it, and this runs once a row.
    if title.isascii():
        text = title.lower()
    else:
        text = unicodedata.normalize("NFKC", title).casefold().replace("\u2019", "'")
    text = text.replace("e-mail", "email").replace("c++", "cpp").replace("c#", "csharp")
    if "sign" in text or "log" in text or "check" in text or "opt" in text:
        text = _PHRASAL.sub(r"\1\2", text)
    return text


def _series(text: str) -> int:
    if not any(c.isdigit() for c in text):
        return 1
    if named := _SERIES_WORD.search(text):
        return int(named[1])
    if (end := _SERIES_END.search(text)) and 1 <= int(end[1]) <= _SERIES_MOST:
        before = text[: end.start(1)].split()
        if not before or before[-1].strip("#([").lower() not in _NUMBERED_NAMES:
            return int(end[1])
    return 1


def title_key(title: str) -> TitleKey:
    text = _read(title)

    latin = [_stem(w.split("'")[0]) for w in _WORD.findall(text)]
    latin_words = set(latin)
    found_intents, found_about = set(), set()
    for table, found in ((_INTENT_STEMS, found_intents), (_ABOUT_STEMS, found_about)):
        for name, (words, japanese) in table.items():
            if any(w in words for w in latin) or any(j in text for j in japanese):
                found.add(name)

    weights: dict[str, float] = {}
    for word in latin:
        if (
            len(word) > 1
            and word not in _STOP_STEMS
            and word not in _KIND_WORDS
            and not word.isdigit()
        ):
            weights[word] = 1.0

    japanese = text
    for name, (_words, forms) in _INTENTS.items():
        for form in forms:
            japanese = japanese.replace(form, " ")
    for form in _STOP_JA:
        japanese = japanese.replace(form, " ")
    for run in _RUN.findall(japanese):
        for pair, weight in _run_weights(run):
            weights[pair] = max(weight, weights.get(pair, 0.0))

    return TitleKey(
        plain=_SEPARATORS.sub(" ", text).strip(),
        weights=weights,
        total=sum(weights.values()),
        numbers=frozenset(_NUMBER.findall(text)),
        series=_series(text),
        intents=frozenset(found_intents),
        about=frozenset(found_about),
        sides=frozenset(
            (n, side)
            for n, pair in enumerate(_OPPOSITES)
            for side, word in enumerate(pair)
            if (_stem(word) in latin_words if word.isascii() else word in text)
        ),
        negated=any(w in _NEGATIONS for w in latin),
    )


def different_jobs(a: TitleKey, b: TitleKey) -> bool:
    """Something in the two titles says they are two jobs, however alike the rest is: other
    numbers, two places in a series, a thing and its tests, add and remove, import and export."""
    return bool(
        (a.numbers and b.numbers and a.numbers != b.numbers)
        or a.series != b.series
        or a.about != b.about
        or (a.intents and b.intents and not (a.intents & b.intents))
        or ("remove" in a.intents) != ("remove" in b.intents)
        or a.negated != b.negated
        or any((n, 1 - side) in b.sides and (n, side) not in b.sides for n, side in a.sides)
    )


def same_work(a: TitleKey, b: TitleKey, *, just_made: bool = False) -> float:
    """How surely `a` and `b` are the same job: 0.0 when they are not a strong match, else the
    share of their words in common (up to 1.0), for ordering. `just_made`: one of them was filed
    minutes ago, so much shared is enough (rule 4)."""
    if not a.plain or not b.plain:
        return 0.0
    if a.plain == b.plain:
        return 1.0
    if different_jobs(a, b):
        return 0.0
    common = a.weights.keys() & b.weights.keys()
    shared = sum(min(a.weights[w], b.weights[w]) for w in common)
    if shared < MIN_SHARED:
        return 0.0
    score = 2 * shared / (a.total + b.total)
    swapped = a.total - shared >= _OWN_WORD and b.total - shared >= _OWN_WORD
    strict = swapped or shared < _SHORT
    own = max(a.total, b.total) - shared
    if just_made and shared >= MIN_SHARED_JUST_MADE and own >= _REWORDED:
        strict = False
    return score if score >= (MIN_SCORE_SWAP if strict else MIN_SCORE) else 0.0


def _floor(key: TitleKey) -> float:
    """The least weight of this title that any strong match holds: `MIN_SCORE / (2 - MIN_SCORE)`
    of it, and `MIN_SHARED` (or all of a title lighter than that)."""
    return max(min(MIN_SHARED, key.total), key.total * MIN_SCORE / (2 - MIN_SCORE)) - 1e-9


def _could_match(key: TitleKey, floor: float, read: str) -> bool:
    """A cheap bound before the other title is split into words: every shared word or pair is in
    its text, so a text holding too little of this title cannot be a match."""
    weight = 0.0
    for word, its in key.weights.items():
        if word in read:
            weight += its
            if weight >= floor:
                return True
    return not key.weights and key.plain in _SEPARATORS.sub(" ", read)


def _probes(key: TitleKey) -> list[str]:
    """Words of which any strong match must hold at least one.

    A match holds at least `_floor` of this title's weight, so words that together weigh more
    than the rest cannot all be missing from it. The longest are taken first (they are
    the rarer ones). The database drops every other row, so Python reads few titles.
    """
    need = key.total - _floor(key)
    chosen: list[str] = []
    weight = 0.0
    for word in sorted(key.weights, key=lambda w: (-len(w), w)):
        chosen.append(word)
        weight += key.weights[word]
        if weight > need or len(chosen) >= _PROBES_PER_TITLE:
            break
    return chosen


def _stored_as(probe: str) -> Iterable[str]:
    """Other ways a title may hold a word `_read` rewrote."""
    for read, stored in _STORED_AS.items():
        if read in probe:
            yield from (probe.replace(read, s) for s in stored)
    if phrasal := re.fullmatch(r"(sign|log|check|opt)(up|in|out|off|on)", probe):
        yield from (f"{phrasal[1]} {phrasal[2]}", f"{phrasal[1]}-{phrasal[2]}")


def _rows(project_id: int, team_id: str, keys: Sequence[TitleKey], exclude: set[int]):
    """Open tasks and milestones, and the ones closed lately, that share a telling word. ONE query."""
    probes = sorted({p for key in keys for p in _probes(key)})
    plain_only = [key.plain for key in keys if key.plain and not key.weights]
    if not probes and not plain_only:
        return []
    cutoff = timezone.now() - timedelta(days=CLOSED_DAYS)
    # Plain `LIKE` on the lower-cased title, a fifth of the cost of normalizing every row in SQL.
    telling = Q(title__regex=_WIDE_FORMS)
    for probe in probes + plain_only:
        telling |= Q(lower_title__contains=probe)
        for stored in _stored_as(probe):
            telling |= Q(lower_title__contains=stored)
    return list(
        # `is_init_task` marks a form somebody has not submitted: nobody's work yet.
        TaskMaster.objects.filter(
            project_id=project_id, team_id=team_id, is_deleted=False, is_init_task=False
        )
        # A closed row not touched since the cutoff was closed before it.
        .filter(
            ~Q(status__in=FINISHED_STATUSES) | Q(status="Closed", ts_updated_at__gte=cutoff),
        )
        .exclude(task_id__in=list(exclude))
        .annotate(lower_title=Lower("title"))
        .filter(telling)
        .order_by("-ts_updated_at")
        .values_list(
            "task_id", "title", "status", "project_task_number", "project__code", "ts_created_at"
        )[:SCAN_LIMIT]
    )


def _closed_lately(task_ids: Iterable[int]) -> set[int]:
    """Of these, the ones whose history says they were closed within `CLOSED_DAYS`."""
    cutoff = timezone.now() - timedelta(days=CLOSED_DAYS)
    return set(
        TaskActivity.objects.filter(
            task_id__in=list(task_ids),
            action_type=TaskActivityActionType.STATUS.value,
            new_value="Closed",
            ts_created_at__gte=cutoff,
        ).values_list("task_id", flat=True)
    )


def find_same_work(
    *,
    project_id: int,
    team_id: str,
    titles: Sequence[str],
    exclude_task_ids: Iterable[int] = (),
    per_title: int = 1,
    just_made: bool = False,
) -> list[list[dict[str, Any]]]:
    """For each of `titles`, the tasks of this project that are very likely the same work, best
    first (at most `per_title`): `{task_id, display_id, title, status}`. `just_made`: also apply
    rule 4 to the rows made within `JUST_MADE`.

    The caller must have checked that the reader may see the project. At most two queries.
    """
    keys = [title_key(t) for t in titles]
    out: list[list[dict[str, Any]]] = [[] for _ in keys]
    rows = _rows(project_id, team_id, keys, set(exclude_task_ids))
    if not rows:
        return out
    texts = [_read(row[1]) for row in rows]
    recent = timezone.now() - JUST_MADE if just_made else None
    read: dict[int, TitleKey] = {}  # only the rows that pass the cheap bound for some title
    matches = []
    for key in keys:
        found, floor = [], _floor(key)
        for row, text in zip(rows, texts):
            if not _could_match(key, floor, text):
                continue
            other = read.get(row[0]) or read.setdefault(row[0], title_key(row[1]))
            if score := same_work(key, other, just_made=bool(recent and row[5] >= recent)):
                found.append((score, row))
        # The closest first; then an open one before a closed one, then the newest.
        found.sort(key=lambda pair: (-pair[0], pair[1][2] == "Closed", -pair[1][0]))
        matches.append(found)

    cutoff = timezone.now() - timedelta(days=CLOSED_DAYS)
    closed = {row[0] for found in matches for _score, row in found if row[2] == "Closed"}
    # A row made lately was closed lately too, with or without a history entry (made as Closed).
    lately = {row[0] for row in rows if row[0] in closed and row[5] >= cutoff}
    if closed - lately:
        lately |= _closed_lately(closed - lately)

    for i, found in enumerate(matches):
        for _score, (task_id, title, status, number, code, _created) in found:
            if status == "Closed" and task_id not in lately:
                continue
            display_id = f"{code}-{number}" if code and number is not None else f"#{task_id}"
            out[i].append(
                {"task_id": task_id, "display_id": display_id, "title": title, "status": status}
            )
            if len(out[i]) >= per_title:
                break
    return out
