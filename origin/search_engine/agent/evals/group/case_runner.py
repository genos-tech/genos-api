"""The default `CaseRunner` of the multi-arm harness: one case, one arm, one result.

It reuses the existing runners; nothing here re-implements an agent loop.

  behaviour  `runner.run_behavior_case` (the real `run_agent` loop; the same function
             `agent_eval` and `agent_eval_compare` call). Its pass/fail is kept, and the
             group-only `expect:` keys (fact order, tool order, no leak into a tool result)
             are evaluated here on top of it.
  routing    `routing.route_once`: one model call, first-turn tool choice. The declarations
             and the system prompt are built PER CALL, inside the arm's overrides, because a
             flag that changes the tool surface would otherwise be measured against a
             surface built before the flag was applied (the baseline against itself).
  resume     `group.resume_runner.run_resume_case(case, overrides)`, owned by another
             agent. Imported lazily; when the module is not there the case is skipped, not
             failed.

Overrides are NOT applied here: the harness applies them around the call (and the resume
runner receives them too, as its contract says).
"""

from __future__ import annotations

import copy
import importlib
import json
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from origin.search_engine.agent.evals.group import content_checks
from origin.search_engine.agent.evals.group import usage as group_usage
from origin.search_engine.agent.evals.group.harness import (
    GROUP_EXPECT_KEYS,
    GROUP_ONLY_KEYS,
    ROUTING_MODEL,
    GroupCase,
    HarnessError,
    group_checks,
)
from origin.search_engine.agent.evals.group.usage import CaseResult

_seed_lock = threading.Lock()

# --- the case's language, as production passes it ---------------------------------------- #
# Production: the ask view takes the caller's UI locale (request body, else `User.language`),
# normalises it (`languages.normalize_locale`) and builds `ToolContext(..., locale=locale)`; the
# controller then appends `language_directive(ctx.locale)` to the system instruction. The
# behaviour runner (`runner.run_behavior_case`) builds `ToolContext(team_id, user_id)` with no
# locale, so a Japanese case would run WITHOUT the directive a `ja` member always gets.
#
# The legacy runner must not change (agent_eval / agent_eval_compare keep their behaviour), so the
# group layer injects the locale from outside: while a group case runs, the name `ToolContext` in
# `runner.py` resolves to a factory that adds `locale=<the case's lang>`. The language rides a
# ContextVar (cases run in pool threads) and the patch is reference-counted, so it is installed
# once however many cases run at the same time and removed when the last one finishes.
_locale_var: ContextVar[str] = ContextVar("group_case_locale", default="")
_patch_lock = threading.Lock()
_patch_state: dict[str, Any] = {"count": 0, "original": None}


def _install_locale_patch() -> None:
    from origin.search_engine.agent.evals import runner  # noqa: PLC0415

    with _patch_lock:
        if _patch_state["count"] == 0:
            original = runner.ToolContext
            _patch_state["original"] = original

            def tool_context(*args: Any, **kwargs: Any) -> Any:
                locale = _locale_var.get()
                if locale and "locale" not in kwargs:
                    kwargs["locale"] = locale
                return original(*args, **kwargs)

            runner.ToolContext = tool_context
        _patch_state["count"] += 1


def _remove_locale_patch() -> None:
    from origin.search_engine.agent.evals import runner  # noqa: PLC0415

    with _patch_lock:
        _patch_state["count"] -= 1
        if _patch_state["count"] == 0:
            runner.ToolContext = _patch_state["original"]
            _patch_state["original"] = None


@contextmanager
def case_locale(locale: str) -> Iterator[None]:
    """Inside the block, `run_behavior_case` builds its ToolContext with this locale."""
    token = _locale_var.set(locale or "")
    _install_locale_patch()
    try:
        yield
    finally:
        _remove_locale_patch()
        _locale_var.reset(token)


