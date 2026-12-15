"""WO-A acceptance tests (gap review §6). Must fail on unmodified f4c2910."""

from __future__ import annotations

import http.client
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core
from core import (
    CoreError, RuleResolutionError, UnverifiedRuleError,
    get_rule, init_db, migrate, resolve_rules,
)
from checklist_builder import build_checklist
from svp_documents import _demo_params, draft_chain


def _new_tx(conn, **kw):
    params = dict(
        regime="RA12009_IRR", posting_date="2026-11-05",
        mode="Small Value Procurement",
        drafter_id="staff-01",
        legal_basis_note="Legal officer memo: RA 12009 applies (synthetic WO-A fixture)",
    )
    params.update(kw)
    from core import create_transaction
    return create_transaction(conn, **params)


def _chain_params(abc, *, pe_type="NGA", income_class=None, mode="Small Value Procurement",
                  suppliers=False):
    """Synthetic SVP/DA params: one line whose total equals abc."""
    p = _demo_params()
    p["pe_type"] = pe_type
    if income_class is not None:
        p["income_class"] = income_class
    elif "income_class" in p:
        del p["income_class"]
    p["mode_of_procurement"] = mode
    p["items"] = [{
        "stock_no": "1", "unit": "lot",
        "description": "Synthetic WO-A fixture item",
        "quantity": 1, "unit_cost": float(abc),
    }]
    if suppliers:
        p["suppliers"] = [
            {"supplier": "SAMPLE SUPPLIER A", "bid_amount": float(abc) * 0.9},
            {"supplier": "SAMPLE SUPPLIER B", "bid_amount": float(abc) * 0.95},
            {"supplier": "SAMPLE SUPPLIER C", "bid_amount": float(abc)},
        ]
        p["award"] = {
            "supplier": "SAMPLE SUPPLIER A",
            "bid_amount": float(abc) * 0.9,
            "address": "Sample Street, Sample City", "tin": "000-000-000-000",
            "representative": "JUAN SAMPLE-REP",
            "items": [{
                "stock_no": "1", "unit": "lot",
                "description": "Synthetic WO-A fixture item",
                "quantity": 1, "unit_cost": float(abc) * 0.9,
            }],
        }
    else:
        p["suppliers"] = []
        p.pop("award", None)
    return p


def _doc_keys(checklist):
    return [d["key"] for d in checklist["documents"]]


class Fix1EffectivityAndThresholds(unittest.TestCase):
    def setUp(self):
        self.conn = init_db(":memory:")

    def tearDown(self):
        self.conn.close()

    def test_a_resolve_rules_effectivity_is_2025_02_25(self):
        with self.assertRaises(RuleResolutionError):
            resolve_rules(self.conn, "2025-02-24", "RA12009_IRR")
        resolved = resolve_rules(self.conn, "2025-02-25", "RA12009_IRR")
        self.assertEqual(resolved["regime"], "RA12009_IRR")
        self.assertEqual(resolved["ruleset_id"], "rs-ra12009-2025-02r2")

    def test_b_svp_ceiling_lgu_and_nga_table(self):
        svp_ceiling = getattr(core, "svp_ceiling", None)
        self.assertTrue(callable(svp_ceiling), "svp_ceiling helper is missing")
        cases = [
            ("municipality", "4th", 200_000),
            ("city", "3rd", 1_600_000),
            ("province", "5th", 1_200_000),
            ("barangay", None, 100_000),
            ("NGA", None, 2_000_000),
        ]
        for pe_type, income_class, amount in cases:
            got = svp_ceiling(self.conn, "RA12009_IRR", pe_type, income_class)
            self.assertEqual(got["amount"], amount, (pe_type, income_class))
            self.assertTrue(got.get("section_ref"), (pe_type, income_class))
            self.assertIn("34.", got["section_ref"], (pe_type, income_class))

    def test_c_sixth_class_fails_closed(self):
        svp_ceiling = getattr(core, "svp_ceiling", None)
        self.assertTrue(callable(svp_ceiling), "svp_ceiling helper is missing")
        with self.assertRaises(UnverifiedRuleError):
            svp_ceiling(self.conn, "RA12009_IRR", "municipality", "6th")
        with self.assertRaises(UnverifiedRuleError):
            svp_ceiling(self.conn, "RA12009_IRR", "city", "unknown")

    def test_d_direct_acquisition_max_is_200000(self):
        resolved = resolve_rules(self.conn, "2025-02-25", "RA12009_IRR")
        try:
            value = get_rule(self.conn, resolved, "DIRECT_ACQUISITION_MAX")
        except Exception as exc:
            self.fail(f"DIRECT_ACQUISITION_MAX missing: {exc}")
        amount = value["amount"] if isinstance(value, dict) else value
        self.assertEqual(amount, 200_000)
        self.assertIn("32.1", resolved["rules"]["DIRECT_ACQUISITION_MAX"]["section_ref"])


