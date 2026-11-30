# This is free software for the public good of a permacomputer hosted at
# permacomputer.com, an always-on computer by the people, for the people.
# One which is durable, easy to repair, & distributed like tap water
# for machine learning intelligence.
"""Regression tests for upstream vendored library hardening:
toolcall_repair.py, provenance.py, and mcp_wire.py.
"""

import email.message
import http.server
import io
import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from tools import mcp_wire as W  # noqa: E402
import provenance as P  # noqa: E402
import toolcall_repair as R  # noqa: E402


class TestToolcallRepairHardening(unittest.TestCase):

    def test_leak_tail_regex_is_linear_on_pathological_inputs(self):
        for evil in (
            "</>" * 50 + "x",
            "]<]" * 50 + "x",
            "]<]a" * 50 + "x",
            " " * 2000 + "x",
        ):
            t0 = time.monotonic()
            self.assertEqual(R._LEAK_TAIL_RE.sub("", evil), evil)
            self.assertLess(time.monotonic() - t0, 0.25, evil[:20])
        self.assertEqual(
            R._LEAK_TAIL_RE.sub("", "catan/ocean.py</</path"), "catan/ocean.py"
        )
        self.assertEqual(R._LEAK_TAIL_RE.sub("", "cmd]<]minimax[>[</command>"), "cmd")
        self.assertEqual(R._LEAK_TAIL_RE.sub("", "docs/a<b>.md"), "docs/a<b>.md")

    def test_refused_repair_omits_repair_name_from_noted(self):
        seen = []
        R.set_recorder(lambda s, a, **k: seen.append((s, a)))
        try:
            args, repairs = R.repair_arguments(
                '{"path": "/tmp/a.py", "content": "he said "hi" twice", "x": [}'
            )
        finally:
            R.set_recorder(None)
        self.assertEqual(args, {})
        self.assertEqual(repairs, [])
        self.assertEqual(seen, [("json_repair", "refused")])

    def test_repair_json_preserves_valid_escaped_backslashes(self):
        repaired = R._repair_json('{"p": "C:\\\\alpha",}')
        self.assertEqual(json.loads(repaired), {"p": "C:\\alpha"})
        args, repairs = R.repair_arguments('{"p": "C:\\\\alpha",}')
        self.assertEqual(args, {"p": "C:\\alpha"})
        self.assertEqual(repairs, ["json_repair"])

    def test_unescape_json_body_preserves_nul_bytes(self):
        self.assertEqual(R._unescape_json_body("a\x00b\\nc\\\\nd"), "a\x00b\nc\\nd")

    def test_single_field_object_rejects_compact_multi_field_json(self):
        self.assertIsNone(R._single_field_object('{"a":"x","b":"y"}'))
        self.assertIsNone(R._single_field_object('{"a": "x", "b": "y"}'))
        self.assertEqual(
            R._single_field_object('{"command":"grep -rn "a\\|b" ."}}</tool_call>'),
            {"command": 'grep -rn "a\\|b" .'},
        )

    def test_bare_fallback_sanitizes_lone_surrogates(self):
        args, repairs = R.repair_arguments(
            "echo hi \ud800 there", primary_key="command"
        )
        self.assertEqual(args, {"command": "echo hi \ufffd there"})
        self.assertEqual(repairs, [])


