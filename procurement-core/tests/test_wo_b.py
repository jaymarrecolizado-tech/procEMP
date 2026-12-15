"""WO-B acceptance tests. Must fail on WO-A rev 3 and pass after WO-B."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core
from core import CoreError, create_transaction, init_db, load_seed, migrate, suggest_regime
from rag import AsOfRAG, verify_corpus_integrity
from readiness_report import audit_corpus, build_report, render_markdown

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SEED_CORPUS = os.path.join(HERE, "seed_corpus.json")

NEW_CHUNK_IDS = [
    "RA12009-IRR-S32-1", "RA12009-IRR-S32-2", "RA12009-IRR-S32-3",
    "RA12009-IRR-S34-2", "RA12009-IRR-S113-3", "RA12009-IRR-S117",
    "GPPB-CIRC-01-2025-S2-2", "GPPB-CIRC-01-2025-S2-3",
    "GPPB-CIRC-01-2025-S4-2", "GPPB-CIRC-01-2025-S4-3",
    "GPPB-CIRC-01-2025-S5-1", "GPPB-CIRC-01-2025-S5-2-1",
    "GPPB-CIRC-01-2025-S5-3-1", "GPPB-CIRC-01-2025-S5-4",
    "GPPB-CIRC-01-2025-S8",
    "GPPB-CIRC-06-2026-S3-3", "GPPB-CIRC-06-2026-S3-5",
    "GPPB-CIRC-06-2026-S4-2", "GPPB-CIRC-06-2026-S4-3",
    "GPPB-CIRC-06-2026-S4-3-1", "GPPB-CIRC-06-2026-S4-3-2",
    "GPPB-CIRC-06-2026-S4-3-3", "GPPB-CIRC-06-2026-S4-3-4",
    "GPPB-CIRC-06-2026-S4-3-5", "GPPB-CIRC-06-2026-S4-3-6",
    "GPPB-CIRC-06-2026-S4-3-7", "GPPB-CIRC-06-2026-S7",
    "GPPB-CIRC-06-2026-S4-7-SVP-ROW-TRANSCRIBED",
    "GPPB-RES-12-2025-S1", "GPPB-RES-12-2025-S5",
    "GPPB-RES-12-2025-ANNEX-A-DECISION-TREE",
]

EXPECTED_SHA256 = {
    "RA12009-IRR-S32-1": "34e7f152b3a98f64c903ea9b7f6f43e74bc9b7e9af1a85c5a163e0567a266892",
    "RA12009-IRR-S32-2": "c010035a00e710ee358667cffdebab7f8fcfa99535d973a7b4baa82eaed4b37a",
    "RA12009-IRR-S32-3": "ba143a3f196b570e88df8e5f588d1799e2e8d10a85243f17059b48de85a30782",
    "RA12009-IRR-S34-2": "0a505e14599f0dfe40d83dc999d9064d1392614d4a6fa8f56509443be6d22fd7",
    "RA12009-IRR-S113-3": "9098325d9ccb1eba312954b4182ce19f9d670b87767796c4f5207c95662dfd99",
    "RA12009-IRR-S117": "70951de5928769738af2e98990d7ccbd216027f4fc8bfe61198b1cd4f7c3983e",
    "GPPB-CIRC-01-2025-S2-2": "7055ef1e91b75d50c8d078a184be28913f1d4615ef36126bd3032a46819a6453",
    "GPPB-CIRC-01-2025-S2-3": "79ca594cb0e4fd147c585f78ef1413d6228f5bd822e8faed29dfc14345f0e581",
    "GPPB-CIRC-01-2025-S4-2": "007d454f9ca36dc04bf594e51bffbeb282345c08799df91c46cf2d9305f15606",
    "GPPB-CIRC-01-2025-S4-3": "56fdfe09232399924a011860925fc20965608f9323590b2a5fbcac68af78120a",
    "GPPB-CIRC-01-2025-S5-1": "4dee494f364f87a0a66963667732b30124d59186c5fb0037a1c9b907cf5c3a51",
    "GPPB-CIRC-01-2025-S5-2-1": "a23b1675924d1ce896b626fe99438ec0c3808e97e5cf2f556d05d541b961ca1a",
    "GPPB-CIRC-01-2025-S5-3-1": "b3f9170b958e92dd7737c391765229b2174d222fb1ba5375f68f379583807834",
    "GPPB-CIRC-01-2025-S5-4": "aeed7245b6c3d05329523554553babcedd4167cb529c925bc48d73b515d5c7cf",
    "GPPB-CIRC-01-2025-S8": "ebd39162afd0898296a66fb39bc21a7645461f6cfb739af8a22845e8bdbec752",
    "GPPB-CIRC-06-2026-S3-3": "274ec79f82ceaf0ceda77372017a83902ec6563d0d7820db1f9bcc0f45b9905b",
    "GPPB-CIRC-06-2026-S3-5": "7c5ff26a4654764ec2dae1cb1e6f8be6177e6d2f199e9b78419b00bc8903c49a",
    "GPPB-CIRC-06-2026-S4-2": "596565348fd7a5476ed160df4099e0f83e26685ff43ff30b2488a6c40cc3bd29",
    "GPPB-CIRC-06-2026-S4-3": "09856dd1d87854c0b95670f2a97f42304a9ff0bd4cc4e7f874028a16726f582a",
    "GPPB-CIRC-06-2026-S4-3-1": "2408d50c7363f6ab444c3c4cef8bf92a64fb7c3216aca7253a6efad9055d4d39",
    "GPPB-CIRC-06-2026-S4-3-2": "5fd89d58d38b4ef6515d2b376ae04ddb397872578d4d32da8a7b0522d9f2b7d8",
    "GPPB-CIRC-06-2026-S4-3-3": "fc9e6ba649fb2070e5041825137372d5ba370e4047b2ce128baad8dd337e0c69",
    "GPPB-CIRC-06-2026-S4-3-4": "c738110ebe1ec61b0e62cc575aacdca9700776732415c638ba7606355641a999",
    "GPPB-CIRC-06-2026-S4-3-5": "ab3bac0124d630c0127f6eb2cc2cdfdd5105456b20b20e83ba50d90b03b807b9",
    "GPPB-CIRC-06-2026-S4-3-6": "ef4396c466f051d193d420eb53864c5b161aabc4b549f7b5f6af6d5844ff5d65",
    "GPPB-CIRC-06-2026-S4-3-7": "db75c1ad9ef5bdeddc7a3bcc975ef9ba08d9b0e5638574dd42ce38a66c30a8f2",
    "GPPB-CIRC-06-2026-S7": "3fb1470dff7bb6c3a2907138e4335b16d1e26ae8b9812fb647f7f7c87e065e24",
    "GPPB-CIRC-06-2026-S4-7-SVP-ROW-TRANSCRIBED": "79dd4cb5592d19f45e93778d496439038a4864add5b60b414cefbee0240268b3",
    "GPPB-RES-12-2025-S1": "1c3f1bd4bd9f7638ac025397012e2041ad70fb0490f26481ebdc669f2e76d64d",
    "GPPB-RES-12-2025-S5": "3d0b205f47b007455414b30ed496bbdbc4334bc21d945ea39e0bdcbcbfb114db",
    "GPPB-RES-12-2025-ANNEX-A-DECISION-TREE": "75ccbd6108e4d3973dd3cf8f9089bf6b6a1ebb8182b21d609867b8cdb3d26614",
}

SEC_51 = (
    "RA No. 9184 and its IRR shall be applicable in all procurement projects "
    "published prior to the effectivity of the IRR of RA No. 12009 "
    "(i.e., 25 February 2025)."
)


def _tx(conn, **kw):
    params = dict(
        regime="RA12009_IRR", posting_date="2026-11-05",
        mode="Small Value Procurement",
        drafter_id="staff-01",
        legal_basis_note="Legal officer memo: RA 12009 applies (synthetic WO-B fixture)",
    )
    params.update(kw)
    return create_transaction(conn, **params)


def _seed_chunks():
    with open(SEED_CORPUS, encoding="utf-8") as fh:
        return json.load(fh)["chunks"]


# ---------------------------------------------------------------- Fix 1


class Fix1CorpusChunks(unittest.TestCase):
    def test_all_new_chunk_ids_present_with_metadata(self):
        by_id = {c["chunk_id"]: c for c in _seed_chunks()}
        for cid in NEW_CHUNK_IDS:
            self.assertIn(cid, by_id, cid)
            chunk = by_id[cid]
            self.assertEqual(chunk["regime"], "RA12009_IRR", cid)
            self.assertFalse(chunk["verified"], cid)
            self.assertTrue(chunk.get("source_url"), cid)
            self.assertIsNone(chunk.get("effective_to"))
            self.assertIsNone(chunk.get("supersedes"))
        self.assertEqual(by_id["RA12009-IRR-S32-1"]["effective_from"], "2025-02-25")
        self.assertEqual(by_id["GPPB-CIRC-01-2025-S5-1"]["effective_from"], "2025-09-18")
        self.assertEqual(by_id["GPPB-CIRC-06-2026-S4-3-2"]["effective_from"], "2026-07-04")
        self.assertEqual(by_id["GPPB-RES-12-2025-S1"]["effective_from"], "2025-11-25")
        self.assertIn("gppb.gov.ph", by_id["RA12009-IRR-S32-1"]["source_url"])

    def test_sha256_table_matches_and_integrity_ok(self):
        by_id = {c["chunk_id"]: c for c in _seed_chunks()}
        for cid, digest in EXPECTED_SHA256.items():
            text = by_id[cid]["text"]
            got = hashlib.sha256(text.encode("utf-8")).hexdigest()
            self.assertEqual(got, digest, cid)
        conn = init_db(":memory:")
        try:
            self.assertTrue(verify_corpus_integrity(conn)["ok"])
        finally:
            conn.close()

    def test_new_chunks_are_uncitable(self):
        conn = init_db(":memory:")
        try:
            tx = _tx(conn)
            rag = AsOfRAG(conn)
            by_id = {c["chunk_id"]: c for c in _seed_chunks()}
            for cid in NEW_CHUNK_IDS:
                citation = rag.resolve_citation(
                    f"{by_id[cid]['law']} Sec. {by_id[cid]['section']}", tx)
                self.assertFalse(citation.get("verified"), cid)
                self.assertNotEqual(citation.get("chunk_id"), cid)
        finally:
            conn.close()

    def test_existing_irr_citation_still_resolves(self):
        conn = init_db(":memory:")
        try:
            tx = _tx(conn)
            citation = AsOfRAG(conn).resolve_citation(
                "IRR RA 12009 Sec. 59.1 / ITB checklist", tx)
            self.assertTrue(citation["verified"])
            self.assertEqual(citation["chunk_id"], "RA12009-IRR-S59-1")
        finally:
            conn.close()

    def test_issuance_disambiguates_section_4_3(self):
        conn = init_db(":memory:")
        try:
            conn.execute(
                "UPDATE corpus_chunk SET verified=1 WHERE chunk_id IN (?,?)",
                ("GPPB-CIRC-01-2025-S4-3", "GPPB-CIRC-06-2026-S4-3"),
            )
            tx = _tx(conn)
            rag = AsOfRAG(conn)
            c06 = rag.resolve_citation("GPPB Circular 06-2026 §4.3", tx)
            self.assertTrue(c06["verified"], c06)
            self.assertEqual(c06["chunk_id"], "GPPB-CIRC-06-2026-S4-3")
            c01 = rag.resolve_citation("GPPB Circular 01-2025 §4.3", tx)
            self.assertTrue(c01["verified"], c01)
            self.assertEqual(c01["chunk_id"], "GPPB-CIRC-01-2025-S4-3")
            bare = rag.resolve_citation("§4.3", tx)
            self.assertFalse(bare["verified"], bare)
            self.assertIn("ambiguous", (bare.get("reason") or "").lower())
        finally:
            conn.close()

    def test_source_text_missing_never_resolves_even_if_verified(self):
        conn = init_db(":memory:")
        try:
            conn.execute(
                "UPDATE corpus_chunk SET verified=1 WHERE chunk_id=?",
                ("GPPB-RES-12-2025-ANNEX-A-DECISION-TREE",),
            )
            tx = _tx(conn)
            citation = AsOfRAG(conn).resolve_citation(
                "GPPB Resolution 12-2025 Annex A", tx)
            self.assertFalse(citation.get("verified"), citation)
            self.assertNotEqual(
                citation.get("chunk_id"),
                "GPPB-RES-12-2025-ANNEX-A-DECISION-TREE")
        finally:
            conn.close()

    def test_readiness_lists_source_text_missing(self):
        report = audit_corpus()
        missing = report.get("source_text_missing") or []
        ids = [c.get("chunk_id") if isinstance(c, dict) else c for c in missing]
        self.assertIn("GPPB-RES-12-2025-ANNEX-A-DECISION-TREE", ids)
        md = render_markdown(build_report())
        self.assertIn("source text missing", md.lower())


# ---------------------------------------------------------------- Fix 2


class Fix2TransitionRule(unittest.TestCase):
    def setUp(self):
        self.conn = init_db(":memory:")
        self._prev_verifier = core.set_role_verifier(lambda i, r: True)

    def tearDown(self):
        core.set_role_verifier(self._prev_verifier)
        self.conn.close()

    def test_T2_1_before_cutoff_rfq_proposed_legacy_ambiguous(self):
        out = suggest_regime(self.conn, "2025-02-24", publication_kind="RFQ")
        self.assertEqual(out["proposed_regime"], "RA9184_2016IRR")
        self.assertEqual(out["decision"], "PROPOSED")
        self.assertEqual(out["regime"], "AMBIGUOUS")
        self.assertTrue(out["requires_human_confirmation"])
        self.assertIn("awaiting legal officer confirmation", out["reason"].lower())

    def test_T2_2_after_cutoff_rfq_proposed_ra12009(self):
        out = suggest_regime(self.conn, "2025-02-26", publication_kind="RFQ")
        self.assertEqual(out["proposed_regime"], "RA12009_IRR")
        self.assertEqual(out["decision"], "PROPOSED")
        self.assertEqual(out["regime"], "AMBIGUOUS")

    def test_T2_3_on_cutoff_abstain(self):
        out = suggest_regime(self.conn, "2025-02-25", publication_kind="RFQ")
        self.assertEqual(out["decision"], "ABSTAIN")
        self.assertIsNone(out.get("proposed_regime"))
        self.assertIn("boundar", (out.get("reason") or "").lower())

    def test_T2_4_invalid_dates_abstain(self):
        for bad in (None, "", "2025-2-25", "20250225", "2025-W09-2",
                    "25/02/2025", "2025-02-30", 20250225, "2026-13-01"):
            with self.subTest(bad=bad):
                out = suggest_regime(self.conn, bad, publication_kind="RFQ")
                self.assertEqual(out["decision"], "ABSTAIN", out)

    def test_T2_5_publication_kind_required(self):
        for kind in (None, "DIRECT_ACQUISITION", ""):
            with self.subTest(kind=kind):
                out = suggest_regime(self.conn, "2025-03-01", publication_kind=kind)
                self.assertEqual(out["decision"], "ABSTAIN", out)
                reason = (out.get("reason") or "").lower()
                self.assertTrue("2.3" in reason or "5.1" in reason or "no" in reason)

    def test_T2_6_prior_publication_dates(self):
        mixed = suggest_regime(
            self.conn, "2025-03-01", publication_kind="RFQ",
            prior_publication_dates=["2025-02-10"])
        self.assertEqual(mixed["decision"], "ABSTAIN", mixed)
        all_before = suggest_regime(
            self.conn, "2025-02-20", publication_kind="RFQ",
            prior_publication_dates=["2025-02-10"])
        self.assertEqual(all_before["decision"], "PROPOSED")
        self.assertEqual(all_before["proposed_regime"], "RA9184_2016IRR")
        all_after = suggest_regime(
            self.conn, "2025-03-10", publication_kind="ITB",
            prior_publication_dates=["2025-03-01"])
        self.assertEqual(all_after["proposed_regime"], "RA12009_IRR")
        bad_prior = suggest_regime(
            self.conn, "2025-03-01", publication_kind="RFQ",
            prior_publication_dates=["20250225"])
        self.assertEqual(bad_prior["decision"], "ABSTAIN")

    def test_T2_7_transitory_end_never_routes(self):
        for d in ("2028-05-14", "2028-05-15", "2028-05-16", "2030-01-01"):
            with self.subTest(d=d):
                out = suggest_regime(self.conn, d, publication_kind="RFQ")
                self.assertEqual(out["proposed_regime"], "RA12009_IRR", d)
        early = suggest_regime(self.conn, "2024-08-12", publication_kind="REI")
        self.assertEqual(early["proposed_regime"], "RA9184_2016IRR")

    def test_T2_8_confirm_transition_policy(self):
        from core import confirm_transition_policy
        with self.assertRaises(CoreError):
            confirm_transition_policy(self.conn, "", "note")
        with self.assertRaises(CoreError):
            confirm_transition_policy(self.conn, "officer", "")
        confirm_transition_policy(
            self.conn, "legal-officer-synthetic-01", "synthetic test confirmation",
            actor_role="LEGAL_OFFICER")
        out = suggest_regime(self.conn, "2025-02-26", publication_kind="RFQ")
        self.assertEqual(out["regime"], out["proposed_regime"])
        self.assertEqual(out["regime"], "RA12009_IRR")
        abstain = suggest_regime(self.conn, "2025-02-25", publication_kind="RFQ")
        self.assertEqual(abstain["regime"], "AMBIGUOUS")
        n_before = self.conn.execute(
            "SELECT count(*) c FROM ledger_event "
            "WHERE event_type='TRANSITION_POLICY_CONFIRMED'").fetchone()["c"]
        confirm_transition_policy(
            self.conn, "legal-officer-synthetic-01", "synthetic test confirmation",
            actor_role="LEGAL_OFFICER")
        n_after = self.conn.execute(
            "SELECT count(*) c FROM ledger_event "
            "WHERE event_type='TRANSITION_POLICY_CONFIRMED'").fetchone()["c"]
        self.assertGreaterEqual(n_after, n_before)

    def test_T2_9_load_seed_preserves_confirmed_unless_rule_changed(self):
        from core import confirm_transition_policy
        confirm_transition_policy(
            self.conn, "legal-officer-synthetic-01", "synthetic test confirmation",
            actor_role="LEGAL_OFFICER")
        load_seed(self.conn)
        row = self.conn.execute(
            "SELECT status FROM transition_policy WHERE id=1").fetchone()
        self.assertEqual(row["status"], "CONFIRMED")
        self.conn.execute(
            "UPDATE transition_policy SET note=? WHERE id=1",
            ("tampered-hash-should-reset",))
        load_seed(self.conn)
        row = self.conn.execute(
            "SELECT status FROM transition_policy WHERE id=1").fetchone()
        self.assertEqual(row["status"], "PROPOSED_PENDING_LEGAL_OFFICER")

    def test_T2_10_create_transaction_still_requires_explicit_regime(self):
        with self.assertRaises(CoreError):
            create_transaction(
                self.conn, regime="RA12009_IRR", posting_date="2026-11-05",
                mode="Small Value Procurement", drafter_id="staff-01",
                legal_basis_note="")
        with self.assertRaises(TypeError):
            create_transaction(
                self.conn, posting_date="2026-11-05",
                mode="Small Value Procurement", drafter_id="staff-01",
                legal_basis_note="x")
        tx = create_transaction(
            self.conn, regime="RA9184_2016IRR", posting_date="2025-03-01",
            mode="Small Value Procurement", drafter_id="staff-01",
            legal_basis_note="Legal officer chose RA 9184 contrary to suggestion (synthetic)")
        self.assertTrue(tx)

    def test_T2_11_seed_policy_json(self):
        with open(os.path.join(HERE, "seed_rules.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        pol = data["transition_policy"]
        self.assertNotEqual(pol["status"], "CONFIRMED")
        self.assertEqual(pol["status"], "PROPOSED_PENDING_LEGAL_OFFICER")
        note = pol["note"]
        parsed = json.loads(note) if isinstance(note, str) else note
        self.assertEqual(parsed["approved_by"], "LEGAL_OFFICER_REQUIRED")
        self.assertEqual(parsed["cutoff_date"], "2025-02-25")
        self.assertIn(SEC_51, json.dumps(parsed, ensure_ascii=False))
        self.assertTrue(parsed["compliance_runway_not_regime_switch"])
        for rs in data["rulesets"]:
            self.assertEqual(rs["approved_by"], "LEGAL_OFFICER_REQUIRED")

    def test_T2_12_suggest_regime_is_read_only_and_clockless(self):
        before = {}
        for (name,) in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"):
            before[name] = self.conn.execute(
                f"SELECT count(*) c FROM {name}").fetchone()["c"]
        ledger = self.conn.execute("SELECT count(*) c FROM ledger_event").fetchone()["c"]

        def boom(*a, **k):
            raise AssertionError("clock was read")

        with mock.patch("core.now", boom), mock.patch("core.datetime", boom):
            suggest_regime(self.conn, "2025-03-01", publication_kind="RFQ")
        after_ledger = self.conn.execute(
            "SELECT count(*) c FROM ledger_event").fetchone()["c"]
        self.assertEqual(after_ledger, ledger)
        for name, n in before.items():
            self.assertEqual(
                self.conn.execute(f"SELECT count(*) c FROM {name}").fetchone()["c"],
                n, name)

    def test_T2_13_readiness_and_migrate_confirmed(self):
        report = build_report()
        self.assertFalse(report["rules"]["transition_policy_confirmed"])
        text = " ".join(report["blockers"]).lower()
        self.assertIn("circular 01-2025", text)
        self.assertIn("legal officer", text)
        from core import confirm_transition_policy
        confirm_transition_policy(
            self.conn, "legal-officer-synthetic-01", "synthetic test confirmation",
            actor_role="LEGAL_OFFICER")
        tmp = tempfile.mkdtemp(prefix="procemp-wob-mig-")
        target = os.path.join(tmp, "dst.db")
        try:
            report = migrate(self.conn, target)
            self.assertTrue(report["ok"], report)
            dst = core._connect(target)
            try:
                row = dst.execute(
                    "SELECT status FROM transition_policy WHERE id=1").fetchone()
                self.assertEqual(row["status"], "CONFIRMED")
            finally:
                dst.close()
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- Fix 3


class Fix3FormFlags(unittest.TestCase):
    def setUp(self):
        self.conn = init_db(":memory:")
        self.tx = _tx(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_flags_loaded_and_labelled(self):
        from forms import list_forms
        forms = {f["code"]: f for f in list_forms(self.conn)}
        not_yet = {"RFQ_REI", "ABSTRACT_OF_BIDS", "NOTICE_OF_AWARD", "NOTICE_POST_QUAL"}
        legacy = {"PROCUREMENT_MONITORING_REPORT", "BLACKLISTING_ORDER", "SUSPENSION_ORDER"}
        for code in not_yet:
            self.assertTrue(forms[code].get("not_yet_issued"), code)
            self.assertIn("NOT YET ISSUED BY GPPB", forms[code].get("label", ""))
        for code in legacy:
            self.assertTrue(forms[code].get("legacy_template"), code)
            self.assertIn("LEGACY RA 9184 TEMPLATE", forms[code].get("label", ""))
        self.assertTrue(forms["PR"]["not_yet_issued"])
        self.assertEqual(forms["PR"]["classification"], "NO_GPPB_TEMPLATE")
        self.assertTrue(forms["BAC_RESOLUTION"]["not_yet_issued"])
        flagged = {c for c, f in forms.items()
                   if f.get("not_yet_issued") or f.get("legacy_template")}
        self.assertEqual(
            flagged, not_yet | legacy | {"PR", "BAC_RESOLUTION"})
        self.assertEqual(len(forms), 38)

    def test_register_refuses_not_yet_issued_allows_legacy_and_standard(self):
        from forms import register_official_form
        with self.assertRaises(CoreError) as ctx:
            register_official_form(self.conn, "RFQ_REI", "abc", "v1", "officer")
        self.assertIn("no official body", str(ctx.exception).lower())
        register_official_form(
            self.conn, "APP", "hash-std", "v1", "officer-synthetic")
        register_official_form(
            self.conn, "BLACKLISTING_ORDER", "hash-leg", "v1", "officer-synthetic")
        from forms import list_forms
        forms = {f["code"]: f for f in list_forms(self.conn)}
        self.assertTrue(forms["APP"]["official_body_registered"])
        self.assertIn("LEGACY RA 9184 TEMPLATE", forms["BLACKLISTING_ORDER"]["label"])
        self.assertIn("NOT AN RA 12009 FORM", forms["BLACKLISTING_ORDER"]["label"])

    def test_for_release_refused_even_if_verified_forced(self):
        from forms import render_draft
        self.conn.execute(
            "UPDATE form_registry SET verified=1, body_available=1 WHERE code='RFQ_REI'")
        fields = {
            "approved_by": "bac-secretariat-01",
            "values": {"pr_number": "PR-1", "item_description": "x",
                       "abc": "1", "submission_deadline": "2026-11-20"},
            "source_refs": {k: "synthetic" for k in (
                "pr_number", "item_description", "abc", "submission_deadline")},
        }
        with self.assertRaises(CoreError):
            render_draft(self.conn, self.tx, "RFQ_REI", fields, for_release=True)
        draft = render_draft(self.conn, self.tx, "RFQ_REI", fields)
        self.assertIn("NOT YET ISSUED", draft["body"])

    def test_legacy_draft_banner(self):
        from forms import register_official_form, render_draft
        register_official_form(
            self.conn, "SUSPENSION_ORDER", "h", "v1", "officer-synthetic")
        fields = {
            "approved_by": "bac-secretariat-01",
            "values": {"subject_name": "synthetic", "reason": "synthetic"},
            "source_refs": {"subject_name": "synthetic", "reason": "synthetic"},
        }
        draft = render_draft(
            self.conn, self.tx, "SUSPENSION_ORDER", fields, for_release=True)
        self.assertIn("LEGACY RA 9184 TEMPLATE", draft["body"])

    def test_old_schema_upgrade_and_migrate_checksum(self):
        tmp = tempfile.mkdtemp(prefix="procemp-wob-forms-")
        src_path = os.path.join(tmp, "old.db")
        try:
            src = init_db(src_path, seed=True)
            cols = [r[1] for r in src.execute("PRAGMA table_info(form_registry)")]
            self.assertIn("not_yet_issued", cols)
            src.close()
            target = os.path.join(tmp, "dst.db")
            src = core._connect(src_path)
            report = migrate(src, target)
            self.assertTrue(report["ok"], report)
            src.close()
            dst = core._connect(target)
            dst.execute("UPDATE form_registry SET note='tampered' WHERE code='APP'")
            src2 = core._connect(src_path)
            rec = core.reconcile_table_counts(src2, dst)
            self.assertFalse(rec["ok"], rec)
            src2.close()
            dst.close()
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)

    def test_readiness_lists_form_groups(self):
        report = build_report()
        self.assertEqual(len(report["forms"]["forms_not_yet_issued"]), 6)
        self.assertEqual(len(report["forms"]["forms_legacy_template"]), 3)
        md = render_markdown(report)
        self.assertIn("not yet issued", md.lower())
        self.assertIn("legacy", md.lower())

    def test_schema_pg_has_columns(self):
        pg = open(os.path.join(HERE, "schema_pg.sql"), encoding="utf-8").read()
        self.assertIn("not_yet_issued", pg)
        self.assertIn("legacy_template", pg)


# ---------------------------------------------------------------- Fix 4


class Fix4ModelConfig(unittest.TestCase):
    def _clear(self):
        for k in ("PROCEMP_MODEL_TIER", "PROCEMP_EXTRACTION_MODEL",
                  "PROCEMP_EMBEDDING_MODEL", "PROCEMP_MODEL_VERSION_LABEL"):
            os.environ.pop(k, None)

    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in (
            "PROCEMP_MODEL_TIER", "PROCEMP_EXTRACTION_MODEL",
            "PROCEMP_EMBEDDING_MODEL", "PROCEMP_MODEL_VERSION_LABEL")}
        self._clear()

    def tearDown(self):
        self._clear()
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_tier_defaults(self):
        from model_config import get_extraction_model
        self.assertEqual(get_extraction_model(), "qwen3.5:9b")
        os.environ["PROCEMP_MODEL_TIER"] = "laptop"
        self.assertEqual(get_extraction_model(), "qwen3.5:4b")
        os.environ["PROCEMP_MODEL_TIER"] = "cpu"
        self.assertEqual(get_extraction_model(), "qwen3.5:2b")

    def test_env_and_argument_precedence(self):
        from model_config import get_extraction_model
        os.environ["PROCEMP_MODEL_TIER"] = "cpu"
        os.environ["PROCEMP_EXTRACTION_MODEL"] = "explicit-env-model"
        self.assertEqual(get_extraction_model(), "explicit-env-model")
        self.assertEqual(get_extraction_model("cli-model"), "cli-model")

    def test_invalid_tier_and_blank_env(self):
        from model_config import get_extraction_model
        os.environ["PROCEMP_MODEL_TIER"] = "phone"
        with self.assertRaises(CoreError):
            get_extraction_model()
        os.environ["PROCEMP_MODEL_TIER"] = "desktop"
        os.environ["PROCEMP_EXTRACTION_MODEL"] = "   "
        self.assertEqual(get_extraction_model(), "qwen3.5:9b")

    def test_embedding_default_and_override(self):
        from model_config import get_embedding_model
        self.assertEqual(get_embedding_model(), "qwen3-embedding:0.6b")
        os.environ["PROCEMP_EMBEDDING_MODEL"] = "local-embedder"
        self.assertEqual(get_embedding_model(), "local-embedder")

    def test_label_is_not_finetune(self):
        from model_config import get_model_version_label
        label = get_model_version_label()
        self.assertNotIn("-ft-", label)
        self.assertTrue(label)

    def test_httpembedding_sends_configured_name(self):
        from rag import HTTPEmbedding
        seen = {"model": None}

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
                seen["model"] = body.get("model")
                payload = b'{"data":[{"embedding":[0.1,0.2]}]}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *a):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            emb = HTTPEmbedding(url=f"http://127.0.0.1:{port}/v1/embeddings")
            emb.embed("synthetic")
            self.assertEqual(seen["model"], "qwen3-embedding:0.6b")
        finally:
            server.shutdown()
            server.server_close()

    def test_no_legacy_qwen25_or_nomic_in_non_test_sources(self):
        hits = []
        for root, dirs, files in os.walk(HERE):
            dirs[:] = [d for d in dirs if d not in ("tests", "__pycache__")]
            for name in files:
                if not name.endswith((".py", ".json")):
                    continue
                path = os.path.join(root, name)
                text = open(path, encoding="utf-8").read()
                if re.search(r"qwen2\.5|Qwen2\.5|nomic", text):
                    if "legacy_names" in text and text.count("qwen2.5") + text.count("Qwen2.5") + text.count("nomic") <= 3:
                        continue
                    hits.append(os.path.relpath(path, HERE))
        self.assertEqual(hits, [], hits)

    def test_no_network_from_config(self):
        from model_config import get_extraction_model, get_embedding_model

        def boom(*a, **k):
            raise AssertionError("network")

        with mock.patch("urllib.request.urlopen", boom):
            get_extraction_model()
            get_embedding_model()


# ---------------------------------------------------------------- Fix 5


SYN_TOKEN = "synthetic-adapter-token-0001-wob2"


@contextmanager
def _adapter_token(value=SYN_TOKEN):
    prev = os.environ.get("PROCEMP_ADAPTER_TOKEN")
    if value is None:
        os.environ.pop("PROCEMP_ADAPTER_TOKEN", None)
    else:
        os.environ["PROCEMP_ADAPTER_TOKEN"] = value
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop("PROCEMP_ADAPTER_TOKEN", None)
        else:
            os.environ["PROCEMP_ADAPTER_TOKEN"] = prev


class Fix5AdapterTokenAndLimits(unittest.TestCase):
    def test_require_adapter_token_rejects_bad_values(self):
        from core import require_adapter_token
        for bad in (None, "", "   ", "has space", "café", "tok\nen"):
            with self.subTest(bad=bad), _adapter_token(bad if isinstance(bad, str) else None):
                if bad is None:
                    os.environ.pop("PROCEMP_ADAPTER_TOKEN", None)
                with self.assertRaises(CoreError) as ctx:
                    require_adapter_token()
                self.assertNotIn("café", str(ctx.exception))
                if isinstance(bad, str) and bad.strip():
                    self.assertNotIn(bad.strip(), str(ctx.exception))

    def test_serve_refuses_to_start_without_token(self):
        import model_adapter_server as mas
        constructed = []

        class BoomServer:
            def __init__(self, *a, **k):
                constructed.append(True)
                raise AssertionError("HTTPServer must not be constructed")

        with _adapter_token(None), mock.patch.object(
                mas, "ThreadingHTTPServer", BoomServer):
            with self.assertRaises(CoreError):
                mas.serve(
                    "127.0.0.1", 8092, upstream_kind="ollama",
                    upstream_url="http://127.0.0.1:9/api/chat", model="stub")
        self.assertFalse(constructed)

    def test_make_handler_requires_token(self):
        import model_adapter_server as mas

        class A:
            def handle(self, req):
                return {"ok": True}

        with _adapter_token(None):
            with self.assertRaises(CoreError):
                mas.make_handler(A())

    def _start(self, adapter, token=SYN_TOKEN):
        import model_adapter_server as mas
        with _adapter_token(token):
            handler = mas.make_handler(adapter, token=token)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server

    def test_post_auth_and_health(self):
        class Flag:
            called = False

            def handle(self, req):
                Flag.called = True
                return {"ok": True}

        server = self._start(Flag())
        port = server.server_address[1]
        try:
            import http.client
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("GET", "/")
            health = c.getresponse()
            body = json.loads(health.read().decode("utf-8"))
            self.assertEqual(health.status, 200)
            self.assertTrue(body.get("auth_required"))
            self.assertNotIn("synthetic-adapter", json.dumps(body))
            c.request("POST", "/", body=b"{}", headers={
                "Content-Type": "application/json", "Content-Length": "2"})
            denied = c.getresponse()
            denied.read()
            self.assertEqual(denied.status, 401)
            self.assertFalse(Flag.called)
            c.request("POST", "/", body=b"{}", headers={
                "Content-Type": "application/json", "Content-Length": "2",
                "Authorization": f"Bearer {SYN_TOKEN}"})
            ok = c.getresponse()
            ok.read()
            self.assertEqual(ok.status, 200)
            self.assertTrue(Flag.called)
            c.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_g1_length_required_and_empty_and_chunked(self):
        class Flag:
            called = False

            def handle(self, req):
                Flag.called = True
                return {"ok": True}

        server = self._start(Flag())
        port = server.server_address[1]
        try:
            import http.client
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.putrequest("POST", "/")
            c.putheader("Authorization", f"Bearer {SYN_TOKEN}")
            c.putheader("Content-Type", "application/json")
            c.endheaders()
            resp = c.getresponse()
            resp.read()
            self.assertEqual(resp.status, 411)
            c.request("POST", "/", body=b"", headers={
                "Authorization": f"Bearer {SYN_TOKEN}",
                "Content-Type": "application/json", "Content-Length": "0"})
            z = c.getresponse()
            z.read()
            self.assertEqual(z.status, 400)
            c.putrequest("POST", "/")
            c.putheader("Authorization", f"Bearer {SYN_TOKEN}")
            c.putheader("Transfer-Encoding", "chunked")
            c.putheader("Content-Type", "application/json")
            c.endheaders()
            te = c.getresponse()
            te.read()
            self.assertIn(te.status, (400, 501))
            self.assertFalse(Flag.called)
            c.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_g2_partial_body_timeout(self):
        class Flag:
            called = False

            def handle(self, req):
                Flag.called = True
                return {"ok": True}

        prev = os.environ.get("PROCEMP_ADAPTER_REQUEST_TIMEOUT")
        os.environ["PROCEMP_ADAPTER_REQUEST_TIMEOUT"] = "1"
        try:
            server = self._start(Flag())
            port = server.server_address[1]
            s = socket.create_connection(("127.0.0.1", port), timeout=5)
            try:
                s.sendall(
                    b"POST / HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    b"Authorization: Bearer " + SYN_TOKEN.encode() + b"\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: 20\r\n\r\n{"
                )
                s.settimeout(3)
                try:
                    data = s.recv(4096)
                except socket.timeout:
                    data = b""
                self.assertTrue(
                    data.startswith(b"HTTP/1.1 408") or data.startswith(b"HTTP/1.0 408"),
                    data)
                self.assertFalse(Flag.called)
            finally:
                try:
                    s.close()
                except OSError:
                    pass
                threading.Thread(target=server.shutdown, daemon=True).start()
                server.server_close()
        finally:
            if prev is None:
                os.environ.pop("PROCEMP_ADAPTER_REQUEST_TIMEOUT", None)
            else:
                os.environ["PROCEMP_ADAPTER_REQUEST_TIMEOUT"] = prev

    def test_g4_client_caps_before_network(self):
        from extraction import ExtractionError, LocalHTTPBackend
        from core import MAX_REQUEST_BYTES

        called = []

        def boom(*a, **k):
            called.append(True)
            raise AssertionError("network")

        backend = LocalHTTPBackend(url="http://127.0.0.1:9/", model_version="stub")
        huge = [{"page": 1, "text": "A" * (MAX_REQUEST_BYTES + 10)}]
        with mock.patch("urllib.request.urlopen", boom), _adapter_token():
            with self.assertRaises(ExtractionError) as ctx:
                backend.extract(huge, {"unused": True})
        self.assertFalse(called)
        self.assertIn("exceeds", str(ctx.exception).lower())

    def test_g5_response_too_large_is_502(self):
        from core import MAX_RESPONSE_BYTES

        class Huge:
            def handle(self, req):
                return {"blob": "B" * (MAX_RESPONSE_BYTES + 10)}

        server = self._start(Huge())
        port = server.server_address[1]
        try:
            import http.client
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("POST", "/", body=b"{}", headers={
                "Authorization": f"Bearer {SYN_TOKEN}",
                "Content-Type": "application/json", "Content-Length": "2"})
            resp = c.getresponse()
            body = resp.read()
            self.assertEqual(resp.status, 502, body)
            self.assertIn(b"response too large", body)
            c.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_g6_error_mapping_no_secret_leak(self):
        class Boom:
            def handle(self, req):
                raise RuntimeError("UPSTREAM-SECRET-MARKER-xyz")

        server = self._start(Boom())
        port = server.server_address[1]
        try:
            import http.client
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("POST", "/", body=b"not-json", headers={
                "Authorization": f"Bearer {SYN_TOKEN}",
                "Content-Type": "application/json", "Content-Length": "8"})
            resp = c.getresponse()
            body = resp.read()
            self.assertEqual(resp.status, 400, body)
            self.assertNotIn(b"UPSTREAM-SECRET-MARKER-xyz", body)
            c.request("POST", "/", body=b"{}", headers={
                "Authorization": f"Bearer {SYN_TOKEN}",
                "Content-Type": "application/json", "Content-Length": "2"})
            resp2 = c.getresponse()
            body2 = resp2.read()
            self.assertIn(resp2.status, (500, 502))
            self.assertNotIn(b"UPSTREAM-SECRET-MARKER-xyz", body2)
            c.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_g4_embedding_batch_splits(self):
        from rag import HTTPEmbedding
        seen = []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
                texts = body.get("input") or []
                seen.append(len(texts))
                data = [{"embedding": [0.1]} for _ in texts]
                payload = json.dumps({"data": data}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *a):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            emb = HTTPEmbedding(url=f"http://127.0.0.1:{port}/v1/embeddings")
            texts = [f"item-{i}" for i in range(70)]
            vecs = emb.embed_batch(texts)
            self.assertEqual(len(vecs), 70)
            self.assertTrue(any(n <= 64 for n in seen))
            self.assertGreaterEqual(len(seen), 2)
        finally:
            server.shutdown()
            server.server_close()

    def test_separate_tokens(self):
        import model_adapter_server as mas
        seen = {"up": None}

        class Capture(BaseHTTPRequestHandler):
            def do_POST(self):
                seen["up"] = self.headers.get("Authorization")
                n = int(self.headers.get("Content-Length", "0") or 0)
                if n:
                    self.rfile.read(n)
                payload = b'{"message":{"content":"{}"}}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *a):
                pass

        up = ThreadingHTTPServer(("127.0.0.1", 0), Capture)
        up_port = up.server_address[1]
        threading.Thread(target=up.serve_forever, daemon=True).start()
        prev_up = os.environ.get("PROCEMP_UPSTREAM_TOKEN")
        os.environ["PROCEMP_UPSTREAM_TOKEN"] = "synthetic-upstream-secret-xyz-01"
        try:
            client = mas.UpstreamClient(
                "ollama", f"http://127.0.0.1:{up_port}/api/chat", "stub")
            client.complete("sys", "user")
            self.assertEqual(seen["up"], "Bearer synthetic-upstream-secret-xyz-01")
            class A:
                called = False

                def handle(self, req):
                    A.called = True
                    return {"ok": True}

            server = self._start(A(), token=SYN_TOKEN)
            port = server.server_address[1]
            import http.client
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("POST", "/", body=b"{}", headers={
                "Authorization": "Bearer synthetic-upstream-secret-xyz-01",
                "Content-Type": "application/json", "Content-Length": "2"})
            resp = c.getresponse()
            resp.read()
            self.assertEqual(resp.status, 401)
            self.assertFalse(A.called)
            c.close()
            server.shutdown()
            server.server_close()
        finally:
            up.shutdown()
            up.server_close()
            if prev_up is None:
                os.environ.pop("PROCEMP_UPSTREAM_TOKEN", None)
            else:
                os.environ["PROCEMP_UPSTREAM_TOKEN"] = prev_up

    def test_localhttpbackend_401_mentions_token_env(self):
        from extraction import ExtractionError, LocalHTTPBackend

        class Flag:
            def handle(self, req):
                return {"ok": True}

        server = self._start(Flag(), token=SYN_TOKEN)
        port = server.server_address[1]
        try:
            with _adapter_token("wrong-token"):
                backend = LocalHTTPBackend(
                    url=f"http://127.0.0.1:{port}/", model_version="stub")
                with self.assertRaises(ExtractionError) as ctx:
                    backend.extract([{"page": 1, "text": "x"}], {})
            self.assertIn("PROCEMP_ADAPTER_TOKEN", str(ctx.exception))
            self.assertNotIn(SYN_TOKEN, str(ctx.exception))
        finally:
            server.shutdown()
            server.server_close()


# ---------------------------------------------------------------- WO-B rev 2 (independent review)


OLD_FORM_COLS = (
    "code,name,classification,category,applies_to,required_fields,"
    "official_file_hash,official_file_version,body_available,verified,source,note"
)


def _make_old_schema_forms_db(path):
    """Seeded DB whose form_registry matches the pre-WO-B schema (no flags, no PR/BAC)."""
    conn = init_db(path, seed=True)
    conn.execute("PRAGMA foreign_keys = OFF")
    rows = conn.execute(
        f"SELECT {OLD_FORM_COLS} FROM form_registry "
        "WHERE code NOT IN ('PR','BAC_RESOLUTION')"
    ).fetchall()
    conn.execute("DROP TABLE form_registry")
    conn.execute(
        """
        CREATE TABLE form_registry (
          code TEXT PRIMARY KEY,
          name TEXT NOT NULL,
          classification TEXT NOT NULL,
          category TEXT NOT NULL,
          applies_to TEXT NOT NULL,
          required_fields TEXT NOT NULL,
          official_file_hash TEXT,
          official_file_version TEXT,
          body_available INTEGER NOT NULL DEFAULT 0,
          verified INTEGER NOT NULL DEFAULT 0,
          source TEXT NOT NULL,
          note TEXT
        )
        """
    )
    placeholders = ",".join("?" for _ in OLD_FORM_COLS.split(","))
    conn.executemany(
        f"INSERT INTO form_registry ({OLD_FORM_COLS}) VALUES ({placeholders})",
        [tuple(r[c.strip()] for c in OLD_FORM_COLS.split(",")) for r in rows],
    )
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


class WoBRev2ReviewFixes(unittest.TestCase):
    def test_R1_old_schema_migrate_keeps_form_flags_and_new_rows(self):
        from forms import register_official_form
        tmp = tempfile.mkdtemp(prefix="procemp-wob2-r1-")
        src_path = os.path.join(tmp, "old.db")
        dst_path = os.path.join(tmp, "new.db")
        try:
            src = _make_old_schema_forms_db(src_path)
            cols = [r[1] for r in src.execute("PRAGMA table_info(form_registry)")]
            self.assertNotIn("not_yet_issued", cols)
            self.assertIsNone(src.execute(
                "SELECT 1 FROM form_registry WHERE code='PR'").fetchone())
            report = migrate(src, dst_path)
            self.assertTrue(report["ok"], report)
            src.close()
            dst = core._connect(dst_path)
            try:
                nyi = dst.execute(
                    "SELECT not_yet_issued FROM form_registry WHERE code='NOTICE_OF_AWARD'"
                ).fetchone()
                self.assertIsNotNone(nyi)
                self.assertEqual(int(nyi["not_yet_issued"]), 1)
                self.assertIsNotNone(dst.execute(
                    "SELECT 1 FROM form_registry WHERE code='PR'").fetchone())
                self.assertIsNotNone(dst.execute(
                    "SELECT 1 FROM form_registry WHERE code='BAC_RESOLUTION'").fetchone())
                with self.assertRaises(CoreError):
                    register_official_form(
                        dst, "NOTICE_OF_AWARD", "abc", "v1", "officer-synthetic")
            finally:
                dst.close()
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)

    def test_R2_tampered_confirmed_policy_is_unconfirmed_on_use(self):
        from core import confirm_transition_policy
        conn = init_db(":memory:")
        prev = core.set_role_verifier(lambda i, r: True)
        try:
            confirm_transition_policy(
                conn, "legal-officer-synthetic-01", "synthetic test confirmation",
                actor_role="LEGAL_OFFICER")
            ok = suggest_regime(conn, "2025-02-26", publication_kind="RFQ")
            self.assertEqual(ok["regime"], "RA12009_IRR")
            payload = json.loads(conn.execute(
                "SELECT note FROM transition_policy WHERE id=1").fetchone()["note"])
            payload["cutoff_date"] = "2099-01-01"
            conn.execute(
                "UPDATE transition_policy SET note=? WHERE id=1",
                (json.dumps(payload, sort_keys=True),))
            tampered = suggest_regime(conn, "2025-02-26", publication_kind="RFQ")
            self.assertEqual(tampered["regime"], "AMBIGUOUS", tampered)
            self.assertIn(tampered["decision"], ("ABSTAIN", "PROPOSED"))
            tx = create_transaction(
                conn, regime="RA12009_IRR", posting_date="2026-11-05",
                mode="Small Value Procurement", drafter_id="staff-01",
                legal_basis_note="Legal officer memo: explicit regime (synthetic)")
            self.assertTrue(tx)
        finally:
            core.set_role_verifier(prev)
            conn.close()

    def test_R3_placeholder_and_short_tokens_rejected(self):
        from core import require_adapter_token, upstream_auth_headers
        placeholder = "CHANGE_ME_openssl_rand_hex_32"
        with _adapter_token(placeholder):
            with self.assertRaises(CoreError) as ctx:
                require_adapter_token()
            self.assertNotIn(placeholder, str(ctx.exception))
        with _adapter_token("a" * 31):
            with self.assertRaises(CoreError):
                require_adapter_token()
        with _adapter_token("synthetic-placeholder-token-00000001"):
            with self.assertRaises(CoreError):
                require_adapter_token()
        prev = os.environ.get("PROCEMP_UPSTREAM_TOKEN")
        try:
            os.environ["PROCEMP_UPSTREAM_TOKEN"] = "CHANGE_ME_openssl_rand_hex_32"
            with self.assertRaises(CoreError) as ctx:
                upstream_auth_headers()
            self.assertNotIn("CHANGE_ME", str(ctx.exception))
        finally:
            if prev is None:
                os.environ.pop("PROCEMP_UPSTREAM_TOKEN", None)
            else:
                os.environ["PROCEMP_UPSTREAM_TOKEN"] = prev

    def test_R4_nested_brackets_json_is_400(self):
        from core import MAX_REQUEST_BYTES
        class Flag:
            called = False

            def handle(self, req):
                Flag.called = True
                return {"ok": True}

        server = self._start_adapter(Flag())
        port = server.server_address[1]
        try:
            import http.client
            raw = b"[" * MAX_REQUEST_BYTES
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            c.request("POST", "/", body=raw, headers={
                "Authorization": f"Bearer {SYN_TOKEN}",
                "Content-Type": "application/json",
                "Content-Length": str(len(raw)),
            })
            resp = c.getresponse()
            body = resp.read()
            self.assertEqual(resp.status, 400, body[:200])
            self.assertIn(b"invalid JSON", body)
            self.assertFalse(Flag.called)
            c.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_R5_multi_section_citation_requires_every_section(self):
        conn = init_db(":memory:")
        try:
            conn.execute(
                "UPDATE corpus_chunk SET verified=1 WHERE chunk_id=?",
                ("GPPB-CIRC-06-2026-S4-3",),
            )
            tx = _tx(conn)
            rag = AsOfRAG(conn)
            partial = rag.resolve_citation("GPPB Circular 06-2026 §4.3/§4.7", tx)
            self.assertFalse(partial.get("verified"), partial)
            conn.execute(
                "UPDATE corpus_chunk SET verified=1 WHERE chunk_id=?",
                ("GPPB-CIRC-06-2026-S4-7-SVP-ROW-TRANSCRIBED",),
            )
            both = rag.resolve_citation("GPPB Circular 06-2026 §4.3/§4.7", tx)
            self.assertTrue(both.get("verified"), both)
        finally:
            conn.close()

    def test_R6_docs_do_not_name_qwen25_or_nomic(self):
        root = os.path.dirname(HERE)
        hits = []
        for rel in ("plan.md", "procurement-review"):
            path = os.path.join(root, rel)
            walk = [path] if os.path.isfile(path) else []
            if os.path.isdir(path):
                for dirpath, _, files in os.walk(path):
                    for name in files:
                        if name.endswith(".md"):
                            walk.append(os.path.join(dirpath, name))
            for fp in walk:
                with open(fp, encoding="utf-8") as fh:
                    text = fh.read()
                if re.search(r"qwen2\.5|Qwen2\.5|nomic", text, flags=re.I):
                    hits.append(os.path.relpath(fp, root))
        self.assertEqual(hits, [], hits)

    def test_R7_review_ui_labels_come_from_registry(self):
        from review_server import render_draft_form
        conn = init_db(":memory:")
        try:
            html = render_draft_form(conn=conn)
            self.assertIn("NOT YET ISSUED BY GPPB", html)
            self.assertIn("LEGACY RA 9184 TEMPLATE", html)
            conn.execute(
                "UPDATE form_registry SET not_yet_issued=0, legacy_template=0")
            html2 = render_draft_form(conn=conn)
            self.assertNotIn("NOT YET ISSUED BY GPPB", html2)
            self.assertNotIn("LEGACY RA 9184 TEMPLATE", html2)
        finally:
            conn.close()

    def test_R8_timeout_is_total_deadline_and_invalid_config_errors(self):
        import model_adapter_server as mas

        class Flag:
            called = False

            def handle(self, req):
                Flag.called = True
                return {"ok": True}

        prev = os.environ.get("PROCEMP_ADAPTER_REQUEST_TIMEOUT")
        os.environ["PROCEMP_ADAPTER_REQUEST_TIMEOUT"] = "not-a-number"
        try:
            with self.assertRaises(CoreError) as ctx:
                mas.make_handler(Flag(), token=SYN_TOKEN)
            self.assertIn("PROCEMP_ADAPTER_REQUEST_TIMEOUT", str(ctx.exception))
        finally:
            if prev is None:
                os.environ.pop("PROCEMP_ADAPTER_REQUEST_TIMEOUT", None)
            else:
                os.environ["PROCEMP_ADAPTER_REQUEST_TIMEOUT"] = prev

        os.environ["PROCEMP_ADAPTER_REQUEST_TIMEOUT"] = "1"
        try:
            server = self._start_adapter(Flag())
            port = server.server_address[1]
            s = socket.create_connection(("127.0.0.1", port), timeout=8)
            try:
                s.sendall(
                    b"POST / HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    b"Authorization: Bearer " + SYN_TOKEN.encode() + b"\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: 70000\r\n\r\n"
                )
                end = time.time() + 1.2
                while time.time() < end:
                    s.sendall(b"x" * 4096)
                    time.sleep(0.15)
                s.settimeout(1.5)
                try:
                    data = s.recv(4096)
                except socket.timeout:
                    data = b""
                self.assertTrue(
                    data.startswith(b"HTTP/1.1 408") or data.startswith(b"HTTP/1.0 408"),
                    data)
                self.assertFalse(Flag.called)
            finally:
                try:
                    s.close()
                except OSError:
                    pass
                threading.Thread(target=server.shutdown, daemon=True).start()
                server.server_close()
        finally:
            if prev is None:
                os.environ.pop("PROCEMP_ADAPTER_REQUEST_TIMEOUT", None)
            else:
                os.environ["PROCEMP_ADAPTER_REQUEST_TIMEOUT"] = prev

    def _start_adapter(self, adapter, token=SYN_TOKEN):
        import model_adapter_server as mas
        with _adapter_token(token):
            handler = mas.make_handler(adapter, token=token)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server


if __name__ == "__main__":
    unittest.main()