class Fix2DraftingGuardsAndPosting(unittest.TestCase):
    def setUp(self):
        self.conn = init_db(":memory:")

    def tearDown(self):
        self.conn.close()

    def test_a_nga_svp_above_2m_is_blocked(self):
        docs, report = draft_chain(self.conn, _chain_params(2_500_000, pe_type="NGA"))
        self.assertFalse(report["ok"], report)
        joined = " ".join(report["violations"])
        self.assertTrue(
            "2,000,000" in joined or "2000000" in joined, joined)
        self.assertIn("34", joined)

    def test_b_municipality_4th_above_ceiling_is_blocked(self):
        docs, report = draft_chain(
            self.conn, _chain_params(250_000, pe_type="municipality",
                                     income_class="4th"))
        self.assertFalse(report["ok"], report)
        joined = " ".join(report["violations"])
        self.assertTrue(
            "200,000" in joined or "200000" in joined, joined)

    def test_c_rfq_states_philgeps_posting(self):
        docs, report = draft_chain(self.conn, _chain_params(250_000, pe_type="NGA"))
        rfq = docs["request_for_quotation"]["data"]
        self.assertTrue(rfq.get("posting_required"), rfq)
        self.assertEqual(rfq.get("posting_days"), 3)
        self.assertTrue(rfq.get("posting_channels"), rfq)
        docs2, _ = draft_chain(self.conn, _chain_params(200_000, pe_type="NGA"))
        rfq2 = docs2["request_for_quotation"]["data"]
        self.assertFalse(rfq2.get("posting_required"), rfq2)

    def test_d_direct_acquisition_refuses_rfq(self):
        raised = None
        docs = None
        try:
            docs, report = draft_chain(
                self.conn, _chain_params(50_000, pe_type="NGA",
                                         mode="Direct Acquisition"))
        except CoreError as exc:
            raised = exc
        if raised is not None:
            self.assertIn("32.1", str(raised))
            self.assertTrue(docs is None or "request_for_quotation" not in docs)
            return
        self.assertIsNotNone(docs)
        self.assertNotIn("request_for_quotation", docs)
        self.assertNotIn("minutes_of_opening", docs)
        self.assertNotIn("abstract_of_bids", docs)

    def test_d2_direct_acquisition_above_200k_refused(self):
        with self.assertRaises(CoreError) as ctx:
            draft_chain(self.conn, _chain_params(
                250_000, pe_type="NGA", mode="Direct Acquisition"))
        self.assertIn("32.1", str(ctx.exception))
        self.assertTrue(
            "200,000" in str(ctx.exception) or "200000" in str(ctx.exception),
            ctx.exception)

    def test_e_missing_pe_type_fails_closed(self):
        params = _chain_params(50_000)
        params.pop("pe_type", None)
        try:
            docs, report = draft_chain(self.conn, params)
        except CoreError:
            return
        self.assertFalse(report["ok"], report)


class Fix3Circ062026Checklist(unittest.TestCase):
    def setUp(self):
        self.conn = init_db(":memory:")
        self.tx = _new_tx(self.conn)

    def tearDown(self):
        self.conn.close()

    def _svp(self, abc, category="goods"):
        return build_checklist(
            self.conn, self.tx, approved_by="bac-secretariat-01",
            abc=abc, procurement_category=category)

    def test_abc_40000_goods_has_permit_no_oss_no_bsd(self):
        keys = _doc_keys(self._svp(40_000, "goods"))
        self.assertIn("mayors_business_permit", keys)
        self.assertIn("philgeps_registration", keys)
        self.assertNotIn("omnibus_sworn_statement", keys)
        self.assertNotIn("bid_securing_declaration", keys)
        for doc in self._svp(40_000, "goods")["documents"]:
            self.assertIn("06-2026", doc["section_ref"])

    def test_abc_60000_includes_oss(self):
        keys = _doc_keys(self._svp(60_000, "goods"))
        self.assertIn("omnibus_sworn_statement", keys)
        self.assertNotIn("bid_securing_declaration", keys)

    def test_abc_600000_includes_itr(self):
        keys = _doc_keys(self._svp(600_000, "goods"))
        self.assertIn("income_business_tax_return", keys)

    def test_infra_includes_pcab(self):
        keys = _doc_keys(self._svp(60_000, "infra"))
        self.assertIn("pcab_license", keys)

    def test_consulting_includes_professional_licence(self):
        keys = _doc_keys(self._svp(60_000, "consulting"))
        self.assertIn("professional_license_cv", keys)

    def test_svp_without_abc_fails_closed(self):
        with self.assertRaises(CoreError):
            build_checklist(self.conn, self.tx, approved_by="bac-secretariat-01")