class TestProvenanceHardening(unittest.TestCase):

    def _closed_session_lines(self):
        l0, h0 = P.chain_line({"type": "session", "status": "active"}, None)
        l1, h1 = P.chain_line({"type": "message", "role": "user"}, h0)
        root = P.session_root([h0, h1])
        l2, h2 = P.chain_line(
            {
                "type": "session",
                "status": "closed",
                "sessionRoot": root,
                **P.version_fields(),
            },
            h1,
        )
        return [l0, l1, l2], h2

    def test_post_close_message_is_a_break(self):
        lines, h_closed = self._closed_session_lines()
        extra, _ = P.chain_line(
            {"type": "message", "role": "user", "content": "forged"}, h_closed
        )
        rep = P.verify_lines(lines + [extra])
        self.assertEqual(rep["state"], P.CORRUPTED)
        self.assertEqual(rep["breaks"], 1)
        self.assertEqual(rep["first_break"], 3)
        self.assertEqual(rep["first_break_reason"], "post_close_entry")

    def test_extra_line_after_session_end_is_a_break(self):
        lines, h_closed = self._closed_session_lines()
        end, h_end = P.chain_line(
            {"type": "message", "role": "system", "subtype": "session_end"}, h_closed
        )
        self.assertEqual(P.verify_lines(lines + [end])["state"], P.VERIFIED)
        extra, _ = P.chain_line(
            {"type": "message", "role": "system", "subtype": "session_end"}, h_end
        )
        rep = P.verify_lines(lines + [end, extra])
        self.assertEqual(rep["state"], P.CORRUPTED)
        self.assertEqual(rep["first_break_reason"], "post_close_entry")

    def test_closed_record_missing_session_root_is_a_break(self):
        l0, h0 = P.chain_line({"type": "session", "status": "active"}, None)
        l1, _ = P.chain_line({"type": "session", "status": "closed"}, h0)
        rep = P.verify_lines([l0, l1])
        self.assertEqual(rep["state"], P.CORRUPTED)
        self.assertEqual(rep["first_break_reason"], "missing_session_root")

    def test_chain_line_rejects_nan_and_infinity(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                P.chain_line({"x": bad}, None)

    def test_merkle_tree_and_session_root_enforce_32_byte_hashes(self):
        with self.assertRaises(ValueError):
            P.MerkleTree.build([b"short"])
        with self.assertRaises(ValueError):
            P.MerkleTree.build([P.ZERO_HASH, b"short"])
        with self.assertRaises(ValueError):
            P.session_root(["abcd"])

    def test_verify_proof_rejects_bad_lengths_and_index_mismatch_without_raising(self):
        leaves = [P.hash_leaf(f"leaf-{i}".encode()) for i in range(4)]
        tree = P.MerkleTree.build(leaves)
        good = tree.proof(1)
        self.assertTrue(P.verify_proof(good))
        # Wrong leaf/root/sibling lengths return False instead of raising.
        self.assertFalse(P.verify_proof(P.MerkleProof(b"short", 0, (), tree.root)))
        self.assertFalse(
            P.verify_proof(P.MerkleProof(good.leaf, 1, good.siblings, b"short"))
        )
        bad_sib = (P.ProofNode(b"short", True), good.siblings[1])
        self.assertFalse(
            P.verify_proof(P.MerkleProof(good.leaf, 1, bad_sib, good.root))
        )
        # Mismatched, negative, bool, or out-of-range leaf_index returns False.
        self.assertFalse(
            P.verify_proof(P.MerkleProof(good.leaf, 0, good.siblings, good.root))
        )
        self.assertFalse(
            P.verify_proof(P.MerkleProof(good.leaf, -1, good.siblings, good.root))
        )
        self.assertFalse(
            P.verify_proof(P.MerkleProof(good.leaf, True, good.siblings, good.root))
        )
        self.assertFalse(
            P.verify_proof(P.MerkleProof(good.leaf, 5, good.siblings, good.root))
        )


class TestMcpWireHardening(unittest.TestCase):

    def test_rejects_non_http_schemes_and_missing_host(self):
        for bad in (
            "file:///etc/passwd",
            "ftp://example.com/x",
            "javascript:alert(1)",
            "https://",
            "",
        ):
            with self.assertRaises(W.JsonRpcError):
                W.http_post_json(bad, {"a": 1})

    def test_response_size_is_bounded(self):
        class _HugeResponse:
            def __init__(self):
                self.seen_amt = None

            def read(self, amt=None):
                self.seen_amt = amt
                return b"x" * (amt if amt is not None else 1024)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        fake = _HugeResponse()
        with mock.patch.object(W, "MAX_RESPONSE_BYTES", 64), mock.patch.object(
            urllib.request, "urlopen", return_value=fake
        ):
            with self.assertRaises(W.JsonRpcError):
                W.http_post_json("https://vendor.example/mcp", {"a": 1})
        self.assertEqual(fake.seen_amt, 65)

    def test_error_body_read_is_bounded(self):
        seen_amt = []

        class _TrackedBody(io.BytesIO):
            def read(self, amt=None):
                seen_amt.append(amt)
                return super().read(amt)

        err = urllib.error.HTTPError(
            "https://vendor.example/mcp",
            500,
            "err",
            email.message.Message(),
            _TrackedBody(b"e" * 20000),
        )
        with mock.patch.object(urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(W.JsonRpcError) as ctx:
                W.http_post_json("https://vendor.example/mcp", {"a": 1})
        self.assertEqual(seen_amt, [4096])
        self.assertEqual(ctx.exception.http_status, 500)

    def test_redirects_are_refused(self):
        class _RedirectHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.send_response(307)
                self.send_header("Location", "http://127.0.0.1:1/secret")
                self.end_headers()

        srv = http.server.HTTPServer(("127.0.0.1", 0), _RedirectHandler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{srv.server_port}/mcp"
            with self.assertRaises(W.JsonRpcError) as ctx:
                W.http_post_json(url, {"jsonrpc": "2.0", "id": 1}, timeout=5)
            self.assertEqual(ctx.exception.http_status, 307)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_jsonrpc_result_error_and_falsy_and_bool_id(self):
        with self.assertRaises(W.JsonRpcError):
            W.jsonrpc_result(json.dumps({"jsonrpc": "2.0", "id": 1, "error": {}}))
        for val in (0, False, "", []):
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": val})
            self.assertEqual(W.jsonrpc_result(body, request_id=1), val)
        self.assertEqual(
            W.jsonrpc_result(
                json.dumps({"jsonrpc": "2.0", "id": 1, "result": None}), request_id=1
            ),
            {},
        )
        bool_id_body = json.dumps({"jsonrpc": "2.0", "id": True, "result": {"ok": 1}})
        with self.assertRaises(W.JsonRpcError):
            W.jsonrpc_result(bool_id_body, request_id=1)

    def test_sse_payloads_line_splitting_and_single_space(self):
        body = 'data: {"text": "a\u2028b\u2029c"}\r\n\r\n'
        msgs = W.jsonrpc_messages(body)
        self.assertEqual(msgs, [{"text": "a\u2028b\u2029c"}])
        self.assertEqual(list(W._sse_payloads("data:  kept\n\n")), [" kept"])

    def test_tool_text_handles_non_list_content(self):
        for bad in (42, "oops", {"text": "nope"}):
            self.assertEqual(W.tool_text({"content": bad}), ("", False))


if __name__ == "__main__":
    unittest.main()
