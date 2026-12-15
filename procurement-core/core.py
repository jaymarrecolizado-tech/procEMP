"""Procurement core: rules registry, append-only ledger, numbering, custody/human gates.

Zero external dependencies (stdlib only). SQLite dialect; see schema.sql.
This is build steps 1-3 of 01-revised-workflow-RA12009.md / 03-tech-spec-rules-evidence-gate.md.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
import os
import re
import sqlite3
import stat
import tempfile
import threading
import uuid
from datetime import date, datetime, timedelta, timezone

_DT = datetime
_D = date

TZ = timezone(timedelta(hours=8))
GENESIS_HASH = "0" * 64
LEGAL_OFFICER_ROLE = "LEGAL_OFFICER"
TRANSITION_POLICY_CONFIRMED = "TRANSITION_POLICY_CONFIRMED"
CONFIRM_VIA = "confirm_transition_policy"


def _deny_role_verifier(legal_officer_id, actor_role):
    return False


_ROLE_VERIFIER = _deny_role_verifier


def set_role_verifier(fn):
    """Install a confirmation role verifier. None restores fail-closed deny."""
    global _ROLE_VERIFIER
    previous = _ROLE_VERIFIER
    _ROLE_VERIFIER = fn if fn is not None else _deny_role_verifier
    return previous


ABSTAIN_THRESHOLD = 0.75
MAX_REQUEST_BYTES = 2 * 1024 * 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
ADAPTER_TOKEN_ENV = "PROCEMP_ADAPTER_TOKEN"
UPSTREAM_TOKEN_ENV = "PROCEMP_UPSTREAM_TOKEN"

# Tables copied by migrate(), excluding singleton transition_policy (copied
# separately) and sqlite internals.
MIGRATE_TABLES = (
    "ruleset", "rule", "corpus_snapshot", "corpus_chunk",
    "corpus_chunk_membership", "form_registry",
    "proc_tx", "stage_gate", "signoff", "number_sequence", "issued_number",
    "document", "verdict", "draft", "sealed_folder",
    "contract_terms", "milestone", "variation_order",
    "correction", "citation_feedback", "benchmark_case",
    "training_batch", "model_version", "eval_run",
    "review_item", "review_action", "ledger_event",
)

_GENERAL_PE_TYPES = {"nga", "gocc", "gfi", "suc"}
_LGU_PE_TYPES = {"province", "city", "municipality"}
_INCOME_CLASS_ALIASES = {
    "1": "1st", "1st": "1st", "first": "1st",
    "2": "2nd", "2nd": "2nd", "second": "2nd",
    "3": "3rd", "3rd": "3rd", "third": "3rd",
    "4": "4th", "4th": "4th", "fourth": "4th",
    "5": "5th", "5th": "5th", "fifth": "5th",
    "6": "6th", "6th": "6th", "sixth": "6th",
}

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA_PATH = os.path.join(HERE, "schema.sql")
SEED_PATH = os.path.join(HERE, "seed_rules.json")
SEED_FORMS_PATH = os.path.join(HERE, "seed_forms.json")
SEED_CORPUS_PATH = os.path.join(HERE, "seed_corpus.json")

STAGES = [
    "DRAFT", "PLANNING", "BIDDING_DOCS", "ADVERTISEMENT", "RECEIVING",
    "OPENING_SCHEDULED", "CONTENT_INGESTION", "EVALUATION", "AWARD",
    "CONTRACT", "IMPLEMENTATION", "COMPLETION", "ARCHIVED",
]

DEFAULT_GATES = [
    ("OPENING_SCHEDULED", "CONTENT_INGESTION", "BAC_CHAIR", 1),
    ("CONTENT_INGESTION", "EVALUATION", "BAC_CHAIR", 1),
    ("EVALUATION", "AWARD", "BAC_CHAIR", 1),
    ("EVALUATION", "AWARD", "HOPE", 1),
    ("AWARD", "CONTRACT", "HOPE", 1),
    ("IMPLEMENTATION", "COMPLETION", "INSPECTION_COMMITTEE", 1),
    ("COMPLETION", "ARCHIVED", "BAC_SECRETARIAT", 1),
]


class CoreError(Exception):
    pass


class RuleResolutionError(CoreError):
    pass


class UnverifiedRuleError(CoreError):
    pass


class MigrationChainError(CoreError):
    """Raised when migrate() finds a broken ledger chain."""


class MigrationMismatch(CoreError):
    """Raised when source and target row counts or checksums differ after a copy."""

    def __init__(self, mismatches):
        self.mismatches = mismatches
        parts = []
        count_mismatch = False
        checksum_mismatch = False
        for item in mismatches:
            if isinstance(item, dict):
                src, tgt = item["source"], item["target"]
                ck_ok = item.get("checksum_match", True)
                if src != tgt:
                    count_mismatch = True
                if ck_ok is False:
                    checksum_mismatch = True
                extra = "" if ck_ok else " checksum mismatch"
                parts.append(f"{item['table']}: source={src} target={tgt}{extra}")
            else:
                parts.append(str(item))
                count_mismatch = True
        if checksum_mismatch and not count_mismatch:
            prefix = "checksum mismatch: "
        elif count_mismatch and checksum_mismatch:
            prefix = "row-count and checksum mismatch: "
        else:
            prefix = "row-count mismatch: "
        super().__init__(prefix + "; ".join(parts))


class PolicyBlocked(CoreError):
    pass


class GateBlocked(CoreError):
    pass


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_limited(readable, max_bytes, *, label="body"):
    """Read at most max_bytes from a file-like object. Fail closed if larger."""
    data = readable.read(max_bytes + 1)
    if data is None:
        return b""
    if len(data) > max_bytes:
        raise CoreError(f"{label} exceeds {max_bytes} bytes")
    return data


_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PUBLICATION_KINDS = {"ITB", "RFQ", "REI"}
_TRANSITION_HASH_SKIP = {"shipped_hash"}


_MIN_SECRET_LEN = 32


def validate_secret_token(raw, env_name) -> str:
    """Validate an adapter/upstream token. Never include the value in errors."""
    if raw is None:
        raise CoreError(
            f"{env_name} is required; set a non-empty ASCII token "
            f"of at least {_MIN_SECRET_LEN} characters"
        )
    if not isinstance(raw, str) or not raw.strip() or raw != raw.strip():
        raise CoreError(
            f"{env_name} is empty or has surrounding whitespace"
        )
    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise CoreError(
            f"{env_name} must not contain whitespace or control characters"
        )
    try:
        raw.encode("ascii")
    except UnicodeEncodeError:
        raise CoreError(f"{env_name} must be ASCII") from None
    lower = raw.lower()
    if (raw.startswith("CHANGE_ME") or lower.startswith("change_me")
            or "placeholder" in lower or "changeme" in lower):
        raise CoreError(
            f"{env_name} looks like a placeholder; set a real secret"
        )
    if len(raw) < _MIN_SECRET_LEN:
        raise CoreError(
            f"{env_name} must be at least {_MIN_SECRET_LEN} characters"
        )
    return raw


def require_adapter_token() -> str:
    """Return PROCEMP_ADAPTER_TOKEN or raise. Never include the value in errors."""
    return validate_secret_token(os.environ.get(ADAPTER_TOKEN_ENV), ADAPTER_TOKEN_ENV)


def adapter_auth_headers(headers=None):
    """Attach Authorization: Bearer from PROCEMP_ADAPTER_TOKEN (client → adapter)."""
    out = dict(headers or {})
    token = os.environ.get(ADAPTER_TOKEN_ENV) or None
    if token:
        out["Authorization"] = "Bearer " + token
    return out


def upstream_auth_headers(headers=None):
    """Attach Authorization: Bearer from PROCEMP_UPSTREAM_TOKEN (adapter → model).

    Never forwards PROCEMP_ADAPTER_TOKEN. If UPSTREAM_TOKEN is unset, no
    Authorization header is sent to the upstream model server.
    """
    out = dict(headers or {})
    token = os.environ.get(UPSTREAM_TOKEN_ENV) or None
    if token:
        token = validate_secret_token(token, UPSTREAM_TOKEN_ENV)
        out["Authorization"] = "Bearer " + token
    return out


def uid() -> str:
    return str(uuid.uuid4())


def now() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def today_manila():
    return datetime.now(TZ).date()


def as_of_date(value):
    """Strict calendar date in Asia/Manila for legal as-of / posting dates."""
    if isinstance(value, _DT):
        if value.tzinfo is not None:
            return value.astimezone(TZ).date()
        return value.date()
    if isinstance(value, _D):
        return value
    if isinstance(value, str) and _ISO_DATE.match(value):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise CoreError(
                f"date must be a real calendar date in YYYY-MM-DD form, got {value!r}"
            ) from exc
    raise CoreError(
        f"date must be YYYY-MM-DD (or a date/datetime), got {value!r}"
    )


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _ensure_form_flag_columns(conn) -> bool:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(form_registry)").fetchall()}
    if not cols:
        return False
    added = False
    if "not_yet_issued" not in cols:
        conn.execute(
            "ALTER TABLE form_registry ADD COLUMN not_yet_issued INTEGER NOT NULL DEFAULT 0"
        )
        added = True
    if "legacy_template" not in cols:
        conn.execute(
            "ALTER TABLE form_registry ADD COLUMN legacy_template INTEGER NOT NULL DEFAULT 0"
        )
        added = True
    return added


def init_db(path: str = ":memory:", seed: bool = True) -> sqlite3.Connection:
    conn = _connect(path)
    with open(SCHEMA_PATH, "r", encoding="utf-8") as fh:
        conn.executescript(fh.read())
    added_flags = _ensure_form_flag_columns(conn)
    if seed:
        load_seed(conn)
        load_forms(conn)
        load_corpus(conn)
    if added_flags:
        _apply_form_registry_seed_overlay(conn)
    return conn


def _transition_payload(note):
    if isinstance(note, dict):
        return dict(note)
    try:
        parsed = json.loads(note)
        if isinstance(parsed, dict):
            return parsed
    except (TypeError, ValueError, json.JSONDecodeError):
        pass
    return {"legacy_note": note}


def _transition_rule_hash(payload) -> str:
    body = {k: payload[k] for k in payload if k not in _TRANSITION_HASH_SKIP}
    return sha256_text(canonical(body))


def _seed_transition_rule_hash() -> str:
    with open(SEED_PATH, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    return _transition_rule_hash(_transition_payload(data["transition_policy"]["note"]))


def _ledger_has_legal_confirmation(conn, rule_hash) -> bool:
    rows = conn.execute(
        "SELECT actor_role, payload FROM ledger_event "
        "WHERE event_type='TRANSITION_POLICY_CONFIRMED'"
    ).fetchall()
    for row in rows:
        if row["actor_role"] != LEGAL_OFFICER_ROLE:
            continue
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("via") != CONFIRM_VIA:
            continue
        if payload.get("rule_hash") == rule_hash:
            return True
    return False


def _transition_policy_confirmed(status, payload, conn=None) -> bool:
    """True only when status is CONFIRMED, the rule hash matches the shipped
    seed, and (when conn is given) a LEGAL_OFFICER confirmation event exists."""
    if status != "CONFIRMED" or not payload:
        return False
    computed = _transition_rule_hash(payload)
    stored = payload.get("shipped_hash")
    if not stored or stored != computed:
        return False
    try:
        shipped = _seed_transition_rule_hash()
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        return False
    if stored != shipped:
        return False
    if conn is not None and not _ledger_has_legal_confirmation(conn, stored):
        return False
    return True


def _write_transition_policy(conn, status, payload):
    payload = dict(payload)
    payload["shipped_hash"] = _transition_rule_hash(payload)
    conn.execute(
        "INSERT OR REPLACE INTO transition_policy (id, status, note) VALUES (1, ?, ?)",
        (status, canonical(payload)),
    )
    return payload["shipped_hash"]


def _refresh_transition_policy(conn, data) -> None:
    pol = data["transition_policy"]
    payload = _transition_payload(pol["note"])
    shipped_hash = _transition_rule_hash(payload)
    existing = conn.execute(
        "SELECT status, note FROM transition_policy WHERE id = 1"
    ).fetchone()
    keep_confirmed = False
    if existing and existing["status"] == "CONFIRMED":
        stored = _transition_payload(existing["note"])
        if stored.get("shipped_hash") == shipped_hash:
            keep_confirmed = True
        else:
            append_event(conn, "SYSTEM", "TRANSITION_POLICY_RESET", "seed", "SYSTEM", {
                "reason": "shipped transition rule JSON changed; confirmation cleared",
                "previous_status": existing["status"],
            })
    if not keep_confirmed:
        _write_transition_policy(conn, pol["status"], payload)


def _supersede_unseeded(conn, data, *, write_event=True) -> list:
    seed_rs = {rs["id"] for rs in data.get("rulesets") or []}
    seed_snaps = {s["id"] for s in data.get("corpus_snapshots") or []}
    seed_rs_regimes = {rs["regime"] for rs in data.get("rulesets") or []}
    seed_snap_regimes = {s["regime"] for s in data.get("corpus_snapshots") or []}
    superseded = []
    for row in conn.execute(
        "SELECT id, regime, effective_from, effective_to FROM ruleset"
    ).fetchall():
        if row["id"] in seed_rs:
            continue
        if row["regime"] not in seed_rs_regimes:
            continue
        if row["effective_to"] == row["effective_from"]:
            continue
        conn.execute(
            "UPDATE ruleset SET effective_to = effective_from WHERE id=?",
            (row["id"],),
        )
        superseded.append(row["id"])
    for row in conn.execute(
        "SELECT id, regime, is_active FROM corpus_snapshot"
    ).fetchall():
        if row["id"] in seed_snaps:
            continue
        if row["regime"] not in seed_snap_regimes:
            continue
        if int(row["is_active"] or 0) == 0:
            continue
        conn.execute(
            "UPDATE corpus_snapshot SET is_active=0 WHERE id=?",
            (row["id"],),
        )
        superseded.append(row["id"])
    if write_event and superseded:
        append_event(conn, "SYSTEM", "RULESET_SUPERSEDED", "SYSTEM", "SYSTEM", {
            "ids": superseded,
        })
    return superseded


def load_seed(conn: sqlite3.Connection, path: str = SEED_PATH) -> None:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    ts = now()
    _refresh_transition_policy(conn, data)
    for snap in data["corpus_snapshots"]:
        conn.execute(
            "INSERT OR REPLACE INTO corpus_snapshot "
            "(id, version, regime, created_at, checksum, approved_by, is_active) "
            "VALUES (?,?,?,?,?,?,?)",
            (snap["id"], snap["version"], snap["regime"], ts, snap["checksum"],
             snap["approved_by"], snap["is_active"]),
        )
    for rs in data["rulesets"]:
        conn.execute(
            "INSERT OR REPLACE INTO ruleset "
            "(id, regime, version, effective_from, effective_to, issuance_ref, "
            " checksum, approved_by, approved_at, note) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (rs["id"], rs["regime"], rs["version"], rs["effective_from"],
             rs["effective_to"], rs["issuance_ref"], rs["checksum"],
             rs["approved_by"], ts, rs.get("note")),
        )
    for rule in data["rules"]:
        exists = conn.execute(
            "SELECT 1 FROM rule WHERE ruleset_id=? AND key=?",
            (rule["ruleset_id"], rule["key"]),
        ).fetchone()
        if exists:
            continue
        conn.execute(
            "INSERT INTO rule "
            "(id, ruleset_id, key, value_json, section_ref, mode, verified, note) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (uid(), rule["ruleset_id"], rule["key"], canonical(rule["value"]),
             rule["section_ref"], rule.get("mode", "*"), int(rule.get("verified", False)),
             rule.get("note")),
        )
    _supersede_unseeded(conn, data, write_event=True)


def load_forms(conn: sqlite3.Connection, path: str = SEED_FORMS_PATH) -> None:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    for form in data["forms"]:
        conn.execute(
            "INSERT OR REPLACE INTO form_registry "
            "(code, name, classification, category, applies_to, required_fields, "
            " official_file_hash, official_file_version, body_available, verified, source, note, "
            " not_yet_issued, legacy_template) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (form["code"], form["name"], form["classification"], form["category"],
             canonical(form["applies_to"]), canonical(form["required_fields"]),
             form.get("official_file_hash"), form.get("official_file_version"),
             int(form.get("body_available", False)), int(form.get("verified", False)),
             data["source"], form.get("note"),
             int(bool(form.get("not_yet_issued", False))),
             int(bool(form.get("legacy_template", False)))),
        )


def _ensure_corpus_membership_table(conn) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS corpus_chunk_membership ("
        " chunk_id TEXT NOT NULL REFERENCES corpus_chunk(chunk_id),"
        " corpus_snapshot_id TEXT NOT NULL REFERENCES corpus_snapshot(id),"
        " PRIMARY KEY (chunk_id, corpus_snapshot_id))"
    )


def _citation_key(row) -> tuple:
    return (row["law"], row["issuance_no"], row["section"], row["regime"])


def _unchanged_seed_chunk(existing, chunk) -> bool:
    return existing["text"] == chunk["text"] and _citation_key(existing) == _citation_key(chunk)


def _attach_chunk_to_snapshot(conn, chunk_id, snap_id) -> bool:
    exists = conn.execute(
        "SELECT 1 FROM corpus_chunk_membership "
        "WHERE chunk_id=? AND corpus_snapshot_id=?",
        (chunk_id, snap_id),
    ).fetchone()
    if exists:
        return False
    conn.execute(
        "INSERT OR IGNORE INTO corpus_chunk_membership "
        "(chunk_id, corpus_snapshot_id) VALUES (?,?)",
        (chunk_id, snap_id),
    )
    return True


def _backfill_home_memberships(conn) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO corpus_chunk_membership "
        "(chunk_id, corpus_snapshot_id) "
        "SELECT chunk_id, corpus_snapshot_id FROM corpus_chunk"
    )


def _insert_corpus_chunk_row(conn, chunk, snap_id) -> None:
    conn.execute(
        "INSERT INTO corpus_chunk "
        "(chunk_id, corpus_snapshot_id, law, issuance_no, section, regime, "
        " effective_from, effective_to, supersedes, source_url, text, "
        " passage_hash, verified) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (chunk["chunk_id"], snap_id, chunk["law"], chunk["issuance_no"],
         chunk["section"], chunk["regime"], chunk["effective_from"],
         chunk["effective_to"], chunk["supersedes"], chunk["source_url"],
         chunk["text"], sha256_text(chunk["text"]),
         int(chunk.get("verified", False))),
    )


def _refresh_corpus_membership(conn, corpus_data, *, write_event=True,
                               event_for=None) -> list:
    """Attach unchanged seed chunks to the shipped snapshot without moving rows.

    Existing human-verified text and flags are never overwritten. A chunk whose
    text and citation match the seed is listed under both its original snapshot
    and the new active snapshot. A ledger event is written only for chunks that
    already existed (event_for) so a fresh seed does not inject a SYSTEM event.
    """
    _ensure_corpus_membership_table(conn)
    _backfill_home_memberships(conn)
    active_id = corpus_data.get("corpus_snapshot_id")
    if not active_id:
        return []
    linked = []
    drifts = []
    for chunk in corpus_data.get("chunks") or []:
        cid = chunk["chunk_id"]
        existing = conn.execute(
            "SELECT text, law, issuance_no, section, regime, verified, "
            "corpus_snapshot_id, effective_from FROM corpus_chunk WHERE chunk_id=?",
            (cid,),
        ).fetchone()
        if existing is None:
            continue
        home = chunk.get("corpus_snapshot_id", active_id)
        _attach_chunk_to_snapshot(conn, cid, existing["corpus_snapshot_id"])
        if not _unchanged_seed_chunk(existing, chunk):
            continue
        for snap in (home, active_id):
            if _attach_chunk_to_snapshot(conn, cid, snap):
                linked.append(cid)
        seed_from = chunk.get("effective_from")
        stored_from = existing["effective_from"]
        if seed_from and stored_from != seed_from:
            drifts.append({
                "chunk_id": cid,
                "stored_effective_from": stored_from,
                "seed_effective_from": seed_from,
            })
    linked = sorted(set(linked))
    notable = linked if event_for is None else [c for c in linked if c in event_for]
    if write_event and notable:
        append_event(conn, "SYSTEM", "CORPUS_SNAPSHOT_MEMBERSHIP_REFRESHED",
                     "SYSTEM", "SYSTEM", {
                         "snapshot_id": active_id,
                         "linked_chunk_ids": notable,
                     })
    if drifts:
        logged = _logged_effective_from_drifts(conn)
        drifts = [
            d for d in drifts
            if (d["chunk_id"], d["stored_effective_from"], d["seed_effective_from"])
            not in logged
        ]
    if write_event and drifts:
        append_event(conn, "SYSTEM", "CORPUS_CHUNK_EFFECTIVE_FROM_DRIFT",
                     "SYSTEM", "SYSTEM", {
                         "snapshot_id": active_id,
                         "chunks": drifts,
                     })
    return linked


def _logged_effective_from_drifts(conn) -> set:
    """(chunk_id, stored, seed) triples already recorded in the ledger."""
    seen = set()
    if not _table_exists(conn, "ledger_event"):
        return seen
    for row in conn.execute(
        "SELECT payload FROM ledger_event "
        "WHERE event_type='CORPUS_CHUNK_EFFECTIVE_FROM_DRIFT'"
    ).fetchall():
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        for item in (payload.get("chunks") or []) if isinstance(payload, dict) else []:
            if isinstance(item, dict):
                seen.add((item.get("chunk_id"), item.get("stored_effective_from"),
                          item.get("seed_effective_from")))
    return seen


def chunk_in_snapshot(conn, chunk_id, snap_id) -> bool:
    row = conn.execute(
        "SELECT 1 FROM corpus_chunk WHERE chunk_id=? AND corpus_snapshot_id=?",
        (chunk_id, snap_id),
    ).fetchone()
    if row:
        return True
    if not _table_exists(conn, "corpus_chunk_membership"):
        return False
    return conn.execute(
        "SELECT 1 FROM corpus_chunk_membership "
        "WHERE chunk_id=? AND corpus_snapshot_id=?",
        (chunk_id, snap_id),
    ).fetchone() is not None


def load_corpus(conn: sqlite3.Connection, path: str = SEED_CORPUS_PATH) -> None:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    _ensure_corpus_membership_table(conn)
    active_id = data["corpus_snapshot_id"]
    preexisting = {
        r["chunk_id"] for r in
        conn.execute("SELECT chunk_id FROM corpus_chunk").fetchall()
    }
    for chunk in data["chunks"]:
        if not chunk.get("source_url"):
            raise CoreError(f"chunk {chunk['chunk_id']} has no source_url")
        cid = chunk["chunk_id"]
        home = chunk.get("corpus_snapshot_id", active_id)
        existing = conn.execute(
            "SELECT verified FROM corpus_chunk WHERE chunk_id=?", (cid,),
        ).fetchone()
        if existing is None:
            _insert_corpus_chunk_row(conn, chunk, home)
        # Never INSERT OR REPLACE: a human-verified row's text and flag stay.
    _refresh_corpus_membership(
        conn, data, write_event=True, event_for=preexisting)
    active = [c["chunk_id"] for c in data["chunks"] if c.get("verified")]
    checksum = sha256_text(canonical(sorted(active)))
    conn.execute(
        "UPDATE corpus_snapshot SET checksum=?, approved_by=? WHERE id=?",
        (checksum, "SEED_VERIFIED_OFFICIAL_TEXTS_REQUIRE_NAMED_HUMAN_REAPPROVAL",
         active_id),
    )


# ---------------------------------------------------------------- ledger

def _ledger_row_hash(version, prev_hash, event_id, tx_id, event_type, actor_id,
                     actor_role, occurred_at, payload_text) -> str:
    if int(version) == 1:
        return sha256_text("|".join(
            [prev_hash, event_id, occurred_at, actor_id, payload_text]))
    return sha256_text(canonical([
        "procemp-ledger-v2", prev_hash, event_id, tx_id, event_type,
        actor_id, actor_role, occurred_at, payload_text,
    ]))


_RESERVED_EVENT_TYPES = frozenset({TRANSITION_POLICY_CONFIRMED})


def _is_reserved_event_type(event_type) -> bool:
    return str(event_type or "").strip().upper() in _RESERVED_EVENT_TYPES


def append_event(conn, tx_id, event_type, actor_id, actor_role, payload,
                 event_id=None) -> dict:
    """Public ledger writer. Reserved event types are refused.

    TRANSITION_POLICY_CONFIRMED can only be written by
    confirm_transition_policy (after the role verifier). There is no flag or
    keyword that unlocks it. Code that can run arbitrary Python in this process,
    or that has write access to the SQLite file, is outside what the app layer
    can stop; see procurement-review/02-risk-gap-register.md (residual risk on
    ledger forgery) for the DB-permission / authentication-layer control.
    """
    if _is_reserved_event_type(event_type):
        raise CoreError(
            "TRANSITION_POLICY_CONFIRMED may only be written by "
            "confirm_transition_policy"
        )
    return _append_event_row(conn, tx_id, event_type, actor_id, actor_role,
                             payload, event_id)


def _append_event_row(conn, tx_id, event_type, actor_id, actor_role, payload,
                      event_id=None) -> dict:
    if not isinstance(event_type, str) or not event_type.strip():
        raise CoreError(
            "event_type must be a non-empty string; refusing to write a row "
            "that would break the ledger chain"
        )
    event_id = event_id or uid()
    existing = conn.execute(
        "SELECT * FROM ledger_event WHERE event_id = ?", (event_id,)
    ).fetchone()
    if existing:
        return dict(existing)
    payload_text = canonical(payload)
    conn.execute("BEGIN IMMEDIATE")
    try:
        # The chain head MUST be read inside the write transaction. Reading it
        # earlier lets two concurrent writers both chain off the same row and
        # fork the ledger, which silently destroys the COA audit trail.
        prev = conn.execute(
            "SELECT seq, row_hash FROM ledger_event ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        prev_hash = prev["row_hash"] if prev else GENESIS_HASH
        occurred_at = now()
        row_hash = _ledger_row_hash(
            2, prev_hash, event_id, tx_id, event_type, actor_id, actor_role,
            occurred_at, payload_text)
        cur = conn.execute(
            "INSERT INTO ledger_event "
            "(event_id, tx_id, event_type, actor_id, actor_role, payload, "
            " occurred_at, prev_hash, row_hash) VALUES (?,?,?,?,?,?,?,?,?)",
            (event_id, tx_id, event_type, actor_id, actor_role, payload_text,
             occurred_at, prev_hash, row_hash),
        )
        seq = cur.lastrowid
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"seq": seq, "event_id": event_id, "event_type": event_type,
            "prev_hash": prev_hash, "row_hash": row_hash}


def verify_chain(conn, from_seq=1, to_seq=None) -> dict:
    rows = conn.execute(
        "SELECT * FROM ledger_event WHERE seq >= ? AND (? IS NULL OR seq <= ?) ORDER BY seq",
        (from_seq, to_seq, to_seq),
    ).fetchall()
    expected_prev = GENESIS_HASH
    if from_seq > 1:
        anchor = conn.execute(
            "SELECT row_hash FROM ledger_event WHERE seq = ?", (from_seq - 1,)
        ).fetchone()
        expected_prev = anchor["row_hash"] if anchor else GENESIS_HASH
    errors = []
    last_seq = None
    seen_v2 = False
    versions = {"v1": 0, "v2": 0}
    for row in rows:
        if last_seq is not None and row["seq"] != last_seq + 1:
            errors.append({"seq": row["seq"], "problem": "sequence gap"})
        if row["prev_hash"] != expected_prev:
            errors.append({"seq": row["seq"], "problem": "prev_hash mismatch"})
        h2 = _ledger_row_hash(
            2, row["prev_hash"], row["event_id"], row["tx_id"], row["event_type"],
            row["actor_id"], row["actor_role"], row["occurred_at"], row["payload"])
        h1 = _ledger_row_hash(
            1, row["prev_hash"], row["event_id"], row["tx_id"], row["event_type"],
            row["actor_id"], row["actor_role"], row["occurred_at"], row["payload"])
        if h2 == row["row_hash"]:
            versions["v2"] += 1
            seen_v2 = True
        elif h1 == row["row_hash"]:
            if seen_v2:
                errors.append({
                    "seq": row["seq"],
                    "problem": "v1 hash after v2 rows",
                })
            else:
                versions["v1"] += 1
        else:
            errors.append({"seq": row["seq"], "problem": "row_hash mismatch"})
        expected_prev = row["row_hash"]
        last_seq = row["seq"]
    return {"ok": not errors, "events_checked": len(rows),
            "first_seq": rows[0]["seq"] if rows else None,
            "last_seq": last_seq, "head_hash": expected_prev, "errors": errors,
            "hash_versions": versions}


def has_event(conn, tx_id, event_type) -> bool:
    return conn.execute(
        "SELECT 1 FROM ledger_event WHERE tx_id = ? AND event_type = ? LIMIT 1",
        (tx_id, event_type),
    ).fetchone() is not None


# ---------------------------------------------------------------- rules

def _parse_publication_date(value):
    try:
        return as_of_date(value)
    except CoreError:
        return None


def suggest_regime(conn, publication_date, *, publication_kind=None,
                   prior_publication_dates=None) -> dict:
    """Advisory regime suggestion from Circular 01-2025 Sec. 5.1. Never auto-selects."""
    row = conn.execute("SELECT status, note FROM transition_policy WHERE id = 1").fetchone()
    policy_status = row["status"] if row else "MISSING"
    payload = _transition_payload(row["note"]) if row else {}
    citations = payload.get("citations") or [
        "GPPB Circular 01-2025 Sec. 5.1",
        "GPPB Circular 01-2025 Sec. 2.3",
        "GPPB Circular 01-2025 Sec. 5.4",
        "IRR of RA 12009 Sec. 113.1",
    ]
    cutoff = _parse_publication_date(payload.get("cutoff_date") or "2025-02-25")
    base = {
        "policy_status": policy_status,
        "requires_human_confirmation": True,
        "approved_by": "LEGAL_OFFICER_REQUIRED",
        "basis": list(citations),
        "source": "transition_policy",
    }

    def abstain(reason, extra=None):
        out = dict(base)
        out.update({
            "regime": "AMBIGUOUS", "proposed_regime": None,
            "decision": "ABSTAIN", "reason": reason,
            "action": "legal officer must choose the regime explicitly",
        })
        if extra:
            out.update(extra)
        return out

    if cutoff is None:
        return abstain("transition policy cutoff_date is unparseable")

    parsed = _parse_publication_date(publication_date)
    if parsed is None:
        return abstain("publication_date must be a real calendar date in YYYY-MM-DD form")
    if publication_kind not in _PUBLICATION_KINDS:
        return abstain(
            "GPPB Circular 01-2025 Secs. 2.3/5.1 give no reckoning date for a "
            "procurement with no published ITB/RFQ/REI; the legal officer chooses explicitly"
        )
    dates = [parsed]
    if prior_publication_dates:
        for item in prior_publication_dates:
            prior = _parse_publication_date(item)
            if prior is None:
                return abstain("prior_publication_dates contains an invalid date")
            dates.append(prior)
    unique = set(dates)
    before = {d for d in unique if d < cutoff}
    after = {d for d in unique if d > cutoff}
    on = {d for d in unique if d == cutoff}
    if on or (before and after):
        if on and not before and not after:
            return abstain(
                "publication on the 2025-02-25 effectivity boundary: Circular 01-2025 "
                "Sec. 5.1 says 'published prior to' that date; the hour of effectivity "
                "is not stated, so this one-day boundary is left to the legal officer"
            )
        return abstain(
            "prior publications straddle or sit on the 2025-02-25 cut-off; "
            "Circular 01-2025 is silent on mixed publication"
        )
    earliest = min(unique)
    if earliest < cutoff:
        proposed = payload.get("before_cutoff_regime") or "RA9184_2016IRR"
    else:
        proposed = payload.get("on_or_after_cutoff_regime") or "RA12009_IRR"
    confirmed = _transition_policy_confirmed(policy_status, payload, conn)
    if policy_status == "CONFIRMED" and not confirmed:
        policy_status = "TAMPERED"
        base["policy_status"] = policy_status
        stored = payload.get("shipped_hash")
        computed = _transition_rule_hash(payload) if payload else None
        if not stored or stored != computed:
            return abstain(
                "confirmed transition policy hash does not match the shipped rule; "
                "treated as unconfirmed (legal officer must re-confirm)"
            )
        if not _ledger_has_legal_confirmation(conn, stored):
            return abstain(
                "no matching confirmation event exists; "
                "treated as unconfirmed (legal officer must re-confirm)"
            )
        return abstain(
            "confirmed transition policy hash does not match the shipped rule; "
            "treated as unconfirmed (legal officer must re-confirm)"
        )
    reason = (
        "rule encoded, awaiting legal officer confirmation"
        if not confirmed
        else "proposed from GPPB Circular 01-2025 Sec. 5.1"
    )
    if proposed == "RA9184_2016IRR":
        reason += (
            "; warning: the legacy RA9184_2016IRR ruleset's rules are unverified "
            "placeholders and every rule read fails closed"
        )
    out = dict(base)
    out.update({
        "proposed_regime": proposed,
        "decision": "PROPOSED",
        "reason": reason,
        "action": "legal officer must choose the regime explicitly" if not confirmed
        else "human-confirmed transition rule",
    })
    out["regime"] = proposed if confirmed else "AMBIGUOUS"
    return out


def confirm_transition_policy(conn, legal_officer_id, confirmation_note, *,
                              actor_role=None, role_verifier=None):
    """Named legal officer confirms the shipped Circular 01-2025 publication-date rule.

    actor_role must equal LEGAL_OFFICER exactly (no case folding). role_verifier,
    when given, is called as role_verifier(legal_officer_id, actor_role) and must
    return exactly True; this is the hook where review_server RBAC would plug in.
    Nothing in the web UI calls this function today.
    """
    if not legal_officer_id or not str(legal_officer_id).strip():
        raise CoreError("legal_officer_id (a named legal officer) is required")
    if not confirmation_note or not str(confirmation_note).strip():
        raise CoreError("confirmation_note is required")
    if actor_role != LEGAL_OFFICER_ROLE:
        raise CoreError(
            f"actor_role must be {LEGAL_OFFICER_ROLE} exactly; got {actor_role!r}"
        )
    verifier = role_verifier if role_verifier is not None else _ROLE_VERIFIER
    if verifier is None:
        raise CoreError(
            "confirmation requires a role_verifier; none is configured (fail closed)"
        )
    try:
        allowed = verifier(legal_officer_id, actor_role)
    except Exception as exc:
        raise CoreError("role_verifier rejected the confirmation") from exc
    if allowed is not True:
        raise CoreError("role_verifier rejected the confirmation")
    row = conn.execute("SELECT status, note FROM transition_policy WHERE id = 1").fetchone()
    if not row:
        raise CoreError("no transition policy is loaded")
    payload = _transition_payload(row["note"])
    computed = _transition_rule_hash(payload)
    stored = payload.get("shipped_hash")
    try:
        shipped = _seed_transition_rule_hash()
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        raise CoreError(
            "cannot read the shipped transition rule; refusing confirmation"
        ) from None
    if not stored or stored != computed or stored != shipped:
        raise CoreError(
            "stored transition rule JSON does not match the shipped hash; "
            "refusing confirmation"
        )
    existing = conn.execute(
        "SELECT * FROM ledger_event WHERE event_type='TRANSITION_POLICY_CONFIRMED' "
        "AND actor_role=? ORDER BY seq",
        (LEGAL_OFFICER_ROLE,),
    ).fetchall()
    unmarked = []
    for ev in existing:
        try:
            ev_payload = json.loads(ev["payload"])
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(ev_payload, dict) or ev_payload.get("rule_hash") != stored:
            continue
        if ev_payload.get("via") == CONFIRM_VIA:
            # Idempotent: a marked confirmation for this rule already exists.
            if row["status"] != "CONFIRMED":
                conn.execute(
                    "UPDATE transition_policy SET status=? WHERE id=1",
                    ("CONFIRMED",),
                )
            return dict(ev)
        # Pre-rev-3 or forged events without the marker never count and never
        # block a real confirmation (N14); they are listed for the auditor.
        unmarked.append(ev["event_id"])
    conn.execute(
        "UPDATE transition_policy SET status=? WHERE id=1",
        ("CONFIRMED",),
    )
    body = {
        "note": confirmation_note,
        "rule_hash": stored,
        "confirmed_at": now(),
        "via": CONFIRM_VIA,
    }
    if unmarked:
        body["unmarked_prior_event_ids"] = unmarked
    return _append_event_row(conn, "SYSTEM", TRANSITION_POLICY_CONFIRMED,
                             legal_officer_id, actor_role, body)


_NO_PIN = object()

_PIN_DEAD_END = (
    "Pinned transaction fields are immutable (trigger proc_tx_no_repin), so "
    "the system cannot re-pin this transaction. A LEGAL_OFFICER must decide "
    "whether to restore the pinned record or to close this transaction and "
    "open a new one under the current ruleset (LEGAL_OFFICER_REQUIRED)."
)


def _require_pin(value, kind) -> str:
    """A pin that was asked for must be a non-empty string; never truthiness."""
    if value is None or isinstance(value, bool) or not isinstance(value, str) \
            or not value.strip():
        raise RuleResolutionError(
            f"ABSTAIN: the transaction has no usable pinned {kind} id "
            f"({value!r}); rules will not be resolved by date instead. "
            + _PIN_DEAD_END
        )
    return value


def resolve_rules(conn, as_of, regime, *, ruleset_id=_NO_PIN,
                  corpus_snapshot_id=_NO_PIN) -> dict:
    """Resolve by date (new transactions) or by explicit pins (existing ones).

    Passing ruleset_id / corpus_snapshot_id means "use exactly this pin":
    None, "", 0, False or whitespace ABSTAIN rather than falling back to the
    date lookup.
    """
    as_of = as_of.isoformat() if isinstance(as_of, date) else str(as_of)
    if ruleset_id is not _NO_PIN:
        ruleset_id = _require_pin(ruleset_id, "ruleset")
        rs = conn.execute("SELECT * FROM ruleset WHERE id=?", (ruleset_id,)).fetchone()
        if not rs:
            raise RuleResolutionError(
                f"ABSTAIN: pinned ruleset {ruleset_id} is missing from this "
                "database. " + _PIN_DEAD_END
            )
        if rs["regime"] != regime:
            raise RuleResolutionError(
                f"ABSTAIN: pinned ruleset {ruleset_id} regime {rs['regime']!r} "
                f"does not match the transaction regime {regime!r}. "
                + _PIN_DEAD_END
            )
    else:
        rs = conn.execute(
            "SELECT * FROM ruleset WHERE regime = ? AND effective_from <= ? "
            "AND (effective_to IS NULL OR ? < effective_to) "
            "ORDER BY effective_from DESC LIMIT 1",
            (regime, as_of, as_of),
        ).fetchone()
        if not rs:
            raise RuleResolutionError(
                f"no active ruleset for regime={regime} as_of={as_of}")
    if corpus_snapshot_id is not _NO_PIN:
        corpus_snapshot_id = _require_pin(corpus_snapshot_id, "corpus snapshot")
        snap = conn.execute(
            "SELECT * FROM corpus_snapshot WHERE id=?", (corpus_snapshot_id,)
        ).fetchone()
        if not snap:
            raise RuleResolutionError(
                f"ABSTAIN: pinned corpus snapshot {corpus_snapshot_id} is "
                "missing from this database. " + _PIN_DEAD_END
            )
        if snap["regime"] != regime:
            raise RuleResolutionError(
                f"ABSTAIN: pinned corpus snapshot {corpus_snapshot_id} regime "
                f"{snap['regime']!r} does not match the transaction regime "
                f"{regime!r}. " + _PIN_DEAD_END
            )
    else:
        snap = conn.execute(
            "SELECT * FROM corpus_snapshot WHERE regime = ? AND is_active = 1 "
            "ORDER BY created_at DESC LIMIT 1",
            (regime,),
        ).fetchone()
        if not snap:
            raise RuleResolutionError(
                f"no active corpus snapshot for regime={regime}")
    rules = {}
    for r in conn.execute(
        "SELECT * FROM rule WHERE ruleset_id = ? AND mode = '*'", (rs["id"],)
    ).fetchall():
        rules[r["key"]] = {"value": json.loads(r["value_json"]),
                           "section_ref": r["section_ref"],
                           "verified": bool(r["verified"]), "note": r["note"]}
    return {"regime": regime, "ruleset_id": rs["id"],
            "ruleset_version": rs["version"], "corpus_snapshot_id": snap["id"],
            "corpus_version": snap["version"], "rules": rules}


def resolve_tx_rules(conn, tx) -> dict:
    """Resolve the ruleset and snapshot pinned on an existing transaction."""
    return resolve_rules(
        conn, tx["posting_date"], tx["regime"],
        ruleset_id=tx["ruleset_id"],
        corpus_snapshot_id=tx["corpus_snapshot_id"],
    )


def pinned_ruleset_superseded(conn, tx) -> bool:
    """True when the transaction's pinned ruleset is no longer the one a date
    lookup would give for its posting date (it was superseded after the pin)."""
    pinned = resolve_tx_rules(conn, tx)
    by_date = resolve_rules(conn, tx["posting_date"], tx["regime"])
    return pinned["ruleset_id"] != by_date["ruleset_id"]


def assert_pinned_rules_current(conn, tx, what="this operation") -> None:
    """Fail closed when the named operation would mix a superseded pinned
    ruleset with rules resolved by date (for example the SVP ceiling and the
    Direct Acquisition maximum, which are looked up by date, not via the pin)."""
    if pinned_ruleset_superseded(conn, tx):
        pinned = resolve_tx_rules(conn, tx)
        by_date = resolve_rules(conn, tx["posting_date"], tx["regime"])
        raise RuleResolutionError(
            f"ABSTAIN: transaction {tx['id']} is pinned to superseded ruleset "
            f"{pinned['ruleset_id']}, but {what} resolves its rules by date "
            f"({by_date['ruleset_id']}); old and new rules must not be mixed. "
            "A LEGAL_OFFICER must decide how to handle this transaction "
            "(LEGAL_OFFICER_REQUIRED). " + _PIN_DEAD_END
        )


def warn_pinned_ruleset_superseded(conn, tx, actor_id="system") -> bool:
    """Write one PINNED_RULESET_SUPERSEDED_WARNING event per transaction and
    pinned ruleset. Returns True when the pin is superseded."""
    if not pinned_ruleset_superseded(conn, tx):
        return False
    rows = conn.execute(
        "SELECT payload FROM ledger_event WHERE tx_id=? AND event_type=?",
        (tx["id"], "PINNED_RULESET_SUPERSEDED_WARNING"),
    ).fetchall()
    for row in rows:
        try:
            if json.loads(row["payload"]).get("ruleset_id") == tx["ruleset_id"]:
                return True
        except (TypeError, ValueError, AttributeError):
            continue
    by_date = resolve_rules(conn, tx["posting_date"], tx["regime"])
    append_event(conn, tx["id"], "PINNED_RULESET_SUPERSEDED_WARNING", actor_id,
                 "SYSTEM", {
                     "ruleset_id": tx["ruleset_id"],
                     "ruleset_version": tx["ruleset_version"],
                     "current_ruleset_id": by_date["ruleset_id"],
                     "note": "pinned ruleset superseded; the transaction keeps "
                             "its pinned rules, a LEGAL_OFFICER must decide "
                             "whether it continues (LEGAL_OFFICER_REQUIRED)",
                 })
    return True


def get_rule(conn, resolved, key, allow_unverified=False):
    entry = resolved["rules"].get(key)
    if entry is None:
        raise RuleResolutionError(f"rule '{key}' not defined for {resolved['ruleset_version']}")
    if not entry["verified"] and not allow_unverified:
        raise UnverifiedRuleError(
            f"rule '{key}' for {resolved['regime']} is unverified; "
            f"confirm with BAC Secretariat before use ({entry['section_ref']})"
        )
    return entry["value"]


def _norm_pe_type(pe_type):
    if not pe_type or not isinstance(pe_type, str) or not pe_type.strip():
        raise UnverifiedRuleError(
            "procuring-entity type is missing; fail closed "
            "(NGA/GOCC/GFI/SUC/province/city/municipality/barangay)"
        )
    return pe_type.strip().lower()


def _norm_income_class(income_class):
    if income_class is None or str(income_class).strip() == "":
        return None
    raw = str(income_class).strip().lower()
    raw = raw.replace("-class", "").replace(" class", "").strip()
    klass = _INCOME_CLASS_ALIASES.get(raw)
    if klass is None:
        raise UnverifiedRuleError(
            f"unknown LGU income class {income_class!r}; fail closed "
            "(IRR RA 12009 Sec. 34.2 has no row for this class — ask GPPB-TSO)"
        )
    return klass


def svp_ceiling(conn, regime, pe_type, income_class=None, as_of=None) -> dict:
    """Applicable SVP ceiling for a procuring entity. Fail closed on 6th class
    or unknown class (IRR RA 12009 Sec. 34.2 has no 6th-class row)."""
    as_of = today_manila().isoformat() if as_of is None else as_of_date(as_of).isoformat()
    resolved = resolve_rules(conn, as_of, regime)
    pe = _norm_pe_type(pe_type)
    if pe in _GENERAL_PE_TYPES:
        value = get_rule(conn, resolved, "SVP_THRESHOLD")
        return {
            "amount": value["amount"] if isinstance(value, dict) else value,
            "currency": value.get("currency", "PHP") if isinstance(value, dict) else "PHP",
            "section_ref": resolved["rules"]["SVP_THRESHOLD"]["section_ref"],
            "pe_type": pe,
        }
    if pe == "barangay":
        table = get_rule(conn, resolved, "SVP_CEILING_LGU")
        return {
            "amount": table["barangay"],
            "currency": "PHP",
            "section_ref": resolved["rules"]["SVP_CEILING_LGU"]["section_ref"],
            "pe_type": pe,
        }
    if pe in _LGU_PE_TYPES:
        klass = _norm_income_class(income_class)
        if klass is None:
            raise UnverifiedRuleError(
                f"income_class is required for LGU type {pe_type!r}; fail closed "
                "(IRR RA 12009 Sec. 34.2)"
            )
        if klass == "6th":
            raise UnverifiedRuleError(
                "IRR RA 12009 Sec. 34.2 has no 6th-class row; fail closed — ask GPPB-TSO"
            )
        table = get_rule(conn, resolved, "SVP_CEILING_LGU")
        by_type = table.get(pe) if isinstance(table, dict) else None
        if not isinstance(by_type, dict) or klass not in by_type:
            raise UnverifiedRuleError(
                f"no verified SVP ceiling for {pe}/{klass} (IRR RA 12009 Sec. 34.2); fail closed"
            )
        return {
            "amount": by_type[klass],
            "currency": "PHP",
            "section_ref": resolved["rules"]["SVP_CEILING_LGU"]["section_ref"],
            "pe_type": pe,
            "income_class": klass,
        }
    raise UnverifiedRuleError(
        f"unknown procuring-entity type {pe_type!r}; fail closed"
    )


def _normalize_posting_date(value):
    """Require a real ISO date; a typo must not resolve a ruleset silently."""
    try:
        return as_of_date(value).isoformat()
    except CoreError as exc:
        raise CoreError(
            f"posting_date must be an ISO date (YYYY-MM-DD), got {value!r}"
        ) from exc


def _validate_tx_context(resolved, mode, award_criterion):
    """Fail closed when mode/award criterion are outside the verified rules.

    Unverified rulesets (e.g. legacy RA 9184 placeholders) are not validated
    here: their rules fail closed on read, and the transaction records the
    legal officer's explicit regime choice. For verified rulesets the mode and
    award criterion must match exactly — never a silent best guess.
    """
    if not mode or not isinstance(mode, str):
        raise CoreError("mode is required (e.g. 'Competitive Bidding')")
    modes = resolved["rules"].get("MODES")
    if modes and modes["verified"] and mode not in modes["value"]:
        raise CoreError(
            f"mode '{mode}' is not a verified mode for {resolved['ruleset_version']} "
            f"({modes['section_ref']}); allowed: {', '.join(modes['value'])}"
        )
    if award_criterion:
        criteria = resolved["rules"].get("AWARD_CRITERIA")
        if criteria and criteria["verified"] and award_criterion not in criteria["value"]:
            raise CoreError(
                f"award_criterion '{award_criterion}' is not verified for "
                f"{resolved['ruleset_version']} ({criteria['section_ref']}); "
                f"allowed: {', '.join(criteria['value'])}"
            )


# ---------------------------------------------------------------- numbering

_issue_lock = threading.Lock()


def issue_number(conn, doc_type, unit, year) -> str:
    """Atomic, gap-free, logged. Safe across concurrent connections."""
    with _issue_lock:
        for _ in range(50):
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT next_value FROM number_sequence WHERE type=? AND unit=? AND year=?",
                    (doc_type, unit, year),
                ).fetchone()
                ordinal = row["next_value"] if row else 1
                if row:
                    conn.execute(
                        "UPDATE number_sequence SET next_value=? WHERE type=? AND unit=? AND year=?",
                        (ordinal + 1, doc_type, unit, year),
                    )
                else:
                    conn.execute(
                        "INSERT INTO number_sequence (type, unit, year, next_value) VALUES (?,?,?,?)",
                        (doc_type, unit, year, ordinal + 1),
                    )
                number = f"{unit}-{doc_type}-{year}-{ordinal:05d}"
                conn.execute(
                    "INSERT INTO issued_number (number, type, unit, year, ordinal, status, issued_at) "
                    "VALUES (?,?,?,?,?,'ACTIVE',?)",
                    (number, doc_type, unit, year, ordinal, now()),
                )
                conn.execute("COMMIT")
                return number
            except sqlite3.OperationalError as exc:
                conn.execute("ROLLBACK")
                if "locked" not in str(exc).lower():
                    raise
        raise CoreError("could not obtain numbering lock")


def void_number(conn, number, reason, approver) -> None:
    row = conn.execute("SELECT * FROM issued_number WHERE number = ?", (number,)).fetchone()
    if not row:
        raise CoreError(f"unknown number {number}")
    if row["status"] == "VOID":
        return
    conn.execute(
        "UPDATE issued_number SET status='VOID', void_reason=?, void_approver=? WHERE number=?",
        (reason, approver, number),
    )
    append_event(conn, "SYSTEM", "NUMBER_VOIDED", approver, "APPROVER",
                 {"number": number, "reason": reason})


# ---------------------------------------------------------------- transactions

def create_transaction(conn, *, regime, posting_date, mode, award_criterion=None,
                       drafter_id, legal_basis_note, number=None, stage="RECEIVING") -> str:
    posting_date = _normalize_posting_date(posting_date)
    if not drafter_id:
        raise CoreError("drafter_id is required: every draft must have a named human author")
    if not legal_basis_note:
        raise CoreError("legal_basis_note is required: a human must state why this regime applies")
    if stage not in STAGES:
        raise CoreError(f"unknown stage '{stage}' (valid: {', '.join(STAGES)})")
    policy_usable = True
    pol = conn.execute("SELECT status, note FROM transition_policy WHERE id = 1").fetchone()
    if pol:
        policy_usable = _transition_policy_confirmed(
            pol["status"], _transition_payload(pol["note"]), conn
        )
    resolved = resolve_rules(conn, posting_date, regime)
    _validate_tx_context(resolved, mode, award_criterion)
    tx_id = uid()
    number = number or issue_number(conn, "PR", "RO2", int(posting_date[:4]))
    conn.execute(
        "INSERT INTO proc_tx (id, number, regime, ruleset_id, ruleset_version, "
        "corpus_snapshot_id, mode, award_criterion, posting_date, stage, drafter_id, "
        "legal_basis_note, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tx_id, number, regime, resolved["ruleset_id"], resolved["ruleset_version"],
         resolved["corpus_snapshot_id"], mode, award_criterion, posting_date, stage,
         drafter_id, legal_basis_note, now()),
    )
    for from_s, to_s, role, count in DEFAULT_GATES:
        conn.execute(
            "INSERT INTO stage_gate (id, tx_id, from_stage, to_stage, required_role, required_count) "
            "VALUES (?,?,?,?,?,?)",
            (uid(), tx_id, from_s, to_s, role, count),
        )
    append_event(conn, tx_id, "TRANSACTION_CREATED", drafter_id, "BAC_SECRETARIAT", {
        "number": number, "regime": regime, "ruleset_version": resolved["ruleset_version"],
        "corpus_snapshot_id": resolved["corpus_snapshot_id"], "mode": mode,
        "award_criterion": award_criterion, "posting_date": posting_date,
        "legal_basis_note": legal_basis_note,
        "transition_policy_confirmed": bool(policy_usable),
    })
    return tx_id


def get_tx(conn, tx_id) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM proc_tx WHERE id = ?", (tx_id,)).fetchone()
    if not row:
        raise CoreError(f"unknown transaction {tx_id}")
    return row


# ---------------------------------------------------------------- custody gate

PRE_OPENING_ALLOWED_ARTIFACT_CLASSES = frozenset({
    "SUPPORTING_DOC",
    "COMPLETION_DOCUMENT",
})


def _lower_keys(obj):
    if isinstance(obj, dict):
        return {str(k).lower(): _lower_keys(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_lower_keys(v) for v in obj]
    return obj


# Secret-looking metadata keys (heuristic; keys only, values are never scanned).
#
# A key is normalised (NFKD, accents and zero-width characters removed,
# look-alike Cyrillic/Greek letters folded to ASCII), split on separators and
# camelCase, and lower-cased. It is checked in two variants: as written, and
# with simple leetspeak folded (0->o 1->i 3->e 4->a 5->s 7->t @->a $->s).
#  * FRAGMENTS are matched inside the compacted key ("bidPassword",
#    "BID-PASSWORD", "bid.password " -> "bidpassword").
#  * TOKENS are matched as whole words only, so "bypass_note", "passport_no" and
#    "bac_secretariat" stay allowed while "pass", "pwd1", "pin", "otp" block.
#  * AMBIGUOUS tokens (pass, pin, token, session, sid, auth) are ignored when the
#    key also holds a benign qualifier word ("token_count", "session_date",
#    "auth_level", "pass_fail", "map_pin", "sid_number"). Fragments and the
#    unambiguous tokens are never exempted ("password_count" still blocks).
# Trade-offs: heuristic only; unusual spellings ("pasword", extra letters) and a
# bare "key" pass; a few digit-bearing benign keys can over-block (fail closed).
_SECRET_KEY_FRAGMENTS = (
    "password", "passwd", "passphrase", "passcode", "passkey", "keypass",
    "storepass", "apikey", "accesskey", "secretkey", "privatekey", "privkey",
    "sshkey", "hmackey", "licensekey", "licencekey", "signingkey",
    "encryptionkey", "decryptionkey", "clientsecret", "sessionid",
    "sessionkey", "sessiontoken", "authtoken", "accesstoken", "refreshtoken",
    "idtoken", "bearertoken", "credential", "authorization", "cookie",
    "pincode", "mfacode", "otpcode", "authcode", "authzcode",
)
_SECRET_KEY_TOKENS = frozenset({
    "pwd", "pw", "secret", "secrets", "otp", "totp", "hotp", "mfa", "bearer",
    "jwt", "authz", "authn",
})
_SECRET_KEY_AMBIGUOUS_TOKENS = frozenset({
    "pass", "pin", "token", "tokens", "session", "sid", "auth",
})
_SECRET_KEY_BENIGN_QUALIFIERS = frozenset({
    "count", "counts", "date", "time", "level", "fail", "failed", "through",
    "number", "num", "no", "size", "length", "limit", "type", "status",
    "expiry", "expires", "max", "min", "total", "ratio", "rate", "map",
    "mark", "score", "flag", "mode", "name", "label",
})
_KEY_TOKEN_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")
_CONFUSABLES = {
    # Cyrillic
    "\u0430": "a", "\u0435": "e", "\u043e": "o", "\u0440": "p", "\u0441": "c",
    "\u0443": "y", "\u0445": "x", "\u0456": "i", "\u0458": "j", "\u0455": "s",
    "\u0501": "d", "\u04bb": "h", "\u0410": "A", "\u0415": "E", "\u041e": "O",
    "\u0420": "P", "\u0421": "C", "\u0425": "X", "\u0406": "I", "\u0412": "B",
    "\u041d": "H", "\u041a": "K", "\u041c": "M", "\u0422": "T", "\u0405": "S",
    # Greek
    "\u03bf": "o", "\u03b1": "a", "\u03c1": "p", "\u03b5": "e", "\u03b9": "i",
    "\u03c4": "t", "\u03bd": "v", "\u03ba": "k", "\u03c5": "u",
    "\u039f": "O", "\u0391": "A", "\u03a1": "P", "\u0395": "E", "\u0399": "I",
    "\u03a4": "T", "\u039d": "N", "\u039a": "K", "\u03a5": "Y", "\u0392": "B",
    # dotless i and other Latin look-alikes
    "\u0131": "i", "\u0269": "i", "\u026a": "i", "\u0261": "g",
}
_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s",
                       "7": "t", "@": "a", "$": "s"})


def _fold_key_text(key) -> str:
    text = unicodedata.normalize("NFKD", str(key))
    out = []
    for ch in text:
        cat = unicodedata.category(ch)
        if cat in ("Cf", "Mn", "Me"):
            continue
        out.append(_CONFUSABLES.get(ch, ch))
    return "".join(out)


def _secret_key_tokens(key) -> list:
    tokens = []
    for part in re.split(r"[^0-9A-Za-z]+", _fold_key_text(key)):
        tokens.extend(t.lower() for t in _KEY_TOKEN_RE.findall(part))
    return tokens


def _secret_tokens_hit(tokens) -> bool:
    if any(t in _SECRET_KEY_TOKENS for t in tokens):
        return True
    compact = "".join(tokens)
    if any(frag in compact for frag in _SECRET_KEY_FRAGMENTS):
        return True
    if any(t in _SECRET_KEY_AMBIGUOUS_TOKENS for t in tokens):
        return not any(t in _SECRET_KEY_BENIGN_QUALIFIERS for t in tokens)
    return False


def _is_secret_metadata_key(key) -> bool:
    folded = _fold_key_text(key)
    if _secret_tokens_hit(_secret_key_tokens(folded)):
        return True
    leet = folded.translate(_LEET)
    return leet != folded and _secret_tokens_hit(_secret_key_tokens(leet))


def _metadata_has_secret_key(obj) -> bool:
    if isinstance(obj, dict):
        for key, val in obj.items():
            if _is_secret_metadata_key(key):
                return True
            if _metadata_has_secret_key(val):
                return True
        return False
    if isinstance(obj, list):
        return any(_metadata_has_secret_key(v) for v in obj)
    return False


def ingest_document(conn, tx_id, artifact_class, content, metadata, actor_id="system",
                    actor_role="SERVICE") -> dict:
    """I3: no bid content is stored before the public opening event exists."""
    tx = get_tx(conn, tx_id)
    metadata = _lower_keys(dict(metadata or {}))
    klass = (artifact_class or "").strip().upper()
    if _metadata_has_secret_key(metadata):
        append_event(conn, tx_id, "POLICY_BLOCKED", actor_id, actor_role, {
            "attempt": "ingest_document", "artifact_class": artifact_class,
            "reason": "secret metadata key",
        })
        raise PolicyBlocked("e-bid passwords must never enter the system (IRR Sec. 58.3)")
    opened = has_event(conn, tx_id, "BID_OPENING_RECORDED")
    if not opened and klass not in PRE_OPENING_ALLOWED_ARTIFACT_CLASSES:
        append_event(conn, tx_id, "POLICY_BLOCKED", actor_id, actor_role, {
            "attempt": "ingest_document", "artifact_class": artifact_class,
            "reason": "no BID_OPENING_RECORDED event",
        })
        raise PolicyBlocked(
            "bid contents are sealed until the BAC publicly opens them "
            "(IRR RA 12009 Sec. 58.1, 58.5, 59.1)"
        )
    if klass == "FINANCIAL_ENVELOPE":
        resolved = resolve_tx_rules(conn, tx)
        missing_rule = "FINANCIAL_ENVELOPE_SEALED_FOR" not in resolved["rules"]
        sealed_for = []
        if not missing_rule:
            sealed_for = get_rule(conn, resolved, "FINANCIAL_ENVELOPE_SEALED_FOR",
                                  allow_unverified=True) or []
        sealed = (
            missing_rule
            or tx["award_criterion"] is None
            or tx["award_criterion"] in sealed_for
        )
        if sealed and not has_event(conn, tx_id, "FINANCIAL_OPENING_RECORDED"):
            append_event(conn, tx_id, "POLICY_BLOCKED", actor_id, actor_role, {
                "attempt": "ingest_financial_envelope",
                "reason": "financial envelopes sealed until second opening (Sec. 58.2(b))",
            })
            raise PolicyBlocked("financial envelope sealed for MEARB/MARB (IRR Sec. 58.2(b))")
    content_hash = sha256_text(content if isinstance(content, str) else repr(content))
    doc_id = uid()
    opening = conn.execute(
        "SELECT seq FROM ledger_event WHERE tx_id=? AND event_type='BID_OPENING_RECORDED' ORDER BY seq DESC LIMIT 1",
        (tx_id,),
    ).fetchone()
    conn.execute(
        "INSERT INTO document (id, tx_id, artifact_class, content_hash, metadata, ingested_at, opening_seq) "
        "VALUES (?,?,?,?,?,?,?)",
        (doc_id, tx_id, artifact_class, content_hash, canonical(metadata), now(),
         opening["seq"] if opening else None),
    )
    append_event(conn, tx_id, "DOCUMENT_INGESTED", actor_id, actor_role, {
        "document_id": doc_id, "artifact_class": artifact_class,
        "content_hash": content_hash, "opening_seq": opening["seq"] if opening else None,
    })
    return {"document_id": doc_id, "content_hash": content_hash}


def record_bid_opening(conn, tx_id, chair_id, minutes_ref, envelopes, attendees) -> dict:
    return append_event(conn, tx_id, "BID_OPENING_RECORDED", chair_id, "BAC_CHAIR", {
        "minutes_ref": minutes_ref, "envelopes_opened": envelopes,
        "financial_envelopes_sealed": "FINANCIAL_ENVELOPE" not in envelopes,
        "attendees": attendees, "password_disclosed_by_bidders": True,
        "recorded_at": now(),
    })


def record_financial_opening(conn, tx_id, chair_id, minutes_ref) -> dict:
    return append_event(conn, tx_id, "FINANCIAL_OPENING_RECORDED", chair_id, "BAC_CHAIR", {
        "minutes_ref": minutes_ref, "recorded_at": now(),
    })


# ---------------------------------------------------------------- human gates

def add_signoff(conn, tx_id, from_stage, to_stage, signer_id, signer_role,
                document_hash, method="WET_INK_SCAN", signature_hash=None) -> str:
    gate = conn.execute(
        "SELECT * FROM stage_gate WHERE tx_id=? AND from_stage=? AND to_stage=? AND required_role=?",
        (tx_id, from_stage, to_stage, signer_role),
    ).fetchone()
    if not gate:
        raise CoreError(f"no gate configured for {from_stage}->{to_stage} / {signer_role}")
    sid = uid()
    conn.execute(
        "INSERT INTO signoff (id, tx_id, gate_id, signer_id, signer_role, method, "
        "signature_hash, document_hash, signed_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (sid, tx_id, gate["id"], signer_id, signer_role, method,
         signature_hash or sha256_text(f"{signer_id}|{document_hash}|{now()}"),
         document_hash, now()),
    )
    append_event(conn, tx_id, "SIGNOFF_RECORDED", signer_id, signer_role, {
        "signoff_id": sid, "gate_id": gate["id"], "from_stage": from_stage,
        "to_stage": to_stage, "document_hash": document_hash, "method": method,
    })
    return sid


def _valid_signoffs(conn, tx_id, gate, document_hash, drafter_id):
    return conn.execute(
        "SELECT DISTINCT signer_id FROM signoff WHERE gate_id=? AND document_hash=? "
        "AND signer_role=? AND signer_id<>?",
        (gate["id"], document_hash, gate["required_role"], drafter_id),
    ).fetchall()


def request_transition(conn, tx_id, to_stage, current_document_hash) -> dict:
    tx = get_tx(conn, tx_id)
    from_stage = tx["stage"]
    if to_stage not in STAGES:
        raise CoreError(f"unknown stage {to_stage}")
    if to_stage == "CONTENT_INGESTION" and not has_event(conn, tx_id, "BID_OPENING_RECORDED"):
        append_event(conn, tx_id, "GATE_BLOCKED", "system", "STATE_MACHINE", {
            "from_stage": from_stage, "to_stage": to_stage,
            "reason": "BID_OPENING_RECORDED event missing",
        })
        raise GateBlocked("public bid opening must be recorded before content ingestion")
    latest = conn.execute(
        "SELECT content_hash FROM draft WHERE tx_id=? ORDER BY created_at DESC LIMIT 1",
        (tx_id,),
    ).fetchone()
    if latest and latest["content_hash"] != current_document_hash:
        append_event(conn, tx_id, "GATE_BLOCKED", "system", "STATE_MACHINE", {
            "from_stage": from_stage, "to_stage": to_stage,
            "reason": "stale document hash: draft was edited after the signoff",
            "supplied": current_document_hash, "current": latest["content_hash"],
        })
        raise GateBlocked("document was edited; signoffs bound to the old hash are invalid")
    gates = conn.execute(
        "SELECT * FROM stage_gate WHERE tx_id=? AND from_stage=? AND to_stage=?",
        (tx_id, from_stage, to_stage),
    ).fetchall()
    missing = []
    for gate in gates:
        found = _valid_signoffs(conn, tx_id, gate, current_document_hash, tx["drafter_id"])
        if len(found) < gate["required_count"]:
            missing.append({"role": gate["required_role"],
                            "needed": gate["required_count"], "have": len(found),
                            "reasons": ["no signoff for this document hash",
                                        "or signer is also the drafter"]})
    if missing:
        append_event(conn, tx_id, "GATE_BLOCKED", "system", "STATE_MACHINE", {
            "from_stage": from_stage, "to_stage": to_stage, "missing": missing,
            "document_hash": current_document_hash,
        })
        raise GateBlocked(f"transition {from_stage}->{to_stage} blocked: {canonical(missing)}")
    conn.execute("UPDATE proc_tx SET stage=? WHERE id=?", (to_stage, tx_id))
    return append_event(conn, tx_id, "STAGE_TRANSITION", "system", "STATE_MACHINE", {
        "from_stage": from_stage, "to_stage": to_stage,
        "document_hash": current_document_hash,
        "satisfied_gates": [g["required_role"] for g in gates],
    })


# ---------------------------------------------------------------- verdicts

def submit_verdict(conn, tx_id, verdict, actor_id="checker", actor_role="MODEL") -> dict:
    required = ["status", "missing_documents", "invalid_documents", "notes",
                "evidence_spans", "rule_citations", "confidence", "decision",
                "model_version", "ruleset_version", "corpus_snapshot_id", "prompt_hash"]
    missing = [k for k in required if k not in verdict]
    if missing:
        raise CoreError(f"verdict missing fields: {missing}")
    if verdict["decision"] not in ("PASS", "FAIL", "ABSTAIN"):
        raise CoreError("invalid decision")
    reasons = []
    if verdict["confidence"] < ABSTAIN_THRESHOLD:
        reasons.append("confidence below threshold")
    if not verdict["rule_citations"] or not verdict["evidence_spans"]:
        reasons.append("missing citations or evidence spans")
    if not all(c.get("verified", True) for c in verdict["rule_citations"]):
        reasons.append("unverified citation")
    if reasons and verdict["decision"] != "ABSTAIN":
        verdict = dict(verdict)
        verdict["decision"] = "ABSTAIN"
        verdict["abstain_reasons"] = reasons
    verdict = dict(verdict)
    verdict["advisory"] = True
    vid = uid()
    conn.execute(
        "INSERT INTO verdict (id, tx_id, payload, created_at) VALUES (?,?,?,?)",
        (vid, tx_id, canonical(verdict), now()),
    )
    append_event(conn, tx_id, "VERDICT_PRODUCED", actor_id, actor_role, {
        "verdict_id": vid, "decision": verdict["decision"],
        "model_version": verdict["model_version"],
        "ruleset_version": verdict["ruleset_version"],
        "corpus_snapshot_id": verdict["corpus_snapshot_id"],
        "prompt_hash": verdict["prompt_hash"],
    })
    verdict["verdict_id"] = vid
    if verdict["decision"] in ("ABSTAIN", "FAIL"):
        try:
            from review_queue import enqueue_verdict
            enqueue_verdict(conn, tx_id, vid, created_by=actor_id)
        except Exception:
            # Review-queue enqueueing is advisory automation; verdict submission
            # must still succeed.
            pass
    return verdict


def get_verdict(conn, verdict_id) -> dict:
    row = conn.execute("SELECT payload FROM verdict WHERE id=?", (verdict_id,)).fetchone()
    if not row:
        raise CoreError("unknown verdict")
    return json.loads(row["payload"])


# ---------------------------------------------------------------- audit

def export_folder(conn, tx_id) -> dict:
    tx = dict(get_tx(conn, tx_id))
    events = [dict(r) for r in conn.execute(
        "SELECT seq, event_id, event_type, actor_id, actor_role, payload, occurred_at, "
        "prev_hash, row_hash FROM ledger_event WHERE tx_id=? ORDER BY seq", (tx_id,)
    ).fetchall()]
    documents = [dict(r) for r in conn.execute(
        "SELECT * FROM document WHERE tx_id=? ORDER BY ingested_at", (tx_id,)
    ).fetchall()]
    signoffs = [dict(r) for r in conn.execute(
        "SELECT * FROM signoff WHERE tx_id=? ORDER BY signed_at", (tx_id,)
    ).fetchall()]
    verdicts = [dict(r) for r in conn.execute(
        "SELECT * FROM verdict WHERE tx_id=? ORDER BY created_at", (tx_id,)
    ).fetchall()]
    drafts = [dict(r) for r in conn.execute(
        "SELECT * FROM draft WHERE tx_id=? ORDER BY created_at", (tx_id,)
    ).fetchall()]
    body = {"transaction": tx, "events": events, "documents": documents,
            "signoffs": signoffs, "verdicts": verdicts, "drafts": drafts}
    chain = verify_chain(conn)
    return {**body, "manifest": {
        "folder_hash": sha256_text(canonical(body)),
        "ledger_head_hash": chain["head_hash"],
        "chain_ok": chain["ok"],
        "event_count": len(events),
        "exported_at": now(),
    }}


def _db_file_path(conn) -> str:
    for row in conn.execute("PRAGMA database_list"):
        if row["name"] == "main":
            return row["file"] or ""
    return ""


def _paths_are_same(path_a, path_b) -> bool:
    if not path_a or not path_b:
        return False
    try:
        return os.path.realpath(path_a) == os.path.realpath(path_b)
    except OSError:
        return os.path.abspath(path_a) == os.path.abspath(path_b)


def _assert_migrate_paths(source_path, target_path, tmp_path=None):
    if _paths_are_same(source_path, target_path):
        raise CoreError(
            "migrate() refuses to copy a database onto itself "
            f"(source and target are {os.path.realpath(target_path)})"
        )
    if tmp_path and _paths_are_same(source_path, tmp_path):
        raise CoreError(
            "migrate() refuses a source that collides with the temporary copy path "
            f"({source_path})"
        )
    if tmp_path and _paths_are_same(target_path, tmp_path):
        raise CoreError(
            "migrate() refuses a target that collides with the temporary copy path"
        )


def _migrate_temp_path(target_path) -> str:
    directory = os.path.dirname(os.path.abspath(target_path)) or os.getcwd()
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix="procemp-migrate-", suffix=".db", dir=directory)
    os.close(fd)
    os.remove(tmp_path)
    return tmp_path


def _jsonable(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return value


def _table_columns(conn, table):
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def _table_checksum(conn, table, cols=None) -> str:
    """Order-independent SHA-256 of canonical row payloads (not just COUNT(*))."""
    cols = list(cols) if cols is not None else _table_columns(conn, table)
    if not cols:
        return sha256_text("[]")
    collist = ",".join(cols)
    rows = conn.execute(f"SELECT {collist} FROM {table}").fetchall()
    payload = sorted(
        canonical([_jsonable(row[c]) for c in cols])
        for row in rows
    )
    return sha256_text("\n".join(payload))


def _table_exists(conn, name) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
        (name,),
    ).fetchone() is not None


def reconcile_table_counts(source_conn, target_conn, tables=None) -> dict:
    """Independent SELECT COUNT(*) and content checksum per table."""
    tables = tables or MIGRATE_TABLES
    mismatches = []
    counts = {}
    for table in tables:
        src_exists = _table_exists(source_conn, table)
        tgt_exists = _table_exists(target_conn, table)
        if not src_exists and table != "corpus_chunk_membership":
            raise CoreError(f"source table {table} is missing")
        src = (
            source_conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            if src_exists else 0
        )
        tgt = (
            target_conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            if tgt_exists else 0
        )
        src_cols = _table_columns(source_conn, table) if src_exists else []
        tgt_colset = set(_table_columns(target_conn, table)) if tgt_exists else set()
        common = [c for c in src_cols if c in tgt_colset]
        src_sum = _table_checksum(source_conn, table, common) if src_exists else sha256_text("[]")
        tgt_sum = _table_checksum(target_conn, table, common) if tgt_exists else sha256_text("[]")
        counts[table] = {
            "source": src, "target": tgt,
            "checksum_source": src_sum, "checksum_target": tgt_sum,
        }
        if src != tgt or src_sum != tgt_sum:
            mismatches.append({
                "table": table, "source": src, "target": tgt,
                "checksum_match": src_sum == tgt_sum,
            })
    return {"ok": not mismatches, "counts": counts, "mismatches": mismatches}


def _copy_table_rows(source_conn, target, table) -> None:
    if not _table_exists(source_conn, table):
        raise CoreError(f"source table {table} is missing")
    src_cols = _table_columns(source_conn, table)
    tgt_colset = set(_table_columns(target, table))
    cols = [c for c in src_cols if c in tgt_colset]
    if not cols:
        raise CoreError(f"source table {table} has no columns")
    collist = ",".join(cols)
    rows = source_conn.execute(f"SELECT {collist} FROM {table}").fetchall()
    if not rows:
        return
    placeholders = ",".join("?" for _ in cols)
    target.executemany(
        f"INSERT INTO {table} ({collist}) VALUES ({placeholders})",
        [tuple(r[c] for c in cols) for r in rows],
    )


def _apply_form_registry_seed_overlay(conn) -> list:
    """Apply seed form flags and missing seed rows after a schema-evolving copy.

    Old-schema sources lack not_yet_issued/legacy_template and the newer PR /
    BAC_RESOLUTION rows. Copying common columns would default those flags to 0
    and omit the new codes, which would make NOTICE_OF_AWARD registerable.
    Fail closed if the overlay cannot be applied and verified.
    Does not call _ensure_form_flag_columns (adding columns with DEFAULT 0
    would fail open; the caller must have added columns already).
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(form_registry)").fetchall()}
    if "not_yet_issued" not in cols or "legacy_template" not in cols:
        raise CoreError(
            "migrate() cannot apply form registry flags; columns missing after copy"
        )
    if not os.path.isfile(SEED_FORMS_PATH):
        raise CoreError("form registry seed is missing; migrate() fails closed")
    try:
        with open(SEED_FORMS_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        raise CoreError("form registry seed is unreadable; migrate() fails closed") from exc
    forms = data.get("forms")
    if not forms:
        raise CoreError("form registry seed has no forms; migrate() fails closed")
    source = data.get("source") or "seed"
    changed = []
    for form in forms:
        code = form.get("code")
        if not code:
            raise CoreError("form registry seed row is missing code; migrate() fails closed")
        nyi = int(bool(form.get("not_yet_issued", False)))
        legacy = int(bool(form.get("legacy_template", False)))
        existing = conn.execute(
            "SELECT code, not_yet_issued, legacy_template, verified, official_file_hash "
            "FROM form_registry WHERE code=?", (code,)
        ).fetchone()
        if existing:
            before = (
                int(existing["not_yet_issued"] or 0),
                int(existing["legacy_template"] or 0),
                int(existing["verified"] or 0),
                existing["official_file_hash"],
            )
            conn.execute(
                "UPDATE form_registry SET not_yet_issued=?, legacy_template=? WHERE code=?",
                (nyi, legacy, code),
            )
            if nyi:
                conn.execute(
                    "UPDATE form_registry SET verified=0, body_available=0, "
                    "official_file_hash=NULL, official_file_version=NULL WHERE code=?",
                    (code,),
                )
            after = conn.execute(
                "SELECT not_yet_issued, legacy_template, verified, official_file_hash "
                "FROM form_registry WHERE code=?", (code,)
            ).fetchone()
            now_t = (
                int(after["not_yet_issued"] or 0),
                int(after["legacy_template"] or 0),
                int(after["verified"] or 0),
                after["official_file_hash"],
            )
            if before != now_t:
                changed.append(code)
        else:
            conn.execute(
                "INSERT INTO form_registry "
                "(code, name, classification, category, applies_to, required_fields, "
                " official_file_hash, official_file_version, body_available, verified, "
                " source, note, not_yet_issued, legacy_template) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (form["code"], form["name"], form["classification"], form["category"],
                 canonical(form["applies_to"]), canonical(form["required_fields"]),
                 form.get("official_file_hash"), form.get("official_file_version"),
                 int(form.get("body_available", False)), int(form.get("verified", False)),
                 source, form.get("note"), nyi, legacy),
            )
            changed.append(code)
    for form in forms:
        code = form["code"]
        row = conn.execute(
            "SELECT not_yet_issued, legacy_template FROM form_registry WHERE code=?",
            (code,),
        ).fetchone()
        if not row:
            raise CoreError(
                f"migrate() overlay failed to seed form {code}; refusing replace"
            )
        want_nyi = int(bool(form.get("not_yet_issued", False)))
        want_legacy = int(bool(form.get("legacy_template", False)))
        if int(row["not_yet_issued"]) != want_nyi or int(row["legacy_template"]) != want_legacy:
            raise CoreError(
                f"migrate() overlay failed to apply registry flags for {code}; "
                "refusing replace"
            )
    return changed


