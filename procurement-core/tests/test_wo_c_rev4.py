"""WO-C rev 4 tests (N14, N15, N16, S-08 lock-down, NEW-1 pins, small items).

Synthetic data only. Must fail on the uncommitted WO-C rev 3 tree.
"""

from __future__ import annotations

import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core
from core import (
    CoreError, PolicyBlocked, RuleResolutionError, create_transaction, init_db,
    migrate, suggest_regime,
)
from tests.test_wo_c import _make_old_style_db, _hand_docs

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TPC = "TRANSITION_POLICY_CONFIRMED"
LO = "legal-officer-synthetic-01"


def _allow(_i, _r):
    return True


def _regime(conn):
    return suggest_regime(conn, "2025-03-01", publication_kind="ITB")["regime"]


def _raw_ledger_insert(conn, event_type, actor_role, payload, actor_id="synthetic"):
    """Simulate a row written without going through append_event (old code or
    direct DB access), with a correct v2 hash so the chain still verifies."""
    prev = conn.execute(
        "SELECT row_hash FROM ledger_event ORDER BY seq DESC LIMIT 1").fetchone()
    prev_hash = prev[0] if prev else core.GENESIS_HASH
    eid = str(uuid.uuid4())
    ts = core.now()
    text = core.canonical(payload)
    row_hash = core._ledger_row_hash(
        2, prev_hash, eid, "SYSTEM", event_type, actor_id, actor_role, ts, text)
    conn.execute(
        "INSERT INTO ledger_event (event_id, tx_id, event_type, actor_id, "
        "actor_role, payload, occurred_at, prev_hash, row_hash) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (eid, "SYSTEM", event_type, actor_id, actor_role, text, ts, prev_hash, row_hash))
    return eid


def _legacy_unmarked_confirmation(conn):
    """What a rev-2 confirm_transition_policy wrote: no 'via' marker."""
    shipped = core._seed_transition_rule_hash()
    eid = _raw_ledger_insert(conn, TPC, "LEGAL_OFFICER", {
        "note": "rev-2 era confirmation (synthetic)", "rule_hash": shipped,
        "confirmed_at": "2026-12-01T09:00:00+08:00"}, actor_id=LO)
    conn.execute("UPDATE transition_policy SET status='CONFIRMED' WHERE id=1")
    return eid


def _marked_events(conn):
    out = []
    for r in conn.execute(
            "SELECT * FROM ledger_event WHERE event_type=?", (TPC,)).fetchall():
        if json.loads(r["payload"]).get("via") == core.CONFIRM_VIA:
            out.append(r)
    return out


class Rev4N14Reconfirm(unittest.TestCase):
    def setUp(self):
        self.prev = core.set_role_verifier(None)

    def tearDown(self):
        core.set_role_verifier(self.prev)

    def test_unmarked_legacy_event_does_not_block_reconfirm(self):
        conn = init_db(":memory:")
        legacy = _legacy_unmarked_confirmation(conn)
        self.assertEqual(_regime(conn), "AMBIGUOUS")
        ev = core.confirm_transition_policy(
            conn, LO, "re-confirm after upgrade (synthetic)",
            actor_role="LEGAL_OFFICER", role_verifier=_allow)
        payload = json.loads(conn.execute(
            "SELECT payload FROM ledger_event WHERE event_id=?",
            (ev["event_id"],)).fetchone()["payload"])
        self.assertEqual(payload["via"], core.CONFIRM_VIA)
        self.assertEqual(payload["unmarked_prior_event_ids"], [legacy])
        self.assertEqual(_regime(conn), "RA12009_IRR")
        self.assertTrue(core.verify_chain(conn)["ok"])

    def test_reconfirm_is_idempotent(self):
        conn = init_db(":memory:")
        _legacy_unmarked_confirmation(conn)
        a = core.confirm_transition_policy(
            conn, LO, "first", actor_role="LEGAL_OFFICER", role_verifier=_allow)
        b = core.confirm_transition_policy(
            conn, LO, "second", actor_role="LEGAL_OFFICER", role_verifier=_allow)
        self.assertEqual(a["event_id"], b["event_id"])
        self.assertEqual(len(_marked_events(conn)), 1)

    def test_reconfirm_after_migrate_of_rev2_style_db(self):
        tmp = tempfile.mkdtemp(prefix="procemp-r4-n14-")
        try:
            src_path = os.path.join(tmp, "rev2.db")
            src = init_db(src_path)
            _legacy_unmarked_confirmation(src)
            dst_path = os.path.join(tmp, "rev4.db")
            migrate(src, dst_path)
            src.close()
            dst = core._connect(dst_path)
            try:
                self.assertEqual(_regime(dst), "AMBIGUOUS")
                core.confirm_transition_policy(
                    dst, LO, "re-confirm after migrate (synthetic)",
                    actor_role="LEGAL_OFFICER", role_verifier=_allow)
                self.assertEqual(_regime(dst), "RA12009_IRR")
                self.assertEqual(len(_marked_events(dst)), 1)
                self.assertTrue(core.verify_chain(dst)["ok"])
            finally:
                dst.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_reconfirm_still_fails_closed_without_verifier(self):
        conn = init_db(":memory:")
        _legacy_unmarked_confirmation(conn)
        with self.assertRaises(CoreError):
            core.confirm_transition_policy(
                conn, LO, "no verifier", actor_role="LEGAL_OFFICER")
        with self.assertRaises(CoreError):
            core.confirm_transition_policy(
                conn, LO, "wrong role", actor_role="BAC_SECRETARIAT",
                role_verifier=_allow)
        self.assertEqual(len(_marked_events(conn)), 0)
        self.assertEqual(_regime(conn), "AMBIGUOUS")

    def test_reconfirm_restores_status_from_marked_event(self):
        conn = init_db(":memory:")
        ev = core.confirm_transition_policy(
            conn, LO, "first", actor_role="LEGAL_OFFICER", role_verifier=_allow)
        conn.execute(
            "UPDATE transition_policy SET status='PROPOSED_PENDING_LEGAL_OFFICER' WHERE id=1")
        self.assertEqual(_regime(conn), "AMBIGUOUS")
        again = core.confirm_transition_policy(
            conn, LO, "again", actor_role="LEGAL_OFFICER", role_verifier=_allow)
        self.assertEqual(again["event_id"], ev["event_id"])
        self.assertEqual(_regime(conn), "RA12009_IRR")


BLOCKED_KEYS = [
    "password", "Password", "PASSWORD", "password ", " password", "bid_password",
    "BID_PASSWORD", "bidPassword", "BidPassword", "bid.password", "bid-password",
    "userpassword", "pass_word", "passwd", "passphrase", "pass_phrase", "passcode",
    "pass", "pwd", "pwd1", "pin", "pin_code", "otp",
    "secret", "secretKey", "secret_key", "clientSecret", "client_secret",
    "token", "authToken", "auth_token", "accessToken", "access_token",
    "refreshToken", "idToken", "bearer", "jwt",
    "apiKey", "api_key", "api-key", "x-api-key", "APIKEY", "accessKey",
    "privateKey", "private_key", "signingKey", "encryptionKey", "decryptionKey",
    "sessionId", "session_id", "SESSIONID", "sessionKey", "sessionToken", "sid",
    "credentials", "credential", "Authorization", "auth", "cookie", "Cookie",
    "\uff50\uff41\uff53\uff53\uff57\uff4f\uff52\uff44",  # fullwidth "password"
    "pass\u200bword",                                     # zero-width inside
    "to\u200bken",                                        # zero-width splits a token
    "userPin", "bidPwd", "myToken", "passkey", "bidPasskey",  # camelCase tokens
]
ALLOWED_KEYS = [
    "bypass_note", "passport_no", "bac_secretariat", "secretariat_office",
    "compass_bearing_note", "supplier_name", "abc_amount", "description",
    "document_title", "page_count", "keyword", "monkey_wrench", "pinyin_name",
    "spinner", "shipping_mode", "author", "authority_ref",
]


class Rev4N16SecretKeys(unittest.TestCase):
    def test_blocked_keys(self):
        for key in BLOCKED_KEYS:
            with self.subTest(key=key):
                self.assertTrue(core._metadata_has_secret_key({key: "x"}), key)
                self.assertTrue(core._metadata_has_secret_key({"outer": [{key: "x"}]}), key)

    def test_allowed_keys(self):
        for key in ALLOWED_KEYS:
            with self.subTest(key=key):
                self.assertFalse(core._metadata_has_secret_key({key: "x"}), key)

    def test_ingest_blocks_camelcase_secret(self):
        conn = init_db(":memory:")
        tx = create_transaction(
            conn, regime="RA12009_IRR", posting_date="2026-11-05",
            mode="Small Value Procurement", drafter_id="staff-01",
            legal_basis_note="Legal officer memo: synthetic")
        for key in ("bidPassword", "authToken", "clientSecret", "sessionId"):
            with self.subTest(key=key):
                with self.assertRaises(PolicyBlocked):
                    core.ingest_document(conn, tx, "SUPPORTING_DOC", "synthetic",
                                         {key: "synthetic-not-a-secret"})
        n = conn.execute("SELECT count(*) FROM document").fetchone()[0]
        self.assertEqual(n, 0)


class Rev4S08LockDown(unittest.TestCase):
    def setUp(self):
        self.prev = core.set_role_verifier(None)
        self.conn = init_db(":memory:")

    def tearDown(self):
        core.set_role_verifier(self.prev)
        self.conn.close()

    def test_append_event_has_no_unlock_keyword(self):
        params = inspect.signature(core.append_event).parameters
        self.assertNotIn("_allow_confirm", params)
        with self.assertRaises(TypeError):
            core.append_event(self.conn, "SYSTEM", TPC, LO, "LEGAL_OFFICER",
                              {"rule_hash": core._seed_transition_rule_hash(),
                               "via": core.CONFIRM_VIA}, _allow_confirm=True)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM ledger_event").fetchone()[0], 0)

    def test_reserved_type_variants_refused(self):
        for et in (TPC, " transition_policy_confirmed ", "Transition_Policy_Confirmed"):
            with self.subTest(et=et):
                with self.assertRaises(CoreError):
                    core.append_event(self.conn, "SYSTEM", et, LO, "LEGAL_OFFICER",
                                      {"rule_hash": "x", "via": core.CONFIRM_VIA})

    def test_reader_ignores_unmarked_row_written_outside_app(self):
        _raw_ledger_insert(self.conn, TPC, "LEGAL_OFFICER",
                           {"rule_hash": core._seed_transition_rule_hash()})
        self.conn.execute("UPDATE transition_policy SET status='CONFIRMED' WHERE id=1")
        self.assertTrue(core.verify_chain(self.conn)["ok"])
        self.assertEqual(_regime(self.conn), "AMBIGUOUS")

    def test_reader_ignores_marked_row_with_wrong_role(self):
        _raw_ledger_insert(self.conn, TPC, "IT",
                           {"rule_hash": core._seed_transition_rule_hash(),
                            "via": core.CONFIRM_VIA})
        self.conn.execute("UPDATE transition_policy SET status='CONFIRMED' WHERE id=1")
        self.assertEqual(_regime(self.conn), "AMBIGUOUS")

    def test_import_time_default_verifier_denies(self):
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]); import core\n"
            "assert core._ROLE_VERIFIER is core._deny_role_verifier\n"
            "c = core.init_db(':memory:')\n"
            "try:\n"
            "    core.confirm_transition_policy(c, 'lo', 'n', actor_role='LEGAL_OFFICER')\n"
            "    print('CONFIRMED')\n"
            "except core.CoreError:\n"
            "    print('REFUSED')\n")
        out = subprocess.run([sys.executable, "-c", code, HERE],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.stdout.strip(), "REFUSED", out.stderr)

    def test_residual_threat_is_documented(self):
        path = os.path.join(os.path.dirname(HERE), "procurement-review",
                            "02-risk-gap-register.md")
        text = open(path, encoding="utf-8").read()
        self.assertTrue("TRANSITION_POLICY_CONFIRMED" in text, "residual not documented")
        self.assertTrue("raw SQL" in text, "raw SQL residual not documented")


