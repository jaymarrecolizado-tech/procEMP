"""WO-C rev 3 tests. Must fail on the uncommitted WO-C rev 2 tree."""

from __future__ import annotations

import inspect
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core
from core import (
    CoreError, RuleResolutionError, create_transaction, init_db, migrate,
    suggest_regime,
)
from tests.test_wo_c import NEW_SNAP_ID, _make_old_style_db, _snapshot_chunk_rows

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SEED_CORPUS = os.path.join(HERE, "seed_corpus.json")
WORKLIST = os.path.join(
    os.path.dirname(HERE), "procurement-review", "07-readiness-worklist.md")


def _allow(_id, _role):
    return True


def _deny(_id, _role):
    return False


class Rev3New1PinnedRuleset(unittest.TestCase):
    def test_migrated_in_flight_tx_builds_checklist_from_pinned_rules(self):
        from checklist_builder import build_checklist
        tmp = tempfile.mkdtemp(prefix="procemp-woc-r3-n1-")
        try:
            src = _make_old_style_db(os.path.join(tmp, "old.db"))
            old_tx = src.execute("SELECT * FROM proc_tx").fetchone()
            old_ver = old_tx["ruleset_version"]
            old_id = old_tx["ruleset_id"]
            dst = os.path.join(tmp, "new.db")
            migrate(src, dst)
            src.close()
            dstc = core._connect(dst)
            try:
                cl = build_checklist(
                    dstc, old_tx["id"], approved_by="bac-secretariat-01",
                    abc=100_000, procurement_category="goods")
                self.assertEqual(cl["ruleset_version"], old_ver)
                keys = {d["key"] for d in cl["documents"]}
                self.assertIn("philgeps_registration", keys)
                resolved = core.resolve_rules(
                    dstc, old_tx["posting_date"], old_tx["regime"],
                    ruleset_id=old_id,
                    corpus_snapshot_id=old_tx["corpus_snapshot_id"])
                self.assertEqual(resolved["ruleset_id"], old_id)
                new_tx = create_transaction(
                    dstc, regime="RA12009_IRR", posting_date="2026-11-05",
                    mode="Small Value Procurement", drafter_id="staff-01",
                    legal_basis_note="Legal officer memo: synthetic")
                new_row = dstc.execute(
                    "SELECT * FROM proc_tx WHERE id=?", (new_tx,)).fetchone()
                self.assertNotEqual(new_row["ruleset_id"], old_id)
            finally:
                dstc.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_missing_pinned_ruleset_names_repin_and_abstains(self):
        conn = init_db(":memory:")
        try:
            with self.assertRaises(RuleResolutionError) as ctx:
                core.resolve_rules(
                    conn, "2026-11-05", "RA12009_IRR",
                    ruleset_id="rs-missing-pinned-id",
                    corpus_snapshot_id="corpus-missing-pin")
            msg = str(ctx.exception).lower()
            self.assertIn("re-pin", msg)
            self.assertIn("abstain", msg)
        finally:
            conn.close()


class Rev3S01PlatinumGrounding(unittest.TestCase):
    def _raw(self, snippet):
        from extraction import valid_stub_response
        raw = valid_stub_response()
        phil = raw["documents"]["philgeps_registration"]
        phil["fields"]["platinum"] = True
        phil["confidence"]["platinum"] = 0.99
        phil["evidence"]["platinum"] = {"page": 1, "snippet": snippet}
        return raw

    def _pages(self, text):
        return [{"page": 1, "text": text}]

    def test_short_snippet_refused(self):
        from extraction import validate_output, load_schema
        page = "PhilGEPS Platinum Certificate of Registration is attached."
        result = validate_output(
            self._raw("e"), load_schema(), self._pages(page))
        self.assertTrue(any("ungrounded" in u.lower() for u in result.uncertain_fields))
        self.assertNotIn("platinum", result.documents.get("philgeps_registration", {}))

    def test_snippet_without_platinum_refused(self):
        from extraction import validate_output, load_schema
        page = "PhilGEPS certificate of registration is attached for this bidder."
        snippet = "PhilGEPS certificate of registration is"
        result = validate_output(
            self._raw(snippet), load_schema(), self._pages(page))
        self.assertTrue(any("ungrounded" in u.lower() for u in result.uncertain_fields))
        self.assertNotIn("platinum", result.documents.get("philgeps_registration", {}))

    def test_snippet_not_on_page_refused(self):
        from extraction import validate_output, load_schema
        page = "Mayor's permit only, no procurement membership card."
        snippet = "PhilGEPS Platinum Certificate of Registration"
        result = validate_output(
            self._raw(snippet), load_schema(), self._pages(page))
        self.assertTrue(any("ungrounded" in u.lower() for u in result.uncertain_fields))
        self.assertNotIn("platinum", result.documents.get("philgeps_registration", {}))

    def test_valid_platinum_snippet_accepted(self):
        from extraction import validate_output, load_schema
        page = "PhilGEPS Platinum Certificate of Registration is attached."
        snippet = "PhilGEPS Platinum Certificate of Registration"
        result = validate_output(
            self._raw(snippet), load_schema(), self._pages(page))
        self.assertFalse(any("ungrounded" in u.lower() for u in result.uncertain_fields))
        self.assertTrue(result.documents["philgeps_registration"].get("platinum"))


