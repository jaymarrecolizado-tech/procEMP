"""Runtime model/embedder names for ProcEMP.

Qwen3.5 dense models are the plan (9B desktop / 4B laptop / 2B CPU). Exact
Ollama/LM Studio tags are overridable. There is no fine-tuning plan; RAG first.
Names are configured at runtime — never downloaded by this module.
"""

from __future__ import annotations

import os
import re

from core import CoreError

TIERS = {
    "desktop": "qwen3.5:9b",
    "laptop": "qwen3.5:4b",
    "cpu": "qwen3.5:2b",
}
DEFAULT_TIER = "desktop"
DEFAULT_EMBEDDING_MODEL = "qwen3-embedding:0.6b"
TIER_ENV = "PROCEMP_MODEL_TIER"
EXTRACTION_ENV = "PROCEMP_EXTRACTION_MODEL"
EMBEDDING_ENV = "PROCEMP_EMBEDDING_MODEL"
LABEL_ENV = "PROCEMP_MODEL_VERSION_LABEL"

# legacy_names: previous hard-coded Qwen2.5-3B / nomic-embed-text ids. Kept
# only so operators can recognise old docs; not used as defaults.
_NAME_RE = re.compile(r"^[!-~]+$")


def _env(name):
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return None
    return str(raw).strip()


def _validate_name(value, *, what="model name"):
    if not value or not str(value).strip():
        raise CoreError(f"{what} is empty")
    value = str(value).strip()
    if not _NAME_RE.match(value) or any(ch.isspace() for ch in value):
        raise CoreError(f"{what} must be non-empty printable ASCII without spaces")
    return value


def get_tier():
    raw = _env(TIER_ENV)
    if raw is None:
        return DEFAULT_TIER
    if raw not in TIERS:
        raise CoreError(
            f"{TIER_ENV}={raw!r} is not a valid tier; "
            f"valid: {', '.join(sorted(TIERS))}"
        )
    return raw


def get_extraction_model(explicit=None):
    if explicit is not None and str(explicit).strip():
        return _validate_name(explicit, what="extraction model")
    env = _env(EXTRACTION_ENV)
    if env:
        return _validate_name(env, what="extraction model")
    return TIERS[get_tier()]


def get_embedding_model(explicit=None):
    if explicit is not None and str(explicit).strip():
        return _validate_name(explicit, what="embedding model")
    env = _env(EMBEDDING_ENV)
    if env:
        return _validate_name(env, what="embedding model")
    return DEFAULT_EMBEDDING_MODEL


def get_model_version_label(explicit=None):
    if explicit is not None and str(explicit).strip():
        return _validate_name(explicit, what="model version label")
    env = _env(LABEL_ENV)
    if env:
        return _validate_name(env, what="model version label")
    slug = get_extraction_model().replace(":", "-").replace(".", "-")
    return f"{slug}-procurement-v1"


def describe_config():
    return {
        "tier": get_tier(),
        "extraction_model": get_extraction_model(),
        "embedding_model": get_embedding_model(),
        "model_version_label": get_model_version_label(),
        "fine_tune": False,
        "note": "base model configured at runtime; no fine-tuning plan",
    }
