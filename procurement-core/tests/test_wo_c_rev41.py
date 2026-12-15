"""WO-C rev 4.1 tests: Forge R4-1..R4-4 and the survivors of Forge's mutants.

Synthetic data only. Must fail on the uncommitted WO-C rev 4 tree.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core
from core import (
    CoreError, RuleResolutionError, create_transaction, init_db, migrate,
    suggest_regime,
)
from tests.test_wo_c import _make_old_style_db, _chain_params
from tests.test_wo_c_rev4 import (
    _allow, _raw_ledger_insert, _regime, LO, TPC, _marked_events,
)

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(HERE)


class R41ConfirmRuleHash(unittest.TestCase):
    """R4-1: the reader and the idempotent branch both depend on rule_hash
    (kills Forge F01 and F03)."""

    def setUp(self):
        self.prev = core.set_role_verifier(None)
        self.conn = init_db(":memory:")

    def tearDown(self):
        core.set_role_verifier(self.prev)
        self.conn.close()

    def test_marked_event_for_a_different_rule_hash_does_not_confirm(self):
        _raw_ledger_insert(self.conn, TPC, "LEGAL_OFFICER", {
            "rule_hash": "0" * 64, "via": core.CONFIRM_VIA, "note": "other rule"},
            actor_id=LO)
        self.conn.execute("UPDATE transition_policy SET status='CONFIRMED' WHERE id=1")
        self.assertTrue(core.verify_chain(self.conn)["ok"])
        self.assertEqual(_regime(self.conn), "AMBIGUOUS")

    def test_reconfirm_after_rule_change_writes_a_new_event(self):
        old = _raw_ledger_insert(self.conn, TPC, "LEGAL_OFFICER", {
            "rule_hash": "f" * 64, "via": core.CONFIRM_VIA, "note": "old rule text"},
            actor_id=LO)
        ev = core.confirm_transition_policy(
            self.conn, LO, "confirm the current rule", actor_role="LEGAL_OFFICER",
            role_verifier=_allow)
        self.assertNotEqual(ev["event_id"], old)
        payload = json.loads(self.conn.execute(
            "SELECT payload FROM ledger_event WHERE event_id=?",
            (ev["event_id"],)).fetchone()["payload"])
        self.assertEqual(payload["rule_hash"], core._seed_transition_rule_hash())
        self.assertEqual(_regime(self.conn), "RA12009_IRR")
        self.assertEqual(len(_marked_events(self.conn)), 2)
        # and now the current rule is idempotent again
        again = core.confirm_transition_policy(
            self.conn, LO, "again", actor_role="LEGAL_OFFICER", role_verifier=_allow)
        self.assertEqual(again["event_id"], ev["event_id"])


class R41BuildSnapshotKey(unittest.TestCase):
    """R4-1: law and section changes must not link a verified chunk (F15, F16)."""

    def _linked(self, **change):
        import rag
        conn = init_db(":memory:")
        try:
            row = dict(conn.execute(
                "SELECT * FROM corpus_chunk WHERE verified=1 AND regime='RA12009_IRR' "
                "LIMIT 1").fetchone())
            chunk = dict(row)
            chunk.update(change)
            chunk["verified"] = True
            rag.AsOfRAG(conn).build_snapshot(
                "snap-r41-synthetic", "synthetic", "RA12009_IRR", [chunk],
                "synthetic-approver")
            linked = conn.execute(
                "SELECT 1 FROM corpus_chunk_membership WHERE chunk_id=? AND "
                "corpus_snapshot_id='snap-r41-synthetic'",
                (row["chunk_id"],)).fetchone() is not None
            kept = conn.execute(
                "SELECT text, law, section, verified FROM corpus_chunk WHERE chunk_id=?",
                (row["chunk_id"],)).fetchone()
            self.assertEqual((kept["text"], kept["law"], kept["section"], kept["verified"]),
                             (row["text"], row["law"], row["section"], 1))
            return linked
        finally:
            conn.close()

    def test_unchanged_chunk_links(self):
        self.assertTrue(self._linked())

    def test_changed_law_does_not_link(self):
        self.assertFalse(self._linked(law="Some Other Law (synthetic)"))

    def test_changed_section_does_not_link(self):
        self.assertFalse(self._linked(section="999.9"))


class R41DriftEvents(unittest.TestCase):
    """F09 and F24: drift de-duplication key and malformed ledger payloads."""

    def _migrated(self, tmp):
        src = _make_old_style_db(os.path.join(tmp, "old.db"))
        dst = os.path.join(tmp, "new.db")
        migrate(src, dst)
        src.close()
        return core._connect(dst)

    def _drift_events(self, conn):
        return [json.loads(r["payload"]) for r in conn.execute(
            "SELECT payload FROM ledger_event WHERE "
            "event_type='CORPUS_CHUNK_EFFECTIVE_FROM_DRIFT' ORDER BY seq").fetchall()]

    def test_changed_seed_value_for_a_logged_chunk_is_logged_again(self):
        tmp = tempfile.mkdtemp(prefix="procemp-r41-drift-")
        try:
            conn = self._migrated(tmp)
            first = self._drift_events(conn)
            self.assertEqual(len(first), 1)
            drifted = first[0]["chunks"][0]["chunk_id"]
            with open(core.SEED_CORPUS_PATH, encoding="utf-8") as fh:
                data = json.load(fh)
            for chunk in data["chunks"]:
                if chunk["chunk_id"] == drifted:
                    chunk["effective_from"] = "2025-03-15"
            core._refresh_corpus_membership(conn, data, write_event=True)
            events = self._drift_events(conn)
            self.assertEqual(len(events), 2)
            self.assertEqual([c["chunk_id"] for c in events[1]["chunks"]], [drifted])
            self.assertEqual(events[1]["chunks"][0]["seed_effective_from"], "2025-03-15")
            core._refresh_corpus_membership(conn, data, write_event=True)
            self.assertEqual(len(self._drift_events(conn)), 2)
            conn.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_malformed_drift_payloads_do_not_crash_or_suppress_logging(self):
        tmp = tempfile.mkdtemp(prefix="procemp-r41-bad-")
        try:
            src = _make_old_style_db(os.path.join(tmp, "old.db"))
            # Rows written outside the app, with payloads that are not objects.
            for bad in (["not", "an", "object"], "just a string", 42, None):
                _raw_ledger_insert(src, "CORPUS_CHUNK_EFFECTIVE_FROM_DRIFT", "SYSTEM", bad)
            dst = os.path.join(tmp, "new.db")
            migrate(src, dst)
            src.close()
            conn = core._connect(dst)
            try:
                real = [p for p in self._drift_events(conn) if isinstance(p, dict)]
                self.assertEqual(len(real), 1)
                self.assertTrue(core.verify_chain(conn)["ok"])
            finally:
                conn.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class R41EventType(unittest.TestCase):
    """R4-3: event_type must be a non-empty string; the chain stays valid."""

    def test_non_string_event_types_are_refused_and_chain_stays_valid(self):
        conn = init_db(":memory:")
        try:
            core.append_event(conn, "SYSTEM", "R41_NOTE", "tester", "SERVICE", {"n": 1})
            before = conn.execute("SELECT count(*) FROM ledger_event").fetchone()[0]
            for bad in (5, 0, None, b"bytes", 1.5, ["x"], {"a": 1}, True, "", "   "):
                with self.subTest(event_type=bad):
                    with self.assertRaises(CoreError):
                        core.append_event(conn, "SYSTEM", bad, "tester", "SERVICE", {})
                    self.assertTrue(core.verify_chain(conn)["ok"])
            self.assertEqual(
                conn.execute("SELECT count(*) FROM ledger_event").fetchone()[0], before)
            core.append_event(conn, "SYSTEM", "R41_NOTE_2", "tester", "SERVICE", {"n": 2})
            self.assertTrue(core.verify_chain(conn)["ok"])
        finally:
            conn.close()


BLOCKED = [
    # R4-4 additions
    "ssh_key", "sshKey", "ssh-key", "hmac_key", "hmacKey", "license_key", "licenseKey",
    "licence_key", "privkey", "privKey", "private_key", "pincode", "pinCode",
    "pin_code", "mfa_code", "mfaCode", "mfa", "otp", "totp", "otp_code",
    "authz", "authz_token", "authzToken", "authn_token", "authcode", "auth_code",
    "keypass", "storepass",
    # joined forms that only the fragment list catches, and bare ambiguous tokens
    "mfacode", "otpcode", "authzcode", "authn", "session", "sid",
    # Forge's survivors F10/F11
    "pw", "tokens", "secrets", "api_tokens",
    # confusables and leetspeak
    "p\u0430ssword",            # Cyrillic a
    "pas\u0455word", "\u0440assword", "p\u0430ss_w\u043erd", "\u03c1assword",
    "p\u0430sswor\u0501", "p\u00e1ssword", "Passw0rd", "p4ssword", "p@ssword", "p@$$w0rd",
    "s3cret", "t0ken_value", "4pi_key", "0tp", "pa55word",
    # previously covered, still covered
    "password", "bidPassword", "BID_PASSWORD", "authToken", "apiKey", "accessToken",
    "clientSecret", "sessionId", "session_token", "credentials", "Authorization",
    "pin", "pass", "pwd1", "bearer", "jwt", "cookie", "password_count",
    "auth_token_count",
]
ALLOWED = [
    # over-blocks fixed in R4-4
    "token_count", "tokenCount", "session_date", "sessionDate", "auth_level",
    "pass_fail", "passFail", "pass_through", "map_pin", "sid_number", "pin_status",
    "token_type", "session_time", "auth_mode",
    # correctly allowed
    "bypass_note", "passport_no", "bac_secretariat", "secretary", "author",
    "authority_ref", "authorized_by", "keyword", "compass", "passage", "opt_out",
    "supplier_name", "description", "page_count", "document_title", "sidebar",
    "pinyin", "spinner", "monkey_wrench", "pasword", "key",
]


class R41SecretKeys(unittest.TestCase):
    def test_blocked(self):
        for key in BLOCKED:
            with self.subTest(key=key.encode("unicode_escape").decode()):
                self.assertTrue(core._is_secret_metadata_key(key))
                self.assertTrue(core._metadata_has_secret_key({"x": [{key: "v"}]}))

    def test_allowed(self):
        for key in ALLOWED:
            with self.subTest(key=key):
                self.assertFalse(core._is_secret_metadata_key(key))

    def test_trade_offs_are_documented(self):
        src = open(os.path.join(HERE, "core.py"), encoding="utf-8").read()
        self.assertIn("Trade-offs", src)
        self.assertIn("leetspeak", src)

    def test_ingest_blocks_confusable_and_leet_keys(self):
        conn = init_db(":memory:")
        try:
            tx = create_transaction(
                conn, regime="RA12009_IRR", posting_date="2026-11-05",
                mode="Small Value Procurement", drafter_id="staff-01",
                legal_basis_note="Legal officer memo: synthetic")
            for key in ("p\u0430ssword", "p4ssword", "ssh_key", "mfa_code"):
                with self.subTest(key=key.encode("unicode_escape").decode()):
                    with self.assertRaises(core.PolicyBlocked):
                        core.ingest_document(conn, tx, "SUPPORTING_DOC", "synthetic",
                                             {key: "synthetic-not-a-secret"})
            res = core.ingest_document(conn, tx, "SUPPORTING_DOC", "synthetic",
                                       {"token_count": 3, "session_date": "2026-11-05"})
            self.assertTrue(res["document_id"])
        finally:
            conn.close()


class R41PinnedSuperseded(unittest.TestCase):
    """R4-2: a transaction pinned to a superseded ruleset must not mix old
    pinned rules with rules resolved by date."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="procemp-r41-pin-")
        src = _make_old_style_db(os.path.join(self.tmp, "old.db"))
        self.old_tx = src.execute("SELECT * FROM proc_tx").fetchone()["id"]
        dst = os.path.join(self.tmp, "new.db")
        migrate(src, dst)
        src.close()
        self.conn = core._connect(dst)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _warnings(self, tx_id):
        return self.conn.execute(
            "SELECT payload FROM ledger_event WHERE tx_id=? AND "
            "event_type='PINNED_RULESET_SUPERSEDED_WARNING'", (tx_id,)).fetchall()

    def test_pinned_old_rules_lack_the_svp_keys(self):
        tx = core.get_tx(self.conn, self.old_tx)
        pinned = core.resolve_tx_rules(self.conn, tx)
        self.assertNotIn("SVP_CEILING_LGU", pinned["rules"])
        self.assertNotIn("DIRECT_ACQUISITION_MAX", pinned["rules"])
        with self.assertRaises(RuleResolutionError):
            core.get_rule(self.conn, pinned, "SVP_CEILING_LGU")
        by_date = core.resolve_rules(self.conn, tx["posting_date"], tx["regime"])
        self.assertIn("SVP_CEILING_LGU", by_date["rules"])

    def test_draft_chain_with_tx_id_abstains_for_superseded_pin(self):
        import svp_documents
        params = _chain_params(100_000)
        params["tx_id"] = self.old_tx
        with self.assertRaises(RuleResolutionError) as ctx:
            svp_documents.draft_chain(self.conn, params)
        msg = str(ctx.exception)
        self.assertIn("ABSTAIN", msg)
        self.assertIn("LEGAL_OFFICER", msg)
        self.assertIn("must not be mixed", msg)
        self.assertIn("LEGAL_OFFICER_REQUIRED", msg)
        self.assertIn(self.old_tx, msg)

    def test_draft_chain_without_tx_id_and_with_current_pin_still_works(self):
        import svp_documents
        docs, report = svp_documents.draft_chain(self.conn, _chain_params(100_000))
        self.assertTrue(docs)
        tx = create_transaction(
            self.conn, regime="RA12009_IRR", posting_date="2026-11-05",
            mode="Small Value Procurement", drafter_id="staff-01",
            legal_basis_note="Legal officer memo: synthetic")
        params = _chain_params(100_000)
        params["tx_id"] = tx
        docs, report = svp_documents.draft_chain(self.conn, params)
        self.assertTrue(docs)

    def test_guard_helpers(self):
        tx = core.get_tx(self.conn, self.old_tx)
        self.assertTrue(core.pinned_ruleset_superseded(self.conn, tx))
        with self.assertRaises(RuleResolutionError):
            core.assert_pinned_rules_current(self.conn, tx, "a test")
        new_id = create_transaction(
            self.conn, regime="RA12009_IRR", posting_date="2026-11-05",
            mode="Small Value Procurement", drafter_id="staff-01",
            legal_basis_note="Legal officer memo: synthetic")
        new_tx = core.get_tx(self.conn, new_id)
        self.assertFalse(core.pinned_ruleset_superseded(self.conn, new_tx))
        core.assert_pinned_rules_current(self.conn, new_tx, "a test")

    def test_build_checklist_warns_once_and_validate_returns_a_warning(self):
        from checklist_builder import build_checklist, validate_checklist_for_checker
        cl = build_checklist(self.conn, self.old_tx, approved_by="bac-secretariat-01",
                             abc=100_000, procurement_category="goods")
        self.assertEqual(len(self._warnings(self.old_tx)), 1)
        payload = json.loads(self._warnings(self.old_tx)[0]["payload"])
        self.assertEqual(payload["ruleset_id"], "rs-ra12009-2025-02")
        self.assertIn("LEGAL_OFFICER_REQUIRED", payload["note"])
        self.assertEqual(payload["ruleset_version"], core.get_tx(self.conn, self.old_tx)["ruleset_version"])
        self.assertTrue(payload["current_ruleset_id"])
        self.assertNotEqual(payload["current_ruleset_id"], payload["ruleset_id"])
        build_checklist(self.conn, self.old_tx, approved_by="bac-secretariat-01",
                        abc=100_000, procurement_category="goods")
        self.assertEqual(len(self._warnings(self.old_tx)), 1)
        warnings = validate_checklist_for_checker(cl, self.conn, self.old_tx)
        self.assertTrue(any("superseded" in w for w in warnings), warnings)
        self.assertTrue(core.verify_chain(self.conn)["ok"])

    def test_blank_tx_id_is_not_silently_ignored(self):
        import svp_documents
        for bad in ("", 0):
            params = _chain_params(100_000)
            params["tx_id"] = bad
            with self.assertRaises(CoreError):
                svp_documents.draft_chain(self.conn, params)

    def test_warning_for_another_ruleset_does_not_suppress_this_one(self):
        from checklist_builder import build_checklist
        core.append_event(self.conn, self.old_tx, "PINNED_RULESET_SUPERSEDED_WARNING",
                          "system", "SYSTEM", {"ruleset_id": "rs-some-other"})
        build_checklist(self.conn, self.old_tx, approved_by="bac-secretariat-01",
                        abc=100_000, procurement_category="goods")
        ids = [json.loads(r["payload"])["ruleset_id"] for r in self._warnings(self.old_tx)]
        self.assertEqual(sorted(ids), ["rs-ra12009-2025-02", "rs-some-other"])

    def test_current_transaction_gets_no_warning(self):
        from checklist_builder import build_checklist, validate_checklist_for_checker
        new_id = create_transaction(
            self.conn, regime="RA12009_IRR", posting_date="2026-11-05",
            mode="Small Value Procurement", drafter_id="staff-01",
            legal_basis_note="Legal officer memo: synthetic")
        cl = build_checklist(self.conn, new_id, approved_by="bac-secretariat-01",
                             abc=100_000, procurement_category="goods")
        self.assertEqual(len(self._warnings(new_id)), 0)
        self.assertFalse(any("superseded" in w for w in
                             validate_checklist_for_checker(cl, self.conn, new_id)))


class R41Docs(unittest.TestCase):
    def _read(self, name):
        with open(os.path.join(REPO, "procurement-review", name), encoding="utf-8") as fh:
            return fh.read()

    def test_register_covers_migrate_s01_and_the_human_gate(self):
        text = self._read("02-risk-gap-register.md")
        self.assertTrue("migrate()" in text and "crafted source" in text)
        self.assertTrue("negat" in text.lower() and "S-01" in text)
        self.assertTrue("human gate" in text.lower())
        self.assertIn("PINNED_RULESET_SUPERSEDED_WARNING", text)


if __name__ == "__main__":
    unittest.main()