class Rev4N15DriftIdempotent(unittest.TestCase):
    def _count(self, conn, et):
        return conn.execute(
            "SELECT count(*) FROM ledger_event WHERE event_type=?", (et,)).fetchone()[0]

    def test_drift_and_membership_events_logged_once(self):
        tmp = tempfile.mkdtemp(prefix="procemp-r4-n15-")
        try:
            src = _make_old_style_db(os.path.join(tmp, "old.db"))
            dst = os.path.join(tmp, "new.db")
            migrate(src, dst)
            src.close()
            c = core._connect(dst)
            first_drift = self._count(c, "CORPUS_CHUNK_EFFECTIVE_FROM_DRIFT")
            first_member = self._count(c, "CORPUS_SNAPSHOT_MEMBERSHIP_REFRESHED")
            c.close()
            self.assertEqual(first_drift, 1)
            self.assertEqual(first_member, 1)
            for _ in range(3):
                c = init_db(dst, seed=True)
                c.close()
            again = os.path.join(tmp, "again.db")
            migrate(core._connect(dst), again)
            for path in (dst, again):
                c = core._connect(path)
                try:
                    self.assertEqual(self._count(c, "CORPUS_CHUNK_EFFECTIVE_FROM_DRIFT"), 1)
                    self.assertEqual(self._count(c, "CORPUS_SNAPSHOT_MEMBERSHIP_REFRESHED"), 1)
                    self.assertTrue(core.verify_chain(c)["ok"])
                finally:
                    c.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def _add_shadow_ruleset(conn, effective_from="2026-01-01"):
    """A later ruleset for the same regime with different values, so a caller
    that resolves by date (instead of by the pin) gets different answers."""
    base = "rs-ra12009-2025-02r2"
    conn.execute(
        "INSERT INTO ruleset (id, regime, version, effective_from, effective_to, "
        "issuance_ref, checksum, approved_by, approved_at, note) "
        "SELECT 'rs-shadow-synthetic', regime, 'RA12009_IRR@shadow-synthetic', ?, NULL, "
        "issuance_ref, checksum, approved_by, approved_at, 'synthetic test only' "
        "FROM ruleset WHERE id=?", (effective_from, base))
    conn.execute(
        "INSERT INTO rule (id, ruleset_id, key, value_json, section_ref, mode, verified, note) "
        "SELECT 'shadow-' || id, 'rs-shadow-synthetic', key, value_json, section_ref, "
        "mode, verified, note FROM rule WHERE ruleset_id=?", (base,))
    for key, value in (("CHECKLIST_AUTHORITY", "SHADOW_SYNTHETIC"),
                       ("FORM_SET", "SHADOW_SYNTHETIC"),
                       ("FINANCIAL_ENVELOPE_SEALED_FOR", [])):
        conn.execute(
            "UPDATE rule SET value_json=? WHERE ruleset_id='rs-shadow-synthetic' AND key=?",
            (json.dumps(value), key))