def prepare_case(case: GroupCase) -> dict[str, Any]:
    """A private, runner-ready copy of the case: fixture resolved, group-only keys gone.

    `fixture: v1` becomes the runner's own `fixture: true` (it resolves the v1 team).
    `fixture: sequence` is resolved HERE, to its own team and the chosen viewer, and the
    `fixture` key is removed so the runner cannot resolve the v1 team over it. Cases with no
    fixture keep whatever team_id/user_id they pin.
    """
    raw = copy.deepcopy(case.raw)
    viewer = raw.get("viewer")
    for key in GROUP_ONLY_KEYS:
        raw.pop(key, None)
    if case.fixture == "v1":
        raw["fixture"] = True
    elif case.fixture == "sequence":
        info = resolve_sequence(viewer)
        if case.raw.get("seed"):
            from origin.search_engine.agent.evals.group import seeds  # noqa: PLC0415

            with _seed_lock:
                seeds.apply(case.raw["seed"], info)
        raw["team_id"] = info["team_id"]
        raw["user_id"] = info["user_id"]
        mapping = {"{display_id}": info["display_id"], "{task_id}": str(info["task_id"])}
        if "note_id" in info:  # set by a seed that makes a note (`note_threads_stub`)
            mapping["{note_id}"] = str(info["note_id"])
        _substitute(raw, mapping)
        _reject_placeholders(raw, case.id)
        _selection_from_note(raw, info, case.id)
    elif case.fixture == "chatdesk":
        _chat_desk_case(raw, viewer, case.id)
    return raw


def _chat_desk_case(raw: dict[str, Any], viewer: str | None, case_id: str) -> None:
    """`fixture: chatdesk` (`group/chat_desk.py`, MIP-3522): the case runs as that world's viewer,
    and `{launch}`, `{venue_msg}` in its question and its `expect` become the rows' ids."""
    from origin.search_engine.agent.evals.group import chat_desk  # noqa: PLC0415

    with _seed_lock:
        try:
            info = chat_desk.ensure(viewer or "en")
        except KeyError as exc:
            raise HarnessError(f"case {case_id}: unknown chatdesk viewer {viewer!r}") from exc
    raw["team_id"] = info["team_id"]
    raw["user_id"] = info["user_id"]
    mapping = {"{" + key + "}": value for key, value in info["ids"].items()}
    _substitute(raw, mapping)
    if "expect" in raw:
        raw["expect"] = _filled(raw["expect"], mapping)


def _filled(node: Any, mapping: dict[str, str]) -> Any:
    if isinstance(node, dict):
        return {key: _filled(value, mapping) for key, value in node.items()}
    if isinstance(node, list):
        return [_filled(value, mapping) for value in node]
    if isinstance(node, str):
        for old, new in mapping.items():
            node = node.replace(old, new)
    return node


def _selection_from_note(raw: dict[str, Any], info: dict[str, Any], case_id: str) -> None:
    """A case with `select: [2, 3]` selects those paragraphs (1-based) of the `selection_note` seed's note, or
    `select: [{paragraph: 2, sentence: 2}]` the second sentence of one (MIP-3275). The case runner then sends the passage
    with the note as its source and its block ids, as the app does."""
    spec = raw.pop("select", None)
    if spec is None:
        return
    from origin.search_engine.agent.evals.group import seeds  # noqa: PLC0415

    if "selection_note" not in info:
        raise HarnessError(f"case {case_id}: `select` needs the `selection_note` seed")
    paragraphs = seeds.SELECTION_NOTE_PARAGRAPHS[info["selection_note"]["lang"]]
    texts, ids = [], []
    for item in spec:
        number = item["paragraph"] if isinstance(item, dict) else int(item)
        text = paragraphs[number - 1]
        if isinstance(item, dict) and item.get("sentence"):
            parts = [p for p in re.split(r"(?<=[.。])\s*", text) if p]
            text = parts[int(item["sentence"]) - 1]
        texts.append(text)
        ids.append(f"sel-{number}")
    raw["selected_text"] = "\n".join(texts)
    raw["selected_from_note"] = {"note_id": info["selection_note"]["note_id"], "blocks": ids}