class Rev3S08ConfirmationPath(unittest.TestCase):
    def setUp(self):
        self.conn = init_db(":memory:")
        # Restore the fail-closed module default; do not inject a deny stub
        # that would mask a default-allow mutant.
        if hasattr(core, "set_role_verifier"):
            self._prev = core.set_role_verifier(None)
        else:
            self._prev = None

    def tearDown(self):
        if hasattr(core, "set_role_verifier"):
            core.set_role_verifier(self._prev)
        self.conn.close()

    def test_append_event_confirm_type_refused(self):
        with self.assertRaises(CoreError) as ctx:
            core.append_event(
                self.conn, "SYSTEM", "TRANSITION_POLICY_CONFIRMED",
                "legal-officer-synthetic-01", "LEGAL_OFFICER",
                {"rule_hash": "forged"})
        self.assertIn("confirm", str(ctx.exception).lower())
        n = self.conn.execute(
            "SELECT count(*) c FROM ledger_event "
            "WHERE event_type='TRANSITION_POLICY_CONFIRMED'").fetchone()["c"]
        self.assertEqual(n, 0)

    def test_self_asserted_role_without_verifier_refused(self):
        from core import confirm_transition_policy
        with self.assertRaises(CoreError):
            confirm_transition_policy(
                self.conn, "legal-officer-synthetic-01", "note",
                actor_role="LEGAL_OFFICER")
        st = self.conn.execute(
            "SELECT status FROM transition_policy WHERE id=1").fetchone()["status"]
        self.assertNotEqual(st, "CONFIRMED")

    def test_raw_flip_plus_forged_event_does_not_confirm(self):
        self.conn.execute("UPDATE transition_policy SET status='CONFIRMED' WHERE id=1")
        with self.assertRaises(CoreError):
            core.append_event(
                self.conn, "SYSTEM", "TRANSITION_POLICY_CONFIRMED",
                "legal-officer-synthetic-01", "LEGAL_OFFICER",
                {"rule_hash": "forged", "via": "confirm_transition_policy"})
        out = suggest_regime(self.conn, "2025-03-01", publication_kind="ITB")
        self.assertEqual(out["regime"], "AMBIGUOUS")

    def test_injected_verifier_confirms(self):
        from core import confirm_transition_policy
        ev = confirm_transition_policy(
            self.conn, "legal-officer-synthetic-01", "note",
            actor_role="LEGAL_OFFICER",
            role_verifier=_allow)
        self.assertEqual(ev["event_type"], "TRANSITION_POLICY_CONFIRMED")
        payload = json.loads(self.conn.execute(
            "SELECT payload FROM ledger_event "
            "WHERE event_type='TRANSITION_POLICY_CONFIRMED'").fetchone()["payload"])
        self.assertTrue(payload.get("via") or payload.get("confirm_path")
                        or payload.get("marker"))
        out = suggest_regime(self.conn, "2025-03-01", publication_kind="ITB")
        self.assertEqual(out["regime"], "RA12009_IRR")