class Rev4New1Pins(unittest.TestCase):
    def setUp(self):
        self.conn = init_db(":memory:")
        self.tx = create_transaction(
            self.conn, regime="RA12009_IRR", posting_date="2026-11-05",
            mode="Small Value Procurement", award_criterion="MEARB",
            drafter_id="staff-01", legal_basis_note="Legal officer memo: synthetic")
        _add_shadow_ruleset(self.conn)
        self.assertEqual(core.resolve_rules(
            self.conn, "2026-11-05", "RA12009_IRR")["ruleset_id"], "rs-shadow-synthetic")

    def tearDown(self):
        self.conn.close()

    def _tx(self):
        return self.conn.execute("SELECT * FROM proc_tx WHERE id=?", (self.tx,)).fetchone()

    def test_falsy_pins_abstain_never_fall_back(self):
        for v in (None, "", "   ", 0, False):
            for kw in ("ruleset_id", "corpus_snapshot_id"):
                with self.subTest(kw=kw, v=v):
                    with self.assertRaises(RuleResolutionError) as ctx:
                        core.resolve_rules(self.conn, "2026-11-05", "RA12009_IRR", **{kw: v})
                    msg = str(ctx.exception).lower()
                    self.assertIn("abstain", msg)
                    self.assertIn("no usable pinned", msg)
            with self.subTest(tx_pin=v):
                tx = dict(self._tx())
                tx["ruleset_id"] = v
                with self.assertRaises(RuleResolutionError):
                    core.resolve_tx_rules(self.conn, tx)

    def test_dead_end_message_is_explicit(self):
        with self.assertRaises(RuleResolutionError) as ctx:
            core.resolve_rules(self.conn, "2026-11-05", "RA12009_IRR",
                               ruleset_id="rs-missing-synthetic")
        msg = str(ctx.exception)
        self.assertIn("ABSTAIN", msg)
        self.assertIn("immutable", msg)
        self.assertIn("cannot re-pin", msg)
        self.assertIn("LEGAL_OFFICER_REQUIRED", msg)

    def test_regime_mismatch_abstains_for_ruleset_and_snapshot(self):
        with self.assertRaises(RuleResolutionError):
            core.resolve_rules(self.conn, "2026-11-05", "RA12009_IRR",
                               ruleset_id="rs-ra9184-2016")
        with self.assertRaises(RuleResolutionError):
            core.resolve_rules(self.conn, "2026-11-05", "RA12009_IRR",
                               ruleset_id="rs-ra12009-2025-02r2",
                               corpus_snapshot_id="corpus-ra9184-2016")

    def test_pinned_snapshot_is_used(self):
        tmp = tempfile.mkdtemp(prefix="procemp-r4-snap-")
        try:
            src = _make_old_style_db(os.path.join(tmp, "old.db"))
            old_tx = src.execute("SELECT * FROM proc_tx").fetchone()
            dst = os.path.join(tmp, "new.db")
            migrate(src, dst)
            src.close()
            c = core._connect(dst)
            try:
                tx = c.execute("SELECT * FROM proc_tx WHERE id=?", (old_tx["id"],)).fetchone()
                resolved = core.resolve_tx_rules(c, tx)
                self.assertEqual(resolved["corpus_snapshot_id"], old_tx["corpus_snapshot_id"])
                self.assertEqual(resolved["ruleset_id"], old_tx["ruleset_id"])
            finally:
                c.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_build_and_validate_checklist_use_pin(self):
        from checklist_builder import build_checklist, validate_checklist_for_checker
        cl = build_checklist(self.conn, self.tx, approved_by="bac-secretariat-01",
                             abc=100_000, procurement_category="goods")
        self.assertEqual(cl["ruleset_version"], "RA12009_IRR@2025-02r2")
        validate_checklist_for_checker(cl, self.conn, self.tx)

    def test_checker_uses_pin(self):
        import checker
        from checklist_builder import build_checklist
        cl = build_checklist(self.conn, self.tx, approved_by="bac-secretariat-01",
                             abc=100_000, procurement_category="goods")
        try:
            checker.evaluate_submission(self.conn, self.tx, cl, {})
        except CoreError as exc:
            self.assertNotIn("checklist authority", str(exc).lower())

    def test_render_draft_uses_pin(self):
        import forms
        try:
            forms.render_draft(self.conn, self.tx, "APP", {})
        except CoreError as exc:
            self.assertNotIsInstance(exc, RuleResolutionError)
            self.assertNotIn("form set", str(exc).lower())

    def test_financial_envelope_ingest_uses_pin(self):
        core.record_bid_opening(self.conn, self.tx, "bac-chair-01", "minutes-synthetic-1",
                                ["TECHNICAL_ENVELOPE"], ["observer-synthetic"])
        with self.assertRaises(PolicyBlocked):
            core.ingest_document(self.conn, self.tx, "FINANCIAL_ENVELOPE",
                                 "synthetic financial proposal", {})