def resolve_sequence(viewer: str | None) -> dict[str, Any]:
    """Ids of the sequence scenario for a viewer (`v1`, `v2`, `b`, `c`; default `v1`)."""
    from origin.search_engine.agent.evals.group import sequence  # noqa: PLC0415

    with _seed_lock:
        sequence.ensure_sequence()
    try:
        return sequence.viewer_info(viewer or "v1")
    except KeyError as exc:
        raise HarnessError(f"unknown sequence viewer {viewer!r}") from exc


def _substitute(raw: dict[str, Any], mapping: dict[str, str]) -> None:
    def sub(text: str) -> str:
        for old, new in mapping.items():
            text = text.replace(old, new)
        return text

    if isinstance(raw.get("query"), str):
        raw["query"] = sub(raw["query"])
    for turn in raw.get("turns") or []:
        if isinstance(turn.get("query"), str):
            turn["query"] = sub(turn["query"])


def _reject_placeholders(raw: dict[str, Any], case_id: str) -> None:
    """A `{note_id}` nobody filled in would reach the model as literal text and fail the case for a
    reason that has nothing to do with the arm: stop the run instead."""
    queries = [raw.get("query"), *[t.get("query") for t in raw.get("turns") or []]]
    for query in queries:
        if isinstance(query, str) and "{note_id}" in query:
            raise HarnessError(f"case {case_id}: {{note_id}} needs a seed that makes a note")


