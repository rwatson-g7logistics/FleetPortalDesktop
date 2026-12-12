"""
utils/admin_auth.py
-------------------
Standalone session state and SHA-256 PIN helper for Admin-gated actions
(Audit Revert and Cross-Machine Cloud Backup Inspector).
"""

import hashlib

_SESSION_ADMIN_UNLOCKED: bool = False


def hash_pin(raw_pin: str) -> str:
    """Returns the SHA-256 hex digest of a stripped PIN string."""
    return hashlib.sha256(raw_pin.strip().encode("utf-8")).hexdigest()


# Alias preserved for existing callers
_hash_pin = hash_pin


def is_admin_unlocked() -> bool:
    """Returns True if Admin Mode is currently unlocked for this desktop session."""
    return _SESSION_ADMIN_UNLOCKED


def set_admin_unlocked(state: bool) -> None:
    """Sets the session-scoped Admin Mode lock state."""
    global _SESSION_ADMIN_UNLOCKED
    _SESSION_ADMIN_UNLOCKED = bool(state)