"""Privacy helpers: HMAC-SHA256 tokenization and deterministic date shifting."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from datetime import date, timedelta
from pathlib import Path

DEFAULT_KEY_FILE = Path.home() / ".config" / "mini_clinical_platform" / "hmac.key"
MAX_SHIFT_DAYS = 180


def load_or_create_key(key_file: Path | None = None, out_dir: Path | None = None) -> tuple[bytes, Path]:
    """Load an existing HMAC key or generate a new one outside the output folder."""
    env_path = os.environ.get("CLINICAL_HMAC_KEY_FILE")
    resolved = Path(key_file) if key_file else (Path(env_path) if env_path else DEFAULT_KEY_FILE)
    resolved = resolved.expanduser().resolve()

    if out_dir is not None:
        out_resolved = out_dir.expanduser().resolve()
        try:
            resolved.relative_to(out_resolved)
            raise ValueError(
                f"HMAC key file ({resolved}) must be stored outside the output folder ({out_resolved})."
            )
        except ValueError as exc:
            if "must be stored outside" in str(exc):
                raise

    if resolved.exists():
        raw_hex = resolved.read_text(encoding="utf-8").strip()
        return bytes.fromhex(raw_hex), resolved

    resolved.parent.mkdir(parents=True, exist_ok=True)
    key_bytes = secrets.token_bytes(32)
    resolved.write_text(key_bytes.hex() + "\n", encoding="utf-8")
    os.chmod(resolved, 0o600)
    return key_bytes, resolved


def make_token(key: bytes, namespace: str, value: str | None) -> str | None:
    """Return a stable keyed HMAC token for non-blank values; preserve blanks as None."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    digest = hmac.new(key, f"{namespace}:{cleaned}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{namespace}_{digest[:16]}"


def patient_date_shift_days(key: bytes, raw_patient_id: str, enabled: bool = True) -> int:
    """Return a stable non-zero integer day offset in [-MAX_SHIFT_DAYS, MAX_SHIFT_DAYS]."""
    if not enabled:
        return 0
    digest = hmac.new(key, f"shift:{raw_patient_id.strip()}".encode("utf-8"), hashlib.sha256).digest()
    raw_int = int.from_bytes(digest[:4], "big")
    # Map into [-MAX_SHIFT_DAYS, -1] U [1, MAX_SHIFT_DAYS] so every patient shifts.
    span = MAX_SHIFT_DAYS * 2
    val = (raw_int % span) - MAX_SHIFT_DAYS
    return val if val < 0 else val + 1


def shift_date_iso(date_str: str | None, shift_days: int) -> str | None:
    """Shift a validated YYYY-MM-DD string by shift_days."""
    if not date_str:
        return None
    if shift_days == 0:
        return date_str
    return (date.fromisoformat(date_str) + timedelta(days=shift_days)).isoformat()
