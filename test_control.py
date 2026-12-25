"""Real loopback HTTP and launcher tests; provider network calls always simulated."""
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import queue
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import agent_control as c
import bridge as b


K1 = "FixtureOpenAIKey-NoRealProvider"
K2 = "FixtureAnthropicKey-NoRealProvider"
API = {"mode":"api","goal":"Review synthetic data","start":"openai","turns":2,
       "requests":2,"openai_model":"fixture-openai","anthropic_model":"fixture-anthropic",
       "openai_key":K1,"anthropic_key":K2,"consent":True}


class HTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ctrl = c.Controller(self.root/"data")
        self.server = c.LocalHTTP(self.ctrl)
        self.thread = threading.Thread(target=self.server.serve_forever,daemon=True,
                                       kwargs={"poll_interval":.01})
        self.thread.start()

    def tearDown(self):
        self.ctrl.stop()
        if self.ctrl.worker is not None:
            self.ctrl.worker.join(3)
        if self.thread.is_alive():
            self.server.shutdown()
        self.thread.join(2)
        self.server.server_close()
        self.tmp.cleanup()

    def request(self, method, path, payload=None, *, headers=None, raw=None):
        auth = {"Host":self.server.host,"X-ALIS-CSRF":self.server.csrf}
        if method=="POST":
            auth.update({"Origin":self.server.origin,"Content-Type":"application/json"})
        if headers:
            for key,value in headers.items():
                if value is None: auth.pop(key,None)
                else: auth[key]=value
        body=raw if raw is not None else (None if payload is None else json.dumps(payload))
        conn=http.client.HTTPConnection("127.0.0.1",self.server.server_port,timeout=3)
        try:
            conn.request(method,path,body=body,headers=auth)
            result=conn.getresponse()
            body=result.read().decode("utf-8")
            return result.status,dict(result.getheaders()),body
        finally:
            conn.close()

    def status(self):
        code,_,body=self.request("GET","/api/status")
        self.assertEqual(code,200,body)
        return json.loads(body)

    def wait_finished(self):
        for _ in range(200):
            result=self.status()
            if not result["active"]: return result
            time.sleep(.01)
        self.fail("Worker did not finish within 2 seconds.")

    def test_loopback_only_and_page_security_headers(self):
        self.assertEqual(self.server.server_address[0],"127.0.0.1")
        code,headers,body=self.request("GET","/",headers={"X-ALIS-CSRF":None})
        self.assertEqual(code,200)
        self.assertIn("Agent Control Center",body)
        self.assertIn(self.server.csrf,body)
        self.assertIn("default-src 'none'",headers["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'",headers["Content-Security-Policy"])
        self.assertIn("connect-src 'self'",headers["Content-Security-Policy"])
        self.assertEqual(headers["Cache-Control"],"no-store")
        self.assertEqual(headers["X-Frame-Options"],"DENY")
        self.assertEqual(headers["Referrer-Policy"],"no-referrer")
        self.assertNotIn("Access-Control-Allow-Origin",headers)
        self.assertNotIn("<script src=",body)
        self.assertNotIn("<link rel=",body)
        self.assertIn("textContent",body)
        self.assertNotIn("innerHTML",body)
        self.assertIn("blob/main/SUPPORT.md",body)

    def test_wrong_host_rejected_even_with_token(self):
        for host in ("example.com", "localhost", "127.0.0.1:1"):
            code,_,_=self.request("GET","/",headers={"Host":host})
            self.assertEqual(code,403)
            code,_,_=self.request("POST","/api/start",{},headers={"Host":host})
            self.assertEqual(code,403)
        self.assertFalse(list(self.ctrl.directory.iterdir()))

    def test_post_origin_must_match_exact_loopback_url(self):
        for origin in (None,"null","https://example.com",self.server.origin+"/"):
            code,_,_=self.request("POST","/api/start",{},headers={"Origin":origin})
            self.assertEqual(code,403)
        self.assertFalse(list(self.ctrl.directory.iterdir()))

    def test_missing_or_wrong_token_blocks_reads_and_writes(self):
        for token in (None,"bad-token"):
            code,_,_=self.request("GET","/api/status",headers={"X-ALIS-CSRF":token})
            self.assertEqual(code,403)
            code,_,_=self.request("POST","/api/start",{},headers={"X-ALIS-CSRF":token})
            self.assertEqual(code,403)
        self.assertFalse(list(self.ctrl.directory.iterdir()))

    def test_cross_site_fetch_and_cors_preflight_blocked(self):
        code,_,_=self.request("GET","/api/status",headers={"Sec-Fetch-Site":"cross-site"})
        self.assertEqual(code,403)
        code,headers,_=self.request("OPTIONS","/api/start")
        self.assertEqual(code,403)
        self.assertNotIn("Access-Control-Allow-Origin",headers)

    def test_invalid_json_unknown_fields_and_limits(self):
        bads=({"mode":"invalid"},{"extra":"shell"},
              {"goal":"   "},{"goal":"x"*4001},{"turns":13},{"turns":True},
              {"turns":6,"requests":3},{"seconds":301},{"output_tokens":4096},
              {"proxy_budget":100},{"openai_key":K1})
        for bad in bads:
            with self.subTest(bad=list(bad)):
                self.assertEqual(self.request("POST","/api/start",bad)[0],400)
        for raw in ('{"turns":2,"turns":4}','{"turns":NaN}','{bad}'):
            self.assertEqual(self.request("POST","/api/start",raw=raw)[0],400)
        self.assertEqual(self.request("POST","/api/start",{},headers={"Content-Type":"text/plain"})[0],415)
        self.assertEqual(self.request("POST","/api/start",raw="x"*(c.MAX_BODY+1))[0],413)
        self.assertFalse(list(self.ctrl.directory.iterdir()))

    @patch.object(b,"api_call",side_effect=AssertionError("No API in offline demo"))
    @patch.dict(os.environ,{"OPENAI_API_KEY":K1,"ANTHROPIC_API_KEY":K2})
    def test_actual_http_offline_demo_with_configured_env_keys(self, api_call):
        code,_,_=self.request("POST","/api/start",{})
        self.assertEqual(code,202)
        s=self.wait_finished()
        self.assertEqual((s["state"],s["turn"],s["requests"]),("completed",4,4))
        self.assertEqual([x["provider"] for x in s["transcript"]],
                         ["openai","anthropic","openai","anthropic"])
        for prev,next_ in zip(s["transcript"],s["transcript"][1:]):
            self.assertIn(b.digest(prev["text"])[:12],next_["text"])
        api_call.assert_not_called()
        self.assertNotIn(K1,json.dumps(s))
        self.assertNotIn(K2,json.dumps(s))

    def test_reverse_and_proxy_budget_stop(self):
        self.assertEqual(self.request("POST","/api/start",{"start":"anthropic","turns":6,"requests":6})[0],202)
        s=self.wait_finished()
        self.assertEqual([t["provider"] for t in s["transcript"]],
                         ["anthropic","openai","anthropic","openai","anthropic","openai"])
        self.assertEqual(self.request("POST","/api/start",{"proxy_budget":2000,"goal":"x"*3500})[0],202)
        s=self.wait_finished()
        self.assertEqual((s["state"],s["requests"]),("stopped",0))

    def test_api_requires_consent_and_credentials_before_run(self):
        no_consent=dict(API,consent=False)
        self.assertEqual(self.request("POST","/api/start",no_consent)[0],400)
        with patch.dict(os.environ,{"OPENAI_API_KEY":"","ANTHROPIC_API_KEY":""}):
            self.assertEqual(self.request("POST","/api/start",dict(API,openai_key=""))[0],400)
        self.assertEqual(self.request("POST","/api/start",dict(API,goal=K1))[0],400)
        self.assertEqual(self.request("POST","/api/start",dict(API,openai_model=K2))[0],400)
        self.assertFalse(list(self.ctrl.directory.iterdir()))

    def test_explicit_api_fixture_uses_ephemeral_keys_and_redacts(self):
        calls=[]
        def fake(claim,credentials=None):
            self.assertEqual(credentials,{"openai":K1,"anthropic":K2})
            calls.append(claim["provider"])
            return b.Result("fixture echo "+K1+" and "+K2,"fixture-"+K1,13,5)
        with patch.object(b,"api_call",side_effect=fake):
            code,_,response=self.request("POST","/api/start",API)
            self.assertEqual(code,202)
            s=self.wait_finished()
        self.assertEqual(calls,["openai","anthropic"])
        self.assertEqual(s["state"],"completed")
        blob=json.dumps(s)+response
        self.assertIn("[REDACTED]",blob)
        for key in (K1,K2):
            self.assertNotIn(key,blob)
            for db in self.ctrl.directory.rglob("queue.sqlite*"):
                self.assertNotIn(key.encode(),db.read_bytes())

    def test_stop_and_concurrent_start_prevent_second_reservation(self):
        entered,release=threading.Event(),threading.Event()
        calls=[]
        def wait_call(claim,credentials=None):
            calls.append(claim["provider"])
            entered.set()
            if not release.wait(3): raise AssertionError("test timeout")
            return b.Result("fixture reply","fixture-id",10,4)
        with patch.object(b,"api_call",side_effect=wait_call):
            self.assertEqual(self.request("POST","/api/start",API)[0],202)
            self.assertTrue(entered.wait(1))
            try:
                self.assertEqual(self.request("POST","/api/start",{})[0],409)
                self.assertEqual(self.request("POST","/api/quit",{})[0],409)
                code,_,body=self.request("POST","/api/stop",{})
                self.assertEqual(code,200)
                self.assertTrue(json.loads(body)["stop_requested"])
            finally:
                release.set()
            s=self.wait_finished()
        self.assertEqual(calls,["openai"])
        self.assertEqual((s["state"],s["requests"]),("cancelled",1))

    def test_unknown_paths_and_body_fields_rejected(self):
        self.assertEqual(self.request("GET","/private.txt")[0],404)
        self.assertEqual(self.request("GET","/api/status?key=example")[0],404)
        self.assertEqual(self.request("POST","/api/stop",{"x":1})[0],400)
        self.assertFalse(list(self.ctrl.directory.iterdir()))

    def test_quit_only_when_idle(self):
        code,_,body=self.request("POST","/api/quit",{})
        self.assertEqual(code,200)
        self.assertEqual(json.loads(body),{"state":"closed"})
        self.thread.join(2)
        self.assertFalse(self.thread.is_alive())
        self.assertEqual(self.ctrl.status()["state"],"closed")
        with self.assertRaises(RuntimeError):
            self.ctrl.start({})
        self.server.server_close()
        with self.assertRaises(OSError):
            conn=http.client.HTTPConnection("127.0.0.1",self.server.server_port,timeout=.5)
            try:
                conn.request("GET","/")
            finally:
                conn.close()


class LauncherTests(unittest.TestCase):
    def test_python_entrypoint_and_platform_launcher(self):
        source=Path(c.__file__).resolve().parent
        commands=[[sys.executable,str(source/"agent_control.py")]]
        if os.name!="nt":
            commands.append(["sh",str(source/"Start ALIS.command")])
        else:
            commands.append(None)  # actual .bat launcher on a Windows CI runner
        for command in commands:
            with self.subTest(command=command[0] if command else "Windows batch"), tempfile.TemporaryDirectory() as td:
                data_path=Path(td)/"data"
                if command:
                    invocation=command+["--no-browser","--data-dir",str(data_path)]
                else:
                    # Supply the raw cmd.exe command line so the two outer quotes
                    # survive /s /c when the launcher name contains spaces.
                    comspec=os.environ.get("COMSPEC",r"C:\Windows\System32\cmd.exe")
                    invocation=f'"{comspec}" /d /s /c ""{source/"Start ALIS.bat"}" --no-browser --data-dir "{data_path}""'
                proc=subprocess.Popen(invocation,
                    stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,cwd=td)
                lines=queue.Queue()
                t=threading.Thread(target=lambda:lines.put(proc.stdout.readline()),daemon=True)
                t.start()
                try:
                    line=lines.get(timeout=15)
                    self.assertIn("ALIS Agent Control Center: http://127.0.0.1:",line)
                    origin=line.strip().split(": ",1)[1].rstrip("/")
                    port=int(origin.rsplit(":",1)[1])
                    conn=http.client.HTTPConnection("127.0.0.1",port,timeout=3)
                    conn.request("GET","/")
                    response=conn.getresponse();html=response.read().decode()
                    self.assertEqual(response.status,200)
                    token=re.search(r'const TOKEN="([A-Za-z0-9_-]+)";',html).group(1)
                    conn.close()
                    conn=http.client.HTTPConnection("127.0.0.1",port,timeout=3)
                    conn.request("POST","/api/start",body="{}",headers={
                        "Origin":origin,"X-ALIS-CSRF":token,"Content-Type":"application/json"})
                    response=conn.getresponse()
                    self.assertEqual(response.status,202,response.read().decode())
                    response.read();conn.close()
                    for _ in range(200):
                        conn=http.client.HTTPConnection("127.0.0.1",port,timeout=3)
                        conn.request("GET","/api/status",headers={"X-ALIS-CSRF":token})
                        response=conn.getresponse()
                        s=json.loads(response.read());conn.close()
                        if not s["active"]:break
                        time.sleep(.01)
                    self.assertEqual((s["state"],s["turn"]),("completed",4))
                    conn=http.client.HTTPConnection("127.0.0.1",port,timeout=3)
                    conn.request("POST","/api/quit",body="{}",headers={
                        "Origin":origin,"X-ALIS-CSRF":token,"Content-Type":"application/json"})
                    response=conn.getresponse()
                    self.assertEqual(response.status,200)
                    response.read();conn.close()
                    self.assertEqual(proc.wait(5),0)
                    with self.assertRaises(OSError):
                        conn=http.client.HTTPConnection("127.0.0.1",port,timeout=.5)
                        try:
                            conn.request("GET","/")
                        finally:
                            conn.close()
                finally:
                    if proc.poll() is None:
                        proc.terminate();proc.wait(5)
                    proc.stdout.close();proc.stderr.close()


if __name__=="__main__":
    unittest.main()