class Rev3N11MembershipMatch(unittest.TestCase):
    def test_text_change_is_not_linked_to_active(self):
        tmp = tempfile.mkdtemp(prefix="procemp-woc-r3-n11t-")
        try:
            src = _make_old_style_db(os.path.join(tmp, "old.db"))
            src.execute(
                "UPDATE corpus_chunk SET text='tampered-synthetic-text' "
                "WHERE chunk_id='RA12009-IRR-S34-1'")
            dst = os.path.join(tmp, "new.db")
            migrate(src, dst)
            src.close()
            dstc = core._connect(dst)
            try:
                ids = {r["chunk_id"] for r in _snapshot_chunk_rows(dstc, NEW_SNAP_ID)}
                self.assertNotIn("RA12009-IRR-S34-1", ids)
                row = dstc.execute(
                    "SELECT text, verified FROM corpus_chunk "
                    "WHERE chunk_id='RA12009-IRR-S34-1'").fetchone()
                self.assertEqual(row["text"], "tampered-synthetic-text")
                self.assertEqual(int(row["verified"]), 1)
            finally:
                dstc.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_citation_change_is_not_linked_to_active(self):
        tmp = tempfile.mkdtemp(prefix="procemp-woc-r3-n11c-")
        try:
            src = _make_old_style_db(os.path.join(tmp, "old.db"))
            src.execute(
                "UPDATE corpus_chunk SET section='99.9' "
                "WHERE chunk_id='RA12009-IRR-S34-1'")
            dst = os.path.join(tmp, "new.db")
            migrate(src, dst)
            src.close()
            dstc = core._connect(dst)
            try:
                ids = {r["chunk_id"] for r in _snapshot_chunk_rows(dstc, NEW_SNAP_ID)}
                self.assertNotIn("RA12009-IRR-S34-1", ids)
                row = dstc.execute(
                    "SELECT section, verified FROM corpus_chunk "
                    "WHERE chunk_id='RA12009-IRR-S34-1'").fetchone()
                self.assertEqual(row["section"], "99.9")
                self.assertEqual(int(row["verified"]), 1)
            finally:
                dstc.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_verify_requires_membership_not_just_home_column(self):
        from rag import AsOfRAG
        tmp = tempfile.mkdtemp(prefix="procemp-woc-r3-n11v-")
        try:
            src = _make_old_style_db(os.path.join(tmp, "old.db"))
            dst = os.path.join(tmp, "new.db")
            migrate(src, dst)
            src.close()
            dstc = core._connect(dst)
            try:
                tx = create_transaction(
                    dstc, regime="RA12009_IRR", posting_date="2026-11-05",
                    mode="Small Value Procurement", drafter_id="staff-01",
                    legal_basis_note="Legal officer memo: synthetic")
                rag = AsOfRAG(dstc)
                cit = rag.resolve_citation("IRR RA 12009 Sec. 34.1", tx)
                self.assertTrue(cit.get("verified"), cit)
                home = dstc.execute(
                    "SELECT corpus_snapshot_id FROM corpus_chunk "
                    "WHERE chunk_id=?", (cit["chunk_id"],)).fetchone()
                self.assertNotEqual(home["corpus_snapshot_id"],
                                    dstc.execute("SELECT corpus_snapshot_id FROM proc_tx "
                                                 "WHERE id=?", (tx,)).fetchone()["corpus_snapshot_id"])
                ok, reason = rag.verify(cit, tx)
                self.assertTrue(ok, reason)
            finally:
                dstc.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_build_snapshot_does_not_overwrite_or_relink_verified(self):
        from rag import AsOfRAG
        conn = init_db(":memory:")
        try:
            before = conn.execute(
                "SELECT text, verified FROM corpus_chunk "
                "WHERE chunk_id='RA12009-IRR-S34-1'").fetchone()
            self.assertEqual(int(before["verified"]), 1)
            rag = AsOfRAG(conn)
            rag.build_snapshot(
                "corpus-synthetic-overwrite", "RA12009_IRR@synthetic",
                "RA12009_IRR", [{
                    "chunk_id": "RA12009-IRR-S34-1",
                    "law": "IRR of RA 12009", "issuance_no": "synthetic",
                    "section": "34.1", "effective_from": "2027-01-01",
                    "source_url": "https://www.gppb.gov.ph",
                    "text": "synthetic overwrite of a verified row",
                    "verified": True,
                }], approver="legal-officer-01")
            after = conn.execute(
                "SELECT text, verified FROM corpus_chunk "
                "WHERE chunk_id='RA12009-IRR-S34-1'").fetchone()
            self.assertEqual(after["text"], before["text"])
            self.assertEqual(int(after["verified"]), 1)
            mem = conn.execute(
                "SELECT 1 FROM corpus_chunk_membership WHERE chunk_id=? "
                "AND corpus_snapshot_id=?",
                ("RA12009-IRR-S34-1", "corpus-synthetic-overwrite"),
            ).fetchone()
            self.assertIsNone(mem)
        finally:
            conn.close()