class Rev4SmallItems(unittest.TestCase):
    PAGE = "PhilGEPS Platinum Certificate of Registration is attached."

    def _run(self, snippet, page_no=1, page=None):
        from extraction import validate_output, load_schema, valid_stub_response
        raw = valid_stub_response()
        phil = raw["documents"]["philgeps_registration"]
        phil["fields"]["platinum"] = True
        phil["confidence"]["platinum"] = 0.99
        phil["evidence"]["platinum"] = {"page": page_no, "snippet": snippet}
        res = validate_output(raw, load_schema(), [{"page": 1, "text": page or self.PAGE}])
        ungrounded = any("ungrounded" in u.lower() for u in res.uncertain_fields)
        return (not ungrounded) and bool(
            res.documents.get("philgeps_registration", {}).get("platinum"))

    def test_page_number_types(self):
        self.assertTrue(self._run("PhilGEPS Platinum Certificate", 1))
        for bad in (True, 1.0, "1", None, 0, -1, 2, [1]):
            with self.subTest(page_no=bad):
                self.assertFalse(self._run("PhilGEPS Platinum Certificate", bad))

    def test_snippet_length_boundary(self):
        page = "philgeps platinum xx and more text"
        self.assertFalse(self._run("philgeps platinum x", page=page))   # 19
        self.assertTrue(self._run("philgeps platinum xx", page=page))   # 20

    def test_snippet_needs_philgeps_or_certificate(self):
        page = "Platinum membership level gold for this supplier"
        self.assertFalse(self._run("Platinum membership level gold", page=page))
        page2 = "Platinum certificate for this supplier is attached"
        self.assertTrue(self._run("Platinum certificate for this supplier", page=page2))

    def test_nonfinite_amount_is_hard(self):
        from svp_documents import _check_svp_ceiling, _hard_violations
        docs = _hand_docs(abc=float("nan"))
        v = []
        _check_svp_ceiling(docs["purchase_request"]["data"],
                           docs["request_for_quotation"]["data"], v)
        self.assertTrue(_hard_violations(v), v)

    def test_build_snapshot_key_matches_core(self):
        import rag
        conn = init_db(":memory:")
        row = dict(conn.execute(
            "SELECT * FROM corpus_chunk WHERE verified=1 AND regime='RA12009_IRR' "
            "LIMIT 1").fetchone())
        r = rag.AsOfRAG(conn)

        def linked(snap_id, **change):
            chunk = dict(row)
            chunk.update(change)
            chunk["verified"] = True
            r.build_snapshot(snap_id, "synthetic", "RA12009_IRR", [chunk],
                             "synthetic-approver")
            return conn.execute(
                "SELECT 1 FROM corpus_chunk_membership WHERE chunk_id=? AND "
                "corpus_snapshot_id=?", (row["chunk_id"], snap_id)).fetchone() is not None

        self.assertTrue(linked("snap-same-synthetic"))
        self.assertFalse(linked("snap-issuance-synthetic", issuance_no="OTHER-ISSUANCE"))
        self.assertFalse(linked("snap-regime-synthetic", regime="RA9184_2016IRR"))
        self.assertFalse(linked("snap-text-synthetic", text=row["text"] + " altered"))
        kept = conn.execute("SELECT text, issuance_no, verified FROM corpus_chunk "
                            "WHERE chunk_id=?", (row["chunk_id"],)).fetchone()
        self.assertEqual((kept["text"], kept["issuance_no"], kept["verified"]),
                         (row["text"], row["issuance_no"], 1))


if __name__ == "__main__":
    unittest.main()
