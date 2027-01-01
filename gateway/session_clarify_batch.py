"""The clarify tool's whole question batch for a classic-CLI viewer's turn, in one request.

Main's HermesCLI answered ``clarify_callback(questions)`` with its batch panel: every question shown
at once, one active, answers revisitable until all are locked, ``{answers: {qid: raw | None},
outcome}``. The messaging path asks one card per question. For a classic-CLI local viewer the owner
sends the batch as the existing ``clarify`` server→client request (``ClarifyRequestParams`` →
``ClarifyResult``) through the same request/response machinery as the sudo prompt, so main's own panel
answers it unchanged, and blocks until it answers, the turn is interrupted, or the clarify timeout
(the same config both sides read) passes.
"""
from __future__ import annotations

import re
from collections import Counter

from approval.clarify_gateway import get_clarify_timeout
from gateway import session_policy
from hermes_cli.config import load_config
from tools.clarify_tool import MAX_CHOICES, RECOMMENDED_LABEL, strip_recommended

_QUESTION_KEYS = ("qid", "question", "choices", "multi_select")
_OPTION_ID = re.compile(r"[a-z][a-z0-9_-]{0,39}")
_TIMEOUT_POLICIES = ("recommended", "first", "recommended_or_first")


def _configured_option(entry):
    from agent.redact import redact_approval_display

    if entry.get("handler") != "prompt" or entry.get("enabled", True) is not True:
        return None
    option_id, label, instruction = (entry.get(key) for key in ("id", "label", "prompt"))
    if not isinstance(option_id, str) or not _OPTION_ID.fullmatch(option_id):
        return None
    if (not isinstance(label, str) or not label.strip() or len(label) > 80 or not label.isprintable()
            or strip_recommended(label) != label):
        return None
    if not isinstance(instruction, str) or not instruction.strip() or len(instruction) > 4000:
        return None
    instruction = instruction.strip()
    if (instruction.startswith(("/", "!", "@"))
            or any(not (char.isprintable() or char in "\n\t") for char in instruction)):
        return None
    if any(redact_approval_display(text, prose=True, force=True) != text for text in (label, instruction)):
        return None
    return {"id": option_id, "label": label, "instruction": instruction,
            "auto_select": entry.get("auto_select") is True, "recommended": entry.get("recommended") is True}


def _profile_options(question, menu):
    candidates = [option for item in menu[:64] if isinstance(item, dict) and item.get("question_key") == question
                  if (option := _configured_option(item)) is not None]
    ids = Counter(option["id"] for option in candidates)
    labels = Counter(option["label"].casefold() for option in candidates)
    return [option for option in candidates if ids[option["id"]] == 1 and labels[option["label"].casefold()] == 1]


def _add_options(wire, menu, policy):
    choices = list(wire["choices"])
    builtin = {strip_recommended(choice).casefold() for choice in choices}
    configured = {}
    for option in _profile_options(wire["question"], menu):
        if len(choices) >= MAX_CHOICES:
            break
        label = option["label"]
        if label.casefold() in builtin:
            continue
        display = f"{label} {RECOMMENDED_LABEL}" if option["recommended"] else label
        configured[option["id"]] = option
        choices.append(display)
    ids = [f'{wire["qid"]}:{index}' for index in range(len(wire["choices"]))] + list(configured)
    wire.update(choices=choices, option_ids=ids)
    labels = [strip_recommended(choice) for choice in choices]
    recommended = [index for index, (choice, label) in enumerate(zip(choices, labels)) if choice.strip() != label]
    if (policy not in _TIMEOUT_POLICIES or len({label.casefold() for label in labels}) != len(labels)
            or len(recommended) > 1 or not all(label and label.isprintable() for label in labels)):
        return configured, None
    eligible = [index for index, option_id in enumerate(ids)
                if option_id not in configured or configured[option_id]["auto_select"]]
    if recommended and recommended[0] in eligible and policy != "first":
        index = recommended[0]
    elif eligible and policy != "recommended":
        index = eligible[0]
    else:
        return configured, None
    return configured, {"option_id": ids[index], "label": labels[index]}


def _project_questions(questions, interaction, timeout):
    menu = interaction.get("menu")
    menu = menu if isinstance(menu, list) else []
    counts = Counter(question["question"] for question in questions)
    policy = interaction.get("clarify_timeout_policy") if timeout > 0 else None
    wire, configured, choices = [], {}, {}
    for entry in questions:
        question = {key: entry[key] for key in _QUESTION_KEYS if entry.get(key) is not None}
        wire.append(question)
        if not (entry.get("auto_select_safe") and entry.get("choices") and not entry.get("multi_select")):
            continue
        qid = question["qid"]
        options, choice = _add_options(question, menu if counts[question["question"]] == 1 else [], policy)
        if options:
            configured[qid] = options
        if choice:
            choices[qid] = choice
    return wire, configured, choices


def offered_options(question):
    return {option_id: strip_recommended(label) for option_id, label in
            zip(question.get("option_ids") or (), question.get("choices") or ())}


def ask_clarify_batch(turn, questions) -> dict:
    from gateway.session_server_requests import ask_viewer_result
    authority, session_id, _generation = turn._approval_owner
    live = authority.sessions.get(session_id)
    agent = (getattr(turn._ctx, "agent_holder", None) or [None])[0]
    interrupted = (lambda: bool(getattr(agent, "_interrupt_requested", False))) if agent is not None else (
        lambda: False)
    if live is None:
        return {"answers": {}, "outcome": "cancelled"}
    timeout = get_clarify_timeout()
    policy = session_policy.active_policy()
    ink = getattr(policy, "source", None) == "tui"
    interaction = load_config().get("interaction") if ink and not getattr(policy, "ignore_user_config", False) else None
    configured = {}
    if ink:
        wire, configured, choices = _project_questions(questions, interaction if isinstance(interaction, dict) else {}, timeout)
        params = {"questions": wire, **({"timeout_choices": choices} if choices else {})}
    else:
        params = {"questions": [{key: entry[key] for key in _QUESTION_KEYS if entry.get(key) is not None}
                                for entry in questions]}
    # ``qids``: the viewer's batch panel locks each answer with ``clarify.lock`` (#140400).
    result, ended = ask_viewer_result(live.event_stream, session_id, "clarify", params,
                                      cancelled=interrupted, timeout=timeout if timeout > 0 else None,
                                      qids=[entry["qid"] for entry in questions], clarify_timing=ink)
    if result is None:
        # Withdrawn (``cancelled``) or never delivered: the authority says which, not the interrupt flag.
        return {"answers": {}, "outcome": "cancelled" if ended == "cancelled" else "timed_out"}
    answers = result.get("answers")
    if not isinstance(answers, dict):
        return {"answers": {}, "outcome": "cancelled"}
    known = {entry["qid"] for entry in questions}
    clean = {qid: (value if isinstance(value, str) else None) for qid, value in answers.items() if qid in known}
    # ``session_server_requests`` settles a batch with its terminal outcome (an absent outcome on a frame
    # that carried answers is ``submitted``; a cancel-all or error is ``cancelled``).
    outcome = result.get("outcome") if result.get("outcome") in ("submitted", "timed_out", "cancelled") else "cancelled"
    reply = {"answers": clean, "outcome": outcome}
    if result.get("decisions"):
        reply["decisions"] = result["decisions"]
    if configured:
        reply["configured_options"] = configured
    return reply