def _format_chain_errors(report, prefix) -> str:
    bits = []
    for err in (report.get("errors") or [])[:3]:
        bits.append(f"seq={err.get('seq')} problem={err.get('problem')}")
    extra = "; ".join(bits) if bits else "chain not ok"
    return f"{prefix}: {extra}"


def _insert_missing_shipped_legal(conn, rules_data, corpus_data) -> list:
    added = []
    ts = now()
    for rs in rules_data.get("rulesets") or []:
        if conn.execute("SELECT 1 FROM ruleset WHERE id=?", (rs["id"],)).fetchone():
            continue
        conn.execute(
            "INSERT INTO ruleset "
            "(id, regime, version, effective_from, effective_to, issuance_ref, "
            " checksum, approved_by, approved_at, note) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (rs["id"], rs["regime"], rs["version"], rs["effective_from"],
             rs["effective_to"], rs["issuance_ref"], rs["checksum"],
             rs["approved_by"], ts, rs.get("note")),
        )
        added.append(rs["id"])
    for snap in rules_data.get("corpus_snapshots") or []:
        if conn.execute("SELECT 1 FROM corpus_snapshot WHERE id=?", (snap["id"],)).fetchone():
            continue
        conn.execute(
            "INSERT INTO corpus_snapshot "
            "(id, version, regime, created_at, checksum, approved_by, is_active) "
            "VALUES (?,?,?,?,?,?,?)",
            (snap["id"], snap["version"], snap["regime"], ts, snap["checksum"],
             snap["approved_by"], snap["is_active"]),
        )
        added.append(snap["id"])
    for rule in rules_data.get("rules") or []:
        if conn.execute(
            "SELECT 1 FROM rule WHERE ruleset_id=? AND key=?",
            (rule["ruleset_id"], rule["key"]),
        ).fetchone():
            continue
        conn.execute(
            "INSERT INTO rule "
            "(id, ruleset_id, key, value_json, section_ref, mode, verified, note) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (uid(), rule["ruleset_id"], rule["key"], canonical(rule["value"]),
             rule["section_ref"], rule.get("mode", "*"), int(rule.get("verified", False)),
             rule.get("note")),
        )
        added.append(f"{rule['ruleset_id']}:{rule['key']}")
    snap_id = corpus_data.get("corpus_snapshot_id")
    preexisting = {
        r["chunk_id"] for r in
        conn.execute("SELECT chunk_id FROM corpus_chunk").fetchall()
    }
    for chunk in corpus_data.get("chunks") or []:
        cid = chunk["chunk_id"]
        if conn.execute("SELECT 1 FROM corpus_chunk WHERE chunk_id=?", (cid,)).fetchone():
            continue
        if not chunk.get("source_url"):
            raise CoreError(f"chunk {cid} has no source_url")
        home = chunk.get("corpus_snapshot_id", snap_id)
        _insert_corpus_chunk_row(conn, chunk, home)
        added.append(cid)
    _refresh_corpus_membership(
        conn, corpus_data, write_event=True, event_for=preexisting)
    return added


