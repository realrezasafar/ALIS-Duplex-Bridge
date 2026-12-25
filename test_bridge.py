"""Offline unit, fault-injection and CLI integration tests; no real provider calls."""
import io
import json
import urllib.error
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import bridge as b


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name)/"queue.sqlite")
        self.store = b.Store(self.path)
        self.t = 1000
        self.limits = b.Limits(max_turns=4, max_requests=8)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def submit(self, key="example", mode="mock", start="openai", limits=None):
        models = {"openai":"test-openai", "anthropic":"test-anthropic"}
        return self.store.submit("Review a harmless synthetic example.", key, mode, start,
                                 models if mode=="api" else {}, limits or self.limits, self.t)

    def inspect(self, jid):
        return self.store.inspect(jid, include_text=True)

    @patch.object(b, "post_json", side_effect=AssertionError("Network not allowed"))
    def test_offline_two_way(self, _http):
        jid=self.submit()
        for k in range(4):
            self.assertTrue(b.step(self.store, now=self.t+k))
        j=self.inspect(jid)
        self.assertEqual(j["state"],"completed")
        ts=j["turns"]
        self.assertEqual([x["provider"] for x in ts],["openai","anthropic","openai","anthropic"])
        for k in range(1,4):
            self.assertIn(b.digest(ts[k-1]["text"])[:12],ts[k]["text"])
        self.assertFalse(b.step(self.store, now=self.t+5))

    def test_reverse_direction(self):
        jid=self.submit(start="anthropic")
        for k in range(4): b.step(self.store,now=self.t+k)
        self.assertEqual([x["provider"] for x in self.inspect(jid)["turns"]],
                         ["anthropic","openai","anthropic","openai"])

    def test_idempotent_submit_and_conflict(self):
        a=self.submit()
        self.assertEqual(a,self.submit())
        self.assertRaises(ValueError,self.submit,start="anthropic")

    def test_restart_committed_turn_and_duplicate_completion(self):
        jid=self.submit()
        c=self.store.claim(now=self.t)
        r=b.mock_call(c)
        self.assertTrue(self.store.finish(c,r,now=self.t+1))
        self.assertFalse(self.store.finish(c,r,now=self.t+2))
        self.store.close()
        self.store=b.Store(self.path)
        c2=self.store.claim(now=self.t+3)
        self.assertEqual(c2["provider"],"anthropic")
        self.assertNotEqual(c2["call_id"],c["call_id"])
        self.store.finish(c2,b.mock_call(c2),now=self.t+4)
        self.assertEqual(len(self.inspect(jid)["turns"]),2)

    def test_concurrent_claim_prevented(self):
        jid=self.submit()
        c=self.store.claim(now=self.t)
        other=b.Store(self.path)
        try:
            self.assertIsNone(other.claim(now=self.t+1))
            self.assertTrue(other.finish(c,b.mock_call(c),now=self.t+2))
            self.assertIsNotNone(self.store.claim(now=self.t+3))
        finally: other.close()

    def test_crash_unknown_and_stale_receipt(self):
        jid=self.submit()
        c=self.store.claim(now=self.t)
        self.store.close()
        self.store=b.Store(self.path)
        self.assertIsNone(self.store.claim(now=self.t+60))
        self.assertEqual(self.inspect(jid)["state"],"unknown")
        self.assertFalse(self.store.finish(c,b.mock_call(c),now=self.t+61))
        self.assertEqual(self.inspect(jid)["requests"],1)

    def test_transport_ambiguity_no_retry(self):
        jid=self.submit()
        c=self.store.claim(now=self.t)
        self.store.finish(c,error=b.AdapterError("unknown","transport failure"),now=self.t+1)
        self.assertEqual(self.inspect(jid)["state"],"unknown")
        self.assertIsNone(self.store.claim(now=self.t+60))

    def test_rate_limit_rejected_retry_backoff(self):
        jid=self.submit()
        c1=self.store.claim(now=self.t)
        self.store.finish(c1,error=b.AdapterError("rejected","HTTP 429",8),now=self.t+1)
        self.assertIsNone(self.store.claim(now=self.t+8))
        c2=self.store.claim(now=self.t+9)
        self.assertEqual(c1["turn"],c2["turn"])
        self.assertEqual(c1["provider"],c2["provider"])
        self.assertNotEqual(c1["call_id"],c2["call_id"])
        self.assertFalse(self.store.finish(c1,b.mock_call(c1),now=self.t+10))
        self.store.finish(c2,b.mock_call(c2),now=self.t+10)
        j=self.inspect(jid)
        self.assertEqual(j["requests"],2)
        self.assertEqual(len(j["turns"]),1)
        self.assertEqual(j["attempts"][0]["request_sha256"],j["attempts"][1]["request_sha256"])

    def test_retry_cap(self):
        jid=self.submit(limits=replace(self.limits,max_retries=1))
        a=self.store.claim(now=self.t)
        self.store.finish(a,error=b.AdapterError("rejected","HTTP 429"),now=self.t)
        a=self.store.claim(now=self.t+2)
        self.store.finish(a,error=b.AdapterError("rejected","HTTP 429"),now=self.t+2)
        self.assertEqual(self.inspect(jid)["state"],"stopped")

    def test_request_limit(self):
        jid=self.submit(limits=replace(self.limits,max_requests=2))
        b.step(self.store,now=self.t); b.step(self.store,now=self.t+1)
        self.assertEqual(self.inspect(jid)["state"],"stopped")
        self.assertEqual(self.inspect(jid)["requests"],2)

    def test_proxy_budget_preflight(self):
        jid=self.submit(limits=replace(self.limits,token_proxy_budget=10))
        self.assertFalse(b.step(self.store,now=self.t))
        self.assertEqual(self.inspect(jid)["requests"],0)
        self.assertEqual(self.inspect(jid)["reason"],"token proxy budget")

    def test_runtime_deadline(self):
        jid=self.submit(limits=replace(self.limits,max_runtime_s=1))
        self.assertIsNone(self.store.claim(now=self.t+1))
        self.assertEqual(self.inspect(jid)["state"],"stopped")

    def test_stop_marker(self):
        jid=self.submit()
        c=self.store.claim(now=self.t)
        self.store.finish(c,b.Result("Done\n[BRIDGE_DONE]","mock",10,10),now=self.t)
        self.assertEqual(self.inspect(jid)["reason"],"model stop marker")
        self.assertIsNone(self.store.claim(now=self.t+1))

    def test_cancel_queued(self):
        jid=self.submit()
        self.store.cancel(jid)
        self.assertEqual(self.inspect(jid)["state"],"cancelled")
        self.assertIsNone(self.store.claim(now=self.t))

    def test_cancel_running_retains_receipt_but_stops(self):
        jid=self.submit()
        c=self.store.claim(now=self.t)
        self.store.cancel(jid)
        self.store.finish(c,b.mock_call(c),now=self.t+1)
        self.assertEqual(self.inspect(jid)["state"],"cancelled")
        self.assertEqual(len(self.inspect(jid)["turns"]),1)
        self.assertIsNone(self.store.claim(now=self.t+2))

    def test_api_jobs_not_claimed_without_opt_in(self):
        jid=self.submit(mode="api")
        self.assertIsNone(self.store.claim(now=self.t))
        self.assertEqual(self.inspect(jid)["state"],"queued")
        self.assertEqual(self.store.claim(allow_api=True,now=self.t)["mode"],"api")

    def test_redaction_and_output_cap(self):
        jid=self.submit(limits=replace(self.limits,max_output_bytes=100))
        c=self.store.claim(now=self.t)
        with patch.dict(os.environ,{"OPENAI_API_KEY":"test-private-key-1234567890"}):
            self.store.finish(c,b.Result("test-private-key-1234567890 sk-abcdefghijklmnop " + "A"*300,
                                         "mock-id",10,10),now=self.t)
        t=self.inspect(jid)["turns"][0]["text"]
        self.assertNotIn("private-key",t)
        self.assertNotIn("sk-abcdef",t)
        self.assertLessEqual(len(t.encode()),100)

    @patch.object(b,"post_json")
    def test_openai_adapter_schema(self, req):
        self.submit(mode="api")
        c=self.store.claim(allow_api=True,now=self.t)
        req.return_value={"id":"test-generated","choices":[{"finish_reason":"stop","message":{"content":"hello"}}],
                          "usage":{"prompt_tokens":10,"completion_tokens":4}}
        with patch.dict(os.environ,{"OPENAI_API_KEY":"synthetic-key-only"}):
            r=b.api_call(c)
        self.assertEqual(r.text, "hello")
        args=req.call_args.args
        self.assertEqual(args[0],"https://api.openai.com/v1/chat/completions")
        self.assertFalse(args[2]["store"])
        self.assertEqual(args[2]["max_completion_tokens"], self.limits.max_output_tokens)
        self.assertNotIn("tools",args[2])

    @patch.object(b,"post_json")
    def test_anthropic_adapter_schema(self,req):
        self.submit(mode="api",start="anthropic")
        c=self.store.claim(allow_api=True,now=self.t)
        req.return_value={"id":"test-claude","stop_reason":"end_turn","content":[{"type":"text","text":"review"}],
                          "usage":{"input_tokens":8,"output_tokens":5}}
        with patch.dict(os.environ,{"ANTHROPIC_API_KEY":"synthetic-key-only"}):
            r=b.api_call(c)
        self.assertEqual(r.text,"review")
        args=req.call_args.args
        self.assertEqual(args[0],"https://api.anthropic.com/v1/messages")
        self.assertEqual(args[1]["anthropic-version"],"2023-06-01")
        self.assertEqual(args[2]["max_tokens"],self.limits.max_output_tokens)
        self.assertNotIn("tools",args[2])

    def test_malformed_provider_response_unknown(self):
        with self.assertRaises(b.AdapterError) as e:
            b.parse_result("openai",{"choices":[]})
        self.assertEqual(e.exception.kind,"unknown")

    def test_worker_window_clamps_socket_timeout(self):
        self.submit()
        c=self.store.claim(now=self.t,worker_remaining=0.5)
        self.assertEqual(c["timeout"],0.5)

    def test_provider_truncation_marked(self):
        obj={"id":"mock","choices":[{"finish_reason":"length","message":{"content":"Partial"}}],
             "usage":{"prompt_tokens":10,"completion_tokens":4}}
        self.assertTrue(b.parse_result("openai",obj).text.endswith("[OUTPUT TRUNCATED BY PROVIDER]"))

    @patch("bridge.urllib.request.build_opener")
    def test_http_429_retry_after(self, build):
        build.return_value.open.side_effect=urllib.error.HTTPError(
            "https://api.openai.com/v1/chat/completions",429,"synthetic rate limit",
            {"Retry-After":"30"},io.BytesIO(b"Never logged secret"))
        with self.assertRaises(b.AdapterError) as e:
            b.post_json("https://api.openai.com/v1/chat/completions",{},{"test":True},1)
        self.assertEqual(e.exception.kind,"rejected")
        self.assertEqual(e.exception.retry_after,30)
        self.assertNotIn("secret",str(e.exception))

    @patch("bridge.urllib.request.build_opener")
    def test_http_503_not_retried(self, build):
        build.return_value.open.side_effect=urllib.error.HTTPError(
            "https://api.anthropic.com/v1/messages",503,"synthetic outage",
            {},io.BytesIO(b"Hidden response body"))
        with self.assertRaises(b.AdapterError) as e:
            b.post_json("https://api.anthropic.com/v1/messages",{},{"test":True},1)
        self.assertEqual(e.exception.kind,"unknown")

    def test_redirect_handler_refuses(self):
        self.assertIsNone(b.NoRedirect().redirect_request(None,None,302,"test",{},
                                                            "https://example.invalid"))

    def test_cli_end_to_end(self):
        cmd=[sys.executable,"-B",str(Path(__file__).with_name("bridge.py")),
             "--db",str(Path(self.tmp.name)/"cli.sqlite")]
        def run(*args):
            return json.loads(subprocess.check_output(cmd+list(args), text=True))
        a=run("submit","--key","cli-example","--goal","Review this synthetic note.","--max-turns","4")
        d=run("worker","--max-steps","4")
        self.assertEqual(d["attempts_processed"],4)
        t=run("transcript",a["id"])
        self.assertEqual(t["state"],"completed")
        self.assertEqual(len(t["turns"]),4)
        self.assertEqual(run("worker")["attempts_processed"],0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