class Rev3N12MigrateMembership(unittest.TestCase):
    def test_membership_is_in_migrate_tables_and_reconcile(self):
        self.assertIn("corpus_chunk_membership", core.MIGRATE_TABLES)
        tmp = tempfile.mkdtemp(prefix="procemp-woc-r3-n12-")
        try:
            a = os.path.join(tmp, "a.db")
            b = os.path.join(tmp, "b.db")
            init_db(a, seed=True).close()
            shutil.copy2(a, b)
            ca, cb = core._connect(a), core._connect(b)
            try:
                rec = core.reconcile_table_counts(ca, cb)
                self.assertIn("corpus_chunk_membership", rec["counts"])
                cb.execute(
                    "DELETE FROM corpus_chunk_membership WHERE chunk_id=("
                    "SELECT chunk_id FROM corpus_chunk_membership LIMIT 1)")
                rec2 = core.reconcile_table_counts(ca, cb)
                self.assertFalse(rec2["ok"], rec2)
            finally:
                ca.close()
                cb.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class Rev3N10EffectiveFromDrift(unittest.TestCase):
    def test_legacy_effective_from_kept_and_logged(self):
        tmp = tempfile.mkdtemp(prefix="procemp-woc-r3-n10-")
        try:
            src = _make_old_style_db(os.path.join(tmp, "old.db"))
            before = src.execute(
                "SELECT effective_from FROM corpus_chunk "
                "WHERE chunk_id='RA12009-IRR-S34-1'").fetchone()["effective_from"]
            self.assertEqual(before, "2025-02-01")
            dst = os.path.join(tmp, "new.db")
            migrate(src, dst)
            src.close()
            dstc = core._connect(dst)
            try:
                after = dstc.execute(
                    "SELECT effective_from FROM corpus_chunk "
                    "WHERE chunk_id='RA12009-IRR-S34-1'").fetchone()["effective_from"]
                self.assertEqual(after, "2025-02-01")
                rows = dstc.execute(
                    "SELECT payload FROM ledger_event WHERE event_type IN "
                    "('CORPUS_CHUNK_EFFECTIVE_FROM_DRIFT',"
                    " 'CORPUS_EFFECTIVE_FROM_DRIFT')"
                ).fetchall()
                self.assertGreaterEqual(len(rows), 1)
                blob = " ".join(r["payload"] for r in rows)
                self.assertIn("RA12009-IRR-S34-1", blob)
                self.assertIn("2025-02-01", blob)
            finally:
                dstc.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class Rev3N13SeedDocs(unittest.TestCase):
    def test_seed_note_requires_new_id_on_text_change(self):
        with open(SEED_CORPUS, encoding="utf-8") as fh:
            note = json.load(fh)["source_note"].lower()
        self.assertIn("chunk_id", note)
        self.assertIn("snapshot", note)
        self.assertTrue(
            "new chunk_id" in note or "new `chunk_id`" in note
            or "new chunk id" in note)
        with open(WORKLIST, encoding="utf-8") as fh:
            body = fh.read().lower()
        self.assertIn("chunk_id", body)
        self.assertTrue("new chunk_id" in body or "new `chunk_id`" in body
                        or "changing seed text" in body)


class Rev3LowItems(unittest.TestCase):
    def test_hard_violations_by_code_not_message(self):
        from svp_documents import _hard_violations
        rewritten = [{"code": "SVP_CEILING_EXCEEDED",
                      "message": "totally different wording"}]
        hard = _hard_violations(rewritten)
        self.assertTrue(hard)
        decoy = [{"code": "SOFT_DATE",
                  "message": "ABC 1 exceeds the applicable SVP ceiling of 0"}]
        self.assertEqual(_hard_violations(decoy), [])

    def test_bypass_note_allowed_password_blocked(self):
        from core import ingest_document, PolicyBlocked
        conn = init_db(":memory:")
        try:
            tx = create_transaction(
                conn, regime="RA12009_IRR", posting_date="2026-11-05",
                mode="Competitive Bidding", award_criterion="LCRB",
                drafter_id="staff-01",
                legal_basis_note="Legal officer memo: synthetic")
            doc = ingest_document(
                conn, tx, "SUPPORTING_DOC", "notes",
                {"bypass_note": "synthetic reviewer note", "filename": "n.pdf"})
            self.assertTrue(doc["document_id"])
            for meta in (
                {"password": "x"},
                {"secret": "x"},
                {"token": "x"},
                {"api_key": "x"},
                {"BID_PASSWORD": "x"},
            ):
                with self.subTest(meta=meta):
                    with self.assertRaises(PolicyBlocked):
                        ingest_document(conn, tx, "SUPPORTING_DOC", "x", meta)
        finally:
            conn.close()

    def test_chmod_0600_after_close_before_replace(self):
        src = inspect.getsource(core.migrate)
        close_at = src.rfind("target.close()")
        chmod_at = src.rfind("os.chmod(tmp_path, 0o600)")
        replace_at = src.find("os.replace(tmp_path, target_path)")
        self.assertGreater(close_at, 0)
        self.assertGreater(chmod_at, close_at)
        self.assertGreater(replace_at, chmod_at)
        self.assertEqual(
            stat.S_IMODE(0o600), 0o600)


if __name__ == "__main__":
    unittest.main()