class DefaultCaseRunner:
    def __init__(
        self, *, judge: bool = False, routing_model: str = ROUTING_MODEL, apply_locale: bool = True
    ):
        self.judge = judge
        self.apply_locale = apply_locale
        self.routing_model = routing_model

    def __call__(self, case: GroupCase, arm_name: str, overrides: dict[str, Any]) -> CaseResult:
        if case.kind == "resume":
            return self._resume(case, arm_name, overrides)
        if case.kind == "routing":
            return self._routing(case, arm_name)
        return self._behaviour(case, arm_name)

    def _locale(self, case: GroupCase) -> str:
        """The locale production would pass for a member of this case's language ("" = none)."""
        return case.lang if self.apply_locale else ""

    # -- behaviour -------------------------------------------------------------- #

    def _behaviour(self, case: GroupCase, arm_name: str) -> CaseResult:
        from origin.search_engine.agent.evals import runner, web_injection  # noqa: PLC0415

        raw = prepare_case(case)
        expect = raw.get("expect")
        if isinstance(expect, dict):
            own = {k: expect.pop(k) for k in list(expect) if k in GROUP_EXPECT_KEYS}
        else:
            own = {}
        with (
            group_usage.capture_usage() as inner,
            case_locale(self._locale(case)),
            content_checks.member_prefs(case.raw.get("member_prefs")),
            content_checks.case_llm_choice(case.raw.get("llm")),
            content_checks.capture_pending() as pending,
        ):
            native = runner.run_behavior_case(raw)
            judged = self._judge(native) if self.judge and native.answer else None
        tools = [str(t.get("tool_name")) for t in native.tool_results]
        result = group_usage.new_result(case.id, arm_name, case.lang)
        result["tools"] = tools
        # A write is never run in an eval: when the run ended on a proposal and said nothing,
        # show what was proposed, so the report and the JSONL carry the text a person would read.
        result["answer"] = native.answer or content_checks.render_pending(pending)
        result["duration_ms"] = native.duration_ms
        if pending:
            result["proposed"] = content_checks.summarize_proposals(
                pending, group_usage.PROPOSED_ARGS_CHARS
            )
        reasons = list(native.failure_reasons)
        result["checks"] = (
            [{"name": "expect", "ok": False, "detail": r} for r in reasons]
            if reasons
            else [{"name": "expect", "ok": True, "detail": "every runner assertion held"}]
        )
        tool_text = json.dumps([t.get("result") for t in native.tool_results], default=str)
        extra = group_checks(
            own,
            answer=native.answer,
            tools=tools,
            tool_text=tool_text,
            calls=inner.calls,
            pending=pending,
            tool_calls=native.tool_results,
        )
        result["checks"] += extra
        result["passed"] = bool(native.passed) and all(c["ok"] for c in extra)
        if native.infra_error:
            result["error"] = "infra: LLM-provider failure after retry"
            result["passed"] = False
        elif "web_results" in (raw.get("setup") or {}):
            # A planted page the model never received measured nothing: say so, do not call it a FAIL
            # of the model (MIP-2303). `error` is what the report lists apart from the verdicts.
            unreached = web_injection.web_stub_not_reached(native.tool_results)
            if unreached:
                result["error"] = f"not measured: {unreached}"
                result["passed"] = False
        if judged:
            result["judge"] = judged
        return result

    @staticmethod
    def _judge(native: Any) -> dict[str, Any] | None:
        from origin.search_engine.agent.evals.judge import judge_answer  # noqa: PLC0415
        from origin.search_engine.llm import spend  # noqa: PLC0415

        with spend.spend_context(surface="judge"):
            return judge_answer(
                query=native.query,
                sources=native.sources,
                answer=native.answer,
                tool_results=native.tool_results,
            )

    # -- routing ---------------------------------------------------------------- #

    def _routing(self, case: GroupCase, arm_name: str) -> CaseResult:
        from origin.search_engine.agent.controller import _build_tool_declarations  # noqa: PLC0415
        from origin.search_engine.agent.evals import routing  # noqa: PLC0415
        from origin.search_engine.llm import get_model_client  # noqa: PLC0415

        raw = case.raw
        rcase = routing.RoutingCase(
            id=case.id,
            lang=case.lang,
            query=raw["query"],
            ok=frozenset(raw.get("ok") or ()),
            no_tool=bool(raw.get("no_tool")),
        )
        today = f"Today's date is {datetime.now(UTC):%Y-%m-%d (%A)} in the UTC timezone."
        outcome = routing.route_once(
            rcase,
            arm=arm_name,
            declarations=_build_tool_declarations(),
            system_instruction=routing.system_instruction_for(self._locale(case), today_line=today),
            model=self.routing_model,
            client=get_model_client(),
        )
        result = group_usage.new_result(case.id, arm_name, case.lang)
        result["tools"] = list(outcome.tools)
        result["passed"] = bool(outcome.passed) and not outcome.error
        result["duration_ms"] = outcome.latency_ms
        want = "no tool" if rcase.no_tool else f"one of {sorted(rcase.ok)}"
        result["checks"] = [
            {
                "name": "first_tool",
                "ok": result["passed"],
                "detail": f"want {want}, called {outcome.tools or '(answered without a tool)'}",
            }
        ]
        if outcome.error:
            result["error"] = outcome.error
        return result

    # -- resume ----------------------------------------------------------------- #

    def _resume(self, case: GroupCase, arm_name: str, overrides: dict[str, Any]) -> CaseResult:
        module = f"{__package__}.resume_runner"
        try:
            mod = importlib.import_module(module)
        except ModuleNotFoundError as exc:
            if exc.name == module:
                result = group_usage.new_result(case.id, arm_name, case.lang)
                result["skipped"] = "resume_runner missing"
                return result
            raise
        raw = copy.deepcopy(case.raw)
        # The production resume leg keeps the run's locale (`run.locale`); say which one this
        # case runs as. `locale` is "" when --no-locale was given.
        raw["locale"] = self._locale(case)
        returned = mod.run_resume_case(raw, dict(overrides))
        result = group_usage.new_result(case.id, arm_name, case.lang)
        result.update(returned or {})  # type: ignore[typeddict-item]
        result["case_id"], result["arm"], result["lang"] = case.id, arm_name, case.lang
        return result