def _remove_stale_sqlite_sidecars(target_path):
    for suffix in ("-journal", "-wal", "-shm"):
        stale = target_path + suffix
        try:
            if os.path.exists(stale):
                os.remove(stale)
        except OSError:
            pass


def _fsync_file(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path):
    directory = os.path.dirname(os.path.abspath(path)) or "."
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    try:
        fd = os.open(directory, flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def migrate(source_conn, target_path, actor_id="it-admin", overwrite=False) -> dict:
    """Local -> VPS: copy to a unique temp file, reconcile, then atomic replace.

    Refuses same-path copies, a source that collides with the temp path, and
    clobbering an existing target unless overwrite=True. Temp names come from
    mkstemp in the target directory (never target+'.tmp'). On failure the temp
    file is deleted so no partial target remains.
    """
    source_path = _db_file_path(source_conn)
    _assert_migrate_paths(source_path, target_path)
    if os.path.exists(target_path) and not overwrite:
        raise CoreError(
            f"migrate() refuses to overwrite existing target {target_path}; "
            "pass overwrite=True to replace it"
        )
    src_chain = verify_chain(source_conn)
    if not src_chain["ok"]:
        raise MigrationChainError(
            _format_chain_errors(src_chain, "source ledger chain is broken")
        )
    tmp_path = _migrate_temp_path(target_path)
    _assert_migrate_paths(source_path, target_path, tmp_path)
    target = None
    try:
        target = init_db(tmp_path, seed=False)
        if os.name != "nt":
            try:
                os.chmod(tmp_path, 0o600)
            except (PermissionError, NotImplementedError):
                if os.name == "nt":
                    pass
                else:
                    raise
        _copy_table_rows(source_conn, target, "transition_policy")
        for table in MIGRATE_TABLES:
            if table == "ledger_event":
                continue
            if table == "corpus_chunk_membership" and not _table_exists(
                    source_conn, table):
                continue
            _copy_table_rows(source_conn, target, table)
        if not _table_exists(source_conn, "ledger_event"):
            raise CoreError("source table ledger_event is missing")
        rows = source_conn.execute(
            "SELECT seq,event_id,tx_id,event_type,actor_id,actor_role,payload,"
            "occurred_at,prev_hash,row_hash FROM ledger_event ORDER BY seq"
        ).fetchall()
        if rows:
            target.executemany(
                "INSERT INTO ledger_event (seq,event_id,tx_id,event_type,actor_id,"
                "actor_role,payload,occurred_at,prev_hash,row_hash) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                [tuple(r) for r in rows],
            )
        counts = reconcile_table_counts(source_conn, target)
        if not counts["ok"]:
            raise MigrationMismatch(counts["mismatches"])
        tgt_chain = verify_chain(target)
        if (
            not tgt_chain["ok"]
            or tgt_chain["events_checked"] != src_chain["events_checked"]
            or tgt_chain["head_hash"] != src_chain["head_hash"]
        ):
            raise MigrationChainError(
                _format_chain_errors(
                    tgt_chain,
                    "copied ledger chain does not match the source",
                )
            )
        form_changed = _apply_form_registry_seed_overlay(target)
        with open(SEED_PATH, encoding="utf-8") as fh:
            rules_data = json.load(fh)
        with open(SEED_CORPUS_PATH, encoding="utf-8") as fh:
            corpus_data = json.load(fh)
        added = _insert_missing_shipped_legal(target, rules_data, corpus_data)
        superseded = _supersede_unseeded(target, rules_data, write_event=False)
        _refresh_transition_policy(target, rules_data)
        if added or superseded or form_changed:
            append_event(
                target, "SYSTEM", "MIGRATION_RULES_REFRESHED", "SYSTEM", "SYSTEM", {
                    "ids_added": added,
                    "ids_superseded": superseded,
                    "form_codes": form_changed,
                },
            )
        report = verify_chain(target)
        append_event(target, "SYSTEM", "MIGRATION_VERIFIED", actor_id, "IT", {
            "source_events": len(rows), "chain_ok": True,
            "head_hash": report["head_hash"], "target": os.path.basename(target_path),
            "row_counts_ok": True,
        })
        final = verify_chain(target)
        if not final["ok"]:
            raise MigrationChainError(
                _format_chain_errors(final, "ledger chain broken after migration event")
            )
        target.close()
        target = None
        _fsync_file(tmp_path)
        if os.name != "nt":
            os.chmod(tmp_path, 0o600)
        if overwrite:
            _remove_stale_sqlite_sidecars(target_path)
        os.replace(tmp_path, target_path)
        if os.name != "nt":
            mode = stat.S_IMODE(os.stat(target_path).st_mode)
            if mode != 0o600:
                raise CoreError(
                    f"migrated database mode is {oct(mode)}, expected 0o600"
                )
            _fsync_dir(target_path)
        return final
    except Exception:
        if target is not None:
            try:
                sqlite3.Connection.close(target)
            except Exception:
                pass
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise
