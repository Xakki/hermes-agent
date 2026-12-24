"""Read fresh policy for callers that cannot use last-known-good configuration."""

import logging

from hermes_cli.config import load_config_readonly
from hermes_cli.config_backend import ConfigBackendUnavailable

logger = logging.getLogger(__name__)


def read_native_deny_rules() -> list[str] | None:
    """Return normalized effective deny globs, or None when policy is indeterminate."""
    try:
        rules = load_config_readonly(strict=True).get("approvals", {}).get("deny", [])
        if not isinstance(rules, list) or any(type(rule) is not str for rule in rules):
            return None
    except ConfigBackendUnavailable:
        return None
    except Exception as exc:
        # Preserve the stack without disclosing configuration values from exception text.
        logger.exception("Native deny policy read failed (%s)", type(exc).__name__,
                         exc_info=(RuntimeError, RuntimeError("policy is indeterminate"), exc.__traceback__))
        return None
    return [rule.strip() for rule in rules if rule.strip()]
