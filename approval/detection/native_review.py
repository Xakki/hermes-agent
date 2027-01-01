"""Native restrictions still win when an unrelated finding was reported first."""

import os

from approval.detection import parser_budget as _parser_budget
from approval.detection.patterns import (
    SMART_MANUAL_ONLY_DESCRIPTIONS, _CONTENT_RULE_DESCRIPTIONS, _SCAN_INCOMPLETE_DESCRIPTION,
    _PARSER_LIMIT_DESCRIPTION, _MALFORMED_EXEC_DESCRIPTION, _iter_dangerous_descriptions,
    _command_detection_variants, _iter_shell_command_word_spans, _deobfuscate_shell_word_for_detection,
)

_NATIVE_REVIEW_EXCLUSIONS = SMART_MANUAL_ONLY_DESCRIPTIONS | _CONTENT_RULE_DESCRIPTIONS | frozenset({
    _SCAN_INCOMPLETE_DESCRIPTION, _PARSER_LIMIT_DESCRIPTION, _MALFORMED_EXEC_DESCRIPTION,
    "delete in root path", "recursive delete", "recursive delete (long flag)",
    "recursive delete (flags after operands)", "sudo with privilege flag (stdin/askpass/shell/list)",
    "sudo with combined-flag privilege escalation",
})


def native_command_review_candidate(command: str) -> tuple[str, ...] | None:
    """Evidence for the staged native review lane, never permission to execute or disclose."""
    try:
        with _parser_budget.parser_budget(command):
            keys = tuple(dict.fromkeys(_iter_dangerous_descriptions(command)))
            if keys and _NATIVE_REVIEW_EXCLUSIONS.isdisjoint(keys) and not _has_owner_only_shell_verb(command):
                return keys
    except (_parser_budget.ParserBudgetExceeded, RecursionError):
        return None
    return None


def _has_owner_only_shell_verb(command: str) -> bool:
    # Even plain sudo or nonrecursive deletion can be hidden behind another command's finding.
    capped: list[str] = []
    for variant in _command_detection_variants(command, capped=capped, floors=True):
        for _, _, word in _iter_shell_command_word_spans(variant):
            name = os.path.basename(_deobfuscate_shell_word_for_detection(word)).lower()
            if name in {'sudo', 'sudoedit', 'doas', 'rm', 'rmdir', 'unlink', 'shred'}:
                return True
    return bool(capped)