class Fix4MigrateHardening(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="procemp-woa-mig-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_a_same_path_raises_and_leaves_source(self):
        path = os.path.join(self.tmp, "src.db")
        conn = init_db(path)
        try:
            st_before = os.stat(path)
            n_before = conn.execute("SELECT count(*) c FROM rule").fetchone()["c"]
            raised = False
            try:
                migrate(conn, path)
            except Exception:
                raised = True
            self.assertTrue(raised, "migrate(same path) must raise")
            self.assertTrue(os.path.exists(path))
            self.assertEqual(os.stat(path).st_ino, st_before.st_ino)
            self.assertEqual(
                conn.execute("SELECT count(*) c FROM rule").fetchone()["c"],
                n_before)
        finally:
            conn.close()

    def test_b_dropped_source_table_leaves_no_partial(self):
        src_path = os.path.join(self.tmp, "src.db")
        target = os.path.join(self.tmp, "dst.db")
        conn = init_db(src_path)
        try:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("DROP TABLE form_registry")
            raised = False
            try:
                migrate(conn, target)
            except Exception:
                raised = True
            self.assertTrue(raised, "migrate with dropped source table must raise")
            self.assertFalse(os.path.exists(target), "partial target left behind")
            self.assertFalse(os.path.exists(target + ".tmp"), "partial .tmp left behind")
            leftovers = [
                n for n in os.listdir(self.tmp) if n.startswith("procemp-migrate-")
            ]
            self.assertFalse(leftovers, leftovers)
        finally:
            conn.close()

    def test_c_existing_target_without_overwrite_is_unchanged(self):
        src_path = os.path.join(self.tmp, "src.db")
        target = os.path.join(self.tmp, "dst.db")
        src = init_db(src_path)
        with open(target, "wb") as fh:
            fh.write(b"EXISTING-TARGET-BYTES")
        try:
            raised = False
            try:
                migrate(src, target)
            except Exception:
                raised = True
            self.assertTrue(raised, "migrate onto existing target must raise")
            with open(target, "rb") as fh:
                self.assertEqual(fh.read(), b"EXISTING-TARGET-BYTES")
        finally:
            src.close()

    def test_d_reconcile_helper_reports_missing_row(self):
        reconcile = getattr(core, "reconcile_table_counts", None)
        self.assertTrue(callable(reconcile), "reconcile_table_counts helper is missing")
        src = init_db(":memory:")
        tgt = init_db(":memory:")
        try:
            tgt.execute("DELETE FROM rule WHERE key = 'MODES'")
            report = reconcile(src, tgt)
            self.assertFalse(report["ok"], report)
            tables = []
            for item in report["mismatches"]:
                tables.append(item["table"] if isinstance(item, dict) else item[0])
            self.assertIn("rule", tables)
        finally:
            src.close()
            tgt.close()


class Fix5AdapterLimitsAndToken(unittest.TestCase):
    """Optional P1-5. Fail immediately if the constants are absent so the
    unmodified tree cannot hang waiting to read a 2 MiB body."""

    def test_oversized_post_is_413_and_does_not_call_upstream(self):
        import model_adapter_server as mas
        limit = getattr(mas, "MAX_REQUEST_BYTES", None) or getattr(
            core, "MAX_REQUEST_BYTES", None)
        self.assertIsNotNone(limit, "MAX_REQUEST_BYTES is missing")

        class FlagAdapter:
            called = False

            def handle(self, req):
                FlagAdapter.called = True
                return {"ok": True}

        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            mas.make_handler(FlagAdapter(), token="synthetic-adapter-token-0001-wob2"))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            client.putrequest("POST", "/")
            client.putheader("Content-Length", str(limit + 1))
            client.putheader("Content-Type", "application/json")
            client.endheaders()
            resp = client.getresponse()
            resp.read()
            self.assertEqual(resp.status, 413)
            self.assertFalse(FlagAdapter.called)
        finally:
            client.close()
            server.shutdown()
            server.server_close()

    def test_oversized_upstream_body_raises_coreerror(self):
        import model_adapter_server as mas
        limit = getattr(mas, "MAX_RESPONSE_BYTES", None) or getattr(
            core, "MAX_RESPONSE_BYTES", None)
        self.assertIsNotNone(limit, "MAX_RESPONSE_BYTES is missing")

        class HugeHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length:
                    self.rfile.read(length)
                body = b'{"message":{"content":"' + b"A" * (limit + 1) + b'"}}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), HugeHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = mas.UpstreamClient(
                "ollama", f"http://127.0.0.1:{port}/api/chat", "stub")
            with self.assertRaises(CoreError):
                client.complete("sys", "user")
        finally:
            server.shutdown()
            server.server_close()

    def test_token_required_on_post_but_health_stays_open(self):
        import model_adapter_server as mas

        class FlagAdapter:
            def handle(self, req):
                return {"ok": True}

        prev = os.environ.get("PROCEMP_ADAPTER_TOKEN")
        os.environ["PROCEMP_ADAPTER_TOKEN"] = "wo-a-secret-token-00000000000001"
        server = ThreadingHTTPServer(("127.0.0.1", 0), mas.make_handler(FlagAdapter()))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            client.request("GET", "/")
            health = client.getresponse()
            health.read()
            self.assertEqual(health.status, 200)
            client.request("POST", "/", body=b"{}", headers={
                "Content-Type": "application/json", "Content-Length": "2"})
            denied = client.getresponse()
            denied.read()
            self.assertEqual(denied.status, 401)
        finally:
            client.close()
            server.shutdown()
            server.server_close()
            if prev is None:
                os.environ.pop("PROCEMP_ADAPTER_TOKEN", None)
            else:
                os.environ["PROCEMP_ADAPTER_TOKEN"] = prev


def _filled_draft_form(**overrides):
    from review_server import _DRAFT_DEFAULTS
    d = _DRAFT_DEFAULTS
    form = {}
    for k in ("purpose", "end_user", "office", "rc_code", "fund_cluster",
              "pr_date", "deadline_date", "deadline_time", "opening_date",
              "opening_time", "delivery_date", "place", "payment_term",
              "req_name", "req_desig", "app_name", "app_desig",
              "bac_chair", "sec_head", "email", "accountant"):
        form[k] = [str(d.get(k) or "")]
    form["pe_type"] = [d.get("pe_type") or "NGA"]
    form["actor_id"] = ["rev2-actor"]
    for i, it in enumerate(d["items"], start=1):
        form[f"item_stock_{i}"] = [it.get("stock_no", "")]
        form[f"item_desc_{i}"] = [it.get("description", "")]
        form[f"item_unit_{i}"] = [it.get("unit", "")]
        form[f"item_qty_{i}"] = [str(it.get("quantity", ""))]
        form[f"item_cost_{i}"] = [str(it.get("unit_cost", ""))]
    for key, value in overrides.items():
        form[key] = [value]
    return form


class Rev2DraftPeTypeFailClosed(unittest.TestCase):
    def setUp(self):
        self.conn = init_db(":memory:")
        self.tmp = tempfile.mkdtemp(prefix="procemp-rev2-draft-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def tearDown(self):
        self.conn.close()

    def test_blank_pe_type_on_draft_fails_closed(self):
        from review_server import handle_draft_post
        with self.assertRaises(CoreError) as ctx:
            handle_draft_post(self.conn, _filled_draft_form(pe_type=""), self.tmp)
        msg = str(ctx.exception).lower()
        self.assertTrue("pe_type" in msg or "procuring" in msg, ctx.exception)
        self.assertFalse(os.listdir(self.tmp), "draft PDFs written for a blank pe_type")

    def test_unknown_pe_type_on_draft_fails_closed(self):
        from review_server import handle_draft_post
        with self.assertRaises(CoreError) as ctx:
            handle_draft_post(
                self.conn, _filled_draft_form(pe_type="spacestation"), self.tmp)
        msg = str(ctx.exception).lower()
        self.assertTrue(
            "unknown" in msg or "fail closed" in msg or "procuring" in msg,
            ctx.exception)
        self.assertFalse(os.listdir(self.tmp), "draft PDFs written for an unknown pe_type")


class Rev2MigrateTmpCollision(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="procemp-rev2-mig-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_source_equal_to_target_tmp_does_not_destroy_source(self):
        target = os.path.join(self.tmp, "dst.db")
        src_path = target + ".tmp"
        conn = init_db(src_path)
        try:
            st_before = os.stat(src_path)
            n_before = conn.execute("SELECT count(*) c FROM rule").fetchone()["c"]
            report = migrate(conn, target)
            self.assertTrue(report["ok"], report)
            self.assertTrue(os.path.exists(src_path), "source was deleted")
            self.assertEqual(os.stat(src_path).st_ino, st_before.st_ino)
            self.assertEqual(
                conn.execute("SELECT count(*) c FROM rule").fetchone()["c"],
                n_before)
            self.assertTrue(os.path.exists(target))
        finally:
            conn.close()

    def test_source_colliding_with_temp_path_is_refused(self):
        assert_paths = getattr(core, "_assert_migrate_paths", None)
        self.assertTrue(callable(assert_paths), "_assert_migrate_paths is missing")
        with self.assertRaises(CoreError) as ctx:
            assert_paths("/tmp/dst.db.tmp", "/tmp/dst.db", "/tmp/dst.db.tmp")
        self.assertIn("temp", str(ctx.exception).lower())

    def test_checksum_mismatch_with_equal_counts(self):
        reconcile = getattr(core, "reconcile_table_counts", None)
        self.assertTrue(callable(reconcile), "reconcile_table_counts helper is missing")
        src = init_db(":memory:")
        tgt = init_db(":memory:")
        try:
            tgt.execute("UPDATE rule SET note='tampered-checksum' WHERE key='MODES'")
            report = reconcile(src, tgt)
            self.assertFalse(report["ok"], report)
            tables = [
                item["table"] if isinstance(item, dict) else item[0]
                for item in report["mismatches"]
            ]
            self.assertIn("rule", tables)
            rule = report["counts"]["rule"]
            self.assertEqual(rule["source"], rule["target"])
        finally:
            src.close()
            tgt.close()


class Rev2AdapterAuthAndLength(unittest.TestCase):
    def _restore_token(self, prev):
        if prev is None:
            os.environ.pop("PROCEMP_ADAPTER_TOKEN", None)
        else:
            os.environ["PROCEMP_ADAPTER_TOKEN"] = prev

    def test_localhttpbackend_roundtrip_with_adapter_token(self):
        import model_adapter_server as mas
        from extraction import LocalHTTPBackend

        class EchoAdapter:
            def handle(self, req):
                return {"ok": True, "model_version": "rev2-stub"}

        prev = os.environ.get("PROCEMP_ADAPTER_TOKEN")
        os.environ["PROCEMP_ADAPTER_TOKEN"] = "rev2-roundtrip-token-000000000001"
        server = ThreadingHTTPServer(("127.0.0.1", 0), mas.make_handler(EchoAdapter()))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            backend = LocalHTTPBackend(
                url=f"http://127.0.0.1:{port}/", model_version="rev2-stub")
            out = backend.extract([{"page": 1, "text": "synthetic"}], {"unused": True})
            self.assertEqual(out.get("ok"), True)
            self.assertEqual(out.get("model_version"), "rev2-stub")
        finally:
            server.shutdown()
            server.server_close()
            self._restore_token(prev)

    def test_upstream_client_sends_bearer_token(self):
        import model_adapter_server as mas
        seen = {"auth": None}

        class CaptureHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                seen["auth"] = self.headers.get("Authorization")
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length:
                    self.rfile.read(length)
                body = b'{"message":{"content":"{}"}}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        prev_adapter = os.environ.get("PROCEMP_ADAPTER_TOKEN")
        prev_upstream = os.environ.get("PROCEMP_UPSTREAM_TOKEN")
        os.environ.pop("PROCEMP_ADAPTER_TOKEN", None)
        os.environ["PROCEMP_UPSTREAM_TOKEN"] = "rev2-upstream-token-000000000001"
        server = ThreadingHTTPServer(("127.0.0.1", 0), CaptureHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = mas.UpstreamClient(
                "ollama", f"http://127.0.0.1:{port}/api/chat", "stub")
            client.complete("sys", "user")
            self.assertEqual(seen["auth"], "Bearer rev2-upstream-token-000000000001")
        finally:
            server.shutdown()
            server.server_close()
            self._restore_token(prev_adapter)
            if prev_upstream is None:
                os.environ.pop("PROCEMP_UPSTREAM_TOKEN", None)
            else:
                os.environ["PROCEMP_UPSTREAM_TOKEN"] = prev_upstream

    def test_non_ascii_authorization_is_401(self):
        import model_adapter_server as mas

        class FlagAdapter:
            called = False

            def handle(self, req):
                FlagAdapter.called = True
                return {"ok": True}

        prev = os.environ.get("PROCEMP_ADAPTER_TOKEN")
        os.environ["PROCEMP_ADAPTER_TOKEN"] = "ascii-token-00000000000000000001"
        server = ThreadingHTTPServer(("127.0.0.1", 0), mas.make_handler(FlagAdapter()))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            client.putrequest("POST", "/")
            client.putheader("Content-Type", "application/json")
            client.putheader("Content-Length", "2")
            client.putheader("Authorization", "Bearer café")
            client.endheaders()
            client.send(b"{}")
            resp = client.getresponse()
            body = resp.read()
            self.assertEqual(resp.status, 401, body)
            self.assertFalse(FlagAdapter.called)
        finally:
            client.close()
            server.shutdown()
            server.server_close()
            self._restore_token(prev)

    def test_non_integer_content_length_is_400(self):
        import model_adapter_server as mas

        class FlagAdapter:
            called = False

            def handle(self, req):
                FlagAdapter.called = True
                return {"ok": True}

        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            mas.make_handler(FlagAdapter(), token="synthetic-adapter-token-0001-wob2"))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            client.putrequest("POST", "/")
            client.putheader("Content-Type", "application/json")
            client.putheader("Content-Length", "not-a-number")
            client.endheaders()
            resp = client.getresponse()
            resp.read()
            self.assertEqual(resp.status, 400)
            self.assertFalse(FlagAdapter.called)
        finally:
            client.close()
            server.shutdown()
            server.server_close()

    def test_negative_content_length_is_400(self):
        import model_adapter_server as mas

        class FlagAdapter:
            called = False

            def handle(self, req):
                FlagAdapter.called = True
                return {"ok": True}

        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            mas.make_handler(FlagAdapter(), token="synthetic-adapter-token-0001-wob2"))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            client.putrequest("POST", "/")
            client.putheader("Content-Type", "application/json")
            client.putheader("Content-Length", "-1")
            client.endheaders()
            resp = client.getresponse()
            resp.read()
            self.assertEqual(resp.status, 400)
            self.assertFalse(FlagAdapter.called)
        finally:
            client.close()
            server.shutdown()
            server.server_close()


class Rev2MayorsPermitCirc062026(unittest.TestCase):
    def setUp(self):
        self.conn = init_db(":memory:")
        self.tx = _new_tx(self.conn)
        from core import record_bid_opening, add_signoff, request_transition, sha256_text
        h = sha256_text("minutes-rev2")
        request_transition(self.conn, self.tx, "OPENING_SCHEDULED", h)
        record_bid_opening(self.conn, self.tx, "bac-chair-01", "minutes-1",
                           ["TECHNICAL_ENVELOPE"], ["bac-chair-01"])
        add_signoff(self.conn, self.tx, "OPENING_SCHEDULED", "CONTENT_INGESTION",
                    "bac-chair-01", "BAC_CHAIR", h)
        request_transition(self.conn, self.tx, "CONTENT_INGESTION", h)
        self.checklist = build_checklist(
            self.conn, self.tx, approved_by="bac-secretariat-01",
            abc=40_000, procurement_category="goods")

    def tearDown(self):
        self.conn.close()

    def test_expired_permit_with_renewal_receipt_is_accepted(self):
        from checker import evaluate_submission
        permit_item = next(
            d for d in self.checklist["documents"] if d["key"] == "mayors_business_permit")
        self.assertIn("4.3.2", permit_item["section_ref"])
        extracted = {
            "as_of": "2026-11-05",
            "documents": {
                "philgeps_registration": {
                    "present": True, "valid_until": "2027-06-30"},
                "mayors_business_permit": {
                    "present": True, "valid_until": "2020-01-01",
                    "official_receipt_for_renewal": True},
            },
        }
        v = evaluate_submission(self.conn, self.tx, self.checklist, extracted)
        self.assertEqual(v["decision"], "PASS", v)
        self.assertNotIn("mayors_business_permit", v["invalid_documents"])

    def test_philgeps_platinum_substitutes_for_permit(self):
        from checker import evaluate_submission
        permit_item = next(
            d for d in self.checklist["documents"] if d["key"] == "mayors_business_permit")
        self.assertIn("4.3.2", permit_item["section_ref"])
        extracted = {
            "as_of": "2026-11-05",
            "documents": {
                "philgeps_registration": {
                    "present": True, "valid_until": "2027-06-30", "platinum": True},
            },
        }
        v = evaluate_submission(self.conn, self.tx, self.checklist, extracted)
        self.assertEqual(v["decision"], "PASS", v)
        self.assertNotIn("mayors_business_permit", v["missing_documents"])
        self.assertNotIn("mayors_business_permit", v["invalid_documents"])


def _open_for_check(conn, tx, tag="rev3"):
    from core import record_bid_opening, add_signoff, request_transition, sha256_text
    h = sha256_text(f"minutes-{tag}")
    request_transition(conn, tx, "OPENING_SCHEDULED", h)
    record_bid_opening(conn, tx, "bac-chair-01", "minutes-1",
                       ["TECHNICAL_ENVELOPE"], ["bac-chair-01"])
    add_signoff(conn, tx, "OPENING_SCHEDULED", "CONTENT_INGESTION",
                "bac-chair-01", "BAC_CHAIR", h)
    request_transition(conn, tx, "CONTENT_INGESTION", h)


class Rev3NegativePermitTests(unittest.TestCase):
    def setUp(self):
        self.conn = init_db(":memory:")
        self.tx = _new_tx(self.conn)
        _open_for_check(self.conn, self.tx)
        self.checklist = build_checklist(
            self.conn, self.tx, approved_by="bac-secretariat-01",
            abc=40_000, procurement_category="goods")

    def tearDown(self):
        self.conn.close()

    def _eval(self, documents, as_of="2026-11-05"):
        from checker import evaluate_submission
        payload = {"documents": documents}
        if as_of is not None:
            payload["as_of"] = as_of
        return evaluate_submission(self.conn, self.tx, self.checklist, payload)

    def test_expired_permit_without_renewal_receipt_fails(self):
        v = self._eval({
            "philgeps_registration": {
                "present": True, "valid_until": "2027-06-30"},
            "mayors_business_permit": {
                "present": True, "valid_until": "2020-01-01"},
        })
        self.assertEqual(v["decision"], "FAIL", v)
        self.assertIn("mayors_business_permit", v["invalid_documents"])

    def test_expired_permit_with_receipt_false_fails(self):
        v = self._eval({
            "philgeps_registration": {
                "present": True, "valid_until": "2027-06-30"},
            "mayors_business_permit": {
                "present": True, "valid_until": "2020-01-01",
                "official_receipt_for_renewal": False},
        })
        self.assertEqual(v["decision"], "FAIL", v)
        self.assertIn("mayors_business_permit", v["invalid_documents"])

    def test_platinum_missing_false_string_empty_none_do_not_substitute(self):
        base_phil = {"present": True, "valid_until": "2027-06-30"}
        cases = [
            dict(base_phil),
            {**base_phil, "platinum": False},
            {**base_phil, "platinum": "false"},
            {**base_phil, "platinum": ""},
            {**base_phil, "platinum": None},
        ]
        for phil in cases:
            with self.subTest(platinum=phil.get("platinum", "<missing>")):
                v = self._eval({"philgeps_registration": phil})
                self.assertNotEqual(v["decision"], "PASS", v)
                self.assertIn("mayors_business_permit", v["missing_documents"])

    def test_platinum_true_with_expired_philgeps_still_fails(self):
        v = self._eval({
            "philgeps_registration": {
                "present": True, "valid_until": "2020-01-01", "platinum": True},
        })
        self.assertEqual(v["decision"], "FAIL", v)
        self.assertIn("philgeps_registration", v["invalid_documents"])


class Rev3PhilgepsPlatinumStrictBool(unittest.TestCase):
    def test_string_false_is_not_platinum(self):
        from checker import _philgeps_platinum
        self.assertFalse(_philgeps_platinum({
            "philgeps_registration": {
                "present": True, "valid_until": "2027-06-30", "platinum": "false",
            },
        }))
        self.assertTrue(_philgeps_platinum({
            "philgeps_registration": {
                "present": True, "valid_until": "2027-06-30", "platinum": True,
            },
        }))


class Rev3AsOfExpiryAbstain(unittest.TestCase):
    def setUp(self):
        self.conn = init_db(":memory:")
        self.tx = _new_tx(self.conn, mode="Competitive Bidding")
        _open_for_check(self.conn, self.tx, tag="rev3-asof")
        from checker import sample_checklist
        self.checklist = sample_checklist(
            resolve_rules(self.conn, "2026-11-05", "RA12009_IRR")["ruleset_version"])

    def tearDown(self):
        self.conn.close()

    def _complete(self, **extra):
        docs = {
            "philgeps_registration": {"present": True, "valid_until": "2027-06-30"},
            "omnibus_sworn_statement": {
                "present": True, "signed": True, "notarized": True},
            "bid_securing_declaration": {"present": True, "signed": True},
            "financial_proposal": {"present": True, "amount": 950000},
        }
        payload = {"documents": docs}
        payload.update(extra)
        return payload

    def test_unparseable_as_of_on_not_expired_abstains(self):
        from checker import evaluate_submission
        v = evaluate_submission(
            self.conn, self.tx, self.checklist,
            self._complete(as_of="not-a-date"))
        self.assertIn(v["decision"], ("ABSTAIN", "NEEDS_REVIEW"), v)
        self.assertNotEqual(v["decision"], "PASS", v)

    def test_missing_as_of_on_not_expired_abstains(self):
        from checker import evaluate_submission
        v = evaluate_submission(
            self.conn, self.tx, self.checklist, self._complete())
        self.assertIn(v["decision"], ("ABSTAIN", "NEEDS_REVIEW"), v)
        self.assertNotEqual(v["decision"], "PASS", v)


class Rev3ChecksumMismatchMessage(unittest.TestCase):
    def test_checksum_only_mismatch_says_checksum_not_row_count(self):
        from core import MigrationMismatch
        exc = MigrationMismatch([{
            "table": "rule", "source": 10, "target": 10, "checksum_match": False,
        }])
        msg = str(exc).lower()
        self.assertIn("checksum mismatch", msg)
        self.assertNotIn("row-count mismatch", msg)


class Rev3UpstreamTokenSeparation(unittest.TestCase):
    def _restore(self, adapter_prev, upstream_prev):
        if adapter_prev is None:
            os.environ.pop("PROCEMP_ADAPTER_TOKEN", None)
        else:
            os.environ["PROCEMP_ADAPTER_TOKEN"] = adapter_prev
        if upstream_prev is None:
            os.environ.pop("PROCEMP_UPSTREAM_TOKEN", None)
        else:
            os.environ["PROCEMP_UPSTREAM_TOKEN"] = upstream_prev

    def _capture_auth(self):
        seen = {"auth": None}

        class CaptureHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                seen["auth"] = self.headers.get("Authorization")
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length:
                    self.rfile.read(length)
                body = b'{"message":{"content":"{}"}}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), CaptureHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, port, seen

    def test_adapter_token_is_not_forwarded_to_upstream(self):
        import model_adapter_server as mas
        adapter_prev = os.environ.get("PROCEMP_ADAPTER_TOKEN")
        upstream_prev = os.environ.get("PROCEMP_UPSTREAM_TOKEN")
        os.environ["PROCEMP_ADAPTER_TOKEN"] = "adapter-only-secret-000000000001"
        os.environ.pop("PROCEMP_UPSTREAM_TOKEN", None)
        server, port, seen = self._capture_auth()
        try:
            client = mas.UpstreamClient(
                "ollama", f"http://127.0.0.1:{port}/api/chat", "stub")
            client.complete("sys", "user")
            self.assertIsNone(seen["auth"])
        finally:
            server.shutdown()
            server.server_close()
            self._restore(adapter_prev, upstream_prev)

    def test_upstream_token_is_sent_when_set(self):
        import model_adapter_server as mas
        adapter_prev = os.environ.get("PROCEMP_ADAPTER_TOKEN")
        upstream_prev = os.environ.get("PROCEMP_UPSTREAM_TOKEN")
        os.environ["PROCEMP_ADAPTER_TOKEN"] = "adapter-only-secret-000000000001"
        os.environ["PROCEMP_UPSTREAM_TOKEN"] = "upstream-secret-0000000000000001"
        server, port, seen = self._capture_auth()
        try:
            client = mas.UpstreamClient(
                "ollama", f"http://127.0.0.1:{port}/api/chat", "stub")
            client.complete("sys", "user")
            self.assertEqual(seen["auth"], "Bearer upstream-secret-0000000000000001")
        finally:
            server.shutdown()
            server.server_close()
            self._restore(adapter_prev, upstream_prev)


if __name__ == "__main__":
    unittest.main()

