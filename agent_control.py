#!/usr/bin/env python3
"""ALIS Agent Control Center: a local, bounded browser interface for the public relay.

Attribution: ALIS | Reza Safarzadeh Fallahhesar | https://helloalis.com
No consumer-account automation, telemetry, arbitrary tools, automatic payments,
or remote web server. Provider keys are held in process memory for one run only.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
import http.server
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tempfile
import threading
import time
import uuid
import webbrowser

import bridge as b

MAX_BODY = 24_000
MODEL = re.compile(r"[A-Za-z0-9._:-]{1,128}")
KEY = re.compile(r"[A-Za-z0-9._~+/=\-]{8,512}")
ALLOWED = {"mode","goal","start","turns","requests","seconds","output_tokens",
           "proxy_budget","openai_model","anthropic_model","openai_key","anthropic_key",
           "consent"}
DEFAULT_GOAL = "Compare ways to verify that an AI assistant completed a task."
PANEL = Path(__file__).with_name("control_panel.html")


def private_dir(path):
    directory = Path(path).expanduser()
    if directory.is_symlink():
        raise ValueError("Data directory must not be a symbolic link.")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not directory.is_dir():
        raise ValueError("Data path is not a directory.")
    if os.name != "nt":
        meta = directory.stat()
        if meta.st_uid != os.getuid() or stat.S_IMODE(meta.st_mode) & 0o077:
            raise ValueError("Data directory must belong to you and have permissions 0700.")
    return directory.resolve()


def integer(data, name, low, high, default):
    value = data.get(name, default)
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be an integer between {low} and {high}.")
    return value


def validate(data):
    """Validate before allocating any queue or initiating a provider call."""
    if not isinstance(data, dict) or set(data)-ALLOWED:
        raise ValueError("Unknown request field.")
    mode = data.get("mode", "mock")
    if mode not in ("mock", "api"):
        raise ValueError("Choose offline demo or authorized API mode.")
    start = data.get("start", "openai")
    if start not in b.PROVIDERS:
        raise ValueError("Unknown starting provider.")
    goal = data.get("goal", DEFAULT_GOAL if mode == "mock" else "")
    if not isinstance(goal, str) or not goal.strip() or len(goal.encode("utf-8")) > 4000:
        raise ValueError("Enter a non-empty goal of at most 4,000 UTF-8 bytes.")
    turns = integer(data, "turns", 2, 12, 4)
    requests = integer(data, "requests", 2, 24, turns)
    if requests < turns:
        raise ValueError("Attempt limit must be at least the reply limit.")
    limits = b.Limits(max_turns=turns, max_requests=requests,
                      max_retries=1, max_runtime_s=integer(data,"seconds",10,300,120),
                      request_timeout_s=25, max_input_bytes=16000,
                      max_output_tokens=integer(data,"output_tokens",64,1024,400),
                      max_output_bytes=5000,
                      token_proxy_budget=integer(data,"proxy_budget",2000,200000,25000))
    limits.validate()
    keys, models = {}, {}
    if mode == "api":
        if data.get("consent") is not True:
            raise ValueError("Explicitly consent to paid API use and cross-provider text sharing.")
        for provider, env in (("openai","OPENAI_API_KEY"), ("anthropic","ANTHROPIC_API_KEY")):
            supplied = data.get(provider+"_key", "")
            if not isinstance(supplied, str):
                raise ValueError("Provider credentials must be text.")
            key = supplied or os.environ.get(env, "")
            if not KEY.fullmatch(key):
                raise ValueError(f"Supply a valid-looking {provider} API credential for this run.")
            model = data.get(provider+"_model","")
            if not isinstance(model,str) or not MODEL.fullmatch(model):
                raise ValueError(f"Enter your authorized {provider} text model ID.")
            keys[provider], models[provider] = key, model
        if any(key in goal or any(key in model for model in models.values()) for key in keys.values()):
            raise ValueError("A provider credential appeared in a goal or model field.")
    elif any(data.get(field) for field in ("openai_key","anthropic_key")):
        raise ValueError("Offline demo must not receive API credentials.")
    return mode, start, goal, limits, models, keys


def clean_exact(text, keys):
    for key in keys.values():
        if key:
            text = text.replace(key, "[REDACTED]")
    return b.redact(text)


def json_copy(data):
    return json.loads(json.dumps(data, ensure_ascii=False))


class Controller:
    """One bounded run at a time, per-run private SQLite, no exposed control beyond that run."""
    def __init__(self, data_dir):
        self.directory = private_dir(data_dir)
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.worker = None
        self.closed = False
        self.state = {"state":"idle","active":False,"mode":"mock","turn":0,"requests":0,
                      "transcript":[],"attempts":[],"reason":"Ready for offline demonstration.",
                      "run_id":None,"job_id":None,"limits":None,"proxy_used":0}

    def status(self):
        with self.lock:
            return json_copy(self.state)

    def start(self, payload):
        mode, start, goal, limits, models, keys = validate(payload)
        with self.lock:
            if self.closed:
                raise RuntimeError("The local control center is closed.")
            if self.state["active"]:
                raise RuntimeError("A run is already active. Stop it or wait for it to finish.")
            self.stop_event = threading.Event()
            run_id = uuid.uuid4().hex
            run_directory = Path(tempfile.mkdtemp(prefix="run-", dir=self.directory))
            self.state = {"state":"queued","active":True,"mode":mode,"turn":0,"requests":0,
                          "transcript":[],"attempts":[],"reason":"Preparing bounded relay.",
                          "run_id":run_id,"job_id":None,"limits":asdict(limits),"proxy_used":0}
            self.worker = threading.Thread(target=self._run,
                    args=(run_id,run_directory/"queue.sqlite",mode,start,goal,limits,models,keys),
                    daemon=True, name="alis-bounded-relay")
            self.worker.start()
            return {"run_id":run_id,"state":"queued","mode":mode}

    def stop(self):
        with self.lock:
            if not self.state["active"]:
                return {"state":self.state["state"], "stop_requested":False}
            self.stop_event.set()
            self.state["state"] = "stopping"
            self.state["reason"] = "No further attempt reservations. An already reserved request may still finish."
            return {"state":"stopping","stop_requested":True}

    def quit(self):
        # Mark closed synchronously so no new start can sneak in before HTTP shutdown.
        with self.lock:
            if self.state["active"]:
                raise RuntimeError("Stop the active run before quitting.")
            self.closed = True
            self.state.update({"state":"closed","reason":"Local control center closed."})
            return {"state":"closed"}

    def _refresh(self, store, jid, keys, terminal=False):
        j = store.inspect(jid, include_text=True)
        transcript = [{"turn":t["turn"]+1,"provider":t["provider"],"text":clean_exact(t["text"],keys)}
                      for t in j["turns"]]
        attempts = [{k:a.get(k) for k in ("ordinal","turn","provider","state","input_tokens","output_tokens")}
                    for a in j["attempts"]]
        for attempt in attempts:
            attempt["turn"] += 1
        with self.lock:
            self.state.update({"state":j["state"],"active":not terminal,"job_id":jid,
                               "turn":j["turn"],"requests":j["requests"],"proxy_used":j["proxy_used"],
                               "transcript":transcript,"attempts":attempts,
                               "reason":clean_exact(j["reason"],keys)})
            if self.stop_event.is_set() and not terminal:
                self.state["state"] = "stopping"
                self.state["reason"] = "Stop requested; waiting for the currently reserved attempt."

    def _run(self, run_id, path, mode, start, goal, limits, models, keys):
        store, jid = None, None
        try:
            store = b.Store(path)
            jid = store.submit(goal, run_id, mode, start, models, limits)
            self._refresh(store,jid,keys)
            while True:
                # Reserve and stop under the same gate: no new reservation after Stop is accepted.
                with self.lock:
                    if self.stop_event.is_set():
                        store.cancel(jid)
                        break
                    claim = store.claim(allow_api=(mode=="api"))
                self._refresh(store,jid,keys)
                if claim is None:
                    if store.inspect(jid)["state"] in b.TERMINAL:
                        break
                    self.stop_event.wait(.1)
                    continue
                try:
                    if self.stop_event.is_set():
                        # The reservation was made before Stop; no external request is needed.
                        store.cancel(jid)
                        store.finish(claim,error=b.AdapterError("failed","stopped before dispatch"))
                    elif mode == "mock":
                        store.finish(claim,result=b.mock_call(claim))
                    else:
                        res = b.api_call(claim, credentials=keys)
                        res = b.Result(clean_exact(res.text,keys),clean_exact(res.provider_id,keys),
                                       res.input_tokens,res.output_tokens)
                        store.finish(claim,result=res)
                except b.AdapterError as exc:
                    store.finish(claim,error=b.AdapterError(exc.kind,clean_exact(exc.code,keys),exc.retry_after))
                except Exception:
                    store.finish(claim,error=b.AdapterError("unknown","worker error; execution uncertain"))
                self._refresh(store,jid,keys)
                if self.stop_event.is_set():
                    store.cancel(jid)
                    break
                if store.inspect(jid)["state"] in b.TERMINAL:
                    break
        except Exception:
            # Do not print traceback or error details that might contain a submitted input.
            with self.lock:
                self.state.update({"state":"unknown","active":False,
                                   "reason":"Local worker failed; inspect retained queue before replay."})
        else:
            try:
                self._refresh(store,jid,keys,terminal=True)
            except Exception:
                with self.lock:
                    self.state.update({"state":"unknown","active":False,
                        "reason":"Final queue read failed; inspect retained queue before replay."})
        finally:
            keys.clear()
            if store is not None:
                store.close()


def unique_object(pairs):
    data = {}
    for key, val in pairs:
        if key in data:
            raise ValueError("Duplicate JSON field.")
        data[key] = val
    return data


def invalid_constant(_value):
    raise ValueError("Invalid JSON constant.")


class LocalHTTP(http.server.HTTPServer):
    allow_reuse_address = False
    def __init__(self, controller, port=0):
        super().__init__(("127.0.0.1", port), Handler)
        self.controller = controller
        self.csrf = secrets.token_urlsafe(32)
        self.nonce = secrets.token_urlsafe(16)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"
        self.panel = PANEL.read_text(encoding="utf-8").replace("__CSRF__",self.csrf).replace("__NONCE__",self.nonce)


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "ALIS-Control"
    sys_version = ""
    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def log_message(self, *_args):
        # Deliberately no request access logging, body or URL recording.
        return

    def reply(self, code, data, content_type="application/json; charset=utf-8"):
        if not isinstance(data, bytes):
            data = json.dumps(data,ensure_ascii=False,separators=(",",":")).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type",content_type)
        self.send_header("Content-Length",str(len(data)))
        self.send_header("Cache-Control","no-store")
        self.send_header("Referrer-Policy","no-referrer")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("X-Frame-Options","DENY")
        self.send_header("Permissions-Policy","camera=(), microphone=(), geolocation=()")
        self.send_header("Content-Security-Policy",
            f"default-src 'none'; style-src 'nonce-{self.server.nonce}'; "
            f"script-src 'nonce-{self.server.nonce}'; connect-src 'self'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def fail(self, code, message):
        self.reply(code,{"error":message})

    def guard(self, *, authenticated=False, post=False):
        if self.headers.get_all("Host") != [self.server.host]:
            self.fail(403,"Host not allowed."); return False
        origin = self.headers.get_all("Origin")
        if (post and origin != [self.server.origin]) or (origin and origin != [self.server.origin]):
            self.fail(403,"Origin not allowed."); return False
        fetch_site = self.headers.get("Sec-Fetch-Site")
        if authenticated and fetch_site not in (None,"same-origin","none"):
            self.fail(403,"Cross-site request blocked."); return False
        if authenticated:
            tokens = self.headers.get_all("X-ALIS-CSRF")
            if not tokens or len(tokens)!=1 or not secrets.compare_digest(
                    tokens[0].encode("utf-8"), self.server.csrf.encode("utf-8")):
                self.fail(403,"Invalid local session token."); return False
        return True

    def do_GET(self):
        if self.path == "/":
            if self.guard():
                self.reply(200,self.server.panel.encode("utf-8"),"text/html; charset=utf-8")
        elif self.path == "/api/status":
            if self.guard(authenticated=True):
                self.reply(200,self.server.controller.status())
        else:
            self.fail(404,"Unknown local route.")

    def do_POST(self):
        if not self.guard(authenticated=True,post=True):
            return
        if self.path not in ("/api/start","/api/stop","/api/quit"):
            self.fail(404,"Unknown local route."); return
        if self.headers.get_all("Transfer-Encoding"):
            self.fail(400,"Transfer encoding not accepted."); return
        content_types = self.headers.get_all("Content-Type",[])
        if len(content_types)!=1 or content_types[0].split(";")[0].strip().lower()!="application/json":
            self.fail(415,"JSON body required."); return
        lengths = self.headers.get_all("Content-Length",[])
        if len(lengths)!=1 or not re.fullmatch(r"[0-9]{1,8}",lengths[0]):
            self.fail(400,"Valid Content-Length required."); return
        n = int(lengths[0])
        if not 1<=n<=MAX_BODY:
            self.fail(413,"Request body too large or empty."); return
        try:
            raw = self.rfile.read(n)
            if len(raw) != n:
                raise ValueError("Incomplete request.")
            data = json.loads(raw.decode("utf-8"),object_pairs_hook=unique_object,
                              parse_constant=invalid_constant)
        except (ValueError, TimeoutError, OSError):
            self.fail(400,"Invalid JSON request."); return
        try:
            if self.path == "/api/start":
                result = self.server.controller.start(data)
                self.reply(202,result)
            elif data != {}:
                self.fail(400,"No additional fields expected.")
            elif self.path == "/api/stop":
                self.reply(200,self.server.controller.stop())
            else:
                self.reply(200,self.server.controller.quit())
                threading.Thread(target=self.server.shutdown,daemon=True).start()
        except ValueError as exc:
            self.fail(400,str(exc))
        except RuntimeError as exc:
            self.fail(409,str(exc))
        except Exception:
            self.fail(500,"Local operation failed.")

    def do_OPTIONS(self):
        self.fail(403,"Cross-origin requests are not supported.")

    def do_HEAD(self):
        self.fail(405,"Method not allowed.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port",type=int,default=0,help="loopback port; default chooses a free port")
    parser.add_argument("--data-dir",default=str(Path.home()/".alis-agent-control"))
    parser.add_argument("--no-browser",action="store_true",help="print local URL without opening browser")
    args = parser.parse_args(argv)
    if sys.version_info < (3,10):
        print("Python 3.10 or newer is required.",file=sys.stderr); return 2
    if not 0<=args.port<=65535:
        print("Port must be 0–65535.",file=sys.stderr); return 2
    os.umask(0o077)
    try:
        server = LocalHTTP(Controller(args.data_dir),args.port)
    except (ValueError,OSError):
        print("Could not open the local control center. Check the private data directory and port.",
              file=sys.stderr); return 2
    print(f"ALIS Agent Control Center: {server.origin}/",flush=True)
    print("Local only. Keep this window open. Ctrl+C stops the process.",flush=True)
    try:
        if not args.no_browser:
            webbrowser.open(server.origin+"/")
        server.serve_forever(poll_interval=.1)
    except KeyboardInterrupt:
        server.controller.stop()
        worker=server.controller.worker
        if worker is not None and worker.is_alive():
            print("Waiting briefly for the current reserved attempt to settle; otherwise it remains uncertain.",
                  flush=True)
            worker.join(timeout=28)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
