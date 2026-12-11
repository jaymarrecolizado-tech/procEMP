"""Schema-constrained adapter for real local LLMs (no training/fine-tune required).

Sits between ProcEMP's ``extraction.LocalHTTPBackend`` contract and a local
chat/completions model server (Ollama, llama.cpp OpenAI-compatible server,
vLLM, etc.). It prompts the model to return ProcEMP extraction JSON, extracts
JSON from the response, performs light shape normalization, and returns a JSON
object for ProcEMP validation.

IMPORTANT:
- Advisory plumbing/integration only. It does NOT make procurement decisions.
- ProcEMP still fail-closes: invalid schema/confidence/types/hallucinated
  fields become ABSTAIN through ``extraction.validate_output``/checker.
- Use approved, non-confidential samples only. Keep upstream and this adapter
  on loopback. Verify RA 10173/NPC/DPIA/governance before production use.
- A base (non-fine-tuned) model may have low schema-valid rates; that is why
  validation and human review exist.
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from core import (
    CoreError, upstream_auth_headers, canonical, read_limited,
    MAX_REQUEST_BYTES, MAX_RESPONSE_BYTES, ADAPTER_TOKEN_ENV,
    require_adapter_token, validate_secret_token,
)
from extraction import load_schema, validate_output
from training_adapter import _pages_text, build_instruction


def _assert_loopback(url, label="endpoint"):
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or ""
    if host in ("localhost", "127.0.0.1", "::1"):
        return
    try:
        import ipaddress
        if ipaddress.ip_address(host).is_loopback:
            return
    except Exception:
        pass
    raise CoreError(f"refusing non-loopback {label}: {host}")


def _extract_json(text):
    if not isinstance(text, str):
        return None
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass
    # fenced block
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S | re.I)
    if m:
        try:
            return json.loads(m.group(1))
        except Exception:
            pass
    # first object .. last object
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except Exception:
            pass
    return None


def normalize_response(obj, *, model_version):
    """Best-effort normalization for common model output mistakes.

    Never invents document/field values. Only adjusts envelope shape (list
    vs map, common type/confidence key aliases) and fills missing
    model_version/confidence where safely inferable. Unrecognizable shapes
    are returned unchanged so the strict validator fails closed instead of
    the adapter crashing.
    """
    if not isinstance(obj, dict):
        return obj
    out = json.loads(canonical(obj))
    out.setdefault("model_version", model_version)
    docs = out.get("documents")
    if not isinstance(docs, dict):
        # models often return documents as a list; items may key the doc type
        # as "type", "document_type" or "doc_type" (values kept verbatim)
        if isinstance(docs, list):
            mapped = {}
            for item in docs:
                if not isinstance(item, dict):
                    continue
                type_key = next(
                    (k for k in ("type", "document_type", "doc_type")
                     if item.get(k)), None)
                if type_key:
                    mapped[item[type_key]] = {
                        k: v for k, v in item.items() if k != type_key}
            if mapped:
                out["documents"] = mapped
                docs = mapped
        if not isinstance(docs, dict):
            return out
    for key, doc in list(docs.items()):
        if not isinstance(doc, dict):
            continue
        doc.setdefault("status", "OK")
        if "confidence" not in doc and isinstance(doc.get("field_confidences"), dict):
            # common model envelope alias; confidence values preserved as-is
            doc["confidence"] = doc["field_confidences"]
        if "fields" in doc and "confidence" not in doc and isinstance(doc["fields"], dict):
            # unknown confidence -> 0 so ProcEMP abstains rather than over-trusting
            doc["confidence"] = {k: 0.0 for k in doc["fields"].keys()}
        if "confidence" in doc and "fields" not in doc:
            # invalid shape; leave for validator
            pass
    return out


class UpstreamClient:
    def __init__(self, kind, url, model, timeout=120):
        self.kind = kind
        self.url = url
        self.model = model
        self.timeout = timeout
        _assert_loopback(url, "upstream")

    def complete(self, system, user):
        if self.kind == "ollama":
            payload = {
                "model": self.model,
                "stream": False,
                "format": "json",
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "options": {"temperature": 0},
            }
            data = self._post(self.url, payload)
            return ((data.get("message") or {}).get("content") or "")
        if self.kind == "openai":
            payload = {
                "model": self.model,
                "temperature": 0,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            }
            data = self._post(self.url, payload)
            choices = data.get("choices") or []
            if not choices:
                return ""
            msg = choices[0].get("message") or {}
            return msg.get("content") or choices[0].get("text") or ""
        if self.kind == "llama_cpp":
            payload = {
                "prompt": system + "\n\n" + user,
                "temperature": 0,
                "stream": False,
            }
            data = self._post(self.url, payload)
            return data.get("content") or data.get("generation") or data.get("text") or ""
        raise CoreError(f"unsupported upstream kind: {self.kind}")

    def _post(self, url, payload):
        raw = canonical(payload).encode("utf-8")
        if len(raw) > MAX_REQUEST_BYTES:
            raise CoreError(
                f"upstream request exceeds {MAX_REQUEST_BYTES} bytes"
            )
        req = urllib.request.Request(
            url,
            data=raw,
            headers=upstream_auth_headers({"Content-Type": "application/json"}),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = read_limited(
                    resp, MAX_RESPONSE_BYTES, label="upstream response"
                ).decode("utf-8")
        except Exception as exc:
            raise CoreError(f"upstream request failed: {exc}") from exc
        try:
            return json.loads(body)
        except Exception as exc:
            raise CoreError(f"upstream returned non-JSON: {exc}; body={body[:300]}") from exc


class Adapter:
    def __init__(self, upstream, schema=None):
        self.upstream = upstream
        self.schema = schema or load_schema()

    def handle(self, request):
        pages = request.get("pages") or []
        schema = request.get("schema") or self.schema
        model_version = request.get("model_version") or self.upstream.model
        system = build_instruction(schema, pages)
        system += (
            "\nRespond with ONLY a single JSON object. No markdown, no explanation. "
            "The top-level keys must include model_version and documents."
        )
        user = _pages_text(pages) or "(no text provided)"
        text = self.upstream.complete(system, user)
        obj = _extract_json(text)
        if obj is None:
            return {
                "model_version": model_version,
                "documents": {},
                "_adapter_error": "model did not return parseable JSON",
                "_adapter_excerpt": (text or "")[:500],
            }
        obj = normalize_response(obj, model_version=model_version)
        validation = validate_output(obj, schema, pages)
        if not validation.valid:
            obj["_adapter_validation"] = {
                "valid": False,
                "violations": validation.violations,
                "uncertain_fields": validation.uncertain_fields,
                "note": "ProcEMP will fail closed (ABSTAIN) on invalid extraction output.",
            }
        return obj


def _adapter_token():
    return os.environ.get(ADAPTER_TOKEN_ENV) or None


def _handler_timeout():
    raw = os.environ.get("PROCEMP_ADAPTER_REQUEST_TIMEOUT", "30")
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise CoreError("PROCEMP_ADAPTER_REQUEST_TIMEOUT must be an integer 1-300")
    if value < 1 or value > 300:
        raise CoreError("PROCEMP_ADAPTER_REQUEST_TIMEOUT must be 1-300")
    return value


def _redact(text, token=None):
    text = str(text)
    if token:
        text = text.replace(token, "[redacted]")
    text = re.sub(r"(?i)Authorization:\s*Bearer\s+\S+", "Authorization: Bearer [redacted]", text)
    text = re.sub(r"(?i)Bearer\s+\S+", "Bearer [redacted]", text)
    return text


def _bearer_ok(headers, token):
    """Constant-time Bearer compare on ASCII bytes. Empty expected token is never OK.

    The construction-time token is used even if PROCEMP_ADAPTER_TOKEN is later
    unset in the environment. Non-ASCII Authorization values are 401, never 500.
    """
    if not token:
        return False
    auth = (headers.get("Authorization") or "").strip()
    if not auth:
        return False
    try:
        auth_b = auth.encode("ascii")
        expected_b = ("Bearer " + token).encode("ascii")
    except UnicodeEncodeError:
        return False
    return hmac.compare_digest(auth_b, expected_b)


def make_handler(adapter, token=None):
    """Build a POST handler. Token is resolved here and kept in the closure.

    Later changes to PROCEMP_ADAPTER_TOKEN do not affect a running server.
    There is no unauthenticated POST path.
    """
    if token is not None:
        expected = validate_secret_token(token, ADAPTER_TOKEN_ENV)
    else:
        expected = require_adapter_token()
    timeout_s = _handler_timeout()

    class Handler(BaseHTTPRequestHandler):
        timeout = timeout_s

        def setup(self):
            BaseHTTPRequestHandler.setup(self)
            self._deadline = time.monotonic() + timeout_s
            self._apply_deadline()

        def _apply_deadline(self):
            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("request deadline exceeded")
            self.connection.settimeout(remaining)

        def log_message(self, fmt, *args):
            sys.stderr.write("[adapter] " + _redact(fmt % args, expected) + "\n")

        def _send_json(self, status, payload):
            body = canonical(payload).encode("utf-8")
            if len(body) > MAX_RESPONSE_BYTES:
                if payload != {"error": "response too large"}:
                    self._send_json(502, {"error": "response too large"})
                    return
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_body(self, length):
            remaining = min(length, MAX_REQUEST_BYTES)
            chunks = []
            while remaining > 0:
                self._apply_deadline()
                piece = self.rfile.read(min(remaining, 4096))
                if not piece:
                    break
                chunks.append(piece)
                remaining -= len(piece)
            return b"".join(chunks)

        def do_POST(self):  # noqa: N802
            try:
                if self.headers.get("Transfer-Encoding"):
                    self._send_json(400, {"error": "Transfer-Encoding is not supported"})
                    return
                if "Content-Length" not in self.headers:
                    self._send_json(411, {"error": "Content-Length required"})
                    return
                raw_len = self.headers.get("Content-Length")
                try:
                    length = int(raw_len)
                except (TypeError, ValueError):
                    self._send_json(400, {"error": "invalid Content-Length"})
                    return
                if length < 0:
                    self._send_json(400, {"error": "invalid Content-Length"})
                    return
                if length == 0:
                    self._send_json(400, {"error": "empty body"})
                    return
                if length > MAX_REQUEST_BYTES:
                    self._send_json(413, {
                        "error": "request body too large",
                        "max_bytes": MAX_REQUEST_BYTES,
                    })
                    return
                if not _bearer_ok(self.headers, expected):
                    self._send_json(401, {"error": "unauthorized"})
                    return
                raw = self._read_body(length)
                if len(raw) > MAX_REQUEST_BYTES:
                    self._send_json(413, {
                        "error": "request body too large",
                        "max_bytes": MAX_REQUEST_BYTES,
                    })
                    return
                try:
                    text = raw.decode("utf-8")
                    req = json.loads(text)
                except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
                    self._send_json(400, {"error": "invalid JSON"})
                    return
                if not isinstance(req, dict):
                    self._send_json(400, {"error": "invalid JSON"})
                    return
                self._apply_deadline()
                resp = adapter.handle(req)
                self._send_json(200, resp)
            except TimeoutError:
                self._send_json(408, {"error": "request timeout"})
            except OSError as exc:
                if "timed out" in str(exc).lower():
                    self._send_json(408, {"error": "request timeout"})
                else:
                    sys.stderr.write("[adapter] " + _redact(exc, expected) + "\n")
                    self._send_json(500, {"error": "internal error"})
            except CoreError as exc:
                sys.stderr.write("[adapter] " + _redact(exc, expected) + "\n")
                self._send_json(502, {"error": "upstream model server error"})
            except Exception as exc:
                sys.stderr.write("[adapter] " + _redact(exc, expected) + "\n")
                self._send_json(500, {"error": "internal error"})

        def do_GET(self):  # noqa: N802
            self._send_json(200, {
                "status": "ok",
                "service": "procemp-extraction-adapter",
                "advisory_only": True,
                "auth_required": True,
                "contract": "POST JSON {model_version,schema,pages,options}",
            })

    return Handler


def serve(host="127.0.0.1", port=8092, *, upstream_kind, upstream_url, model, timeout=120):
    # Token is required before any socket bind or upstream client is built.
    token = require_adapter_token()
    _assert_loopback(f"http://{host}", "bind host")
    upstream = UpstreamClient(upstream_kind, upstream_url, model, timeout=timeout)
    adapter = Adapter(upstream)
    server = ThreadingHTTPServer((host, port), make_handler(adapter, token=token))
    print(f"ProcEMP extraction adapter on http://{host}:{port}/ (loopback)")
    print(f"Upstream: {upstream_kind} {upstream_url} model={model}")
    print("Advisory integration only; ProcEMP validates/fail-closes downstream.")
    print(f"{ADAPTER_TOKEN_ENV} is required; the construction-time token is kept if the env is later unset.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv=None):
    p = argparse.ArgumentParser(description="Loopback ProcEMP extraction adapter for local LLM servers")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8092)
    p.add_argument("--upstream-kind", required=True, choices=["ollama", "openai", "llama_cpp"])
    p.add_argument("--upstream-url", required=True,
                   help="Ollama: http://127.0.0.1:11434/api/chat; OpenAI-compatible: http://127.0.0.1:8080/v1/chat/completions; llama.cpp: http://127.0.0.1:8080/completion")
    p.add_argument("--model", required=True, help="Upstream model name/id")
    p.add_argument("--timeout", type=int, default=120)
    args = p.parse_args(argv)
    try:
        serve(args.host, args.port, upstream_kind=args.upstream_kind,
              upstream_url=args.upstream_url, model=args.model, timeout=args.timeout)
    except CoreError as exc:
        sys.stderr.write(f"{ADAPTER_TOKEN_ENV} is required: {exc}\n")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())