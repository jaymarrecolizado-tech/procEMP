"""Deterministic document checker (build step 4).

The LLM is NOT in this path. Extraction produces structured fields; this module
applies the BAC-approved required-document checklist deterministically and emits
an evidence-backed, advisory verdict.

Key compliance nuance: "the document is absent" and "the extractor could not read
the field" are different. The first is FAIL, the second is ABSTAIN -> human.
An AI system must never turn an OCR failure into a bidder disqualification.
"""

from __future__ import annotations

from datetime import date

from core import (
    CoreError, get_tx, get_rule, resolve_rules, submit_verdict,
    append_event, sha256_text, now, canonical,
)

MODEL_VERSION = "rules-engine-1.0-no-llm"


def _as_date(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError):
        return None


def _field(doc, name):
    """Return (present, value). Missing field => abstain, never FAIL."""
    if not isinstance(doc, dict) or name not in doc:
        return False, None
    return True, doc[name]


def _is_true(value):
    """True only for the boolean True — not 'true', 'false', 1, or None."""
    return value is True


CIRC_06_2026_PERMIT_REF = "GPPB Circular 06-2026 §4.3.2"


def _philgeps_platinum(documents):
    phil = documents.get("philgeps_registration")
    if not isinstance(phil, dict) or phil.get("status") == "UNREADABLE":
        return False
    return _is_true(phil.get("present")) and _is_true(phil.get("platinum"))


def _eval_mayors_permit_circ_06_2026(key, doc, documents, as_of,
                                    missing, invalid, notes, spans, abstain):
    """Mayor's/Business Permit under GPPB Circular 06-2026 §4.3.2.

    An expired permit is acceptable with an official receipt for the
    renewal application. A PhilGEPS Platinum certificate may substitute
    for the permit.
    """
    if _philgeps_platinum(documents):
        spans.append({"field": "philgeps_registration.platinum", "value": True})
        notes.append(
            "Mayor's/Business Permit satisfied by PhilGEPS Platinum certificate "
            f"({CIRC_06_2026_PERMIT_REF})"
        )
        return
    if doc is None:
        missing.append(key)
        notes.append(f"{key}: not submitted")
        return
    if isinstance(doc, dict) and doc.get("status") == "UNREADABLE":
        abstain.append(f"{key}: document unreadable, cannot determine contents")
        return
    ok, present = _field(doc, "present")
    if not ok:
        abstain.append(f"{key}.present: field not extracted")
        return
    if not present:
        missing.append(key)
        notes.append(f"{key}: marked not present")
        return
    ok, val = _field(doc, "valid_until")
    if not ok:
        abstain.append(f"{key}.valid_until: field not extracted")
        return
    expiry = _as_date(val)
    if expiry is None:
        abstain.append(f"{key}.valid_until: unparseable date {val!r}")
        return
    if as_of is None:
        abstain.append(
            f"{key}.valid_until: as_of date missing or unparseable; "
            "cannot determine expiry"
        )
        return
    if expiry < as_of:
        or_ok, or_val = _field(doc, "official_receipt_for_renewal")
        if or_ok and _is_true(or_val):
            spans.append({"field": f"{key}.valid_until", "value": val})
            spans.append({"field": f"{key}.official_receipt_for_renewal", "value": True})
            notes.append(
                "expired Mayor's/Business Permit accepted with official receipt "
                f"for the renewal application ({CIRC_06_2026_PERMIT_REF})"
            )
            return
        invalid.append(key)
        notes.append(f"{key}: expired on {expiry.isoformat()}")
        spans.append({"field": f"{key}.valid_until", "value": val})
        return
    spans.append({"field": f"{key}.present", "value": True})
    spans.append({"field": f"{key}.valid_until", "value": val})


def evaluate_submission(conn, tx_id, checklist, extracted, actor_id="rules-engine",
                        evidence_map=None, extraction_meta=None, citation_resolver=None):
    """checklist: BAC-approved per-transaction required-document list.
       extracted: structured fields from the OCR/extraction pipeline.
       evidence_map: optional {field: {page, bbox, snippet}} from OCR.
       extraction_meta: optional {model_version, prompt_hash} from the extractor.
    """
    if not checklist.get("approved_by"):
        raise CoreError("checklist must carry approved_by (a named BAC Secretariat officer)")
    tx = get_tx(conn, tx_id)
    if checklist.get("ruleset_version") != tx["ruleset_version"]:
        raise CoreError("checklist ruleset_version does not match the pinned transaction ruleset")
    resolved = resolve_rules(conn, tx["posting_date"], tx["regime"])
    if get_rule(conn, resolved, "CHECKLIST_AUTHORITY") != "BAC_APPROVED_PER_TRANSACTION":
        raise CoreError("checklist authority is not configured for this regime")

    raw_as_of = extracted.get("as_of")
    if raw_as_of is None or (isinstance(raw_as_of, str) and not str(raw_as_of).strip()):
        as_of = None
    else:
        as_of = _as_date(raw_as_of)
    documents = extracted.get("documents", {})
    missing, invalid, notes, spans, citations, abstain = [], [], [], [], [], []

    for item in checklist["documents"]:
        key = item["key"]
        ref = item.get("section_ref", "BAC-approved checklist / Instructions to Bidders")
        if citation_resolver:
            citation = citation_resolver(ref, tx_id)
            citations.append(citation or {
                "section": ref, "verified": False,
                "reason": "citation resolver returned no passage",
            })
        else:
            citations.append({"section": ref, "verified": True,
                              "source": "BAC_APPROVED_CHECKLIST"})
        checks = item.get("checks", [{"type": "present"}])
        if any(c.get("type") == "circ_06_2026_s4_3_2" for c in checks):
            _eval_mayors_permit_circ_06_2026(
                key, documents.get(key), documents, as_of,
                missing, invalid, notes, spans, abstain)
            continue
        if key not in documents:
            missing.append(key)
            notes.append(f"{key}: not submitted")
            continue
        doc = documents[key]
        if doc is None:
            abstain.append(f"{key}: extraction produced no data")
            continue
        if isinstance(doc, dict) and doc.get("status") == "UNREADABLE":
            abstain.append(f"{key}: document unreadable, cannot determine contents")
            continue
        for check in item.get("checks", [{"type": "present"}]):
            ctype = check["type"]
            if ctype == "present":
                ok, val = _field(doc, "present")
                if not ok:
                    abstain.append(f"{key}.present: field not extracted")
                elif not val:
                    missing.append(key)
                    notes.append(f"{key}: marked not present")
                else:
                    spans.append({"field": f"{key}.present", "value": True})
            elif ctype == "signed":
                ok, val = _field(doc, "signed")
                if not ok:
                    abstain.append(f"{key}.signed: field not extracted")
                elif not val:
                    invalid.append(key)
                    notes.append(f"{key}: signature missing")
                else:
                    spans.append({"field": f"{key}.signed", "value": True})
            elif ctype == "notarized":
                ok, val = _field(doc, "notarized")
                if not ok:
                    abstain.append(f"{key}.notarized: field not extracted")
                elif not val:
                    invalid.append(key)
                    notes.append(f"{key}: not notarized")
                else:
                    spans.append({"field": f"{key}.notarized", "value": True})
            elif ctype == "not_expired":
                ok, val = _field(doc, "valid_until")
                if not ok:
                    abstain.append(f"{key}.valid_until: field not extracted")
                    continue
                expiry = _as_date(val)
                if expiry is None:
                    abstain.append(f"{key}.valid_until: unparseable date {val!r}")
                elif as_of is None:
                    abstain.append(
                        f"{key}.valid_until: as_of date missing or unparseable; "
                        "cannot determine expiry"
                    )
                elif expiry < as_of:
                    invalid.append(key)
                    notes.append(f"{key}: expired on {expiry.isoformat()}")
                    spans.append({"field": f"{key}.valid_until", "value": val})
                else:
                    spans.append({"field": f"{key}.valid_until", "value": val})
            elif ctype == "amount_lte_abc":
                ok, val = _field(doc, "amount")
                if not ok:
                    abstain.append(f"{key}.amount: field not extracted")
                    continue
                limit = check.get("limit")
                if limit is None:
                    abstain.append(f"{key}.amount: no ABC limit supplied")
                elif float(val) > float(limit):
                    invalid.append(key)
                    notes.append(f"{key}: amount {val} exceeds ABC {limit}")
                    spans.append({"field": f"{key}.amount", "value": val})
                else:
                    spans.append({"field": f"{key}.amount", "value": val})
            else:
                raise CoreError(f"unknown check type: {ctype}")

    if evidence_map:
        for span in spans:
            extra = evidence_map.get(span["field"])
            if extra:
                span.update(extra)

    if abstain:
        decision, confidence = "ABSTAIN", 0.0
        notes.append("Abstained due to unextracted fields, NOT due to a model probability")
    elif missing or invalid:
        decision, confidence = "FAIL", 1.0
    else:
        decision, confidence = "PASS", 1.0

    extraction_meta = extraction_meta or {}
    verdict = submit_verdict(conn, tx_id, {
        "status": decision, "decision": decision, "confidence": confidence,
        "missing_documents": sorted(set(missing)),
        "invalid_documents": sorted(set(invalid)),
        "notes": notes + [f"abstain_reasons: {canonical(abstain)}" if abstain else "deterministic evaluation"],
        "evidence_spans": spans, "rule_citations": citations,
        "model_version": extraction_meta.get("extraction_model_version", MODEL_VERSION),
        "rules_engine_version": MODEL_VERSION,
        "ruleset_version": tx["ruleset_version"],
        "corpus_snapshot_id": tx["corpus_snapshot_id"],
        "prompt_hash": extraction_meta.get("prompt_hash", sha256_text("no-prompt-deterministic")),
        "checklist_approved_by": checklist["approved_by"],
        "evaluated_at": now(),
    }, actor_id=actor_id, actor_role="RULES_ENGINE")
    return verdict


def sample_checklist(ruleset_version):
    """Illustrative only — a real checklist is generated in Stage 1 and signed by the BAC."""
    return {
        "approved_by": "BAC_SECRETARIAT_DEMO_ONLY",
        "ruleset_version": ruleset_version,
        "documents": [
            {"key": "philgeps_registration", "section_ref": "IRR RA 12009 Sec. 59.1 / ITB checklist",
             "checks": [{"type": "present"}, {"type": "not_expired"}]},
            {"key": "omnibus_sworn_statement", "section_ref": "IRR RA 12009 Sec. 59.1 / ITB checklist",
             "checks": [{"type": "present"}, {"type": "signed"}, {"type": "notarized"}]},
            {"key": "bid_securing_declaration", "section_ref": "IRR RA 12009 Sec. 59.1 / ITB checklist",
             "checks": [{"type": "present"}, {"type": "signed"}]},
            {"key": "financial_proposal", "section_ref": "IRR RA 12009 Sec. 59.1 / ITB checklist",
             "checks": [{"type": "present"}, {"type": "amount_lte_abc", "limit": 1000000}]},
        ],
    }
