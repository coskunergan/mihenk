#!/usr/bin/env python3
"""Mihenk driver: runs the roles with OpenCode and makes every decision from test results.

Flow (mode "new"):
  1. tester   writes a test from the specification alone
  2. solver   x2 writes two independent solutions in separate directories
  3. the script scores both and keeps the better one
  4. loop until the time limit:
       failing test -> worker fixes one bug; the script commits if more tests pass, otherwise reverts
       a bug that resists two attempts -> architect, then a worker with the design change
       all tests pass -> breaker; a new failing breaker test becomes the next bug
       two clean breaker rounds in a row -> done

Usage:
  mihenk.py run <project_dir> [--config mihenk.json] [--run-dir DIR] [--minutes 240] [--sandbox]
                [--score-cmd "bash score.sh {dir}"]
  mihenk.py resume <run_dir> [--minutes M]     continue a stopped run from its last checkpoint (state.json)

The project directory holds the task, the interface files and a mihenk.json config (see README).
Python standard library only.
"""
import argparse
import fnmatch
import hashlib
import json
import os
import random
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import http.client
import http.server
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

MIHENK_VERSION = "5.0.6"
STATE_VERSION = 1        # layout of <run>/state.json, the checkpoint `mihenk.py resume` reads
ROLE_TIMEOUT = {"tester": 60, "solver": 45, "worker": 55, "breaker": 35, "architect": 30, "referee": 20,
                "assessor": 4, "planner": 4, "reviewer": 25, "merger": 25, "distinguisher": 30, "arbiter": 15,
                "checker": 15, "juror": 35, "reporter": 10, "coder": 180, "modeler": 35, "reader": 20,
                "mutator": 25}  # minutes
# Roles whose time limit also follows their thinking budget: a level-4 architect may think 6 x 32K tokens, which
# takes 32 minutes at 100 tok/s, so a fixed 30-minute limit cut it off before it wrote anything (run 20261214).
# Run 20261220-223457: the mutator built all 25 mutants and ran the full test suite on them itself, and was stopped
# after 38 minutes, still active, before it wrote mutants.json; the round had no mutant. It gets the same extension.
BUDGET_TIMEOUT_ROLES = ("architect", "mutator")
BUDGET_TIME_FACTOR = 1.5   # the job's thinking budget plus room for output, tool calls and builds
EXTEND_STEP_MIN = 10.0     # extension given to a role that is still active and has not written its deliverable
EXTEND_IDLE_MIN = 5.0      # "active" means output, a model request or a file change within this many minutes
DRAFT_MARK = "# DRAFT"     # first line of a design-change.md the driver saved from an architect that was stopped
# Every role runs on one model, so the tests, the models and the solutions can share one misreading of the
# specification; such a misreading passes every own test (run 20261214: 243660 of 243660 own checks passed while
# the solution still broke rules of the specification). Even breaker rounds therefore start from the text.
BREAKER_AUDIT = ("This round is a specification audit. Go through the rules of `.mihenk/task.md` in order. For each "
                 "rule, find the test check that pins its exact observable result (return value, state after the "
                 "call, order, limit, behaviour during a multi-step operation and after a power loss), and ask "
                 "whether code that follows a different but plausible reading of the same sentence would still "
                 "pass every test. Where it would, write a check that tells the readings apart, take its expected "
                 "value from the words of the specification and quote them in a comment.\n")
# A worker asks for a design change with a line that starts with this marker. Run 20261215: the line
# "No `DESIGN QUESTION:`." counted as a question, so a bug that was already fixed went to the architect.
DESIGN_QUESTION = re.compile(r"^[^\w\n]*DESIGN QUESTION:[^\w\n]*(?!(?:none|no|nothing|n/a)\b)\w", re.M | re.I)
# Answers of a tunnel or gateway whose model server is gone (Cloudflare: 502, 504, 520-530), or of a server that is
# still loading (503). Other errors are the server's own answer to a request and go back to OpenCode unchanged.
UPSTREAM_DOWN = frozenset({502, 503, 504, *range(520, 531)})
HOLD_SECONDS = 240.0       # how long the proxy holds one request while the model server is away
NET_RETRIES = 3            # restarts of a role that ended because of the network; they use up no attempt
ANSI = re.compile(r"\x1b\[[0-9;]*m")
PASSED = re.compile(r"PASSED\s+(\d+)\s*/\s*(\d+)")
FAILED = re.compile(r"^FAILED:\s*(\S+)(.*)$", re.M)
# The test's own count of injected faults, one line per helper that arms them. Run 20261215: the harness disarmed the
# power cut just before it ran the operation, so its sweeps armed faults and none ever happened, for the whole run.
# The tester's model has no device to fail, so the self-proof could not show it.
FAULTS = re.compile(r"^FAULTS:?\s+(\S+)\s+armed=(\d+)\s+fired=(\d+)", re.M)
HARNESS_DEFECT = re.compile(r"^[^\w\n]*HARNESS DEFECT:[^\w\n]*(?!(?:none|no|n/a)\b)\w", re.M | re.I)
# A worker or the architect shows that the failing check itself is defective. Run 20261215-215356: a test called the
# code under test directly without updating its own model, so two later checks asked for contradicting values. Eight
# workers and two architects named that line; the check had been judged right before, so nobody was asked again.
TEST_DEFECT = re.compile(r"^[^\w\n]*TEST DEFECT:[^\w\n]*(?!(?:none|no|nothing|n/a)\b)\w", re.M | re.I)
# A compiler's or linker's message ("kv.c:3:5: error: ...", "error[E0308]: ...", "error C2065: ..."). Not "make: ***
# [test] Error 1" or cargo's "error: test failed", which only say that a test failed: run 20261220-223457 counted 7
# mutants that the basic test had killed as "do not build".
BUILD_ERROR = re.compile(r"\berror(?:\[\w+\]| \w+)?:(?! test failed)")
MIN_CHECKS_KEPT = 0.95     # a repaired test must still run this share of its checks on the tester's model
BUILD_DIRS = ("target", "build", ".pio", "CMakeFiles", "node_modules", "__pycache__")
SOLVER_FOCUS = {
    "a": ("Design focus: favour the most direct state representation and explicit invariant checks with minimal "
          "moving parts."),
    "b": ("Design focus: favour asymptotic speed under long or repeated operation/restart sequences and low per-item "
          "resource overhead within the specification's budgets (use compact state/indexing rather than repeated full "
          "scans or high amplification)."),
}


# Thinking budget (tokens) per difficulty level. A short difficulty check sets the level of each job;
# a job that fails at its level is retried one level higher.
BUDGET_LEVELS = [2000, 4000, 8000, 16000, 32000]
ROLE_START = {"tester": 2, "solver": 2, "worker": 2, "breaker": 2, "architect": 3, "referee": 2, "assessor": 0,
              "planner": 1, "distinguisher": 2, "arbiter": 2, "checker": 2, "reviewer": 2, "merger": 2,
              "reporter": 1, "coder": 2, "modeler": 2, "reader": 2, "juror": 2, "mutator": 2}
# Hard coding, testing, and specification-judgment roles never start below level 2 (8k/request), and heavy profile's
# level_shift (+1) pushes them to at least level 3 (16k/request; architect reaches level 4 = 32k/request).
# A job's total thinking across all its requests is capped at JOB_FACTOR x its per-request budget. After that every
# request of the job gets FLOOR_BUDGET, so the role stops deliberating and writes, runs and tests instead.
JOB_FACTOR = 6
ROLE_JOB_FACTOR = {"tester": 12, "solver": 10, "worker": 8, "breaker": 8, "modeler": 8}
FLOOR_BUDGET = 1000
FLOOR_BY_LEVEL = {0: 1000, 1: 1000, 2: 2000, 3: 3000, 4: 4000}
SATURATION_RATIO = 0.85
# A streamed answer that is still only thinking past OVERRUN_RATIO x its budget (+ OVERRUN_SLACK tokens) is cut and
# asked again with a small budget (with_short_thinking). A server can close the thinking at the budget, but a model that thinks in blocks may
# open a new block, and it then thinks up to the output limit (run 20261221: 32764 of 32768 tokens, no answer).
OVERRUN_RATIO = 1.25
OVERRUN_SLACK = 1000
CLEANUP_MIN = 15.0      # time limit for removing unused code from an otherwise good change
MIN_IMPROVE_MIN = 10.0  # an improvement that starts just before choose_max_minutes still gets this long
REF_TPS = 100.0         # reference single-slot token speed (tok/s) for ROLE_TIMEOUT calibration
MAX_TIMEOUT_SCALE = 3.0  # cap dynamic role timeout stretch on slower or multi-slot servers
ROLE_MIN = {"tester": 2, "solver": 2, "modeler": 2, "worker": 2, "breaker": 2, "distinguisher": 2,
            "architect": 3, "referee": 2, "arbiter": 2, "checker": 2, "coder": 2, "reviewer": 1, "merger": 1,
            "reader": 2, "juror": 2, "mutator": 2}
ROLE_MAX = {"reviewer": 3, "merger": 3, "reporter": 1, "checker": 3, "architect": 4, "reader": 3,
            # level 4 is reserved for the architect; all other core roles can scale up to level 3 (16k/request)
            "worker": 3, "solver": 3, "tester": 3, "coder": 3, "modeler": 3, "breaker": 3,
            "distinguisher": 3, "referee": 3, "arbiter": 3, "juror": 3, "mutator": 3}
# Profiles: which roles a job uses, the most breaker rounds, and a shift added to every assessed thinking level.
PROFILES = {
    # heavy: two models work side by side. Each writes a test from the specification and a solution; every test runs on
    # both solutions, each model tries to break the other's solution, and the tests, then a jury of both models, choose.
    # A verdict of a pair (arbiters, referees, jurors) counts only when the two models agree. The server holds one
    # model at a time, so jobs are grouped by model.
    "heavy":     {"tester": True,  "solvers": 2, "breaker_rounds": 6, "architect": True,  "level_shift": 1,
                  "ambiguity": True, "pair": True, "cross": True},
    "medium":    {"tester": True,  "solvers": 1, "breaker_rounds": 1, "architect": False, "level_shift": 0,
                  "pair": True},
    "light":     {"tester": True,  "solvers": 1, "breaker_rounds": 0, "architect": False, "level_shift": -1,
                  "pair": True},
    "review":    {"tester": False, "solvers": 0, "breaker_rounds": 0, "architect": False, "level_shift": 0,
                  "pair": True},
    # baseline: one solver and the existing basic test only, no other role (for measuring what the harness adds)
    "single":    {"tester": False, "solvers": 1, "breaker_rounds": 0, "architect": False, "level_shift": 0,
                  "baseline": True},
}
# Who does what in two-model profiles when "role_models" does not say otherwise. A list gives each member of a pair its
# own model: solver a/b, tester 1/2, odd/even breaker rounds, reviewers a/b, a worker's usual attempts / its attempt
# after the architect.
HYBRID_ROLES = {"tester": ("first", "second"), "solver": ("first", "second"), "breaker": ("first", "second"),
                "worker": ("first", "second"), "architect": "second", "juror": ("first", "second"),
                "arbiter": ("first", "second"), "referee": ("first", "second"), "checker": ("second", "first"),
                "reviewer": ("first", "second"), "mutator": ("first", "second")}
# The role behind a job given to Run.parallel, so that jobs can be grouped by model.
JOB_ROLE = {"phase_tester": "tester", "run_second_tester": "tester", "run_modeler": "modeler", "run_solver": "solver",
            "improve_solver": "solver", "arbitrate": "arbiter", "settle_probe": "distinguisher",
            "probe_diff": "distinguisher", "model_probe": "distinguisher"}
SWAP_WAIT_MIN = 10.0       # how long a role waits for its model to be loaded before it starts anyway
DEFAULT_PLAN = {"profile": "heavy", **PROFILES["heavy"], "reason": "default"}


def has_repeat_loop(text, min_len=40, max_len=400, repeats=4):
    """True when the tail of `text` consists of the same substring repeated >= `repeats` times consecutively."""
    n = len(text)
    hi = min(max_len, n // repeats)
    for k in range(min_len, hi + 1):
        unit = text[-k:]
        if all(text[-i * k:-(i - 1) * k] == unit for i in range(2, repeats + 1)):
            return True
    return False


def error_line(out):
    """The line of a failed role's output that names the error: the last one that starts with "Error", else the last
    one that mentions an error, else the end. The first mention is often the task text (a compiler's -Werror)."""
    lines = [x.strip() for x in out.splitlines() if x.strip()]
    for pattern in (r"(\W*|\w+)error\b\W*[:\s]", r".*(?<!-w)error"):
        for x in reversed(lines):
            if re.match(pattern, x, re.I):
                return x
    return out[-200:].strip()


def only_unused_code(text):
    """True when a build failed only because -Werror made warnings about unused code errors."""
    errors = re.findall(r"^.*\berror: .*$", text, re.M)
    return bool(errors) and all(re.search(r"\[-Werror[=,][-\w=,]*unused", x) for x in errors)


def scenario_followers(fails):
    """Rules that fail only later in scenarios another rule broke first, as {rule: that rule}. fails: (rule, rest of
    the FAILED line) in the order of the output. After its first wrong step a random scenario goes on from a wrong
    state, so what fails later in it is the same bug, not another one (run 20261221 spent twelve attempts on three
    such rules). A rule with a failure that names no seed and step, or that breaks a scenario itself, is its own bug."""
    first, seen = {}, {}
    for rule, rest in fails:
        m = re.search(r"\bseed=(\w+)\s+step=(\d+)", rest.split("\n", 1)[0])
        at = (m[1], int(m[2])) if m else None
        seen.setdefault(rule, []).append(at)
        if at and (at[0] not in first or at[1] < first[at[0]][0]):
            first[at[0]] = (at[1], rule)
    followers = {}
    for rule, places in seen.items():
        if all(at and at[1] > first[at[0]][0] and first[at[0]][1] != rule for at in places):
            followers[rule] = first[places[0][0]][1]
    return followers


def with_short_thinking(body):
    """A chat request asked again after its thinking ran over the budget: a small budget, and a tool call required when
    tools are offered, so the answer goes on to the call when the thinking is closed. Turning the thinking off instead
    did not work: Inkling 2 then thought in its visible text (up to 14844 tokens); with the small budget
    all nine trials went straight to a tool call."""
    j = json.loads(body)
    j["reasoning"] = {"max_tokens": FLOOR_BUDGET}
    j["reasoning_budget"] = FLOOR_BUDGET
    if j.get("tools") and j.get("tool_choice") in (None, "auto"):
        j["tool_choice"] = "required"
    return json.dumps(j).encode()


def kill_proc(p):
    """Terminate a child process and, when it is its own session/group leader, its entire process group."""
    try:
        if os.getpgid(p.pid) == p.pid:
            os.killpg(p.pid, signal.SIGKILL)
            return
    except OSError:
        pass
    try:
        p.kill()
    except OSError:
        pass


def run_cmd(cmd, cwd=None, timeout=None):
    """Run a shell command in its own process group and return a CompletedProcess. On a timeout the whole group is
    killed before subprocess.TimeoutExpired is raised: subprocess.run with a shell and a timeout kills only the shell,
    and the test binary it started kept running. In run 20261214 three such ./test_mihenk processes ran for four
    hours and their load made other tests time out. Leftovers of a normal exit are killed too."""
    p = subprocess.Popen(cmd, shell=True, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         errors="replace", start_new_session=True)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            p.communicate(timeout=10)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            pass
        raise
    try:
        os.killpg(p.pid, signal.SIGKILL)   # background children the command left behind
    except OSError:
        pass
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


class BudgetProxy:
    """Small HTTP proxy between OpenCode and the model server. It adds `reasoning.max_tokens`
    (the current job's thinking budget) to every chat request and counts the tokens used."""

    def __init__(self, upstream, context_limit=None, hold_seconds=0.0):
        self.retarget(upstream)
        self.path = self.up_path   # OpenCode is pointed at the proxy with the same path, so paths pass unchanged
        self.lock = threading.Lock()     # OpenCode can send requests at the same time
        # While the model server is away the proxy holds the requests instead of failing them, so the role keeps its
        # session; Run.watch_outage probes the server and calls mark_up. 0 = no holding (nobody watches).
        self.hold_seconds = hold_seconds
        self.up = threading.Event()
        self.up.set()
        self.outage_since = None
        self.outages = 0
        self.outage_total = 0.0
        self.outage_logged = False
        self.last_probe = 0.0
        self.last_error = ""
        self.budget = None
        self.job_cap = None      # total thinking allowed for the current job
        self.job_used = 0
        self.floor_budget = FLOOR_BUDGET
        self.context_limit = context_limit
        self.last_prompt_tokens = 0
        self.last_activity = time.time()
        self.loop_detected = False
        self.empty_streams = 0
        self.overruns = 0        # answers cut because the thinking ran over its budget
        self.usage = {"requests": 0, "reasoning": 0, "completion": 0, "prompt": 0, "gen_seconds": 0.0}
        proxy = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def forward(self, body=None, think_limit=None):
                t_end = time.time() + proxy.hold_seconds
                tries = 0
                while True:
                    cls = http.client.HTTPSConnection if proxy.https else http.client.HTTPConnection
                    conn = cls(proxy.host, proxy.port_up, timeout=300)
                    hold = proxy.hold_seconds > 0 and tries < 3 and time.time() < t_end
                    try:
                        down = self.relay(conn, body, hold, think_limit)
                    finally:
                        conn.close()
                    if down is None:
                        return
                    tries += 1
                    proxy.report_down(down)
                    while not proxy.up.wait(0.5) and time.time() < t_end:
                        if self.client_gone():
                            break
                    if self.client_gone():   # the role was stopped: do not generate for nobody
                        self.close_connection = True
                        return

            def client_gone(self):
                try:
                    readable, _, _ = select.select([self.connection], [], [], 0)
                    return bool(readable) and self.connection.recv(1, socket.MSG_PEEK) == b""
                except (OSError, ValueError):
                    return True

            def relay(self, conn, body, hold=False, think_limit=None):
                """Pass one request on. Returns None when it was answered; with hold, the reason (str) when the
                model server is away and nothing was sent to the client yet. An answer that is still only thinking
                after think_limit tokens is cut and asked again with a small budget, in the same stream."""
                headers = {k: v for k, v in self.headers.items()
                           if k.lower() not in ("host", "content-length", "transfer-encoding")}
                if body is not None:
                    headers["Content-Length"] = str(len(body))
                headers_sent = False
                tail = b""
                streamed_reasoning = 0
                pending = b""
                recent_reasoning = ""
                recent_content = ""
                reasoning_chunks = 0
                content_chunks = 0
                sse_data_chunks = 0
                nonempty_deltas = 0
                cut_reasoning = 0       # thinking tokens of the answer that was cut
                retry = None
                t_req = time.time()
                try:
                    path = self.path
                    if proxy.up_path != proxy.path and path.startswith(proxy.path):
                        path = proxy.up_path + path[len(proxy.path):]
                    conn.request(self.command, path, body=body, headers=headers)
                    r = conn.getresponse()
                    if hold and r.status in UPSTREAM_DOWN:
                        return f"HTTP {r.status}"
                    self.send_response(r.status)
                    for k, v in r.getheaders():
                        if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                            self.send_header(k, v)
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    headers_sent = True
                    while True:
                        chunk = r.read1(65536)
                        if not chunk:
                            break
                        tail = (tail + chunk)[-16384:]
                        lines = (pending + chunk).split(b"\n")
                        pending = lines.pop()
                        abort_stream = False
                        saw_real_token = False
                        for raw in lines:
                            s = raw.strip()
                            if not s.startswith(b"data:"):
                                continue
                            s = s[5:].strip()
                            if not s or s == b"[DONE]":
                                continue
                            sse_data_chunks += 1
                            try:
                                delta = (json.loads(s).get("choices") or [{}])[0].get("delta") or {}
                            except ValueError:
                                continue
                            rc_txt = delta.get("reasoning_content")
                            c_txt = delta.get("content")
                            tc = delta.get("tool_calls")
                            if (isinstance(rc_txt, str) and rc_txt) or (isinstance(c_txt, str) and c_txt) or tc:
                                nonempty_deltas += 1
                                saw_real_token = True
                            if isinstance(rc_txt, str) and rc_txt:
                                streamed_reasoning += 1
                                reasoning_chunks += 1
                                recent_reasoning = (recent_reasoning + rc_txt)[-4096:]
                                if reasoning_chunks % 64 == 0 and has_repeat_loop(recent_reasoning):
                                    with proxy.lock:
                                        proxy.loop_detected = True
                                    abort_stream = True
                                    break
                            if isinstance(c_txt, str) and c_txt:
                                content_chunks += 1
                                recent_content = (recent_content + c_txt)[-4096:]
                                if content_chunks % 64 == 0 and has_repeat_loop(recent_content):
                                    with proxy.lock:
                                        proxy.loop_detected = True
                                    abort_stream = True
                                    break
                            if sse_data_chunks >= 256 and nonempty_deltas == 0:
                                with proxy.lock:
                                    proxy.empty_streams += 1
                                abort_stream = True
                                break
                        if saw_real_token or sse_data_chunks == 0:
                            proxy.last_activity = time.time()
                        if (think_limit and not abort_stream and reasoning_chunks > think_limit
                                and nonempty_deltas == reasoning_chunks and b'"finish_reason":"' not in
                                chunk.replace(b": ", b":")):
                            with proxy.lock:
                                proxy.overruns += 1
                            if retry is None:
                                # only whole lines go out, then the new answer continues the stream
                                whole = chunk[:len(chunk) - len(pending)] + b"\n"
                                try:
                                    self.wfile.write(b"%x\r\n%s\r\n" % (len(whole), whole))
                                    self.wfile.flush()
                                except OSError:
                                    break
                                r.close()
                                conn.close()     # the server stops generating
                                retry = type(conn)(proxy.host, proxy.port_up, timeout=300)
                                retry.request(self.command, path, body=with_short_thinking(body), headers={
                                    k: v for k, v in headers.items() if k != "Content-Length"})
                                r = retry.getresponse()
                                if r.status != 200:
                                    raise http.client.HTTPException(f"HTTP {r.status} to the request with short thinking")
                                cut_reasoning = streamed_reasoning
                                streamed_reasoning = reasoning_chunks = nonempty_deltas = sse_data_chunks = 0
                                recent_reasoning, pending, tail = "", b"", b""
                                continue
                            abort_stream = True
                        if abort_stream:
                            done_ev = b"data: [DONE]\n\n"
                            try:
                                self.wfile.write(b"%x\r\n%s\r\n" % (len(done_ev), done_ev))
                                self.wfile.flush()
                            except OSError:
                                pass
                            break
                        try:
                            self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                            self.wfile.flush()
                        except OSError:
                            break
                    try:
                        self.wfile.write(b"0\r\n\r\n")
                    except OSError:
                        pass  # the client may close as soon as it has the last event
                except (OSError, http.client.HTTPException) as e:
                    if not headers_sent and hold:
                        return str(e) or type(e).__name__
                    if headers_sent:
                        # the answer broke off: close the connection, or the client waits for the rest forever
                        self.close_connection = True
                        if proxy.hold_seconds > 0:
                            proxy.report_down(str(e) or type(e).__name__)
                    else:
                        err = json.dumps({"error": {"message": f"upstream proxy error: {e}"}}).encode()
                        self.send_response(502)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(err)))
                        self.end_headers()
                        try:
                            self.wfile.write(err)
                        except OSError:
                            pass
                    return
                finally:
                    if retry is not None:
                        retry.close()
                    if cut_reasoning:
                        proxy.count_cut(cut_reasoning)
                proxy.count(tail, streamed_reasoning, elapsed=max(0.0, time.time() - t_req))

            def do_GET(self):
                self.forward()

            def read_body(self):
                if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
                    parts = []
                    while True:
                        size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                        if size == 0:
                            while self.rfile.readline().strip():
                                pass   # trailer lines
                            return b"".join(parts)
                        parts.append(self.rfile.read(size))
                        self.rfile.readline()
                return self.rfile.read(int(self.headers.get("Content-Length", 0)))

            def do_POST(self):
                proxy.last_activity = time.time()
                body = self.read_body()
                think_limit = None
                if proxy.budget and self.path.endswith("/chat/completions"):
                    try:
                        j = json.loads(body)
                        with proxy.lock:
                            b = proxy.budget
                            floor_b = proxy.floor_budget
                            if proxy.job_cap is not None and proxy.job_used >= proxy.job_cap:
                                b = min(b, floor_b)
                            if proxy.context_limit and proxy.last_prompt_tokens >= int(SATURATION_RATIO * proxy.context_limit):
                                b = min(b, floor_b)
                            if proxy.loop_detected:
                                b = min(b, FLOOR_BUDGET)
                                proxy.loop_detected = False
                        j["reasoning"] = {"max_tokens": b}
                        j["reasoning_budget"] = b
                        body = json.dumps(j).encode()
                        think_limit = int(OVERRUN_RATIO * b) + OVERRUN_SLACK
                        most = j.get("max_tokens") or j.get("max_completion_tokens")
                        if isinstance(most, int):    # at the architect's level the budget is close to the output limit
                            think_limit = min(think_limit, int(0.9 * most))
                    except ValueError:
                        pass
                self.forward(body, think_limit)

        class QuietThreadingHTTPServer(http.server.ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                exc = sys.exc_info()[1]
                if isinstance(exc, (ConnectionResetError, BrokenPipeError, TimeoutError)):
                    return
                super().handle_error(request, client_address)

        self.server = QuietThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def retarget(self, upstream):
        """Send the requests to this base URL from now on."""
        u = urllib.parse.urlparse(upstream)
        self.https = u.scheme == "https"
        self.host, self.port_up = u.hostname, u.port or (443 if self.https else 80)
        self.up_path = u.path.rstrip("/")

    def report_down(self, error):
        with self.lock:
            self.last_error = str(error)[:200]
            if self.outage_since is None:
                self.outage_since = time.time()
                self.outages += 1
                self.last_probe = 0.0
                self.outage_logged = False
                self.up.clear()

    def mark_up(self):
        """The model server answers: let the held requests go. Returns the length of the outage in seconds."""
        with self.lock:
            length = time.time() - self.outage_since if self.outage_since is not None else 0.0
            self.outage_total += length
            self.outage_since = None
            self.last_activity = time.time()
            self.up.set()
        return length

    def paused(self):
        """Seconds the model server was away so far; a role's clock does not run during them."""
        with self.lock:
            return self.outage_total + (time.time() - self.outage_since if self.outage_since is not None else 0.0)

    def count_cut(self, reasoning):
        """The thinking of an answer that was cut; its stream had no usage block."""
        with self.lock:
            self.usage["reasoning"] += reasoning
            self.usage["completion"] += reasoning
            self.job_used += reasoning

    def count(self, tail, streamed_reasoning=0, elapsed=0.0):
        """Read the usage block from the end of a response (a streamed SSE response or plain JSON)."""
        u = None
        plain_reasoning = 0
        for line in tail.decode(errors="replace").splitlines():
            line = line.strip()
            if line.startswith("data:"):
                line = line[5:].strip()
            if not line.startswith("{"):
                continue
            if '"usage"' not in line and '"reasoning_content"' not in line:
                continue
            try:
                obj = json.loads(line)
                u = obj.get("usage") or u
                if not streamed_reasoning:
                    msg = (obj.get("choices") or [{}])[0].get("message") or {}
                    rc = msg.get("reasoning_content")
                    if isinstance(rc, str) and rc:
                        plain_reasoning = max(1, len(rc) // 4)
            except ValueError:
                continue
        if u:
            r = (u.get("completion_tokens_details") or {}).get("reasoning_tokens", 0)
            if not r:
                r = streamed_reasoning or plain_reasoning
            comp = u.get("completion_tokens", 0)
            with self.lock:
                self.usage["requests"] += 1
                if u.get("prompt_tokens"):
                    self.last_prompt_tokens = u["prompt_tokens"]
                self.usage["prompt"] += u.get("prompt_tokens", 0)
                self.usage["completion"] += comp
                self.usage["reasoning"] += r
                if (comp > 0 or r > 0) and elapsed > 0:
                    self.usage["gen_seconds"] += elapsed
                self.job_used += r


class Run:
    def __init__(self, args):
        self.project = Path(args.project).resolve()
        self.cfg_path = (Path(args.config) if args.config else self.project / "mihenk.json").resolve()
        self.cfg = json.loads(self.cfg_path.read_text())
        self.cfg.setdefault("task", "TASK.md")
        # Roles that run one at a time use the full-context model (256K): in the first heavy run the worker,
        # architect and breaker reached 106-113K of a 128K window. Only roles that run at the same time use the
        # parallel model (2 requests x 192K); the solvers reached at most 86K there.
        self.cfg.setdefault("model", "masaustu/qwen4#low")
        self.cfg.setdefault("model_parallel", "masaustu/qwen4-par#low")
        # requests the model server takes at once: a number (2 for a desktop GPU with 2 x 256K, 3 for a Colab
        # A100/L4 with 3 x 256K) or "auto" (asked from the server; 2 if it does not say)
        self.cfg.setdefault("parallel", 2)
        self.cfg.setdefault("tester_file", "test_mihenk.c")
        self.cfg.setdefault("model_file", "model_mihenk.c")
        self.cfg.setdefault("harness_file", "harness_mihenk.h")   # the tester's reusable harness, shared with breakers
        self.cfg.setdefault("model2_file", "model2_mihenk.c")    # the modeler's independent model
        self.cfg.setdefault("breaker_glob", "breaker_*.c")
        # the second model's test of the specification and its harness. Its name matches breaker_glob, so it is collected,
        # protected and copied like every other added test
        self.cross_file = self.cfg["breaker_glob"].replace("*", "cross")
        self.cross_test = Path(self.cross_file).stem
        h = Path(self.cfg["harness_file"])
        self.harness2_file = str(h.with_name(h.stem + "_cross" + h.suffix))
        self.cfg.setdefault("test_timeout", 120)
        # mutation testing (5.0, experimental): rounds of small deliberate faults in the solution; a fault no test
        # notices shows a blind spot of the tests, and the tester writes a check for it. 0 = off, the 4.9 behaviour.
        self.cfg.setdefault("mutation_rounds", 0)
        self.cfg.setdefault("mutation_count", 25)       # mutants the mutator writes per round
        self.cfg.setdefault("mutation_batch", 2)        # surviving mutants per tester job
        self.cfg.setdefault("mutation_test_minutes", 45)    # time limit of one tester job
        self.cfg.setdefault("mutation_max_minutes", 120)    # all tester jobs of one round together
        self.cfg.setdefault("mutation_max_survivors", 15)
        if getattr(args, "profile", None) != "single" and self.cfg.get("second_model"):
            self.apply_second_model()
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self.dir = Path(args.run_dir or Path.home() / "mihenk-runs" / stamp).resolve()
        self.work = self.dir / "work"
        self.home = self.dir / "home"
        self.agents = Path(__file__).resolve().parent / "agents"
        self.deadline = time.time() + args.minutes * 60 if args.minutes > 0 else float("inf")   # 0 = no limit
        self.sandbox = args.sandbox
        self.score_cmd = args.score_cmd
        self.use_cache = not getattr(args, "no_cache", False)
        self.budgets = not getattr(args, "no_budget", False)
        self.proxies = []    # one per slot
        self.homes = []      # one OpenCode home per slot
        self.lock = threading.Lock()
        self.in_parallel = False
        self.running = {}    # slot -> running OpenCode process
        self.swap_lock = threading.RLock()
        self.loaded = None         # the model the server holds now, when the run uses several of its models
        self.model_slots = {}      # model -> how many requests the server runs at once with it
        self.model_use = {}        # model -> {"calls", "requests", "reasoning", "completion", "minutes"}
        self.swaps, self.swap_seconds = 0, 0.0
        self.pair_log = []         # verdicts of the pairs that two different models judged
        self.upstream_url = None   # the model server's base URL (from the OpenCode config)
        self.aborting = False
        self.prejudged = {}        # referees' verdicts asked in one batch, until validate uses them
        self.stopping = False      # a signal stopped the run: no role is started again
        self.cache_root = Path.home() / "mihenk-runs" / "cache"
        self.t0 = time.time()
        self.attempts = {}   # bug key -> number of worker attempts
        self.stuck = set()      # bug keys given up on
        self.disputed = set()   # test checks the referee judged wrong and the tester could not fix
        self.validated = set()  # test checks the referee already judged
        self.rechecked = set()  # checks judged again because a worker or the architect showed a defect in the test
        self.regression_blocks = {}  # check key -> how many improving fixes it reverted via single-rule regression
        self.level = {}         # job key -> current thinking level (raised when a job fails)
        self.extra_bugs = []    # bugs found without a test (distinguisher, goal checker): (key, text)
        self.extra_meta = {}    # bug key -> how to check that a bug without a test is gone
        self.active_bug = None
        self.followers = {}     # failing checks of the last score that only follow another one (scenario_followers)
        self.vote_log = []      # human-verifiable summary of vote/settle decisions for the final report
        self.goal_checked = False
        self.worker_calls = 0
        self.max_worker_calls = 40
        self.plan = dict(DEFAULT_PLAN)
        self.forced_profile = getattr(args, "profile", None)
        self.question = getattr(args, "question", None)
        self.tests = []      # list of (name, command)
        self.known_totals = {}  # test name -> number of checks it ran when it last completed
        self.stage_name = "setup"
        self.progress = 0
        self.last_call_failed = False
        self.last_call = {}              # how the last role ended: {"capped": bool, "timed_out": bool}
        self.breaker_log = []            # one line per breaker round: its kind, its focus, what it found
        self.interrupted = None          # diff of a worker that was running when the run stopped (see resume)
        # loop counters live on the run (not in loop()) so that a checkpoint can save them
        self.clean_rounds, self.breaker_round, self.net_errors = 0, 1, 0
        self.breaker_bugs = set()        # bug keys a breaker found
        self.breaker_stuck_streak = 0    # breaker bugs given up on in a row; a fixed one resets it
        self.breaker_started = None      # run minute of the first breaker round
        self.resume_notes = []           # one line per resume, for the log and the final report
        self.mutation_round = 0          # mutation rounds started
        self.mutation_log = []           # one line per mutation round, for the final report
        self.mutation_noted = False      # the "mutation testing off" line was logged
        # the arguments as given, with absolute paths, so `mihenk.py resume` can rebuild the run
        self.run_args = {"project": str(self.project), "config": str(self.cfg_path), "run_dir": str(self.dir),
                         "minutes": args.minutes, "sandbox": bool(args.sandbox), "score_cmd": args.score_cmd,
                         "no_cache": bool(getattr(args, "no_cache", False)),
                         "no_budget": bool(getattr(args, "no_budget", False)),
                         "profile": getattr(args, "profile", None), "question": getattr(args, "question", None)}

    # ---------- logging ----------
    def log(self, msg, **data):
        line = f"{time.strftime('%H:%M:%S')} [{int((time.time() - self.t0) / 60):3d} min] {msg}"
        with self.lock:
            print(line, flush=True)
            with open(self.dir / "log.txt", "a") as f:
                f.write(line + "\n")
            with open(self.dir / "events.jsonl", "a") as f:
                f.write(json.dumps({"t": round(time.time() - self.t0), "msg": msg, **data}) + "\n")

    def set_stage(self, name, pct, detail=""):
        """Record the current pipeline stage and overall completion percentage (0..100) in the log."""
        pct = max(0, min(100, int(pct)))
        with self.lock:
            self.stage_name = name
            self.progress = pct
        suffix = f" — {detail}" if detail else ""
        self.log(f"STAGE [{pct:3d}%] {name}{suffix}", stage=name, progress=pct)

    def measured_tps(self, slot=0):
        """Effective output tokens/sec measured by BudgetProxy for this slot (or across all slots)."""
        if not self.proxies:
            return None
        if 0 <= slot < len(self.proxies):
            p = self.proxies[slot]
            with p.lock:
                comp, sec = p.usage.get("completion", 0), p.usage.get("gen_seconds", 0.0)
            if comp >= 500 and sec >= 5.0:
                return comp / sec
        total_comp = 0
        total_sec = 0.0
        for p in self.proxies:
            with p.lock:
                total_comp += p.usage.get("completion", 0)
                total_sec += p.usage.get("gen_seconds", 0.0)
        if total_comp >= 500 and total_sec >= 5.0:
            return total_comp / total_sec
        return None

    def budget_timeout_roles(self):
        return tuple(self.cfg.get("budget_timeout_roles", BUDGET_TIMEOUT_ROLES))

    def role_timeout(self, role, slot=0, level=None):
        """Role timeout in minutes, dynamically scaled by measured token throughput (slower servers get up to 3x).
        For the roles in budget_timeout_roles the limit is at least the time the job's own thinking budget takes
        at the measured speed (BUDGET_TIME_FACTOR x job budget / tok/s)."""
        base = float(ROLE_TIMEOUT[role])
        tps = self.measured_tps(slot)
        scale = max(1.0, min(MAX_TIMEOUT_SCALE, REF_TPS / tps)) if tps and tps > 0 else 1.0
        eff = base * scale
        if level is not None and tps and tps > 0 and role in self.budget_timeout_roles():
            job_tokens = ROLE_JOB_FACTOR.get(role, JOB_FACTOR) * BUDGET_LEVELS[level]
            eff = max(eff, BUDGET_TIME_FACTOR * job_tokens / tps / 60)
        return min(eff, max(1.0, self.minutes_left())), tps

    def minutes_left(self):
        return (self.deadline - time.time()) / 60

    # ---------- setup ----------
    def setup(self, resume=False):
        """Private OpenCode homes (one per slot) with the role files and a budget proxy each, then the workspace.
        resume: the workspace of the run already exists and is kept; the homes and role files are made anew."""
        self.dir.mkdir(parents=True, exist_ok=True)
        user_cfg = Path.home() / ".config" / "opencode" / "opencode.jsonc"
        text = user_cfg.read_text() if user_cfg.exists() else "{}"
        rule = '{"action": "websearch", "resource": "*", "effect": "deny"}'
        perms = re.search(r'^\s*"permissions"\s*:\s*\[', text, re.M)
        if perms:   # the user already has a permissions list: add the rule to it instead of a second key
            empty = text[perms.end():].lstrip().startswith("]")
            text = text[:perms.end()] + rule + ("" if empty else ",") + text[perms.end():]
        else:
            i = text.index("{") + 1
            text = text[:i] + f'\n  "permissions": [{rule}],' + text[i:]
        text = self.ensure_model(text, self.cfg["model"], self.cfg.get("context", 262144))
        text = self.ensure_model(text, self.cfg["model_parallel"], self.cfg.get("context_parallel", 262144))
        for role_model in self.role_model_names():
            text = self.ensure_model(text, role_model, self.cfg.get("context", 262144))
        base = self.base_url(text)
        if base:
            self.upstream_url = base.group(1)
        if self.forced_profile != "single" and not self.cfg.get("second_model"):
            found = self.discover_second_model(text)
            if found:
                self.cfg["second_model"] = found
                self.apply_second_model()
                for role_model in self.role_model_names():
                    text = self.ensure_model(text, role_model, self.cfg.get("context", 262144))
                self.log(f"second model discovered: {found}")
        self.switch_model(self.cfg["model"])     # the slot count below is the loaded model's
        slots = self.slot_count()
        ctx_lim = int(self.cfg.get("context_parallel" if slots > 1 else "context", self.cfg.get("context", 262144)))
        for k in range(slots):
            home = self.dir / ("home" if k == 0 else f"home{k}")
            cfg_dir = home / ".config" / "opencode"
            (cfg_dir / "agents").mkdir(parents=True, exist_ok=True)
            slot_text = text
            if base and self.budgets:
                proxy = BudgetProxy(base.group(1), context_limit=ctx_lim,
                                    hold_seconds=float(self.cfg.get("upstream_hold_seconds", HOLD_SECONDS)))
                self.proxies.append(proxy)
                slot_text = (text[:base.start()] + f'"baseURL": "http://127.0.0.1:{proxy.port}{proxy.path}"'
                             + text[base.end():])
            (cfg_dir / "opencode.jsonc").write_text(slot_text)
            self.install_agents(cfg_dir / "agents")
            cache = Path.home() / ".cache" / "opencode"
            if cache.exists() and not (home / ".cache" / "opencode").exists():
                (home / ".cache").mkdir(parents=True, exist_ok=True)
                shutil.copytree(cache, home / ".cache" / "opencode", symlinks=True)
            self.homes.append(home)
        self.home = self.homes[0]
        self.warn_unsandboxed_scorer()
        if not resume:
            self.make_workspace(self.work)
        self.log(f"setup (mihenk {MIHENK_VERSION})", run_dir=str(self.dir), project=str(self.project),
                 model=self.cfg["model"], slots=slots, resume=resume)
        self.log_server()

    def apply_second_model(self):
        """Assign HYBRID_ROLES from cfg['model'] and cfg['second_model'] without overwriting explicit role_models."""
        if not self.cfg.get("second_model"):
            return
        pick = {"first": self.cfg["model"], "second": self.cfg["second_model"]}
        self.cfg["role_models"] = {
            **{role: [pick[x] for x in who] if isinstance(who, tuple) else pick[who]
               for role, who in HYBRID_ROLES.items()}, **self.cfg.get("role_models", {})}

    def discover_second_model(self, text=""):
        """Find a second ready model under the same provider: first on the live model server (/v1/models),
        then in the OpenCode config (opencode.jsonc). If the live server answers with a model list, that list is
        authoritative so a stale model in opencode.jsonc is not picked when the server only serves one model."""
        prov, _, first = self.cfg["model"].partition("/")
        if not prov or not first:
            return None
        first_base = first.split("#")[0]
        if self.upstream_url:
            try:
                with urllib.request.urlopen(self.upstream_url.rstrip("/") + "/models", timeout=10) as resp:
                    payload = json.loads(resp.read().decode("utf-8", "replace"))
                rows = payload.get("data")
                if isinstance(rows, list):
                    for row in rows:
                        mid = (row.get("id") or "").strip()
                        if mid and mid.split("#")[0] != first_base:
                            return f"{prov}/{mid}"
                    return None
            except urllib.error.HTTPError as e:
                e.close()
            except (OSError, ValueError, TypeError, AttributeError):
                pass
        if text:
            try:
                cleaned = re.sub(
                    r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/',
                    lambda m: m.group(0) if m.group(0).startswith('"') else "",
                    text, flags=re.S)
                cleaned = re.sub(r",\s*([}\]])", r"\1", cleaned)
                models = ((json.loads(cleaned).get("providers") or {}).get(prov) or {}).get("models") or {}
                for mid in models:
                    if mid and mid.split("#")[0] != first_base:
                        return f"{prov}/{mid}"
            except (ValueError, TypeError, AttributeError):
                pass
        return None

    def base_url(self, text):
        """The baseURL of the run model's provider, outside comments."""
        prov = self.cfg["model"].partition("/")[0]
        start = re.search(r'^[^/\n]*"' + re.escape(prov) + r'"\s*:\s*\{', text, re.M)
        for m in re.finditer(r'"baseURL"\s*:\s*"([^"]+)"', text, ):
            line_start = text.rfind("\n", 0, m.start()) + 1
            if "//" in text[line_start:m.start()] or (start and m.start() < start.end()):
                continue
            return m
        return None

    def ensure_model(self, text, model, context=262144):
        """If the run's model (provider/name) is not declared in the OpenCode config, declare it as a copy of
        the provider's first model entry, so a server-side alias such as qwen4-par needs no change to the user's
        own configuration."""
        prov, _, rest = model.partition("/")
        name = rest.split("#")[0]
        m = re.search(r'"' + re.escape(prov) + r'"\s*:\s*\{.*?"models"\s*:\s*\{', text, re.S)
        if not m:
            return text
        depth, end = 1, m.end()
        while end < len(text) and depth > 0:
            if text[end] == "{":
                depth += 1
            elif text[end] == "}":
                depth -= 1
            end += 1
        if f'"{name}"' in text[m.end():end]:
            return text
        entry = (f'\n        "{name}": {{"name": "{name} (mihenk)", '
                 f'"limit": {{"context": {context}, "output": 32768}}}},')
        return text[:m.end()] + entry + text[m.end():]

    def install_agents(self, dest):
        for f in self.agents.glob("mihenk-*.md"):
            text = f.read_text()
            if f.stem in ("mihenk-tester", "mihenk-referee", "mihenk-arbiter"):
                # these roles judge the specification, never the solution
                deny = "".join(f'  - action: read\n    resource: "{e}"\n    effect: deny\n' for e in self.cfg["editable"])
                end_fm = text.index("\n---", 3)
                text = text[:end_fm] + "\n" + deny.rstrip("\n") + text[end_fm:]
            (dest / f.name).write_text(text)

    # ---------- several models on one server ----------
    @staticmethod
    def weights(model):
        """The weights behind a model name: provider/name without the #variant and the parallel alias (name-par)."""
        return re.sub(r"-par$", "", str(model).split("#")[0])

    def role_model_names(self):
        """Every model named in "role_models"; a role's value is one model or a list, one per member of a pair."""
        return [m for v in self.cfg.get("role_models", {}).values() for m in (v if isinstance(v, list) else [v])]

    def role_model(self, role, seat=0):
        m = self.cfg.get("role_models", {}).get(role)
        if isinstance(m, list):
            m = m[seat % len(m)] if m else None
        return m or (self.cfg["model_parallel"] if self.in_parallel else self.cfg["model"])

    def seat(self, role, n):
        """The extra argument that gives member n of a pair its own model, if the role has a list of models."""
        return {"seat": n} if isinstance(self.cfg.get("role_models", {}).get(role), list) else {}

    def swappable(self, model):
        """The model's name if the run's server has to load it in place of another one, else None: a model of
        another provider runs elsewhere, and a run with one model never swaps."""
        prov = self.cfg["model"].partition("/")[0]
        own = {self.weights(m) for m in [self.cfg["model"], self.cfg["model_parallel"], *self.role_model_names()]
               if str(m).partition("/")[0] == prov}
        w = self.weights(model)
        return w if len(own) > 1 and w in own else None

    def switch_model(self, model):
        """Have the server load this model before a role starts, so that the load counts against no role's time limit
        or stall guard. Basalt's POST /v1/load answers when the model is loaded; a tunnel may cut a long answer off,
        so it is asked again. A server without that route swaps on the first request."""
        model = self.swappable(model)
        if not model:
            return
        with self.swap_lock:
            if model == self.loaded:
                return
            self.wait_upstream("the model change")
            t = time.time()
            error = ""
            while self.upstream_url and time.time() - t < SWAP_WAIT_MIN * 60:
                req = urllib.request.Request(self.upstream_url.rstrip("/") + "/load", method="POST",
                                             data=json.dumps({"model": model.partition("/")[2]}).encode(),
                                             headers={"Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req, timeout=90) as resp:
                        resp.read()
                    error = ""
                    break
                except urllib.error.HTTPError as e:
                    code = e.code
                    e.close()
                    error = f"HTTP {code}"
                    if code not in UPSTREAM_DOWN and code != 409:    # 409: a request is still running
                        break
                except (OSError, http.client.HTTPException) as e:
                    error = str(e) or type(e).__name__
                time.sleep(float(self.cfg.get("swap_poll_seconds", 5)))
            took = time.time() - t
            if error:
                self.log(f"WARNING: the server did not confirm loading {model} ({error}); the first request loads it")
            if self.loaded is not None:
                self.swaps += 1
                self.swap_seconds += took
            self.log(f"model loaded: {model} ({took:.0f} s" + (f", swap {self.swaps})" if self.swaps else ")"),
                     model=model, seconds=round(took, 1))
            self.loaded = model
            if model not in self.model_slots:
                self.model_slots[model] = self.loaded_slots()

    def loaded_slots(self):
        """Slots of the model the server holds now: Basalt gives each model its own number. None if unknown."""
        n = self.server_slots()
        if n or not self.upstream_url:
            return n
        try:
            with urllib.request.urlopen(re.sub(r"/v1/?$", "", self.upstream_url.rstrip("/")) + "/metrics",
                                        timeout=15) as resp:
                n = json.loads(resp.read().decode("utf-8", "replace"))["engine"].get("batch_slots")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None
        return n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else None

    def job_model(self, fn, kw):
        """The server model a parallel job runs on, or None if it can run beside any other."""
        role = kw.get("role") or JOB_ROLE.get(getattr(fn, "__name__", ""))
        if not role:
            return None
        seat = ("ab".find(str(kw.get("name"))) if role == "solver" else
                1 if getattr(fn, "__name__", "") == "run_second_tester" else kw.get("seat", 0))
        return self.swappable(self.role_model(role, max(0, seat)))

    def parallel(self, jobs):
        """Run jobs at the same time, grouped by model: the server holds one model, so a job that waits for another
        one would leave its slot idle, and alternating requests would swap the model at every turn. The group of the
        loaded model runs first. Results come in the order of the jobs."""
        self.in_parallel = len(self.homes) > 1 and len(jobs) > 1    # it decides a role's default model
        try:
            models = [self.job_model(fn, kw) for fn, kw in jobs]
        finally:
            self.in_parallel = False
        order = sorted({m for m in models if m}, key=lambda m: (m != self.loaded, models.index(m)))
        if len(order) < 2:
            return self.run_group(jobs, order[0] if order else None)
        results = [None] * len(jobs)
        for m in order:
            idx = [i for i, x in enumerate(models) if x == m or (x is None and m == order[0])]
            for i, res in zip(idx, self.run_group([jobs[i] for i in idx], m)):
                results[i] = res
        return results

    def run_group(self, jobs, model=None):
        """Run jobs of one model at the same time, at most one per slot. When a job finishes, its slot takes the next
        job, so a slot that finishes early is not left idle. jobs: list of (function, kwargs); each takes slot=."""
        if len(self.homes) < 2 or len(jobs) < 2:
            return [fn(slot=0, **kw) for fn, kw in jobs]
        self.in_parallel = True
        results = [None] * len(jobs)
        queue = list(enumerate(jobs))
        qlock = threading.Lock()

        errors = []
        done_count = [0]
        total_jobs = len(jobs)

        def worker(slot):
            while True:
                with qlock:
                    if not queue or errors:
                        return
                    n, (fn, kw) = queue.pop(0)
                try:
                    results[n] = fn(slot=slot, **kw)
                    with qlock:
                        done_count[0] += 1
                        c = done_count[0]
                    if self.stage_name == "build-and-test":
                        self.set_stage("build-and-test", max(self.progress, 10 + int(35 * c / total_jobs)),
                                       f"{c}/{total_jobs} jobs done")
                except BaseException as e:   # SystemExit included: a gate in a parallel job must stop the run
                    errors.append(e)
                    self.aborting = True     # the other slot stops too instead of running for up to 45 minutes
                    for proc in list(self.running.values()):
                        kill_proc(proc)
                    return

        try:
            if model:
                self.switch_model(model)
            slots = min(len(self.homes), self.model_slots.get(model) or len(self.homes), len(jobs))
            threads = [threading.Thread(target=worker, args=(s,)) for s in range(slots)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
        finally:
            self.in_parallel = False
            self.aborting = False
        if errors:
            raise errors[0]
        return results

    def ws_ignore(self, *extra):
        return shutil.ignore_patterns(".git", "mihenk.json", self.cfg_path.name, *BUILD_DIRS,
                                      *self.cfg.get("exclude_dirs", []), *extra)

    def make_workspace(self, path):
        shutil.copytree(self.project, path, ignore=self.ws_ignore())
        (path / ".mihenk").mkdir(exist_ok=True)
        shutil.copy(self.project / self.cfg["task"], path / ".mihenk" / "task.md")
        git(path, "init", "-q")
        (path / ".git" / "info").mkdir(parents=True, exist_ok=True)
        (path / ".git" / "info" / "exclude").write_text("*.o\n" + "\n".join(self.cfg.get("ignore", [])) + "\n")
        git(path, "add", "-A")
        git(path, "commit", "-qm", "mihenk: start")

    # ---------- running roles ----------
    def assess(self, role, message, key, slot=0, seat=0):
        """Thinking level for a job. A short assessor call rates a new job; a job that already failed
        keeps its raised level."""
        if key in self.level:
            return self.level[key]
        if not self.proxies:
            return max(ROLE_START.get(role, 2), ROLE_MIN.get(role, 0))
        task_head = (self.task_text()[:3000]
                     if (self.work / ".mihenk" / "task.md").exists() or self.question else "")
        # the job's own model rates it: it is the next one to run, so the short question costs no extra swap
        own = self.role_model(role, seat)
        kw = ({"model": own} if self.swappable(own) and "assessor" not in self.cfg.get("role_models", {}) else {})
        out = self.call("assessor", self.work,
                        f"Task excerpt:\n{task_head}\n\nRole: {role}\nJob:\n{message[:6000]}",
                        f"assess {key}", level=0, slot=slot, **kw)
        m = re.findall(r"LEVEL:\s*([0-4])", out)
        lvl = int(m[-1]) if m else ROLE_START.get(role, 2)
        lvl = max(ROLE_MIN.get(role, 0), lvl)
        r = (re.findall(r"REASON:\s*(.+)", out) or [None])[-1]
        self.log(f"assessed {key}: level {lvl}" + (f" ({r.strip()[:120]})" if r else ""))
        self.level[key] = lvl
        return lvl

    def raise_level(self, key, role="worker"):
        cur = max(self.level.get(key, ROLE_START.get(role, 2)), ROLE_MIN.get(role, 0))
        self.level[key] = min(cur + 1, len(BUDGET_LEVELS) - 1)
        # the level the role really gets: the profile's shift added, capped at the role's highest level
        shift, top = self.plan.get("level_shift", 0), ROLE_MAX.get(role, len(BUDGET_LEVELS) - 1)
        old, new = min(cur + shift, top), min(self.level[key] + shift, top)
        if new > old:
            self.log(f"{key}: thinking level raised to {new}")

    @staticmethod
    def latest_mtime(path):
        latest = 0.0
        for root, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if d != ".git"]
            for fn in files:
                try:
                    latest = max(latest, os.stat(os.path.join(root, fn)).st_mtime)
                except OSError:
                    pass
        return latest

    def call(self, role, workdir, message, title, level=None, slot=0, deliverable=None, limit=None,
             seat=0, model=None):
        """Run one role with OpenCode in a fresh session at a thinking level. Returns the role's whole output.
        deliverable: the file the role must write. For a role in budget_timeout_roles that is still active when its
        time runs out and has not written it yet, the limit is extended in EXTEND_STEP_MIN steps, up to
        "<role>_max_minutes" in mihenk.json (default twice the limit). limit: a lower time limit in minutes.
        seat: which model of the role's list in "role_models" to use; model: use this one instead.
        While the model server is away the role keeps its session and its clock stops (watch_outage); a role that
        ends because of the network is started again without using up its one retry."""
        if level is None:
            level = ROLE_START.get(role, 2)
        floor = ROLE_MIN.get(role, 0)
        if role not in ("assessor", "planner"):
            level = max(floor, level) + self.plan.get("level_shift", 0)
        level = max(floor, min(level, ROLE_MAX.get(role, len(BUDGET_LEVELS) - 1)))
        proxy = self.proxies[slot] if self.proxies else None
        home = self.homes[slot] if self.homes else self.home
        job_factor = ROLE_JOB_FACTOR.get(role, JOB_FACTOR)
        floor_b = FLOOR_BY_LEVEL.get(level, FLOOR_BUDGET)
        before = None
        before_empty = before_overruns = 0
        if proxy:
            with proxy.lock:
                proxy.budget = BUDGET_LEVELS[level]
                proxy.job_cap = job_factor * BUDGET_LEVELS[level]
                proxy.floor_budget = floor_b
                proxy.job_used = 0
                proxy.last_prompt_tokens = 0
                proxy.last_activity = time.time()
                proxy.loop_detected = False
                proxy.context_limit = int(self.cfg.get("context_parallel" if self.in_parallel else "context",
                                                       self.cfg.get("context", 262144)))
            before = dict(proxy.usage)
            before_empty = getattr(proxy, "empty_streams", 0)
            before_overruns = getattr(proxy, "overruns", 0)
        minutes, live_tps = self.role_timeout(role, slot, level)
        extendable = deliverable is not None and role in self.budget_timeout_roles()
        model = model or self.role_model(role, seat)
        cmd = ["opencode", "run", "--standalone", "--auto", "--agent", f"mihenk-{role}",
               "-m", model, "--title", title, message]
        env = {"HOME": str(home), "PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8", "TERM": "dumb"}
        if self.sandbox:
            cmd = self.bwrap(workdir, home) + cmd
            env["HOME"] = "/home/mihenk"
            cwd = None
        else:
            cwd = workdir
        if self.aborting or self.stopping:
            raise SystemExit(f"mihenk: {role} not started, the run is being stopped")
        self.wait_upstream(role)
        self.switch_model(model)
        several = self.swappable(model)
        self.log(f"{role} start: {title}" + (f" on {several.partition('/')[2]}" if several else ""))
        t = time.time()
        stall_limit = float(self.cfg.get("stall_timeout", 600))
        retry_delay = float(self.cfg.get("retry_delay", 2.0))
        out = ""
        attempt = net_retries = 0
        while True:
            if proxy:
                with proxy.lock:
                    proxy.budget = BUDGET_LEVELS[level]
                    proxy.job_cap = job_factor * BUDGET_LEVELS[level]
                    proxy.floor_budget = FLOOR_BY_LEVEL.get(level, FLOOR_BUDGET)
                    proxy.last_activity = time.time()
                    proxy.loop_detected = False
            t_attempt = time.time()
            outages_before = proxy.outages if proxy else 0
            paused_before = proxy.paused() if proxy else 0.0
            p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                 errors="replace", start_new_session=True)
            self.running[slot] = p
            chunks = []
            last_io = [time.time()]

            def _read(pipe=p.stdout):
                try:
                    for line in iter(pipe.readline, ""):
                        chunks.append(line)
                        last_io[0] = time.time()
                except (OSError, ValueError):
                    pass

            rt = threading.Thread(target=_read, daemon=True)
            rt.start()
            timed_out = False
            stalled = False
            extra_min = 0.0     # minutes added because the role was still working on its deliverable
            watch_fs = stall_limit > 0 or extendable
            last_fs_check = 0.0
            last_fs_mtime = self.latest_mtime(workdir) if watch_fs else 0.0
            try:
                while p.poll() is None:
                    if proxy and proxy.outage_since is not None:
                        self.watch_outage(proxy, role, p)
                        time.sleep(0.2)
                        continue
                    now = time.time()
                    minutes, live_tps = self.role_timeout(role, slot, level)
                    if limit is not None:
                        minutes = min(minutes, float(limit))
                    paused = proxy.paused() - paused_before if proxy else 0.0
                    if watch_fs and now - last_fs_check >= 2.0:
                        last_fs_mtime = self.latest_mtime(workdir)
                        last_fs_check = now
                    last_act = max(last_io[0], proxy.last_activity if proxy else 0.0, last_fs_mtime)
                    if now - t_attempt - paused >= (minutes + extra_min) * 60:
                        cap = float(self.cfg.get(f"{role}_max_minutes", 2 * minutes))
                        if (extendable and not deliverable.exists()
                                and now - last_act <= EXTEND_IDLE_MIN * 60
                                and minutes + extra_min + EXTEND_STEP_MIN <= cap
                                and self.minutes_left() > EXTEND_STEP_MIN):
                            extra_min += EXTEND_STEP_MIN
                            self.log(f"{role} extended +{EXTEND_STEP_MIN:g} min to {minutes + extra_min:.0f} min "
                                     f"(active, no {deliverable.name} yet)")
                            continue
                        timed_out = True
                        kill_proc(p)
                        break
                    if stall_limit > 0:
                        if now - last_act >= stall_limit:
                            stalled = True
                            kill_proc(p)
                            break
                    time.sleep(0.2)
                p.wait()
                rt.join(timeout=5)
                out = ANSI.sub("", "".join(chunks))
                if timed_out:
                    tps_note = f" ({live_tps:.0f} tok/s)" if live_tps else ""
                    out += f"\n[mihenk: {role} stopped after {minutes + extra_min:.0f} minutes{tps_note}]"
                elif stalled:
                    out += f"\n[mihenk: {role} stalled after {stall_limit:.0f}s without activity]"
                elif p.returncode != 0:
                    self.log(f"WARNING: {role} exited with code {p.returncode}: {error_line(out)[:200]}")
            finally:
                self.running.pop(slot, None)
                if p.stdout:
                    try:
                        p.stdout.close()
                    except OSError:
                        pass
            if self.stopping:
                raise SystemExit(f"mihenk: {role} stopped by a signal")
            if (not self.aborting and not timed_out and p.returncode != 0 and net_retries < NET_RETRIES
                    and self.minutes_left() > 5
                    and ((proxy and proxy.outages > outages_before) or not self.upstream_ok())):
                net_retries += 1
                self.log(f"{role} ended because of the network; started again (not counted as an attempt)")
                self.wait_upstream(role)
                time.sleep(retry_delay)
                continue
            if not self.aborting and (stalled or (not timed_out and p.returncode != 0)) and attempt == 0 and self.minutes_left() > 5:
                self.log(f"WARNING: {role} {'stalled' if stalled else f'exited with code {p.returncode}'}; retrying once")
                if stalled:
                    level = min(level + 1, ROLE_MAX.get(role, len(BUDGET_LEVELS) - 1))
                time.sleep(retry_delay)
                attempt += 1
                continue
            break
        (self.dir / "reports").mkdir(exist_ok=True)
        name = f"{int(time.time() - self.t0):06d}-{role}-s{slot}.txt"
        (self.dir / "reports" / name).write_text(out)
        used = ""
        req_delta = 0
        if proxy and before is not None:
            empty_delta = getattr(proxy, "empty_streams", 0) - before_empty
            if empty_delta > 0:
                self.log(f"WARNING: upstream emitted {empty_delta} empty SSE stream(s) on slot {slot} "
                         f"(model server may need restart)")
            overruns = getattr(proxy, "overruns", 0) - before_overruns
            if overruns > 0:
                self.log(f"{role}: thinking ran over its budget {overruns} time(s); cut and asked again with a small budget")
            d = {k: proxy.usage[k] - before[k] for k in before}
            req_delta = d["requests"]
            reasons = []
            if proxy.job_used >= proxy.job_cap:
                reasons.append("job cap reached")
            if proxy.context_limit and proxy.last_prompt_tokens >= int(SATURATION_RATIO * proxy.context_limit):
                reasons.append("context saturation floor")
            capped = f" ({', '.join(reasons)})" if reasons else ""
            tps_str = f", {d['completion'] / d['gen_seconds']:.1f} tok/s" if d.get("gen_seconds", 0) > 0 and d["completion"] > 0 else ""
            used = (f", level {level} ({BUDGET_LEVELS[level]} tokens/request, {proxy.job_cap} per job{capped}), "
                    f"{d['requests']} requests, "
                    f"thinking {d['reasoning']}, output {d['completion']}{tps_str}")
            with self.lock:
                use = self.model_use.setdefault(self.weights(model), {"calls": 0, "requests": 0, "reasoning": 0,
                                                                      "completion": 0, "minutes": 0.0})
                use["calls"] += 1
                use["minutes"] += (time.time() - t) / 60
                for k in ("requests", "reasoning", "completion"):
                    use[k] += d[k]
        self.last_call = {"capped": bool(proxy and proxy.job_used >= proxy.job_cap), "timed_out": timed_out}
        self.last_call_failed = (p.returncode != 0 and not timed_out and req_delta == 0)
        self.log(f"{role} done in {(time.time() - t) / 60:.1f} min{used}", report=out[-600:])
        if self.aborting:
            raise SystemExit(f"mihenk: {role} stopped, another parallel job stopped the run")
        return out

    def server_slots(self):
        """How many requests the model server runs at once, if it says: llama.cpp's /props (total_slots) or
        /slots, or a "slots"/"max_running" field in /health. None if it does not say."""
        if not self.upstream_url:
            return None
        root = re.sub(r"/v1/?$", "", self.upstream_url.rstrip("/"))
        for path, pick in (("/props", lambda j: j.get("total_slots")),
                           ("/health", lambda j: j.get("slots") or j.get("max_running") or j.get("max-running")),
                           ("/slots", lambda j: len(j) if isinstance(j, list) else None)):
            try:
                with urllib.request.urlopen(root + path, timeout=15) as r:
                    n = pick(json.loads(r.read().decode("utf-8", "replace")))
            except (OSError, ValueError, AttributeError, TypeError):
                continue
            if isinstance(n, int) and not isinstance(n, bool) and n > 0:
                return n
        return None

    def slot_count(self):
        """Parallel slots of this run. "parallel" in mihenk.json is a number or "auto". A server that reports
        fewer slots wins: extra requests would wait in its queue while the role's time limit and stall guard
        keep counting."""
        want = self.cfg.get("parallel", 2)
        server = self.server_slots()
        if str(want).lower() == "auto":
            n = server or 2
            self.log(f"parallel slots: {n} ({'reported by the model server' if server else 'server does not say; default'})")
            return n
        n = max(1, int(want))
        if server and server < n:
            self.log(f"WARNING: mihenk.json asks for {n} parallel slots but the model server runs {server}; "
                     f"using {server}")
            return server
        return n

    def warn_unsandboxed_scorer(self):
        if self.score_cmd and not self.sandbox:
            self.log("WARNING: --score-cmd without --sandbox: the roles can read every file of this user, the "
                     "external scorer's files included. Use --sandbox when the scorer must stay unseen.")

    def upstream_ok(self):
        """True if the model server answers. A server without /health still counts as up when it answers at all."""
        if not self.upstream_url:
            return True
        root = re.sub(r"/v1/?$", "", self.upstream_url.rstrip("/"))
        for url in (root + "/health", self.upstream_url.rstrip("/") + "/models"):
            try:
                with urllib.request.urlopen(url, timeout=15) as r:
                    if r.status < 500:
                        return True
            except urllib.error.HTTPError as e:
                code = e.code
                e.close()
                if code < 500:
                    return True
            except (OSError, ValueError):
                continue
        return False

    def wait_upstream(self, role):
        """Before a role starts: if the model server does not answer (a Colab tunnel closed or changed its
        address), wait for it, reading the address from the OpenCode config again, instead of letting the role fail and use up a fix attempt. After
        "upstream_wait_minutes" (default 20) the run stops; `mihenk.py resume` continues it from the last
        checkpoint, with the address in the OpenCode config read again."""
        if self.upstream_back():
            return
        limit = float(self.cfg.get("upstream_wait_minutes", 20))
        self.log(f"WARNING: model server {self.upstream_url} does not answer; {role} waits up to {limit:g} min. "
                 f"A new address (connect.sh) is picked up from the OpenCode config")
        t = time.time()
        while time.time() - t < limit * 60 and self.minutes_left() > 1:
            time.sleep(float(self.cfg.get("upstream_poll_seconds", 30)))
            if self.upstream_back():
                self.log(f"model server answers again after {(time.time() - t) / 60:.1f} min")
                return
        raise SystemExit(self.upstream_gone(limit))

    def upstream_gone(self, limit):
        return (f"mihenk: the model server {self.upstream_url} did not answer for {limit:g} minutes. "
                f"Start it again (for Colab: connect.sh with the new address), then continue with: "
                f"python3 {Path(__file__).resolve()} resume {self.dir}")

    def upstream_back(self):
        """True if the model server answers, at its old address or at a new one in the OpenCode config. Requests
        the proxies hold are then let go."""
        if not self.upstream_ok() and not (self.refresh_upstream() and self.upstream_ok()):
            return False
        for proxy in self.proxies:
            if proxy.outage_since is not None:
                proxy.mark_up()
        return True

    def refresh_upstream(self):
        """Read the model server's address from the user's OpenCode config again: a Colab tunnel that reopens has a
        new one, and connect.sh writes it there. Returns True if it changed. Run 20261215 had to be stopped and
        resumed by hand after each of its tunnel drops."""
        user_cfg = Path.home() / ".config" / "opencode" / "opencode.jsonc"
        try:
            m = self.base_url(user_cfg.read_text())
        except (OSError, ValueError):
            return False
        with self.lock:
            old, new = self.upstream_url, m.group(1) if m else None
            if not old or not new or new == old:
                return False
            self.upstream_url = new
            self.loaded = None       # a new server: what it holds is not known
            for proxy in self.proxies:
                proxy.retarget(new)
            if not self.proxies:     # --no-budget: the private configs hold the address itself
                for home in self.homes:
                    f = home / ".config" / "opencode" / "opencode.jsonc"
                    if f.exists():
                        f.write_text(f.read_text().replace(f'"{old}"', f'"{new}"'))
        self.log(f"model server address changed: {old} -> {new}")
        return True

    def watch_outage(self, proxy, role, p):
        """A request of a running role found the model server away. Probe it every "upstream_poll_seconds"; the
        proxy holds the role's requests meanwhile. After "upstream_wait_minutes" the run stops resumably."""
        now = time.time()
        if now - proxy.last_probe < float(self.cfg.get("upstream_poll_seconds", 30)):
            return
        proxy.last_probe = now
        since, logged = proxy.outage_since, proxy.outage_logged
        if since is None:
            return                   # another slot saw the server come back
        if self.upstream_back():
            if logged:
                self.log(f"model server answers again after {(time.time() - since) / 60:.1f} min; {role} continues")
            return
        limit = float(self.cfg.get("upstream_wait_minutes", 20))
        if not logged:
            proxy.outage_logged = True
            self.log(f"WARNING: model server {self.upstream_url} went away while {role} was running "
                     f"({proxy.last_error}); {role} is held for up to {limit:g} min. A new address (connect.sh) is "
                     f"picked up from the OpenCode config")
        if now - since >= limit * 60:
            kill_proc(p)
            raise SystemExit(self.upstream_gone(limit))

    def log_server(self):
        """What the model server says about itself (Basalt's /metrics). Experts outside the VRAM are computed on the
        CPU and slow a run down; the log should show that."""
        if not self.upstream_url:
            return
        root = re.sub(r"/v1/?$", "", self.upstream_url.rstrip("/"))
        try:
            with urllib.request.urlopen(root + "/metrics", timeout=15) as r:
                j = json.loads(r.read().decode("utf-8", "replace"))
            e, t = j["engine"], j.get("totals") or {}
            gpu = ((j.get("hardware_static") or {}).get("gpus") or [{}])[0].get("name", "GPU ?")
            msg = f"model server: {e.get('version')}, {gpu}, {e.get('quant')}, kv {e.get('kv')}, {e.get('batch_slots')} slots"
            if e.get("expert_total"):
                msg += f", experts in VRAM {e.get('expert_slots')}/{e['expert_total']}"
            if t.get("prompt_ms") and t.get("decode_ms"):
                msg += (f"; since its start prefill {(t['prompt'] - t['reused']) / t['prompt_ms'] * 1000:.0f} tok/s "
                        f"(uncached), decode {t['written'] / t['decode_ms'] * 1000:.0f} tok/s per request")
        except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
            return     # llama.cpp and others have no such endpoint, or another format
        self.log(msg)

    def stop_on_signal(self, signum, _frame):
        """SIGTERM/SIGINT: stop the running roles with their process groups (without --sandbox nothing else
        would: every role runs in its own session) and leave the run resumable from its last checkpoint."""
        self.stopping = True
        for proc in list(self.running.values()):
            kill_proc(proc)
        again = (f"Continue with: python3 {Path(__file__).resolve()} resume {self.dir}"
                 if (self.dir / "state.json").exists() else
                 "It has no checkpoint yet; start it again with `run` (finished parts come from the cache)")
        raise SystemExit(f"mihenk: stopped by signal {signum}. {again}")

    def bwrap(self, workdir, home=None):
        home = home or self.home
        cargo = Path.home() / ".cargo"
        rustup = Path.home() / ".rustup"
        return ["bwrap", "--die-with-parent", "--unshare-pid", "--ro-bind", "/", "/", "--dev", "/dev",
                "--proc", "/proc", "--tmpfs", "/home", "--tmpfs", "/tmp",
                *(["--tmpfs", "/data"] if Path("/data").exists() else []),
                "--bind", str(home), "/home/mihenk",
                *(["--ro-bind", str(Path.home() / ".opencode"), "/home/mihenk/.opencode"]
                  if (Path.home() / ".opencode").exists() else []),
                *(["--ro-bind", str(cargo), "/home/mihenk/.cargo"] if cargo.exists() else []),
                *(["--ro-bind", str(rustup), "/home/mihenk/.rustup"] if rustup.exists() else []),
                "--bind", str(workdir), "/home/mihenk/project", "--chdir", "/home/mihenk/project",
                "--clearenv", "--setenv", "HOME", "/home/mihenk",
                "--setenv", "PATH", "/home/mihenk/.cargo/bin:/home/mihenk/.opencode/bin:/usr/local/bin:/usr/bin:/bin",
                "--setenv", "LANG", "C.UTF-8", "--setenv", "TERM", "dumb"]

    # ---------- tests and score ----------
    def test_cmd(self, file):
        stem = Path(file).stem
        return self.cfg["test_template"].format(file=file, bin=stem)

    def collect_tests(self, path):
        tests = [("basic", self.cfg["basic_test"])]
        tests += [(name, cmd) for name, cmd in self.cfg.get("extra_tests", [])]
        tc = self.cfg.get("target_check")
        if isinstance(tc, str) and tc:
            tests.append(("target_check", tc))
        elif isinstance(tc, list):
            tests += [(name, cmd) for name, cmd in tc]
        if (path / self.cfg["tester_file"]).exists():
            tests.append(("tester", self.test_cmd(self.cfg["tester_file"])))
        for f in sorted(path.glob(self.cfg["breaker_glob"])):
            tests.append((f.stem, self.test_cmd(str(f.relative_to(path)))))
        return tests

    def score(self, path, tests=None):
        """Run every test. Returns (passed, total, failures) where failures is a list of (key, text)."""
        passed = total = 0
        failures = []
        self.followers = {}
        for name, cmd in tests or self.collect_tests(path):
            t_test = time.time()
            try:
                p = run_cmd(cmd, cwd=path, timeout=self.cfg["test_timeout"])
                out, code = p.stdout + p.stderr, p.returncode
            except subprocess.TimeoutExpired:
                out, code = f"timeout after {self.cfg['test_timeout']} s", 124
            elapsed = time.time() - t_test
            budget = self.perf_budget(name)
            if budget is not None and code != 124 and elapsed > budget and name not in self.disputed \
                    and f"perf:{name}" not in self.disputed:
                # a time limit is a requirement too: in run 20261214 eight checks failed only by timeout while
                # every check of the harness passed
                total += 1
                failures.append((f"perf:{name}", f"$ {cmd}\nThe test took {elapsed:.1f} s; its time budget is "
                                                 f"{budget:g} s. Find the operations whose cost grows with the "
                                                 f"history or the amount of data and make them cheaper, without "
                                                 f"breaking any rule."))
            if name in self.disputed:
                continue    # a whole test judged wrong (a removed breaker test) counts for nothing
            fails = FAILED.findall(out)
            active_fails = [(rule, rest) for rule, rest in fails if f"{name}:{rule}" not in self.disputed]
            m = PASSED.findall(out)
            aborted = code == 124 or code < 0 or code >= 128
            truncated = not m and (aborted or name in self.known_totals)
            if m and not aborted:
                a, b = map(int, m[-1])
                self.known_totals[name] = max(b, self.known_totals.get(name, 0))
                # checks of excluded rules count neither as failing nor as passing
                if fails and not active_fails:
                    b = a
                else:
                    gone = len(fails) - len(active_fails)
                    b -= min(gone, b - a)
            elif fails:
                nf = len(active_fails)
                if not aborted and name not in self.known_totals:
                    b = nf
                    a = 0
                else:
                    b = max(self.known_totals.get(name, 1), nf, 1)
                    a = 0
            elif code == 0 and not truncated:
                a, b = 1, 1
            else:
                # the test crashed, timed out, exited early, or did not build: all its checks count as failing,
                # otherwise a crash would look like an improvement (1 failing check instead of 54)
                b = max(self.known_totals.get(name, 1), 1)
                a = 0
            passed, total = passed + a, total + b
            self.followers.update({f"{name}:{x}": f"{name}:{y}" for x, y in scenario_followers(active_fails).items()})
            if fails:
                seen = set()
                for rule, rest in active_fails:
                    key = f"{name}:{rule}"
                    if key in seen:
                        continue
                    seen.add(key)
                    failures.append((key, f"$ {cmd}\nFAILED: {rule}{rest}"))
            if (truncated or (not fails and code != 0)) and not any(k == name for k, _ in failures):
                failures.append((f"{name}", f"$ {cmd}\n{out[-4000:]}"))
        return passed, total, failures

    def perf_budget(self, name):
        """Seconds a test may take ("perf_budget" in mihenk.json: one number for every test, or {glob: seconds}
        matched against the test name such as tester, basic or breaker_*). None: no limit."""
        pb = self.cfg.get("perf_budget")
        if isinstance(pb, (int, float)) and not isinstance(pb, bool):
            return float(pb)
        if isinstance(pb, dict):
            for pat, sec in pb.items():
                if fnmatch.fnmatch(name, pat):
                    return float(sec)
        return None

    def external_score(self, path, label):
        """The external scorer (--score-cmd). Its time is logged: a scorer with its own time limit
        is sensitive to machine load. "score_repeat" in mihenk.json runs it more than once."""
        if not self.score_cmd:
            return
        results = []
        for _ in range(max(1, int(self.cfg.get("score_repeat", 1)))):
            t = time.time()
            try:
                p = run_cmd(self.score_cmd.format(dir=path), timeout=self.cfg.get("score_timeout", 900))
            except subprocess.TimeoutExpired:
                results.append(f"timed out ({time.time() - t:.0f} s)")
                continue
            results.append(f"{(p.stdout.strip().splitlines() or ['?'])[-1]} ({time.time() - t:.0f} s)")
        self.log(f"external score ({label}): {' | '.join(results)}")

    # ---------- phases ----------
    def weights_id(self, role=None, seat=0):
        """The model for cache keys: a parallel alias (name-par) serves the same weights as name."""
        named = role in self.cfg.get("role_models", {})
        return re.sub(r"-par(?=#|$)", "", self.role_model(role, seat) if named else self.cfg["model"])

    def tester_key(self, message):
        """Everything the tester's output depends on: its role file, the job message, the model,
        and every project file it can see (the editable files are still stubs at this point)."""
        return self.role_key("mihenk-tester.md", message)

    def hash_files(self, h, base, skip=()):
        """Project files into a cache key; version control data, build caches and the run config stay out."""
        ignored = {".git", ".mihenk", *BUILD_DIRS, *self.cfg.get("exclude_dirs", ())}
        for f in sorted(base.rglob("*")):
            rel = f.relative_to(base)
            if (f.is_file() and rel.parts[0] not in ignored
                    and f.name not in ("mihenk.json", self.cfg_path.name) and str(rel) not in skip):
                h.update(str(rel).encode())
                h.update(f.read_bytes())

    def key_base(self, role_file, message, seat=0):
        h = hashlib.sha256()
        h.update((self.agents / role_file).read_bytes())
        h.update(message.encode())
        h.update(self.weights_id(Path(role_file).stem.replace("mihenk-", ""), seat).encode())
        h.update(str(self.plan.get("level_shift", 0)).encode())   # a profile's thinking level changes the output
        return h

    @staticmethod
    def cache_copy(files, src, dst):
        """Copy files by their path relative to the project, so src/a.c and lib/a.c do not collide."""
        for f in files:
            if (src / f).exists():
                (dst / f).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(src / f, dst / f)

    def existing_code(self):
        """True if the files to change already hold real code (more than a stub)."""
        return any((self.work / f).exists() and len((self.work / f).read_text(errors="replace").strip().splitlines()) > 20
                   for f in self.cfg["editable"])

    # ---------- ambiguities of the specification ----------
    def ambiguity_note(self, role):
        """The line a role gets about .mihenk/ambiguities.md, or "" if the reader wrote none. The list's hash is in
        the line, so a cached tester or solver made with another list is not reused."""
        f = self.work / ".mihenk" / "ambiguities.md"
        if not f.exists() or not f.read_text(errors="replace").strip():
            return ""
        lid = hashlib.sha256(f.read_bytes()).hexdigest()[:8]
        what = {"solver": "make sure your code follows the reading the specification supports for every item",
                "modeler": "make your model follow the reading the specification supports for every item and "
                           "name the item in a comment"}.get(role, "add a distinguishing check for every item: the "
                                                                 "scenario that tells the two readings apart, with "
                                                                 "the expected result of the supported reading")
        return (f"\nThe specification can be read two ways in the places listed in `.mihenk/ambiguities.md` "
                f"(list {lid}); {what}. If you think a listed reading is wrong, follow the text of the "
                f"specification and say so in your output.")

    def phase_ambiguity(self):
        """Before anyone writes code or tests, a reader lists the sentences of the specification that can be read
        two ways. Every role runs on the same model, so a misreading is shared by the tester, the modeler and the
        solvers, and the vote cannot find it (run 20261214: the solution failed on such sentences)."""
        out_file = ".mihenk/ambiguities.md"
        msg = ("List the sentences of the specification in `.mihenk/task.md` that can be read in two ways. "
               f"Write them to `{out_file}`.")
        cache = self.cache_root / f"reader-{self.role_key('mihenk-reader.md', msg)}"
        self.set_stage("ambiguity", 8, "reader lists two-way sentences of the specification")
        if self.use_cache and (cache / out_file).exists():
            self.cache_copy([out_file], cache, self.work)
            self.log(f"reader reused from cache {cache.name}")
        else:
            self.call("reader", self.work, msg, "reader")
            undone = self.revert_tracked()
            if undone:
                self.log(f"reader changed {undone[:5]}; reverted")
            self.clean_untracked()
            if (self.work / out_file).exists():
                cache.mkdir(parents=True, exist_ok=True)
                self.cache_copy([out_file], self.work, cache)
        f = self.work / out_file
        if not f.exists() or not f.read_text(errors="replace").strip():
            self.log("reader wrote no ambiguities")
            return
        items = len(re.findall(r"^#{1,4} |^\d+[.)] ", f.read_text(errors="replace"), re.M))
        git(self.work, "add", "--", out_file)
        git(self.work, "commit", "-qm", "mihenk: ambiguities")
        self.log(f"reader listed {items or 'some'} ambiguous sentence(s) in {out_file}")

    def warn_single_model(self):
        """Independent voters are only independent if they think differently. With one model for every role they
        share its misreadings (plan item 2.1); "second_model" or "role_models" gives roles another model."""
        if self.plan.get("baseline"):
            return
        models = {str(m).split("#")[0] for m in [self.cfg["model"], self.cfg["model_parallel"],
                                                 *self.role_model_names()]}
        if len(models) == 1:
            self.log(f"WARNING: every role runs on one model ({models.pop()}); the tester, modeler and solvers "
                     f"share its misreadings of the specification. Set \"role_models\" in mihenk.json to give the "
                     f"modeler or a solver another model.")

    def two_models(self, role):
        """True if the two members of this role's pair run on different models."""
        return self.weights(self.role_model(role, 0)) != self.weights(self.role_model(role, 1))

    def note_pair(self, role, what, verdicts):
        """Record a verdict pair of two different models: how often they disagree, and on what, is what shows whether
        the second model adds anything."""
        if not self.two_models(role):
            return
        names = [self.weights(self.role_model(role, n)).partition("/")[2] for n in (0, 1)]
        row = {"role": role, "what": what, **{m: v or "NONE" for m, v in zip(names, verdicts)}}
        self.pair_log.append(row)
        if verdicts[0] != verdicts[1]:
            self.log(f"the two models disagree on {what}: " + ", ".join(f"{m} {row[m]}" for m in names), pair=row)

    def log_models(self):
        """What each model did and what the swaps cost."""
        if not self.swappable(self.cfg["model"]):
            return
        for m, u in sorted(self.model_use.items()):
            self.log(f"model {m}: {u['calls']} calls, {u['requests']} requests, thinking {u['reasoning']}, "
                     f"output {u['completion']}, {u['minutes']:.0f} role minutes", **u)
        split = sum(1 for row in self.pair_log if len(set(list(row.values())[2:])) > 1)
        self.log(f"model swaps: {self.swaps}, {self.swap_seconds / 60:.1f} min; two-model verdicts: "
                 f"{len(self.pair_log)}, disagreements: {split}", pairs=self.pair_log)

    def use_reference_model(self):
        return bool(self.cfg.get("reference_model", not self.existing_code()))

    def phase_plan(self):
        """The planner reads the task and picks a profile. The script then applies a few fixed rules."""
        name = self.forced_profile
        reason = "given on the command line"
        if not name:
            files = [str(f.relative_to(self.work)) for f in sorted(self.work.rglob("*"))
                     if f.is_file() and f.relative_to(self.work).parts[0] not in (".git", ".mihenk")]
            existing = self.existing_code()
            msg = (f"Task:\n{self.task_text()[:24000]}\n\n"
                   f"Project files: {', '.join(files)}\n"
                   f"Files to change: {', '.join(self.cfg['editable'])} "
                   f"({'they already contain code' if existing else 'they are empty stubs'})\n"
                   f"Test commands: {self.cfg['basic_test']}")
            out = self.call("planner", self.work, msg, "planner")
            m = re.findall(r'\{[^{}]*"profile"[^{}]*\}', out)
            try:
                j = json.loads(m[-1])
                name, reason = j.get("profile"), j.get("reason", "")
            except (IndexError, ValueError):
                name, reason = "heavy", "planner gave no readable answer"
        if name not in PROFILES:
            name, reason = "heavy", f"unknown profile {name!r}"
        self.plan = {"profile": name, **PROFILES[name], "reason": reason}
        if self.plan.get("pair"):
            ok = self.two_models("reviewer") if name == "review" else (
                self.two_models("arbiter") and self.two_models("referee"))
            if not ok:
                raise SystemExit(
                    f"mihenk: profile {name!r} requires two models (only 'single' runs on one model). "
                    "Set \"second_model\" in mihenk.json, make a second model available on the model server or "
                    "OpenCode config, or set two-model lists in \"role_models\".")
        if self.existing_code() and self.plan["profile"] != "heavy":
            self.plan["solvers"] = 0      # light/medium edit in place; heavy still compares two independent branches
        if "solvers" in self.cfg:
            self.plan["solvers"] = int(self.cfg["solvers"])
        self.log(f"profile {name}: {reason}", plan=self.plan)

    def task_text(self):
        return self.question or (self.work / ".mihenk" / "task.md").read_text()

    def phase_review(self):
        """Profile review: two independent reviewers (on the two models) answer, a merger checks their disagreements."""
        q = self.task_text()
        lvl = self.assess("reviewer", q, "review")
        self.parallel([(self.call, {"role": "reviewer", "workdir": self.work, "level": lvl, "title": f"reviewer {n}",
                                    **self.seat("reviewer", i),
                                    "message": f"Question:\n{q}\n\nWrite your answer to `.mihenk/review-{n}.md`."})
                       for i, n in enumerate(("a", "b"))])
        self.call("merger", self.work, f"Question:\n{q}", "merger", level=lvl)
        ans = self.work / ".mihenk" / "answer.md"
        if ans.exists():
            shutil.copy(ans, self.dir / "answer.md")
            self.log(f"answer written to {self.dir / 'answer.md'}")
        else:
            self.log("the merger wrote no answer")

    def phase_tester(self, slot=0, level=None):
        f, m = self.cfg["tester_file"], self.cfg["model_file"]
        need_model = self.use_reference_model()
        if not need_model:
            # a change to existing code: test the requested behaviour, no full model of the whole module
            message = (f"The code already exists. The task describes a change or a bug. Write a test into `{f}` that checks "
                       f"exactly the behaviour the task asks for, plus the nearby behaviour that must not change. "
                       f"For a bug, the test must reproduce it. No model file is needed for this job; take expected "
                       f"values from the task and the interface, and keep every check within what the task requires.\n"
                       f"The test is built and run with: {self.test_cmd(f)}" + self.ambiguity_note("tester"))
        else:
            model_cmd = self.model_cmd()
            message = (f"Write the test into `{f}`, the harness into `{self.cfg['harness_file']}` (the test includes it) "
                       f"and the reference model into `{m}`. Write the coverage map to `.mihenk/coverage.md`.\n"
                       f"The test is built and run against the solution with: {self.test_cmd(f)}\n"
                       f"Prove it against your model with: {model_cmd}" + self.ambiguity_note("tester"))
        cache = self.cache_root / f"tester-{self.tester_key(message)}"
        extras = [self.cfg["harness_file"], ".mihenk/coverage.md"]
        cached = self.use_cache and (cache / f).exists() and ((cache / m).exists() or not need_model)
        lvl = level
        if cached:
            self.cache_copy([f, m] + extras, cache, self.work)
            self.log(f"tester reused from cache {cache.name} (same role file, task, model and job)")
        else:
            lvl = level if level is not None else self.assess("tester", message, "tester", slot=slot)
            self.call("tester", self.work, message, "tester", level=lvl, slot=slot)
        if not (self.work / f).exists():
            self.log("tester wrote no test file; continuing with the basic test only")
            return
        if need_model:
            # gate: the test must build and pass on the tester's own model before anything relies on it
            ok, out = self.model_check()
            tries = 0
            while not ok and tries < 2 and not cached:
                tries += 1
                self.log(f"tester's test does not pass on its own model; back to the tester ({tries}/2)")
                self.call("tester", self.work,
                          f"Your test does not build or does not pass on your own model. Fix the test, the harness or the "
                          f"model until it does; finish any part you left unfinished.\nCommand: {model_cmd}\n"
                          f"Output (last lines):\n{out[-8000:]}", f"tester fix {tries}", level=lvl, slot=slot)
                ok, out = self.model_check()
            if not ok:
                raise SystemExit("mihenk: the tester's test does not pass on its own model; the run cannot rely on it. "
                                 f"Last output:\n{out[-3000:]}")
            self.hide_model()
        else:
            ok, out = self.builds_and_runs(f)
            tries = 0
            while not ok and tries < 2 and not cached:
                tries += 1
                self.log(f"tester's test does not build or run; back to the tester ({tries}/2)")
                self.call("tester", self.work, f"Your test does not build or does not run to its end. Fix it.\n"
                          f"Command: {self.test_cmd(f)}\nOutput (last lines):\n{out[-8000:]}", f"tester fix {tries}",
                          level=lvl, slot=slot)
                ok, out = self.builds_and_runs(f)
            if not ok:
                raise SystemExit("mihenk: the tester's test does not build or run; the run cannot rely on it. "
                                 f"Last output:\n{out[-3000:]}")
            p_, t_, fails = self.score(self.work, [("tester", self.test_cmd(f))])
            self.log(f"tester test on the current code: {p_}/{t_}, failing {[k for k, _ in fails][:8]}")
        bad = self.revert_tracked(keep=[f, self.cfg["harness_file"], m])
        if bad:
            self.log(f"tester changed files outside its own: {bad[:5]}; reverted")
        if not cached:   # only a proven result is worth reusing
            cache.mkdir(parents=True, exist_ok=True)
            self.cache_copy([f] + extras, self.work, cache)
            self.cache_copy([m], self.dir / "private", cache)
        git(self.work, "add", "-A", "--", *[x for x in (f, self.cfg["harness_file"]) if (self.work / x).exists()])
        git(self.work, "commit", "-qm", "mihenk: tester")

    def solver_key(self, message, slot, base=None):
        """A solver's output depends on its role file, the job message, the model, the project files,
        the tester's test and its slot (a or b: two independent runs)."""
        h = self.key_base("mihenk-solver.md", message, "ab".find(slot))
        h.update(slot.encode())
        # hash the solver's own copy, made before the tester wrote: the shared workspace changes while the
        # tester runs at the same time, which made the key depend on timing
        base = base or self.work
        skip = {self.cfg["tester_file"], self.cfg["harness_file"], self.cfg["model_file"]}
        self.hash_files(h, base, skip)
        return h.hexdigest()[:16]

    def solver_message(self, name=None):
        tests_txt = "\n".join(f"- {c}" for _, c in self.collect_tests(self.work))
        focus = (f"\n{SOLVER_FOCUS[name]}"
                 if name in SOLVER_FOCUS and int(self.plan.get("solvers", 2)) > 1 else "")
        return (f"Write the solution in: {', '.join(self.cfg['editable'])}.\n"
                f"Basic test: {self.cfg['basic_test']}\n"
                f"Other tests you may run:\n{tests_txt}{focus}" + self.ambiguity_note("solver"))

    def prepare_solvers(self):
        """Copies of the project for each solver, made before the tester writes, so solvers stay independent."""
        names = ("a", "b")[:max(1, int(self.plan.get("solvers", 2)))]
        for name in names:
            d = self.dir / f"sol_{name}"
            if d.exists():
                shutil.rmtree(d)
            shutil.copytree(self.work, d, ignore=self.ws_ignore())
        return names

    def run_solver(self, name, msg, level, slot=0):
        d = self.dir / f"sol_{name}"
        cache = self.cache_root / f"solver-{self.solver_key(msg, name, base=d)}"
        files = list(self.cfg["editable"]) + [".mihenk/solution-notes.md"]
        if self.use_cache and all((cache / f).exists() for f in self.cfg["editable"]):
            self.cache_copy(files, cache, d)
            self.log(f"solver {name} reused from cache {cache.name}")
            return
        seat = self.seat("solver", "ab".find(name))
        self.call("solver", d, msg, f"solver {name}", level=level, slot=slot, **seat)
        _, _, b_fails = self.score(d, [("basic", self.cfg["basic_test"])])
        if b_fails and self.minutes_left() > 10:
            self.log(f"solver {name} failed the basic test; running recovery pass")
            self.call("solver", d,
                      f"Your solution in {', '.join(self.cfg['editable'])} does not build or fails the basic test. "
                      f"Fix all build errors and failures now:\n{b_fails[0][1][-4000:]}",
                      f"solver {name} recovery", level=min(level + 1, ROLE_MAX["solver"]), slot=slot,
                      limit=float(self.cfg.get("solver_recovery_minutes", 30)), **seat)
            _, _, b_fails = self.score(d, [("basic", self.cfg["basic_test"])])
        # only a solution that builds and passes the basic test is worth reusing
        if b_fails:
            self.log(f"solver {name} does not pass the basic test; not cached")
            return
        cache.mkdir(parents=True, exist_ok=True)
        self.cache_copy(files, d, cache)

    def phase_solvers(self, names=None, msg=None):
        """Run the solvers (unless already run) and keep the better solution."""
        if names is None:
            names = self.prepare_solvers()
            lvl = self.assess("solver", msg or self.solver_message("a"), "solver")
            self.parallel([(self.run_solver, {"name": n, "msg": msg or self.solver_message(n), "level": lvl})
                           for n in names])
        self.evaluate_solvers(names)

    def copy_tests_to(self, d):
        """Every solution is judged by the same, current tests."""
        for old in d.glob(self.cfg["breaker_glob"]):
            if not (self.work / old.relative_to(d)).exists():
                old.unlink()                             # a test judged wrong and removed
        for name in self.protected():
            (d / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(self.work / name, d / name)

    def rank(self, d):
        """Ranking key of a solution: fewest failing rules first (one bug can fail thousands of checks in long
        random sequences), then fewest failing checks, then highest pass ratio, then fastest runtime (seconds).
        A multi-check suite that timed out or crashed without completing (bare test key in known_totals) counts
        for all of its known checks so it never outranks a solution that ran the suite to completion."""
        t0 = time.time()
        p, t_, fails = self.score(d)
        elapsed = time.time() - t0
        fail_keys = {k for k, _ in fails}
        truncated = {k for k in fail_keys if ":" not in k and k in self.known_totals}
        rules = (sum(max(1, self.known_totals[k]) for k in truncated)
                 + sum(1 for k in fail_keys if k not in truncated and k.partition(":")[0] not in truncated))
        return (rules, t_ - p, -(p / max(t_, 1)), int(elapsed)), p, t_

    def evaluate_solvers(self, names):
        self.set_stage("evaluate-solvers", 50, f"ranking {len(names)} solution(s)")
        dirs = {n: self.dir / f"sol_{n}" for n in names}
        if len(names) == 2:
            # a solution that does not build would fail every check and turn the vote against right tests
            broken = [n for n, d in dirs.items() if self.score(d, [("basic", self.cfg["basic_test"])])[2]]
            if len(broken) == 1:
                n = broken[0]
                shutil.rmtree(self.dir / f"dropped_sol_{n}", ignore_errors=True)
                os.replace(dirs.pop(n), self.dir / f"dropped_sol_{n}")
                names = [x for x in names if x != n]
                self.log(f"solver {n} dropped: it fails the basic test and the other solution passes it")
        if self.plan.get("cross"):
            self.install_cross_test()
        for d in dirs.values():
            self.copy_tests_to(d)
        self.check_faults(list(dirs.values()))
        if len(names) == 2:
            self.diff_solutions()
        # clean the test before it decides anything: checks most implementations fail are settled first
        self.vote()
        for d in dirs.values():
            self.copy_tests_to(d)
        chosen = None
        if self.plan.get("cross") and len(names) == 2:
            self.cross_break(dirs)
            chosen = self.choose(dirs)
        results = []
        for name, d in dirs.items():
            key, p, t_ = self.rank(d)
            self.log(f"solver {name}: {p}/{t_} ({key[1]} failing checks in {key[0]} rules)")
            self.external_score(d, f"solver {name}")
            results.append((key, name, d))
        use_model = (self.dir / "private" / self.cfg["model2_file"]).exists() or self.use_reference_model()
        key, best_name, best_dir = next((x for x in results if x[1] == chosen), None) or min(results)
        for f in self.cfg["editable"]:
            shutil.copy(best_dir / f, self.work / f)
        notes = best_dir / ".mihenk" / "solution-notes.md"
        if notes.exists():
            shutil.copy(notes, self.work / ".mihenk" / "solution-notes.md")
        self.stage()
        git(self.work, "commit", "-qm", f"mihenk: solver {best_name} ({key[1]} failing in {key[0]} rules)")
        self.log(f"kept solver {best_name} ({key[1]} failing checks in {key[0]} rules)",
                 ranking={n: list(k) for k, n, _ in results})
        if self.plan.get("pair"):
            if self.minutes_left() > 30:
                self.set_stage("cross-check", 55, "cross-checking the kept solution")
                self.cross_check(best_name, len(names) == 2, use_model)
            return
        if len(names) == 2 and self.minutes_left() > 30:
            self.set_stage("cross-check", 55, "distinguishing solver a vs solver b")
            self.distinguish(best_name)
        if use_model and self.minutes_left() > 30:
            self.set_stage("cross-check", 58, "cross-checking against independent model")
            self.distinguish_model()

    def cross_break(self, dirs):
        """Each model reads the other one's solution and tries to prove a bug with a test. The test joins the pool and
        runs on both solutions, so the same mistake in the attacker's own solution shows too. Two referees judge a
        failing check before it counts."""
        if self.minutes_left() < 40:
            return
        self.set_stage("cross-break", 52, "each model tries to break the other one's solution")
        base_rules = {m: len({k for k, _ in self.score(d)[2]}) for m, d in dirs.items()}
        leader = min(base_rules, key=base_rules.get) if len(base_rules) == 2 and len(set(base_rules.values())) == 2 else None
        suffix, parent = Path(self.cfg["tester_file"]).suffix, Path(self.cross_file).parent
        jobs, files = [], {}
        for n, seat in (("a", 1), ("b", 0)):             # solver a is the first model's, so the second attacks it
            f = str(parent / f"breaker_x{n}{suffix}")
            box = files[n] = (f, self.impl_dir(f"attack {n}", dirs[n]))
            jobs.append((self.call, {
                "role": "breaker", "workdir": box[1], "title": f"breaker on solution {n}",
                "limit": float(self.cfg.get("cross_break_minutes", 20)), **self.seat("breaker", seat),
                "message": f"Find a violation the current tests miss. Name your test file `{f}`.\n"
                           f"Use the harness `{self.cfg['harness_file']}` and the coverage map `.mihenk/coverage.md`.\n"
                           f"It is built and run with: {self.test_cmd(f)}"}))
        self.parallel(jobs)
        failed = {}
        for n, (f, box) in files.items():
            if not (box / f).exists():
                self.log(f"solution {n}: the other model wrote no test against it")
                continue
            self.cache_copy([f], box, self.work)
            stem, cmd = Path(f).stem, self.test_cmd(f)
            for d in dirs.values():
                self.copy_tests_to(d)
            fails = {m: self.score(d, [(stem, cmd)])[2] for m, d in dirs.items()}
            if all(any("error" in t.lower() and ":" not in k for k, t in fs) for fs in fails.values()):
                (self.work / f).unlink()
                self.log(f"test {f} does not build; removed")
                continue
            git(self.work, "add", "-f", "--", f)
            git(self.work, "commit", "-qm", f"mihenk: test against solution {n}")
            failed[n] = (stem, fails)
        all_checks = {k: t for _, fails in failed.values() for fs in fails.values() for k, t in fs}
        leader_fails = {k for _, fails in failed.values() for k, _ in fails.get(leader, [])} if leader else set(all_checks)
        checks = [(k, t) for k, t in all_checks.items() if k in leader_fails]
        skipped_checks = [(k, t) for k, t in all_checks.items() if k not in leader_fails]
        most = int(self.cfg.get("cross_break_checks", 12))
        if len(checks) > most:
            self.log(f"{len(checks) - most} failing check(s) of the cross attack not judged; they stay in the gate",
                     keys=[k for k, _ in checks[most:]])
        self.validate_all(checks[:most])
        if leader and skipped_checks:
            trailer = next(m for m in base_rules if m != leader)
            leader_added = len({k for _, fails in failed.values() for k, _ in fails.get(leader, [])
                                if k not in self.disputed and k.split(":")[0] not in self.disputed})
            if base_rules[leader] + leader_added >= base_rules[trailer]:
                self.log(f"cross-break: ranking tightened ({base_rules[leader] + leader_added} vs {base_rules[trailer]}); "
                         f"judging {len(skipped_checks)} trailing check(s)")
                self.validate_all(skipped_checks[:most])
            else:
                self.log(f"cross-break: skipped judging {len(skipped_checks)} check(s) that fail only on the trailing solution")
        for n, (stem, fails) in failed.items():
            left = {m: [k for k, _ in fs if k not in self.disputed and stem not in self.disputed] for m, fs in fails.items()}
            self.log(f"solution {n}: the test of the other model fails on " + ", ".join(
                f"{m}: {len(ks)} rule(s)" for m, ks in left.items()), fails=left)
        for d in dirs.values():
            self.copy_tests_to(d)

    def choose(self, dirs):
        """The better of two solutions. The tests decide; when both fail equally many rules, a jury of both models
        reads both solutions without knowing the authors. If the jurors do not name the same one, each author
        improves its own solution from the findings and the choice starts again, "improve_rounds" times at most."""
        rounds = int(self.cfg.get("improve_rounds", 2))
        t0, cap = time.time(), float(self.cfg.get("choose_max_minutes", 120))
        for n in range(rounds + 1):
            self.set_stage("choose", 53, f"choosing between the two solutions (round {n + 1})")
            ranks = {x: self.rank(d)[0] for x, d in dirs.items()}
            best = min(ranks, key=lambda x: (ranks[x], x))
            if ranks["a"][0] != ranks["b"][0]:
                self.log(f"solution {best} chosen by the tests ({ranks['a'][0]} and {ranks['b'][0]} failing rules)")
                return best
            if self.minutes_left() < 20:     # a jury took 3.4 minutes with both model swaps (run 20261216)
                self.log(f"equal in the tests; no jury, only {self.minutes_left():.0f} minutes left: solution {best} kept")
                return best
            if n and (time.time() - t0) / 60 >= cap:
                self.log(f"equal in the tests; no new jury, {(time.time() - t0) / 60:.0f} minutes used for the choice: "
                         f"solution {best} kept")
                return best
            votes, findings = self.jury(dirs, n)
            if votes[0] == votes[1] and votes[0] in dirs:
                self.log(f"solution {votes[0]} chosen by both models")
                return votes[0]
            if n == rounds:
                break
            if self.minutes_left() < 40 or (time.time() - t0) / 60 >= cap:
                self.log(f"no improvement round: {(time.time() - t0) / 60:.0f} minutes used for the choice, "
                         f"{self.minutes_left():.0f} left")
                break
            texts = self.solution_texts(dirs)
            if not self.improve(dirs, findings, t0 + cap * 60):
                self.log(f"neither juror reports a defect; solution {best} kept")
                return best
            if self.solution_texts(dirs) == texts:
                self.log(f"the improvements changed nothing, so the jury is not asked again; solution {best} kept")
                return best
        self.log(f"the two models do not agree on a solution; {best} chosen by its test result")
        return best

    def solution_texts(self, dirs):
        return {x: [(d / f).read_bytes() for f in self.cfg["editable"]] for x, d in dirs.items()}

    def jury(self, dirs, n):
        """Both models read both solutions, named X and Y in an order of chance. Returns the votes (a, b or None) and
        the findings per solution."""
        jobs, boxes = [], []
        for j in (0, 1):
            names = dict(zip("XY", random.sample(sorted(dirs), 2)))
            box = self.blind_copy(f"juror_{j + 1}")
            for label, x in names.items():
                shutil.copytree(dirs[x], box / label, ignore=self.ws_ignore(".mihenk"))
            boxes.append((box, names))
            tests = "\n".join(f"- {c}" for _, c in self.collect_tests(self.work))
            jobs.append((self.ask_verdict, {
                "words": ("X", "Y", "TIE"), "role": "juror", "workdir": box, "title": f"juror {j + 1} round {n + 1}",
                "message": f"Two solutions of the task: X/ and Y/ (full project copies; the files that differ: "
                           f"{', '.join(self.cfg['editable'])}). Both fail equally many rules of the tests.\n"
                           f"Test commands, to be run inside X/ or Y/:\n{tests}", **self.seat("juror", j)}))
        outs = self.parallel(jobs)
        votes, findings = [], {x: [] for x in dirs}
        for out, (box, names) in zip(outs, boxes):
            v = last_word(out, ("X", "Y", "TIE"))
            votes.append(names.get(v))
            f = box / "findings.md"
            for label, text in re.findall(r"^[^\w\n]*([XY]):[ \t]*(\S.*)$", f.read_text(errors="replace") if f.exists()
                                          else "", re.M):
                if not re.match(r"(none|no (\w+ )?(finding|defect|bug|issue|problem|violation)s?|nothing|n/a)\b", text, re.I):
                    findings[names[label]].append(text.strip())
            shutil.rmtree(box, ignore_errors=True)
        self.note_pair("juror", f"choice {n + 1}", [v or "TIE" for v in votes])
        self.log(f"jury: {votes[0] or 'tie'} / {votes[1] or 'tie'}; findings " + ", ".join(
            f"{x}: {len(t)}" for x, t in findings.items()), findings=findings)
        self.vote_log.append(f"choice round {n + 1}: the jurors name {votes[0] or 'neither'} / {votes[1] or 'neither'}")
        return votes, findings

    def improve(self, dirs, findings, until=None):
        """Each author improves its own solution, until the time `until` at most. Returns False if there was nothing
        to work on."""
        jobs = []
        for x, d in dirs.items():
            fails = self.score(d)[2]
            if findings[x] or fails:
                jobs.append((self.improve_solver, {"name": x, "d": d, "fails": fails, "findings": findings[x],
                                                   "until": until}))
        if not jobs:
            return False
        self.parallel(jobs)
        return True

    def improve_solver(self, name, d, fails, findings, slot=0, until=None):
        """One improvement of a solution by its author; undone if any test result gets worse."""
        old = {f: (d / f).read_bytes() for f in self.cfg["editable"]}
        p0, t0, _ = self.score(d)
        rules, failing = {k for k, _ in fails}, t0 - p0
        tests = "\n".join(f"- {c}" for _, c in self.collect_tests(self.work))
        claims = "\n".join(f"- {t}" for t in findings) or "- none"
        shown = "\n\n".join(t[-1500:] for _, t in fails[:6]) or "none"
        self.call("solver", d,
                  f"Improve your solution in {', '.join(self.cfg['editable'])}.\nReviewers who read it claim:\n{claims}\n"
                  f"These are claims, not facts: check each one against the specification, reproduce it with a small "
                  f"program, and change the code only where the claim is true.\nFailing tests:\n{shown}\n\n"
                  f"Do not change any test file. Every test command must still give at least its present result:\n{tests}",
                  f"solver {name} improvement", level=ROLE_START["solver"], slot=slot,
                  limit=None if until is None else max(MIN_IMPROVE_MIN, (until - time.time()) / 60),
                  **self.seat("solver", "ab".find(name)))
        self.copy_tests_to(d)
        p1, t1, new_fails = self.score(d)
        new = {k for k, _ in new_fails}
        if new - rules or (t1 - p1) > failing:
            for f, data in old.items():
                (d / f).write_bytes(data)
            self.log(f"solver {name}: the improvement made a test worse; undone")
        else:
            changed = any((d / f).read_bytes() != data for f, data in old.items())
            self.log(f"solver {name}: {'improved' if changed else 'unchanged'}, failing rules {len(rules)} -> {len(new)}")

    def model_cmd(self, model=None, file=None):
        """The test command with the editable source replaced by a model (the tester's, by default).
        Set "model_template" in mihenk.json ({file}, {bin}, {model}) when the test command does not name the
        source file, for example when it calls make."""
        model = model or self.cfg["model_file"]
        f = file or self.cfg["tester_file"]
        if self.cfg.get("model_template"):
            return self.cfg["model_template"].format(file=f, bin=Path(f).stem, model=model)
        cmd, src = self.test_cmd(f), self.cfg["editable"][0]
        if not re.search(r"(?<![\w./-])" + re.escape(src) + r"(?![\w.-])", cmd):
            raise SystemExit(f"mihenk: the test command does not name {src}, so it cannot be run against a model. "
                             f"Set \"model_template\" in mihenk.json.")
        return re.sub(r"(?<![\w./-])" + re.escape(src) + r"(?![\w.-])", model, cmd, count=1)

    def builds_and_runs(self, test_file):
        """True if a test builds and runs to its end: it prints a PASSED line (failures are allowed)."""
        try:
            p = run_cmd(self.test_cmd(test_file), cwd=self.work, timeout=self.cfg["test_timeout"])
            out = p.stdout + p.stderr
        except subprocess.TimeoutExpired:
            return False, f"timeout after {self.cfg['test_timeout']} s"
        return bool(PASSED.search(out)), out

    def model_check(self):
        """Build and run the tester's test against the tester's own model. Passes only with a PASSED line,
        no FAILED line and exit code 0."""
        if not (self.work / self.cfg["model_file"]).exists():
            return False, "the model file is missing"
        box = self.dir / "model_check"
        shutil.rmtree(box, ignore_errors=True)
        shutil.copytree(self.work, box, ignore=self.ws_ignore())
        try:
            try:
                p = run_cmd(self.model_cmd(), cwd=box, timeout=self.cfg["test_timeout"])
                out, code = p.stdout + p.stderr, p.returncode
            except subprocess.TimeoutExpired:
                out, code = f"timeout after {self.cfg['test_timeout']} s", 124
        finally:
            shutil.rmtree(box, ignore_errors=True)
        fails = len(FAILED.findall(out))
        pm = PASSED.findall(out)
        if pm:
            self.known_totals["tester"] = int(pm[-1][1])
        ok = code == 0 and bool(pm) and fails == 0
        self.log(f"tester test on its own model: exit {code}, {fails} failures, "
                 f"{pm[-1] if pm else 'no PASSED line'}{'' if ok else ' -> NOT PROVEN'}")
        return ok, out

    # ---------- independent model ----------
    def prepare_modeler(self):
        d = self.dir / "modeler"
        if d.exists():
            shutil.rmtree(d)
        shutil.copytree(self.work, d, ignore=self.ws_ignore())   # made before the tester writes: the modeler never sees its files
        return d

    def run_modeler(self, slot=0):
        """An independent reference model of the specification, cached like the tester's output."""
        d = self.dir / "modeler"
        m2 = self.cfg["model2_file"]
        ed = self.cfg["editable"][0]
        msg = (f"Write your model into `{m2}`. It must implement every public function and type from the interface "
               f"(matching `{ed}`), not only what the basic test calls. To check that it builds, copy it over "
               f"`{ed}` in this directory (or test in a copy) and run: {self.cfg['basic_test']}"
               + self.ambiguity_note("modeler"))
        cache = self.cache_root / f"modeler-{self.role_key('mihenk-modeler.md', msg)}"
        if self.use_cache and (cache / m2).exists():
            (d / m2).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(cache / m2, d / m2)
            self.log(f"modeler reused from cache {cache.name}")
        else:
            self.call("modeler", d, msg, "modeler", level=ROLE_START["modeler"], slot=slot)
            ok, err = self.model2_check(d)
            if not ok and self.minutes_left() > 10:
                self.log("modeler output failed basic check; running recovery pass")
                self.call("modeler", d,
                          f"Your model `{m2}` is missing, does not build, or failed the basic test. Finish it and "
                          f"ensure `{self.cfg['basic_test']}` passes when `{m2}` replaces `{ed}`:\n{err[-4000:]}",
                          "modeler recovery", level=min(ROLE_START["modeler"] + 1, ROLE_MAX["modeler"]), slot=slot)
                ok, _ = self.model2_check(d)
            if ok:
                cache.mkdir(parents=True, exist_ok=True)
                self.cache_copy([m2], d, cache)
        if (d / m2).exists():
            (self.dir / "private" / m2).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(d / m2, self.dir / "private" / m2)

    def run_second_tester(self, slot=0, seat=1):
        """The second model's own test and model of the specification, written without seeing the first model's files
        or any solution. The test counts only if it passes on its own model; a model that only passes the basic test
        still votes. The files wait in private/ until every independent job is done."""
        d, (m2, f, h) = self.dir / "modeler", (self.cfg["model2_file"], self.cross_file, self.harness2_file)
        cmd = self.model_cmd(m2, f)
        msg = (f"Write the test into `{f}`, the harness into `{h}` (the test includes it) and the reference model into "
               f"`{m2}`. Write the coverage map to `.mihenk/coverage.md`.\n"
               f"The test is built and run against the solution with: {self.test_cmd(f)}\n"
               f"Prove it against your model with: {cmd}" + self.ambiguity_note("tester"))
        key = self.key_base("mihenk-tester.md", msg, seat)
        self.hash_files(key, self.project)
        cache = self.cache_root / f"tester2-{key.hexdigest()[:16]}"
        files = [m2, f, h]
        if self.use_cache and (cache / f).exists():
            self.cache_copy(files, cache, d)
            self.log(f"second tester reused from cache {cache.name}")
        else:
            lvl, kw = ROLE_START["tester"], self.seat("tester", seat)
            self.call("tester", d, msg, "tester 2", level=lvl, slot=slot, **kw)
            ok, out = self.cross_proof(d)
            for n in (1, 2):
                if ok or self.minutes_left() < 10:
                    break
                self.log(f"the second test does not pass on its own model; back to its tester ({n}/2)")
                self.call("tester", d, f"Your test does not build or does not pass on your own model. Fix the test, the "
                          f"harness or the model until it does; finish any part you left unfinished.\nCommand: {cmd}\n"
                          f"Output (last lines):\n{out[-8000:]}", f"tester 2 fix {n}", level=lvl, slot=slot, **kw)
                ok, out = self.cross_proof(d)
            if ok:
                cache.mkdir(parents=True, exist_ok=True)
                self.cache_copy(files, d, cache)
            else:
                self.log("WARNING: the second test is not proven on its own model; the run goes on without it")
                (d / f).unlink(missing_ok=True)
                if not self.model2_builds(d):
                    (d / m2).unlink(missing_ok=True)
        self.cache_copy(files, d, self.dir / "private")

    def cross_proof(self, d):
        """Does the second test pass on the second model? Checked in a copy."""
        if not ((d / self.cross_file).exists() and (d / self.cfg["model2_file"]).exists()):
            return False, "the test file or the model file is missing"
        box = self.dir / "cross_check"
        shutil.rmtree(box, ignore_errors=True)
        shutil.copytree(d, box, ignore=self.ws_ignore())
        try:
            p = run_cmd(self.model_cmd(self.cfg["model2_file"], self.cross_file), cwd=box,
                        timeout=self.cfg["test_timeout"])
            out, code = p.stdout + p.stderr, p.returncode
        except subprocess.TimeoutExpired:
            out, code = f"timeout after {self.cfg['test_timeout']} s", 124
        finally:
            shutil.rmtree(box, ignore_errors=True)
        pm = PASSED.findall(out)
        ok = code == 0 and bool(pm) and int(pm[-1][1]) > 0 and not FAILED.search(out)
        if ok:
            self.known_totals[self.cross_test] = int(pm[-1][1])
        self.log(f"second test on its own model: exit {code}, {pm[-1] if pm else 'no PASSED line'}"
                 f"{'' if ok else ' -> NOT PROVEN'}")
        return ok, out

    def install_cross_test(self):
        """The second test joins the first one; from now on every test runs on every solution."""
        src = self.dir / "private"
        if not (src / self.cross_file).exists():
            return
        files = [f for f in (self.cross_file, self.harness2_file) if (src / f).exists()]
        self.cache_copy(files, src, self.work)
        git(self.work, "add", "-f", "--", *files)
        git(self.work, "commit", "-qm", "mihenk: second test")

    def model2_check(self, d):
        m2, ed = d / self.cfg["model2_file"], self.cfg["editable"][0]
        if not m2.exists():
            return False, f"{self.cfg['model2_file']} is missing"
        box = self.dir / "model2_check"
        shutil.rmtree(box, ignore_errors=True)
        shutil.copytree(d, box, ignore=self.ws_ignore())
        shutil.copy(m2, box / ed)
        try:
            r = run_cmd(self.cfg["basic_test"], cwd=box, timeout=self.cfg["test_timeout"])
            return r.returncode == 0, r.stdout + r.stderr
        except subprocess.TimeoutExpired:
            return False, f"timeout after {self.cfg['test_timeout']} s"
        finally:
            shutil.rmtree(box, ignore_errors=True)

    def model2_builds(self, d):
        return self.model2_check(d)[0]

    def role_key(self, role_file, message):
        """Cache key of a role that reads only the specification: role file, job, model, project files."""
        h = self.key_base(role_file, message)
        self.hash_files(h, self.project)
        return h.hexdigest()[:16]

    def impl_dir(self, label, src):
        """A full project copy that holds one implementation in place of the editable source, with the
        current tests."""
        d = self.dir / "vote" / re.sub(r"\W+", "_", label)
        shutil.rmtree(d, ignore_errors=True)
        shutil.copytree(self.work, d, ignore=self.ws_ignore())
        if src.is_dir():
            for f in self.cfg["editable"]:
                (d / f).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(src / f, d / f)
        else:
            (d / self.cfg["editable"][0]).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(src, d / self.cfg["editable"][0])
        return d

    def vote(self, limit=6):
        """The independent implementations (the modeler's model and the solutions) check the tester's test.
        A check that most of them fail while the tester's model passes it may be the tester's misreading;
        a check only one of them fails is that implementation's bug. Suspicious checks are settled one
        concrete scenario at a time."""
        tf = self.cfg["tester_file"]
        model = self.dir / "private" / self.cfg["model_file"]
        if not ((self.work / tf).exists() and model.exists()):
            self.log("vote skipped: no test or no tester's model")
            return
        impls = []
        m2 = self.dir / "private" / self.cfg["model2_file"]
        if m2.exists():
            impls.append(("model2", m2))
        for n in ("a", "b"):
            d = self.dir / f"sol_{n}"
            if d.exists() and all((d / f).exists() for f in self.cfg["editable"]):
                impls.append((f"solver {n}", d))
        if not impls:
            return
        test = [("tester", self.test_cmd(tf))]
        if (self.work / self.cross_file).exists():
            # the second test is checked the same way: there the first model's reference model votes
            test.append((self.cross_test, self.test_cmd(self.cross_file)))
            impls.append(("model1", model))
        failing = {}
        impl_dirs = []
        for label, src in impls:
            d = self.impl_dir(label, src)
            impl_dirs.append(d)
            own_test = {"model1": "tester", "model2": self.cross_test}.get(label)   # a model does not vote on its own test
            for k, t in self.score(d, [x for x in test if x[0] != own_test])[2]:
                failing.setdefault(k, []).append((label, d, t))
        voters = len(impls) - (1 if len(test) > 1 else 0)
        need = 1 if voters == 1 else 2
        suspicious = [k for k, v in failing.items() if ":" in k and len(v) >= need]
        self.log(f"vote of {voters} implementations: {len(suspicious)} suspicious rule(s)",
                 failing={k: [x[0] for x in v] for k, v in failing.items()})
        own = self.impl_dir("tester model", model)
        if self.plan.get("pair"):
            own2 = self.impl_dir("second model", m2) if len(test) > 1 else own
            self.vote_batch(suspicious, failing, {"tester": own, self.cross_test: own2}, impl_dirs,
                            limit * len(test))
            return
        settled = 0
        t_vote = time.time()
        cap = float(self.cfg.get("vote_max_minutes", 120))
        for key in suspicious[:limit]:
            if (time.time() - t_vote) / 60 >= cap:
                self.log(f"vote: vote_max_minutes ({cap:g}) used")
                break
            if self.minutes_left() < 30:
                break
            settled += 1
            label, d, text = failing[key][0]
            self.validated.add(key)
            result, report = self.settle(key, text, own, d)
            if self.apply_vote(key, text, label, result, report, impl_dirs):
                own = self.impl_dir("tester model", model)   # the fix may have changed the model
        if settled < len(suspicious):
            self.log(f"vote: {len(suspicious) - settled} suspicious rule(s) not settled; they stay in the gate",
                     keys=suspicious[settled:])

    def apply_vote(self, key, text, label, result, report, impl_dirs):
        """Act on one settled check. Returns True if the tester changed the test."""
        self.log(f"{key}: settled against {label}: test {result}")
        if result == "right":
            self.vote_log.append(f"{key}: kept (test right vs {label})")
            return False
        if result == "wrong" and key.startswith("tester:") \
                and self.tester_fix(key, text, self.cfg["tester_file"], report):
            for other_d in impl_dirs:
                self.copy_tests_to(other_d)              # keep all vote copies on the current test/harness
            self.vote_log.append(f"{key}: fixed by tester (was wrong vs {label})")
            return True
        self.disputed.add(key)
        self.vote_log.append(f"{key}: excluded ({result} vs {label})")
        self.log(f"{key}: excluded from the gate ({result})")
        return False

    def vote_batch(self, suspicious, failing, own, impl_dirs, limit):
        """The vote with judges on two models: first every probe, then every arbiter, then the fixes. Asked rule by
        rule, each question would swap the model twice."""
        tests = {"tester": self.test_cmd(self.cfg["tester_file"]), self.cross_test: self.test_cmd(self.cross_file)}
        keys = suspicious[:limit] if self.minutes_left() >= 30 else []
        end = time.time() + 60 * float(self.cfg.get("vote_max_minutes", 120))
        found = self.parallel([(self.settle_probe, {"key": k, "text": failing[k][0][2],
                                                    "model_dir": own[k.split(":")[0]],
                                                    "other_dir": failing[k][0][1], "box": f"settle_{n}", "end": end})
                               for n, k in enumerate(keys)])
        left = [k for k, f in zip(keys, found) if f == "skipped"] + suspicious[len(keys):]
        asked = [(k, f) for k, f in zip(keys, found) if f != "skipped"]
        verdicts = iter(self.arbitrate_all([f for _, f in asked if f]))
        fixed = False
        for key, f in asked:
            label, d, text = failing[key][0]
            self.validated.add(key)
            result, report = self.settle_verdict(f, next(verdicts), key) if f else ("undecided", "")
            if fixed and result == "wrong" and key not in dict(
                    self.score(d, [(key.split(":")[0], tests[key.split(":")[0]])])[2]):
                self.log(f"{key}: gone after an earlier fix of the test")
                self.vote_log.append(f"{key}: gone after an earlier fix of the test")
                continue
            fixed = self.apply_vote(key, text, label, result, report, impl_dirs) or fixed
        if left:
            self.log(f"vote: {len(left)} suspicious rule(s) not settled; they stay in the gate", keys=left)

    def hide_model(self):
        """The model leaves the project, so that no solver can copy it."""
        m = self.work / self.cfg["model_file"]
        dst = self.dir / "private" / self.cfg["model_file"]
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(m), str(dst))

    def ask_verdict(self, words, role, workdir, message, title, **kw):
        """Call a judging role and make sure it decides: an answer without one of the words is asked for once more.
        Without this a judge that only forgot its last line counts as a disagreement, and a right check is dropped."""
        out = self.call(role, workdir, message, title, **kw)
        if last_word(out, words) or self.minutes_left() < 5:
            return out
        self.log(f"{title}: no verdict in the answer; asked once more")
        again = self.call(role, workdir, f"{message}\n\nAn earlier answer to this job ended without a verdict. The last "
                          f"line of your answer must be exactly one of these words, alone: {', '.join(words)}.",
                          f"{title} again", **kw)
        return again if last_word(again, words) else out

    def judge(self, key, text, file, note=""):
        """Two independent referees. 'right' or 'wrong' when they agree, 'split' when they do not:
        one referee judged the same check right in one run and wrong in another."""
        if not note and key in self.prejudged:
            return self.prejudged.pop(key)
        return self.judge_all([(key, text, file, note)])[0]

    def judge_all(self, checks):
        """judge for several (key, text, file, note): all referees of one model first, then those of the other. Asked
        one by one, every check would swap the model."""
        # each referee works in its own copy: both write scratch programs, and the copy holds no solution source
        boxes = [[self.blind_copy(f"referee_{q}_{n}") for n in (1, 2)] for q in range(len(checks))]
        try:
            outs = self.parallel([(self.ask_verdict, {
                "words": ("TEST_WRONG", "TEST_RIGHT"), "role": "referee", "workdir": box,
                "message": f"Test file: {file}\nFailing check:\n{text}" + (f"\n\n{note}" if note else ""),
                "title": f"referee {key} ({n})", **self.seat("referee", n - 1)})
                for (key, text, file, note), pair in zip(checks, boxes) for n, box in zip((1, 2), pair)])
        finally:
            for pair in boxes:
                for box in pair:
                    shutil.rmtree(box, ignore_errors=True)
        return [self.read_referees(c[0], outs[2 * q:2 * q + 2]) for q, c in enumerate(checks)]

    def read_referees(self, key, outs):
        verdicts = [last_word(out, ("TEST_WRONG", "TEST_RIGHT")) or "NONE" for out in outs]
        result = ("wrong" if verdicts == ["TEST_WRONG"] * 2 else
                  "right" if verdicts == ["TEST_RIGHT"] * 2 else "split")
        self.log(f"referees on {key}: {verdicts[0]} / {verdicts[1]} -> {result}")
        self.note_pair("referee", key, verdicts)
        report = next((o for o, v in zip(outs, verdicts) if v == "TEST_WRONG"), outs[0] or "")
        return result, report

    def blind_copy(self, name):
        """A copy of the workspace without the solution source, for roles that judge the specification only."""
        d = self.dir / name
        shutil.rmtree(d, ignore_errors=True)
        shutil.copytree(self.work, d, ignore=self.ws_ignore())
        for f in self.cfg["editable"]:
            (d / f).unlink(missing_ok=True)
        return d

    def tester_fix(self, key, text, file, report, job=None):
        """The tester fixes one check, and its model if the model shares the mistake. The fixed test must
        pass on the fixed model, otherwise both are undone. job: another task than a wrong check."""
        m = self.cfg["model_file"]
        hidden = self.dir / "private" / m
        backup = hidden.read_bytes() if hidden.exists() else None
        if backup is not None:
            shutil.copy(hidden, self.work / m)
        self.call("tester", self.work,
                  (f"{job}\n{text}\n\nEvidence:\n{report[:8000]}\n\nKeep every check and the names and parameters "
                   f"of the harness functions: other tests use them." if job else
                   f"This check of your test was found wrong against the specification:\n{text}\n\n"
                   f"Evidence:\n{report[:8000]}\n\nFix only this check in `{file}` so that it enforces exactly "
                   f"what the specification requires. Keep everything else.")
                  + (f" If your model `{m}` makes the same mistake, fix it too; the test must pass on it."
                     if backup is not None else ""), f"tester fix {key}")
        bad = self.revert_tracked(keep=[file, self.cfg["harness_file"], m])
        if bad:
            self.log(f"tester changed files outside its own: {bad[:5]}; reverted")
        ok = True
        if backup is not None:
            ok = self.model_check()[0]
            self.hide_model()
        if not ok:
            git(self.work, "checkout", "-q", "HEAD", "--", *[x for x in (file, self.cfg["harness_file"])
                                                            if (self.work / x).exists()])
            hidden.write_bytes(backup)
            self.log(f"the tester's fix of {key} does not pass on its own model; fix undone")
            return False
        self.stage()
        git(self.work, "commit", "-qm", f"mihenk: tester fix {key}")
        return True

    def dead_faults(self, dirs):
        """Fault helpers of the tester's test that arm faults but never cause one, on every given solution.
        None if the test prints no FAULTS line."""
        seen = {}
        for d in dirs:
            try:
                r = run_cmd(self.test_cmd(self.cfg["tester_file"]), cwd=d, timeout=self.cfg["test_timeout"])
            except subprocess.TimeoutExpired:
                continue
            for name, armed, fired in FAULTS.findall(r.stdout + r.stderr):
                a, f = seen.get(name, (0, 0))
                seen[name] = (a + int(armed), f + int(fired))
        if not seen:
            return None
        return sorted(n for n, (a, f) in seen.items() if a > 0 and f == 0)

    def check_faults(self, dirs):
        """Before the test judges anything: do its injected faults really happen in the solutions?"""
        if not (self.work / self.cfg["tester_file"]).exists():
            return
        for attempt in range(3):
            dead = self.dead_faults(dirs)
            if dead is None:
                self.log("fault check: the test prints no FAULTS line")
                return
            if not dead:
                self.log("fault check: every fault helper of the test causes faults")
                return
            self.log(f"fault check: armed but never fired: {', '.join(dead)}")
            if attempt == 2 or not self.tester_fix(
                    "faults", "Helpers: " + ", ".join(dead), self.cfg["tester_file"],
                    "Run against real solutions, these helpers print armed > 0 and fired = 0 in their FAULTS line.",
                    job="Your test arms faults that never happen, so the recovery rules are not tested. Usual causes: the "
                        "fault is disarmed before the operation runs, or armed for a step the operation never reaches. "
                        f"Fix the helpers in `{self.cfg['harness_file']}` or `{self.cfg['tester_file']}`:"):
                self.log("WARNING: these faults are still not tested")
                return
            for d in dirs:
                self.copy_tests_to(d)

    def harness_defect(self, round_no, report):
        """A breaker reported a defect in the shared harness: the tester repairs it, so every test profits and not
        only the breaker's own copy. Returns the keys of the bugs the repaired harness shows."""
        m = HARNESS_DEFECT.search(report)
        if not m or not (self.work / self.cfg["harness_file"]).exists() or self.minutes_left() < 30:
            return []
        self.log(f"breaker {round_no} reports a harness defect; the tester repairs it")
        before = {k for k, _ in self.score(self.work)[2]}
        head = git(self.work, "rev-parse", "HEAD").strip()
        if not self.tester_fix(f"harness defect (round {round_no})", f"Harness: `{self.cfg['harness_file']}`",
                               self.cfg["tester_file"], report[m.start():m.start() + 4000],
                               job="Another tester reports a defect in your shared harness. Check the claim against the "
                                   "code; if it is true, repair the harness, otherwise change nothing."):
            return []
        new = [(k, t) for k, t in self.score(self.work)[2] if k not in before]
        if any(":" not in k for k, _ in new):      # a test that does not build or crashes now
            git(self.work, "reset", "-q", "--hard", head)
            self.log("the repaired harness breaks existing tests; repair undone")
            return []
        return self.validate_all(new)

    def recheck(self, key, text, report, patch=""):
        """Someone who read the code shows a defect in the failing check: the referees judge it again with that
        evidence, once per check, even if it was judged right before. Returns True if the check is settled, so
        that no worker has to satisfy it."""
        m = TEST_DEFECT.search(report or "")
        test, _, rule = key.partition(":")
        is_test = test == "tester" or any(p.stem == test for p in self.work.glob(self.cfg["breaker_glob"]))
        if not (m and rule and is_test) or key in self.rechecked or self.minutes_left() < 15:
            return False
        self.rechecked.add(key)
        self.log(f"{key}: a test defect is reported; the referees judge the check again")
        evidence = report[m.start():m.start() + 4000] + (f"\n\nChange proposed to the test:\n{patch[:4000]}" if patch else "")
        return not self.validate(key, text, evidence)

    def repair_test(self, key, text, file, report):
        """The tester repairs a defect two referees confirmed. A repair that makes the test weaker is undone: it must
        pass on the tester's model, keep its number of checks and keep the fault helpers working."""
        head = git(self.work, "rev-parse", "HEAD").strip()
        hidden = self.dir / "private" / self.cfg["model_file"]
        backup = hidden.read_bytes() if hidden.exists() else None
        totals = dict(self.known_totals)
        checks = None
        if backup is not None:
            shutil.copy(hidden, self.work / self.cfg["model_file"])
            checks = self.known_totals.get("tester") if self.model_check()[0] else None
            self.hide_model()
        dead = self.dead_faults([self.work])
        if not self.tester_fix(key, text, file, report,
                               job="Two referees confirmed that this check fails because of a defect in the test itself "
                                   "(its setup, its model or its expected value), not in the solution. Repair that "
                                   "defect, and the same mistake wherever else it occurs in the test. Remove or weaken "
                                   "no check:"):
            return False
        now_dead = self.dead_faults([self.work])
        why = None
        if checks and self.known_totals.get("tester", 0) < MIN_CHECKS_KEPT * checks:
            why = f"it runs {self.known_totals.get('tester', 0)} checks instead of {checks}"
        elif dead is not None and (now_dead is None or set(now_dead) - set(dead)):
            why = "its fault helpers no longer cause faults"
        if why:
            git(self.work, "reset", "-q", "--hard", head)
            if backup is not None:
                hidden.write_bytes(backup)
            self.known_totals = totals
            self.log(f"the repair of {key} makes the test weaker ({why}); undone")
            return False
        return True

    def validate_all(self, fails):
        """validate for several failing checks. Returns the keys of the right ones. With two judge models the referees
        are asked about all of them at once; validate then acts on the verdicts one by one."""
        fails = list(dict(fails).items())
        if self.plan.get("pair") and len(fails) > 1:
            files = {"tester": self.cfg["tester_file"],
                     **{p.stem: str(p.relative_to(self.work)) for p in self.work.glob(self.cfg["breaker_glob"])}}
            ask = [(k, t, files.get(k.split(":")[0], k.split(":")[0]), "") for k, t in fails
                   if k not in self.validated and k.split(":")[0] not in self.disputed]
            self.prejudged = dict(zip([c[0] for c in ask], self.judge_all(ask))) if ask else {}
        try:
            return [k for k, t in fails if self.validate(k, t)]
        finally:
            self.prejudged = {}

    def validate(self, key, text, evidence=""):
        """Is a failing check right? Two referees must agree. A wrong tester check goes back to the tester;
        a wrong breaker test is removed; a split verdict excludes the check from the gate. evidence: a reported
        defect of the test, judged even if the check was judged before; then a split verdict keeps the check."""
        test = key.split(":")[0]
        if not evidence and key in self.validated or test in self.disputed:
            return key not in self.disputed and test not in self.disputed
        self.validated.add(key)
        file = self.cfg["tester_file"] if test == "tester" else next(
            (str(p.relative_to(self.work)) for p in self.work.glob(self.cfg["breaker_glob"]) if p.stem == test), test)
        note = ("A developer who read the code claims that the test itself is defective. This is a claim, not a fact, and "
                "the developer gains if the check goes away. Follow the setup from its start: does every call that "
                "changes the code under test also change the test's own model, and can one correct implementation "
                "pass this check together with the checks before and after it? If the setup is defective, the test is "
                f"wrong even if its expected value looks plausible.\nClaim:\n{evidence}" if evidence else "")
        result, report = self.judge(key, text, file, note) if note else self.judge(key, text, file)
        if result == "right":
            return True
        if result == "split" and evidence:
            self.log(f"{key}: the referees disagree about the reported defect; the check stays")
            return True
        multi_rule = (":" in key and (
            test in ("tester", self.cross_test)
            or any(k.startswith(test + ":") and k != key and k not in self.disputed for k in self.validated)
            or any(k.startswith(test + ":") and k != key and v[0] == "right" for k, v in self.prejudged.items())))
        if result == "split":
            self.disputed.add(key if multi_rule else test)
            self.log(f"{key}: the referees disagree; excluded from the gate")
            return False
        if test == "tester" and evidence:
            if not self.repair_test(key, text, file, f"{report}\n\nReported defect:\n{evidence}"):
                self.disputed.add(key)
                self.vote_log.append(f"{key}: excluded (defective test, repair failed)")
                self.log(f"{key}: excluded from the gate (defective test, not repaired)")
                return False
            self.vote_log.append(f"{key}: test repaired after a reported defect")
            self.attempts[key] = 0       # the earlier attempts worked against a defective check
            return key in dict(self.score(self.work)[2])
        if test == "tester":
            if not self.tester_fix(key, text, file, report):
                self.disputed.add(key)
                return False
            sol_dirs = [d for d in (self.dir / "sol_a", self.dir / "sol_b") if d.exists()]
            for d in sol_dirs:
                self.copy_tests_to(d)    # judge with the fixed test
            cur_fail = dict(self.score(self.work)[2]).get(key)
            if not cur_fail:
                return False
            still = [cur_fail] + [dict(self.score(d)[2]).get(key) for d in sol_dirs]
            if all(still):
                # every solution still fails the fixed check: a shared bug or a fix that missed. The referees
                # judge the fixed check once more instead of dropping it unjudged.
                again, _ = self.judge(key, cur_fail, file)
                if again == "right":
                    self.log(f"{key} still fails after the tester fix, and the referees judge the fixed check right")
                    return True
                self.disputed.add(key)
                self.log(f"{key} still fails after the tester fix ({again}); excluded from the gate")
            return False
        elif multi_rule:
            self.disputed.add(key)       # one wrong check of a multi-check test: the rest of it stays
            self.log(f"{key}: wrong check of {test}; excluded from the gate")
        else:
            git(self.work, "rm", "-q", "-f", file)
            git(self.work, "commit", "-qm", f"mihenk: remove wrong breaker test {file}")
            self.disputed.add(test)
            self.log(f"removed wrong breaker test {file}")
        return False

    @staticmethod
    def probe_lines(r):
        return (r.stdout if r.stdout.strip() else r.stderr).splitlines()

    def probe_diff(self, name, dir_a, dir_b, focus="", marker=None, **kw):
        """The distinguisher writes a probe whose output differs between two implementations (full project
        copies). With a marker, only output lines starting with it are compared. Returns (box, probe,
        line index in A's output, line A, line B, outputs) or None."""
        probe = "probe_mihenk" + Path(self.cfg["tester_file"]).suffix
        box = self.dir / name
        shutil.rmtree(box, ignore_errors=True)
        shutil.copytree(self.work, box, ignore=self.ws_ignore())
        for n, d in (("a", dir_a), ("b", dir_b)):
            shutil.copytree(d, box / f"cand_{n}", ignore=self.ws_ignore(".mihenk"))
        build = {n: f"cd cand_{n} && cp ../{probe} . && {self.test_cmd(probe)}" for n in ("a", "b")}
        self.call("distinguisher", box,
                  f"Solutions: cand_a/ and cand_b/ (full project copies; the files that differ: "
                  f"{', '.join(self.cfg['editable'])}). Write your probe as `{probe}` in the current directory.\n"
                  f"Build and run it against A: {build['a']}\nAgainst B: {build['b']}" + (f"\n\n{focus}" if focus else ""),
                  f"distinguisher {name}", **kw)
        if not (box / probe).exists():
            self.log("distinguisher wrote no probe")
            return None
        outs = {}
        for n in ("a", "b"):
            try:
                r = run_cmd(build[n], cwd=box, timeout=self.cfg["test_timeout"])
                outs[n] = self.probe_lines(r)
            except subprocess.TimeoutExpired:
                outs[n] = ["timeout"]
        sel = {n: ([(0, f"{marker} <timeout after {self.cfg['test_timeout']}s>")]
                   if marker and outs[n] == ["timeout"]
                   else [(i, x) for i, x in enumerate(outs[n]) if marker is None or x.startswith(marker)])
               for n in outs}
        if marker and not sel["a"]:
            self.log(f"distinguisher's probe prints no {marker} line")
            return None
        diff = next(((ia, x, y) for (ia, x), (_, y) in zip(sel["a"], sel["b"]) if x != y), None)
        if diff is None and len(sel["a"]) != len(sel["b"]):
            k = min(len(sel["a"]), len(sel["b"]))
            ia = sel["a"][k][0] if k < len(sel["a"]) else len(outs["a"])
            diff = (ia, (sel["a"][k][1] if k < len(sel["a"]) else "<end>"),
                    (sel["b"][k][1] if k < len(sel["b"]) else "<end>"))
        if diff is None:
            self.log("distinguisher: the two implementations behave the same on the probe")
            return None
        return (box, probe) + diff + (outs,)

    def arbitrate(self, box, probe, i, x, y, outs, name="arbiter", slot=0, **kw):
        """One concrete question: which of two output lines does the specification require? The arbiter works
        in a copy without the solution source, removed with its scratch files afterwards."""
        seat = self.blind_copy(name)
        shutil.copy(box / probe, seat / probe)
        try:
            verdict = self.ask_verdict(("A", "B", "NEITHER", "OPEN"), "arbiter", seat,
                                       f"Probe source: {probe}\nFirst differing output line (line {i + 1}):\nA: {x}\n"
                                       f"B: {y}\nOutput of A up to there:\n"
                                       + "\n".join(outs["a"][max(0, i - 40):i + 1]), name, slot=slot, **kw)
        finally:
            shutil.rmtree(seat, ignore_errors=True)
        first = last_word(verdict, ("A", "B", "NEITHER", "OPEN"))
        self.log(f"outputs differ at line {i + 1} (A: {x[:60]} | B: {y[:60]}); {name} says {first or 'NONE'}")
        return first, verdict

    def arbitrate_pair(self, box, probe, i, x, y, outs):
        return self.arbitrate_all([(box, probe, i, x, y, outs)], names=lambda q, n: f"arbiter_{n}")[0]

    def arbitrate_all(self, questions, names=lambda q, n: f"arbiter_{q}_{n}"):
        """Two arbiters for each question (what probe_diff returns), all at the same time. Returns one pair per
        question. With a model for each member of a pair, the model changes once for all questions."""
        outs = self.parallel([(self.arbitrate, {"box": box, "probe": probe, "i": i, "x": x, "y": y, "outs": o,
                                                "name": names(q, n + 1), **self.seat("arbiter", n)})
                              for q, (box, probe, i, x, y, o) in enumerate(questions, 1) for n in (0, 1)])
        return [outs[k:k + 2] for k in range(0, len(outs), 2)]

    def distinguish(self, kept):
        """S*-style: ask for a probe whose output differs between the two solutions; two arbiters decide
        which output the specification requires. A wrong kept solution gets the scenario as a bug."""
        found = self.probe_diff("distinguish", self.dir / "sol_a", self.dir / "sol_b")
        if found:
            self.conclude_solutions(kept, found, self.arbitrate_pair(*found))

    def cross_check(self, kept, solutions, model):
        """Both cross-checks of the kept solution with their probes first (in parallel when slots allow) and their
        arbiters together."""
        pjobs, finishers = [], []
        if solutions:
            pjobs.append((self.probe_diff, {"name": "distinguish", "dir_a": self.dir / "sol_a", "dir_b": self.dir / "sol_b"}))
            finishers.append(lambda f, pairs: self.conclude_solutions(kept, f, pairs))
        if model:
            pjobs.append((self.model_probe, {}))
            finishers.append(self.conclude_model)
        founds = self.parallel(pjobs) if len(pjobs) > 1 else [fn(**kw) for fn, kw in pjobs]
        jobs = [(found, conclude) for found, conclude in zip(founds, finishers) if found]
        for (found, conclude), pairs in zip(jobs, self.arbitrate_all([f for f, _ in jobs])):
            conclude(found, pairs)

    def conclude_solutions(self, kept, found, pairs):
        box, probe, i, x, y, outs = found
        verdicts = [v for v, _ in pairs]
        self.note_pair("arbiter", "solver a vs solver b", verdicts)
        if verdicts[0] != verdicts[1] or verdicts[0] not in ("A", "B", "NEITHER"):
            return
        first = verdicts[0]
        verdict = pairs[0][1] or ""
        wrong = {"A": "b", "B": "a", "NEITHER": "both"}.get(first)
        if wrong in (kept, "both"):
            key = f"probe:{i + 1}"
            mine, other = (x, y) if kept == "a" else (y, x)
            expected = f"Expected line {i + 1}: {other!r}.\n" if wrong != "both" else ""
            probe_src = (box / probe).read_text(errors="replace")
            self.extra_meta[key] = {"file": probe, "source": probe_src, "line": i, "bad": mine,
                                    "good": None if wrong == "both" else other}
            self.extra_bugs.append((key, f"A distinguishing scenario shows a bug in the current solution.\n"
                                         f"Probe output line {i + 1}: current solution prints {mine!r}.\n"
                                         f"{expected}"
                                         f"Arbiters (judged against the specification):\n{verdict[:3000]}\n"
                                         f"Probe source ({probe}):\n{probe_src[:8000]}"))

    def distinguish_model(self):
        found = self.model_probe()
        if found:
            self.conclude_model(found, self.arbitrate_pair(*found))

    def model_probe(self, **kw):
        """Cross-check the kept solution against the modeler's independent model on normal, in-capacity
        functional behaviour (no fault injection or overflow), so shared solver/tester misreadings surface."""
        m2 = self.dir / "private" / self.cfg["model2_file"]
        if not m2.exists():
            return None
        mdir = self.impl_dir("model2_probe", m2)
        focus = ("Compare normal functional behaviour within the specification's stated limits (no hardware fault "
                 "injection and no exceeding capacity): active stateful modes/lifecycles interacting with other "
                 "operations, boundary arguments, ordering, and error codes.")
        try:
            return self.probe_diff("distinguish_model", self.work, mdir, focus=focus, **kw)
        finally:
            shutil.rmtree(mdir, ignore_errors=True)

    def conclude_model(self, found, pairs):
        box, probe, i, x, y, outs = found
        verdicts = [v for v, _ in pairs]
        self.note_pair("arbiter", "solution vs independent model", verdicts)
        verdict = next((rep for v, rep in pairs if v in ("B", "NEITHER")), pairs[0][1] or "")
        if verdicts in (["B", "B"], ["NEITHER", "NEITHER"]):
            key = f"probe:model_{i + 1}"
            probe_src = (box / probe).read_text(errors="replace")
            expected = f"Expected line {i + 1}: {y!r}.\n" if verdicts[0] != "NEITHER" else ""
            self.extra_meta[key] = {"file": probe, "source": probe_src, "line": i, "bad": x,
                                    "good": None if verdicts[0] == "NEITHER" else y}
            self.extra_bugs.append((key, f"A functional comparison against the independent model shows a bug in the "
                                         f"current solution.\nProbe output line {i + 1}: current solution prints "
                                         f"{x!r}.\n{expected}"
                                         f"Arbiters (judged against the specification):\n{verdict[:3000]}\n"
                                         f"Probe source ({probe}):\n{probe_src[:8000]}"))

    def settle(self, key, text, model_dir, other_dir):
        """Is a test check right? The tester's model passes it, another implementation fails it. Instead of
        asking a referee to read the whole test, the distinguisher turns the disagreement into one concrete
        scenario and two independent arbiters decide which output the specification requires.
        Returns ('right' | 'wrong' | 'undecided', report)."""
        found = self.settle_probe(key, text, model_dir, other_dir)
        if not found:
            return "undecided", ""
        return self.settle_verdict(found, self.arbitrate_pair(*found), key)

    def settle_probe(self, key, text, model_dir, other_dir, box="settle", end=None, **kw):
        """The scenario for settle, as probe_diff returns it. "skipped" when the vote's time (end) is used up."""
        if end is not None and time.time() >= end:
            return "skipped"
        line = re.search(r"line=(\d+)", text)
        file = self.cross_file if key.startswith(self.cross_test + ":") else self.cfg["tester_file"]
        where = f" at line {line.group(1)} of `{file}`" if line else f" in `{file}`"
        focus = (f"Reduce this test check to a short scenario. It passes on A and fails on B:\n{text[-2000:]}\n"
                 f"The check is{where}. Start from the test's own setup before that check, keep only the steps the "
                 f"check needs, and print the value the check looks at on one line starting with `CHECK:`. "
                 f"That CHECK line must differ between A and B, because the check passes on A and fails on B. "
                 f"Only CHECK lines are compared.")
        return self.probe_diff(box, model_dir, other_dir, focus, marker="CHECK:", **kw)

    def settle_verdict(self, found, pairs, key):
        box, probe, i, x, y, outs = found
        verdicts = [v for v, _ in pairs]
        self.note_pair("arbiter", key, verdicts)
        # A is the tester's model: both arbiters must agree. Missing/timeout output (None) or disagreement -> undecided.
        if verdicts == ["A", "A"]:
            result = "right"
        elif all(v in ("B", "NEITHER", "OPEN") for v in verdicts):
            result = "wrong"
        else:
            result = "undecided"
        verdict = next((rep for v, rep in pairs if v in ("B", "NEITHER", "OPEN")), pairs[0][1] or "")
        report = (f"Scenario ({probe}, output line {i + 1}): your model prints {x!r}, another implementation "
                  f"prints {y!r}.\nArbiter ({verdicts[0] or 'NONE'} / {verdicts[1] or 'NONE'}):\n{verdict[:3000]}\n"
                  f"Probe source:\n{(box / probe).read_text()[:8000]}")
        return result, report

    def diff_solutions(self):
        """Differential check: tests that one solution passes and the other fails point at bugs."""
        tests = self.collect_tests(self.work)
        a = {k for k, _ in self.score(self.dir / "sol_a", tests)[2]}
        b = {k for k, _ in self.score(self.dir / "sol_b", tests)[2]}
        self.log("differential", only_a_fails=sorted(a - b), only_b_fails=sorted(b - a), both_fail=sorted(a & b))

    def fix(self, key, text, tests_txt, before=None):
        n = self.attempts.get(key, 0)
        self.worker_calls += 1
        design = self.work / ".mihenk" / "design-change.md"
        handoff_file = self.work / ".mihenk" / "handoff.md"
        if self.active_bug != key:
            self.clear_notes()
            self.active_bug = key
        left = self.clean_untracked()
        if left:
            self.log(f"removed {len(left)} scratch file(s) left in the workspace: {left[:5]}")
        if n == 2 and self.plan.get("architect", True):
            found = self.run_architect(key, text, tests_txt)
            if self.recheck(key, text, found):
                self.attempts.pop(key, None)
                self.clear_notes()
                return
            n = self.attempts.get(key, n)       # 0 if the check was repaired and still fails
        if n >= 4:
            self.stuck.add(key)
            self.clear_notes()
            self.log(f"giving up on {key}")
            if key in self.breaker_bugs:
                self.breaker_stuck_streak += 1
                self.log(f"breaker findings given up on in a row: {self.breaker_stuck_streak}")
            return
        if self.interrupted:
            handoff_file.parent.mkdir(exist_ok=True)
            with open(handoff_file, "a") as f:
                f.write("\n# Unfinished change of an interrupted worker\nThe run stopped while a worker was editing. Its "
                        "change is not in the source and was never tested; reuse only what you can confirm.\n\n"
                        "```diff\n" + self.interrupted + "\n```\n")
            self.interrupted = None
        extra = ""
        if design.exists() and n >= 2:
            extra = (" Read the architect's unfinished analysis in .mihenk/design-change.md: it is a draft, so check "
                     "each claim before you rely on it." if design.read_text(errors="replace").startswith(DRAFT_MARK)
                     else " Apply the design change in .mihenk/design-change.md.")
        if any((self.work / ".mihenk").glob("undone-*.diff")):
            extra += (" Earlier attempts at this bug were undone. .mihenk/handoff.md names each one, its diff and the "
                      "checks it broke: read it first, reuse what helped and do not repeat what broke.")
        b_pass, b_total, b_fails = self.score(self.work)
        before = b_total - b_pass          # failing checks; the number of checks can change with the code
        before_rules = {k for k, _ in b_fails}
        special = ""
        if key.startswith("probe:"):
            special = ("\nNote: existing project tests already pass. Reproduce this bug by compiling and running a "
                       "temporary copy of the Probe source above in /tmp (do not leave probe files in the project "
                       "directory), verify the output line matches the expected value, and then run every test "
                       "command below.")
        elif key == "goal":
            special = ("\nNote: existing project tests pass, so implement every missing specification requirement "
                       "listed above in the real source file and verify all test commands below still pass.")
        job = (f"Fix this bug.{extra}\n{text}{special}\n\n"
               f"Finish criterion: the failure above no longer appears.\n"
               f"Also run every test command, nothing else may break:\n{tests_txt}")
        # the attempt after the architect goes to the other model: what one model cannot do, the other may
        seat = self.seat("worker", 1 if n == 2 else 0)
        report = self.call("worker", self.work, job, f"worker {key} #{n + 1}",
                           level=self.assess("worker", job, key, **seat), **seat)
        if (self.last_call_failed and self.net_errors < 3
                and not git(self.work, "status", "--porcelain", "--", *self.cfg["editable"]).strip()):
            self.net_errors += 1
            self.attempts[key] = n      # kept, not removed: the loop reads a missing entry as "fixed"
            self.log(f"worker {key}: no answer from the model; not counted as an attempt")
            return
        self.attempts[key] = n + 1
        patch = git(self.work, "diff", "HEAD", "--", *self.protected()) if TEST_DEFECT.search(report or "") else ""
        a_pass, total2, fails = self.measure_change()
        whole_before = {k for k in before_rules if ":" not in k}

        def newly_failing():
            return {k for k, _ in fails if k not in before_rules and k.partition(":")[0] not in whole_before}
        broken = [(k, t) for k, t in fails if k in newly_failing()]
        if broken and all(":" not in k and only_unused_code(t) for k, t in broken) and self.minutes_left() > 5:
            # run 20261221: a fix that halved the failing checks was undone for one function it no longer used
            self.log(f"worker {key}: {', '.join(k for k, _ in broken)} fails only on unused code; asked to remove it")
            last = self.last_call
            self.call("worker", self.work,
                      "The last change to the source is good, but the build fails because of unused code. Remove exactly "
                      "the unused definitions the compiler names, build again and repeat until it is clean. Change "
                      "nothing else.\n" + "\n\n".join(t for _, t in broken),
                      f"worker {key} cleanup", level=ROLE_START["worker"], limit=CLEANUP_MIN, **seat)
            self.last_call = last       # the level of the next attempt follows from the real job
            a_pass, total2, fails = self.measure_change()
        after = total2 - a_pass
        changed = bool(git(self.work, "status", "--porcelain", "--", *self.cfg["editable"]).strip())
        no_test = key.startswith(("probe:", "goal"))
        new_rules = newly_failing()
        if new_rules:
            # one rule can fail thousands of checks, so a fix of it could hide a regression elsewhere:
            # a rule that passed before must still pass
            self.log(f"regression: {sorted(new_rules)[:5]} failed after the change but not before")
        resolved_all = bool(before_rules) and not fails
        if not new_rules and (after < before or resolved_all or (no_test and changed and after <= before
                                                                  and self.extra_resolved(key))):
            self.stage()
            git(self.work, "commit", "-qm", f"mihenk: fix {key} ({a_pass}/{total2}, {after} failing)")
            self.log(f"accepted: failing checks {before} -> {after} ({a_pass}/{total2} pass)")
            self.external_score(self.work, "after fix")
            if key not in {k for k, _ in fails} or no_test:
                self.attempts.pop(key, None)
                self.clear_notes()
                if key in self.breaker_bugs:
                    self.breaker_stuck_streak = 0   # the harness can still fix what the breakers find
                return      # fixed: whatever else the report says must not open the bug again
            else:
                self.attempts[key] = n   # progress: this attempt does not count toward giving up
        else:
            self.record_undone(before, after, [(k, t) for k, t in fails if k in new_rules], report)
            git(self.work, "checkout", "-q", "HEAD", "--", *self.cfg["editable"])
            self.log(f"reverted: failing checks {before} -> {after}" + (" (regression)" if new_rules else ""))
            self.raise_level(key, role="worker")
            if new_rules and after < before and len(new_rules) == 1:
                reg = next(iter(new_rules))
                self.regression_blocks[reg] = self.regression_blocks.get(reg, 0) + 1
                rtest, _, rrule = reg.partition(":")
                is_rtest = rtest == "tester" or any(p.stem == rtest for p in self.work.glob(self.cfg["breaker_glob"]))
                if self.regression_blocks[reg] >= 2 and rrule and is_rtest and reg not in self.rechecked and self.minutes_left() >= 15:
                    self.rechecked.add(reg)
                    self.log(f"{reg}: blocked {self.regression_blocks[reg]} improving fix(es) via regression; the referees judge the check again")
                    reg_text = dict(fails).get(reg, "")
                    self.validate(reg, reg_text, evidence=(
                        f"This check ({reg}) reverted {self.regression_blocks[reg]} separate fixes that reduced overall "
                        f"failing checks ({before} -> {after} on {key}). Verify whether {reg} itself contradicts the "
                        f"specification or another validated test check."))
        if self.recheck(key, text, report, patch):
            self.attempts.pop(key, None)
            self.clear_notes()
            return
        if not no_test and not key.startswith("perf:") \
                and re.search(r"contradict|not required by the spec|specification does not", report, re.I) \
                and key not in self.validated and not self.validate(key, text):
            self.attempts.pop(key, None)
            return
        if DESIGN_QUESTION.search(report) and self.attempts.get(key, 0) < 2:
            self.attempts[key] = 2   # go to the architect next

    def measure_change(self):
        """Keep only the worker's changes to the editable files, then score them."""
        # only the editable files are the worker's to change: tests, harness, interface and simulator stay
        bad = self.revert_tracked(keep=self.cfg["editable"]) + self.remove_new_tests()
        if bad:
            self.log(f"worker changed files outside its own: {bad[:5]}; reverted")
        left = self.clean_untracked()
        if left:
            self.log(f"removed {len(left)} scratch file(s) the worker left: {left[:5]}")
        return self.score(self.work)

    def clear_notes(self):
        """Forget the notes about a bug: the design change, the handoff and the diffs of undone attempts."""
        notes = self.work / ".mihenk"
        for f in (notes / "design-change.md", notes / "handoff.md", *notes.glob("undone-*.diff")):
            f.unlink(missing_ok=True)

    def record_undone(self, before, after, broken, report):
        """Leave an undone attempt to the next worker: its diff, what it broke and its author's last words. Workers
        often run out of steps before they write a handoff (none of 16 did in run 20261221), and the next one then
        found the same change and broke the same check again."""
        diff = git(self.work, "diff", "HEAD", "--", *self.cfg["editable"])
        if not diff.strip():
            return
        notes = self.work / ".mihenk"
        notes.mkdir(exist_ok=True)
        n = len(list(notes.glob("undone-*.diff"))) + 1
        (notes / f"undone-{n}.diff").write_text(diff)
        shown = "\n".join(f"- {k}: {t.partition(chr(10))[2][:600].strip()}" for k, t in broken[:5]) or "- none"
        with open(notes / "handoff.md", "a") as h:
            h.write(f"\n# Attempt {n}, undone by the driver\nFailing checks {before} -> {after}. The change is not in the "
                    f"source; its diff is .mihenk/undone-{n}.diff.\nChecks that passed before and failed with it:\n"
                    f"{shown}\nThe last words of its author (claims, not facts):\n{(report or '').strip()[-1500:]}\n")

    def stage(self):
        """Stage the editable files, the test files and .mihenk notes only; scratch copies a role made stay out."""
        files = list(self.cfg["editable"]) + self.protected()
        git(self.work, "add", "-A", "--", *[f for f in files if (self.work / f).exists()] + [".mihenk"])
        for f in git(self.work, "ls-files", "--others", "--exclude-standard").split():
            if f not in files and not f.startswith(".mihenk/"):
                self.log(f"untracked file left out of the commit: {f}")

    def revert_tracked(self, keep=()):
        """Undo changes to committed files other than `keep` and the .mihenk notes. Returns the files undone."""
        changed = [f for f in git(self.work, "diff", "--name-only", "-z", "HEAD").split("\0") if f]
        bad = [f for f in changed if f not in keep and not f.startswith(".mihenk/")]
        if bad:
            git(self.work, "checkout", "-q", "HEAD", "--", *bad)
        return bad

    def remove_new_tests(self):
        """Delete new, uncommitted files that the driver would run as tests."""
        names = (self.cfg["breaker_glob"], self.cfg["tester_file"], self.cfg["harness_file"], self.harness2_file)
        new = [f for f in git(self.work, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
               if f and any(fnmatch.fnmatch(f, n) for n in names)]
        for f in new:
            (self.work / f).unlink(missing_ok=True)
        return new

    def clean_untracked(self, path=None):
        """Delete the scratch files roles leave in the workspace (probes, debug copies, logs, their binaries): every
        untracked, not ignored file except the .mihenk notes, the editable files, the test files and build
        directories. In run 20261214 more than 30 probe files piled up in work/ and followed it into every copy.
        Returns the files deleted."""
        path = path or self.work
        keep = (*self.cfg["editable"], self.cfg["breaker_glob"], self.cfg["tester_file"], self.cfg["harness_file"],
                self.cfg["model_file"], self.cfg["model2_file"], self.harness2_file)
        skip_dirs = {*BUILD_DIRS, *self.cfg.get("exclude_dirs", ())}
        removed = []
        for f in git(path, "ls-files", "--others", "--exclude-standard", "-z").split("\0"):
            if (not f or f.startswith(".mihenk/") or Path(f).parts[0] in skip_dirs
                    or any(fnmatch.fnmatch(f, k) for k in keep)):
                continue
            target = path / f
            if target.is_file() or target.is_symlink():
                target.unlink()
                removed.append(f)
        return removed

    def rescue_left(self, out):
        """Minutes for a short follow-up that writes down what a role found but did not put in its file; 0 = none
        (switched off, nothing to go on, the role died with the network, or the run is nearly over)."""
        if (not self.cfg.get("role_rescue", True) or not (out or "").strip() or self.last_call_failed
                or self.minutes_left() <= 20):
            return 0.0
        return float(self.cfg.get("role_rescue_minutes", 15))

    def run_architect(self, key, text, tests_txt):
        """The architect works in a full copy of the workspace (with its git history) and only its
        design-change.md comes back. Its edit permission covers only that file, but it has a shell: in run 20261214
        it wrote debug copies with cp and python. If it ends before writing the file, a short follow-up writes it
        from the end of its output (run 20261223: 62 minutes, the cause found, no file); if that fails too, the end
        of the output is saved as a draft. Returns its output and its design change."""
        design = self.work / ".mihenk" / "design-change.md"
        seat = self.dir / "architect"
        shutil.rmtree(seat, ignore_errors=True)
        shutil.copytree(self.work, seat, symlinks=True,
                        ignore=shutil.ignore_patterns(*BUILD_DIRS, *self.cfg.get("exclude_dirs", [])))
        seat_design = seat / ".mihenk" / "design-change.md"
        seat_design.unlink(missing_ok=True)
        try:
            out = self.call("architect", seat,
                            f"This bug resisted two fix attempts.\n{text}\n\n"
                            f"Handoff notes (last 8000 characters):\n{self.handoff()}\nAll test commands:\n{tests_txt}",
                            f"architect {key}", level=max(3, self.level.get(key, ROLE_START["worker"])),
                            deliverable=seat_design)
            limit = 0.0 if seat_design.exists() else self.rescue_left(out)
            if limit:
                self.log(f"architect {key}: ended without its file; a short follow-up writes it")
                self.call("architect", seat,
                          f"An earlier architect session on the bug below ended before it wrote "
                          f"`.mihenk/design-change.md`. The end of its output follows. Write that file now, from this "
                          f"analysis: the cause, the change, the rules it could break, a finish criterion. Do not "
                          f"start a new investigation; mark every claim the output does not show as proven with "
                          f"`UNVERIFIED`. After the file is written you may check one or two of them.\n\n{text}\n\n"
                          f"End of the earlier output:\n{out[-12000:]}",
                          f"architect {key} follow-up", level=ROLE_MIN["architect"], limit=limit)
            if seat_design.exists() and seat_design.read_text(errors="replace").strip():
                shutil.copy(seat_design, design)
                self.log(f"architect {key}: design change written")
            elif (out or "").strip():
                design.write_text(f"{DRAFT_MARK} — architect stopped before writing design-change.md\n"
                                  f"The driver saved the end of the architect's output below. It may stop mid-way "
                                  f"and may hold rejected ideas: check each claim before relying on it.\n\n"
                                  f"{out[-8000:]}\n")
                self.log(f"architect {key}: no design change written; the end of its output was saved as a draft")
            else:
                self.log(f"architect {key}: no design change and no output")
        finally:
            shutil.rmtree(seat, ignore_errors=True)
        return (out or "") + "\n" + (design.read_text(errors="replace") if design.exists() else "")

    def extra_resolved(self, key):
        """A bug found without a test counts as fixed only when its finder no longer sees it: the probe prints
        the expected line again, or a new goal check finds nothing missing. Any edit alone is not enough."""
        meta = self.extra_meta.get(key, {})
        if key.startswith("probe:") and meta:
            box = self.dir / "probe_check"
            shutil.rmtree(box, ignore_errors=True)
            shutil.copytree(self.work, box, ignore=self.ws_ignore())
            (box / meta["file"]).write_text(meta["source"])
            try:
                r = run_cmd(self.test_cmd(meta["file"]), cwd=box, timeout=self.cfg["test_timeout"])
                lines = self.probe_lines(r)
            except subprocess.TimeoutExpired:
                lines = []
            line = lines[meta["line"]] if meta["line"] < len(lines) else "<end>"
            ok = line == meta["good"] if meta["good"] is not None else line != meta["bad"]
            self.log(f"{key}: probe line now {line[:60]!r} -> {'fixed' if ok else 'not fixed'}")
            return ok
        if key == "goal":
            first, _ = self.goal_verdict()
            return first == "DONE"
        return True

    def handoff(self):
        h = self.work / ".mihenk" / "handoff.md"
        return h.read_text(errors="replace")[-8000:] if h.exists() else "(none)"

    def protected(self):
        return [f for f in [self.cfg["tester_file"], self.cfg["harness_file"], self.harness2_file]
                + [str(p.relative_to(self.work)) for p in self.work.glob(self.cfg["breaker_glob"])]
                if (self.work / f).exists()]

    def breaker_focus(self, round_no):
        """The sections of the specification an odd round after the first starts from, so that the free rounds do not
        search the same place again. Taken from the task's own headings, never from an outside result."""
        if not self.cfg.get("breaker_focus", True) or round_no < 3 or round_no % 2 == 0:
            return []
        f = self.work / ".mihenk" / "task.md"
        text = re.sub(r"```.*?```", "", f.read_text(errors="replace") if f.exists() else "", flags=re.S)
        heads = re.findall(r"^#{2,3}[ \t]+(.+?)[ \t#]*$", text, re.M)
        parts = max(1, (int(self.plan.get("breaker_rounds", 6)) + 1) // 2 - 1)     # odd rounds after round 1
        if len(heads) < 2:
            return []
        size = -(-len(heads) // parts)
        k = ((round_no - 3) // 2) % -(-len(heads) // size)
        return heads[k * size:(k + 1) * size]

    def breaker_call(self, message, title, commit, **kw):
        """Run a breaker and judge the tests it added. Returns (keys of the bugs found or None after a
        network error, new files, report, how the call ended)."""
        before = {str(p.relative_to(self.work)) for p in self.work.glob(self.cfg["breaker_glob"])}
        report = self.call("breaker", self.work, message, title, **kw) or ""
        ended, failed = dict(self.last_call), self.last_call_failed   # the referees below overwrite both
        new = {str(p.relative_to(self.work)) for p in self.work.glob(self.cfg["breaker_glob"])} - before
        undone = self.revert_tracked()   # the breaker only adds its test: source, tests and harness stay as they were
        if undone:
            self.log(f"breaker changed {undone[:5]}; reverted")
        for n in sorted(new):
            try:
                r = run_cmd(self.test_cmd(n), cwd=self.work, timeout=self.cfg["test_timeout"])
                out, code = r.stdout + r.stderr, r.returncode
            except subprocess.TimeoutExpired:
                out, code = "timeout", 124   # a hang is a finding like a crash; the referees judge it
            if code != 0 and not FAILED.search(out) and not PASSED.search(out) and "error" in out.lower():
                (self.work / n).unlink()
                new.discard(n)
                self.log(f"breaker test {n} does not build or run; removed")
        if new:
            git(self.work, "add", "--", *sorted(new))
            git(self.work, "commit", "-qm", commit)
        if failed and not new:
            return None, new, report, ended
        _, _, fails = self.score(self.work)
        stems = {Path(n).stem for n in new}
        found = [(k, t) for k, t in fails if k.split(":")[0] in stems]   # breaker_1 must not match breaker_10
        return self.validate_all(found), new, report, ended

    def phase_breaker(self, round_no):
        tpath = Path(self.cfg["tester_file"])
        bfile = str(tpath.parent / f"breaker_{round_no}{tpath.suffix}")
        (self.work / bfile).parent.mkdir(parents=True, exist_ok=True)
        harness = self.cfg["harness_file"]
        audit = self.cfg.get("breaker_audit", True) and round_no % 2 == 0
        focus = [] if audit else self.breaker_focus(round_no)
        if audit:
            self.log(f"breaker {round_no}: specification audit round")
        elif focus:
            self.log(f"breaker {round_no}: starts from {', '.join(focus)}")
        start = (f"Start from these sections of the specification and their interplay with the rest: "
                 f"{'; '.join(focus)}. Go elsewhere only when you find nothing there.\n" if focus else "")
        earlier = ("Earlier rounds (their tests are in the project; look for something else):\n"
                   + "\n".join(f"- {x}" for x in self.breaker_log) + "\n" if self.breaker_log else "")
        use = (f"Use the harness `{harness}`" + ("" if (self.work / harness).exists() else " (missing in this run)")
               + " and the coverage map `.mihenk/coverage.md`.\n")
        found, new, report, ended = self.breaker_call(
            (BREAKER_AUDIT + self.ambiguity_note("tester") + "\n" if audit else "")
            + f"Find a violation the current tests miss. Name your test file `{bfile}`.\n{start}{earlier}{use}"
            f"It is built and run with: {self.test_cmd(bfile)}",
            f"breaker {round_no}", f"mihenk: breaker {round_no}", **self.seat("breaker", round_no - 1))
        if found is None:
            self.log(f"breaker {round_no}: skipped (upstream/network error, not counted as clean)")
            return None
        says_bug = bool(re.search(r"^[^\w\n]*BUG FOUND", report, re.M))
        cut = ended.get("capped") or ended.get("timed_out")
        if not found and (cut or says_bug) and self.cfg.get("breaker_rescue", True) and self.minutes_left() > 20:
            # Run 20261215: breaker 6 reproduced a bug in a scratch file, was stopped at its budget, and left a test
            # that passed; the round counted as clean.
            rfile = str(tpath.parent / f"breaker_{round_no}b{tpath.suffix}")
            scratch = git(self.work, "ls-files", "--others", "--exclude-standard").split()
            self.log(f"breaker {round_no}: {'stopped at its limit' if cut else 'reports a bug its test does not show'}; "
                     f"a short follow-up secures its finding")
            more, new2, report2, _ = self.breaker_call(
                f"An earlier breaker session ended before its finding was secured in a test. The end of its output is "
                f"below. If it shows a violation of the specification, write the shortest deterministic test that "
                f"fails because of it as `{rfile}` and run it. Do not search for other bugs. If it shows none, answer "
                f"`NO BUG FOUND`.\n{use}It is built and run with: {self.test_cmd(rfile)}\n"
                f"Scratch files still in the project: {', '.join(scratch[:20]) or '(none)'}\n\n"
                f"End of the earlier output:\n{report[-8000:]}",
                f"breaker {round_no} follow-up", f"mihenk: breaker {round_no} follow-up",
                limit=float(self.cfg.get("breaker_rescue_minutes", 15)), **self.seat("breaker", round_no - 1))
            found, new = more or [], new | new2
            report += "\n" + report2
        found = found + [k for k in self.harness_defect(round_no, report) if k not in found]
        self.breaker_bugs.update(found)
        kind = "rule-by-rule round" if audit else f"from {', '.join(focus)}" if focus else "free search"
        self.breaker_log.append(f"round {round_no} ({kind}): {', '.join(found) if found else 'nothing found'}")
        self.log(f"breaker {round_no}: {'bug found' if found else 'nothing found'}", new_files=sorted(new),
                 says_bug=says_bug)
        return bool(found)

    def goal_verdict(self, claim="", seat=0):
        start = git(self.work, "rev-list", "--max-parents=0", "HEAD").strip()
        full_diff = git(self.work, "diff", start, "--", *self.cfg["editable"])
        diff = full_diff[:40000]
        if len(full_diff) > 40000:
            diff += (f"\n... [diff truncated at 40000 of {len(full_diff)} chars; read "
                     f"{', '.join(self.cfg['editable'])} directly in the workspace to inspect the full code]")
        out = self.ask_verdict(("DONE", "MISSING"), "checker", self.work,
                               f"The change (diff from the start of this run):\n{diff}" + claim, "goal check",
                               **self.seat("checker", seat))
        if self.last_call_failed:
            self.log("goal check: ERROR (upstream/network failure)")
            return "ERROR", out
        first = last_word(out, ("DONE", "MISSING")) or "NONE"     # no answer is not an approval
        self.log(f"goal check: {first}")
        return first, out

    def goal_check(self):
        """Tests pass; a read-only checker compares the change with the task. Returns True if work was added."""
        first, out = self.goal_verdict()
        if first in ("ERROR", "NONE"):
            return False
        self.goal_checked = True
        if first == "MISSING" and self.two_models("checker"):
            second, out2 = self.goal_verdict(
                f"\n\nAnother checker claims that something is missing. This is a claim, not a fact: check every item "
                f"against the task and the code, and answer MISSING only for what is really missing.\nClaim:\n{out[-4000:]}", 1)
            self.note_pair("checker", "goal check", [first, second])
            if second == "DONE":
                return False
            out = out2 if second == "MISSING" else out
        if first == "MISSING":
            self.extra_bugs.append(("goal", f"A goal check found the task not fully done:\n{out[-4000:]}"))
            return True
        return False

    def loop(self):
        while self.minutes_left() > 5:
            self.save_state("loop")
            if self.worker_calls >= self.max_worker_calls:
                self.log(f"stopping: {self.max_worker_calls} worker calls used")
                return
            passed, total, fails = self.score(self.work)
            follow = {k: self.followers[k] for k, _ in fails if k in self.followers and k not in self.stuck}
            fails = [(k, t) for k, t in fails if k not in self.stuck and k not in follow]
            self.log(f"score {passed}/{total}, open failures {len(fails)}" + (
                f"; {len(follow)} more only follow {', '.join(sorted(set(follow.values())))} in the same scenarios"
                if follow else ""))
            while not fails and self.extra_bugs:
                # an earlier fix often repairs what a probe found too; a worker could only fail to improve it
                key = self.extra_bugs[0][0]
                if not (key.startswith("probe:") and key in self.extra_meta and key not in self.attempts
                        and self.extra_resolved(key)):
                    break
                self.log(f"{key}: already fixed by an earlier change")
                self.extra_bugs.pop(0)
            if not fails and self.extra_bugs:
                fails = [self.extra_bugs[0]]
            if fails:
                self.clean_rounds = 0
                fix_pct = 60 + int(15 * (passed / max(total, 1)))
                self.set_stage("fix-bugs", fix_pct, f"{passed}/{total} passing, {len(fails)} open failure(s)")
                tests_txt = "\n".join(f"- {c}" for _, c in self.collect_tests(self.work))
                self.fix(*fails[0], tests_txt, before=(passed, total))
                if self.extra_bugs and fails[0] == self.extra_bugs[0]:
                    if self.attempts.get(fails[0][0]) is None or fails[0][0] in self.stuck:
                        self.extra_bugs.pop(0)  # fixed (attempts cleared) or given up
                continue
            max_rounds = max(1, int(self.plan.get("breaker_rounds", 6)))
            done = (self.breaker_round > self.plan.get("breaker_rounds", 6) or self.clean_rounds >= 2
                    or self.breakers_exhausted())
            if self.mutation_due(done):
                self.phase_mutation(self.mutation_round + 1)
                self.save_state("loop")
                continue
            if done:
                if not self.plan.get("baseline") and not self.goal_checked:
                    self.set_stage("goal-check", 94, "verifying full specification coverage")
                    added = self.goal_check()
                    self.save_state("loop")
                    if added:
                        continue
                end = (f"{len(self.stuck)} failure(s) given up on: {', '.join(sorted(self.stuck))}" if self.stuck
                       else "all tests pass")
                self.log(f"done: {end}" + ("; the goal check found nothing missing" if self.goal_checked else ""))
                return
            brk_frac = max(self.clean_rounds / 2.0, (self.breaker_round - 1) / max_rounds)
            self.set_stage("breaker", 75 + int(17 * min(1.0, brk_frac)),
                           f"round {self.breaker_round}/{max_rounds} ({self.clean_rounds}/2 clean)")
            if self.breaker_started is None:
                self.breaker_started = (time.time() - self.t0) / 60
            brk = self.phase_breaker(self.breaker_round)
            if brk is None:
                self.net_errors += 1
                if self.net_errors >= 3:
                    self.log("stopping: repeated upstream/network errors in breaker")
                    return
                time.sleep(15)
                continue
            self.net_errors = 0
            if brk:
                self.clean_rounds = 0
            else:
                self.clean_rounds += 1
            self.breaker_round += 1
        self.log("time limit reached")

    def breakers_exhausted(self):
        """True when more breaker rounds are not worth their time: the last two bugs the breakers found could not
        be fixed (run 20261214: one breaker round and its two unfixable bugs took over two hours for no gain in the
        external score), or the breaker rounds used "breaker_max_minutes" from mihenk.json."""
        if self.breaker_stuck_streak >= 2:
            self.log(f"stopping breaker rounds: the last {self.breaker_stuck_streak} breaker findings could not be fixed")
            return True
        cap = self.cfg.get("breaker_max_minutes")
        if cap and self.breaker_started is not None and (time.time() - self.t0) / 60 - self.breaker_started >= cap:
            self.log(f"stopping breaker rounds: breaker_max_minutes ({cap}) used")
            return True
        return False

    # ---------- mutation testing (5.0, experimental) ----------
    def mutation_due(self, done):
        """Is a mutation round due now? Every test passes when the loop asks. Round 1 runs the first time every test
        passes, each later round when the breaker rounds are over, before the goal check. "mutation_rounds": 0 in
        mihenk.json (the default) turns it off: no role is called and nothing else changes."""
        rounds = int(self.cfg.get("mutation_rounds", 0) or 0)
        if rounds <= 0:
            if not self.mutation_noted:
                self.mutation_noted = True
                self.log("mutation testing: off (mutation_rounds 0)")
            return False
        if self.mutation_round >= rounds or self.minutes_left() < 30:
            return False
        return self.mutation_round == 0 or done

    def changed_lines(self, limit=400):
        """Lines of the editable files that accepted fixes added or changed since the chosen solution came in, as
        "file:line: text". Faults there are the most likely to slip through: the tests were written before them."""
        sol = git(self.work, "log", "--format=%H", "-n", "1", "--grep", "^mihenk: solver ").strip()
        if not sol:
            return []
        diff = git(self.work, "diff", "-U0", sol, "HEAD", "--", *self.cfg["editable"])
        lines, file, n = [], None, 0
        for ln in diff.splitlines():
            if ln.startswith("+++ "):
                file = ln[6:] if ln.startswith("+++ b/") else None
            elif ln.startswith("@@"):
                m = re.search(r"\+(\d+)", ln)
                n = int(m.group(1)) if m else 0
            elif ln.startswith("+") and file:
                if ln[1:].strip():
                    lines.append(f"{file}:{n}: {ln[1:].strip()}")
                n += 1
        return lines[:limit]

    @staticmethod
    def parse_mutants(text):
        """The mutator's JSON list; a code fence or words around it are ignored."""
        m = re.search(r"\[.*\]", text or "", re.S)
        if not m:
            return []
        try:
            data = json.loads(m.group(0))
        except ValueError:
            return []
        return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []

    def place_mutants(self, raw, changed):
        """Mutants that can be applied: an editable file, a real change, and an original text found in that file
        (the occurrence nearest to the line the mutator named). Returns (mutants, reasons for the rest)."""
        out, skipped, seen, ids = [], {}, set(), set()
        changed_at = {(c.split(":", 2)[0], int(c.split(":", 2)[1])) for c in changed}
        for i, m in enumerate(raw, 1):
            f, orig, mut = str(m.get("file", "")), str(m.get("original", "")), str(m.get("mutated", ""))
            why = None
            if f not in self.cfg["editable"] or not (self.work / f).exists():
                why = "not an editable file"
            elif not orig.strip() or orig == mut:
                why = "no change"
            if why is None:
                src = (self.work / f).read_text(errors="replace")
                pos = [k.start() for k in re.finditer(re.escape(orig), src)]
                if not pos:
                    why = "original text not in the file"
            if why:
                skipped[why] = skipped.get(why, 0) + 1
                continue
            try:
                line = int(m.get("line") or 0)
            except (TypeError, ValueError):
                line = 0
            at = min(pos, key=lambda k: abs(src.count("\n", 0, k) + 1 - line))
            if (f, at, mut) in seen:
                skipped["duplicate"] = skipped.get("duplicate", 0) + 1
                continue
            seen.add((f, at, mut))
            first = src.count("\n", 0, at) + 1
            span = range(first, first + orig.count("\n") + 1)
            # ids must be unique (statuses are keyed by id, each mutant gets its own directory): rename repeats
            mid = base_id = str(m.get("id") or f"M{i}")
            k = 2
            while re.sub(r"[^\w.-]", "_", mid) in ids:
                mid, k = f"{base_id}-{k}", k + 1
            ids.add(re.sub(r"[^\w.-]", "_", mid))
            out.append({"id": mid, "file": f, "pos": at, "line": first,
                        "original": orig, "mutated": mut, "spec_clause": str(m.get("spec_clause", ""))[:300],
                        "expected_effect": str(m.get("expected_effect", ""))[:300],
                        "changed": any((f, k) in changed_at for k in span)})
        return out[:int(self.cfg.get("mutation_count", 25))], skipped

    def mutant_dir(self, m):
        """A copy of the workspace with one mutant applied (no .git, so no role or commit can reach it)."""
        d = self.dir / "mutants" / re.sub(r"[^\w.-]", "_", m["id"])
        shutil.rmtree(d, ignore_errors=True)
        shutil.copytree(self.work, d, ignore=self.ws_ignore())
        src = (d / m["file"]).read_text(errors="replace")
        (d / m["file"]).write_text(src[:m["pos"]] + m["mutated"] + src[m["pos"] + len(m["original"]):])
        return d

    def mutant_limits(self, tests):
        """A time limit per test for mutated code: five times its time on the accepted code, at least 10 s, at most
        test_timeout. A mutant that loops forever would otherwise cost test_timeout for every test."""
        limits = {}
        for name, cmd in tests:
            t = time.time()
            try:
                run_cmd(cmd, cwd=self.work, timeout=self.cfg["test_timeout"])
            except subprocess.TimeoutExpired:
                pass
            limits[name] = min(float(self.cfg["test_timeout"]), max(10.0, 5 * (time.time() - t)))
        return limits

    def mutant_status(self, d, tests, base, limits):
        """What the tests say about mutated code in d: "killed" (a check that passes on the accepted code fails, or a
        test that passes there exits with an error), "crashed" (a test died of a signal), "timeout", "invalid" (it
        does not build) or "survived" (every test still passes). base: failing keys on the accepted code."""
        crashed = timed_out = False
        for name, cmd in tests:
            if name in self.disputed:
                continue
            try:
                p = run_cmd(cmd, cwd=d, timeout=limits.get(name, self.cfg["test_timeout"]))
                out, code = p.stdout + p.stderr, p.returncode
            except subprocess.TimeoutExpired:
                timed_out = True
                continue
            fails = [f"{name}:{r}" for r, _ in FAILED.findall(out)]
            new = [k for k in fails if k not in base and k not in self.disputed]
            if new:
                return "killed", new[0]
            if code < 0 or code >= 128:
                crashed = True
            elif code != 0 and not fails and name not in base:
                if not PASSED.search(out) and BUILD_ERROR.search(out):
                    return "invalid", name
                return "killed", name
        return ("crashed" if crashed else "timeout" if timed_out else "survived"), None

    def mutator_message(self, n, changed):
        files = ", ".join(f"`{f}`" for f in self.cfg["editable"])
        return (f"Write {int(self.cfg.get('mutation_count', 25))} mutants of {files} to `.mihenk/mutants.json`.\n"
                f"Write the file as soon as you have chosen them, before any build. Do not run the tests on a "
                f"mutant: the driver runs every test on every mutant.\n"
                f"Lines that accepted fixes changed are listed in `.mihenk/changed_lines.txt` "
                f"({len(changed)} lines); take at least half of the mutants from them"
                + (" (the list is empty: spread the mutants over the whole code)" if not changed else "")
                + f".\nThe tests are: {', '.join(c for _, c in self.collect_tests(self.work))}\n"
                + self.ambiguity_note("tester"))

    def tester_mutant_message(self, batch, file, feedback=""):
        lines = []
        for m in batch:
            lines.append(f"{m['id']}  {m['file']} line {m['line']}\n    original: {m['original'].strip()[:400]}\n"
                         f"    mutated:  {m['mutated'].strip()[:400]}\n"
                         + (f"    specification: {m['spec_clause']}\n" if m["spec_clause"] else "")
                         + (f"    effect: {m['expected_effect']}\n" if m["expected_effect"] else ""))
        return ("The following mutants of the solution survived: every existing test still passes when the code "
                "contains them. Each one is a fault the tests cannot see.\n\n" + "\n".join(lines) +
                f"\nWrite one new test file `{file}` with a check for each mutant that FAILS on the mutated code and "
                f"PASSES on code that follows the specification. Take every expected value from the specification "
                f"(`.mihenk/task.md`), never from what the current code happens to do. If the specification does not "
                f"decide the behaviour a mutant changes, write no check for it and say why in one line. Use the "
                f"harness `{self.cfg['harness_file']}` and the style of the existing tests; change no other file.\n"
                f"Work on one mutant at a time. As soon as the first check fails on its mutant and passes on the "
                f"unchanged code, write it to `{file}` and run it there; then add the next one. Keep the file building "
                f"at all times: only this file counts, and the session can be stopped at any moment. A check that is "
                f"verified in `/tmp` but not in the file is lost. A mutant you cannot kill must not hold back the "
                f"others.\n"
                f"It is built and run with: {self.test_cmd(file)}\n" + self.ambiguity_note("tester")
                + (f"\nAn earlier attempt did not work:\n{feedback}\n" if feedback else ""))

    def phase_mutation(self, n):
        """One mutation round: the mutator writes small faults, the driver runs every test on each, and the tester
        writes checks that kill the survivors. A new check that fails on the accepted code goes to the referees like
        a breaker's check; a right one becomes the next bug."""
        rounds = int(self.cfg.get("mutation_rounds", 0))
        self.mutation_round = n
        self.set_stage("mutation", 75, f"round {n}/{rounds}")
        self.log(f"mutation {n}: start")
        changed = self.changed_lines()
        box = self.dir / f"mutator_{n}"
        shutil.rmtree(box, ignore_errors=True)
        shutil.copytree(self.work, box, ignore=self.ws_ignore())
        (box / ".mihenk").mkdir(exist_ok=True)
        (box / ".mihenk" / "changed_lines.txt").write_text("\n".join(changed) + "\n" if changed else "(none)\n")
        target = box / ".mihenk" / "mutants.json"
        target.unlink(missing_ok=True)
        out = self.call("mutator", box, self.mutator_message(n, changed), f"mutator {n}", deliverable=target,
                        **self.seat("mutator", n - 1))
        raw = self.parse_mutants(target.read_text(errors="replace") if target.exists() else out)
        mutants, skipped = self.place_mutants(raw, changed)
        shutil.rmtree(box, ignore_errors=True)
        (self.dir / f"mutants_{n}.json").write_text(json.dumps(mutants, indent=1))   # kept for later study
        if not mutants:
            line = f"round {n}: no usable mutant ({len(raw)} written, skipped {skipped or '-'})"
            self.mutation_log.append(line)
            self.log(f"mutation {line}")
            return
        tests = self.collect_tests(self.work)
        base = {k for k, _ in self.score(self.work)[2]}
        limits = self.mutant_limits(tests)
        status = {}
        for m in mutants:
            d = self.mutant_dir(m)
            status[m["id"]], by = self.mutant_status(d, tests, base, limits)
            shutil.rmtree(d, ignore_errors=True)
            self.log(f"mutant {m['id']} {m['file']}:{m['line']}{' (changed line)' if m['changed'] else ''}: "
                     f"{status[m['id']]}" + (f" by {by}" if by and status[m["id"]] == "killed" else ""))
        count = {s: sum(1 for v in status.values() if v == s)
                 for s in ("killed", "crashed", "timeout", "invalid", "survived")}
        valid = len(mutants) - count["invalid"]
        survivors = [m for m in mutants if status[m["id"]] == "survived"]
        for m in mutants:
            m["status"] = status[m["id"]]
        (self.dir / f"mutants_{n}.json").write_text(json.dumps(mutants, indent=1))
        self.log(f"mutation {n}: {len(mutants)} mutants ({sum(m['changed'] for m in mutants)} from changed lines), "
                 f"{count['killed']} killed, {count['crashed']} crashed, {count['timeout']} timed out, "
                 f"{count['invalid']} do not build, {count['survived']} survived"
                 + (f"; skipped {skipped}" if skipped else ""), **count)
        killed_now, found = self.kill_survivors(n, survivors[:int(self.cfg.get("mutation_max_survivors", 15))],
                                                base, limits)
        score = (valid - len(survivors) + len(killed_now)) / valid if valid else 0.0
        line = (f"round {n}: {len(mutants)} mutants, {count['survived']} survived the tests, the new tests kill "
                f"{len(killed_now)} of them; mutation score {score:.0%}; "
                + (f"bugs found: {', '.join(found)}" if found else "no bug found in the solution"))
        self.mutation_log.append(line)
        self.log(f"mutation {line}")

    def tester_rescue_message(self, batch, file, out):
        """The follow-up for a tester that ended without its file: write down what it had verified."""
        return (f"An earlier session worked on the task below and ended before it wrote `{file}`. The end of its output "
                f"follows the task. Write `{file}` now with the checks that output shows to work, the simplest first, "
                f"and run it. Do not start a new search. If the output shows no working check, write no file and "
                f"say so in one line.\n\n{self.tester_mutant_message(batch, file)}\n"
                f"End of the earlier output:\n{out[-12000:]}")

    def kill_survivors(self, n, survivors, base, limits):
        """The tester writes checks for the surviving mutants, a few at a time, two attempts per batch. When
        the first one leaves no file, the second is a short follow-up that writes down what it had found. One job may
        take mutation_test_minutes, all of them together mutation_max_minutes. A test file
        stays if it kills at least one of its mutants or fails on the accepted code (then the referees judge it). Returns (ids killed, keys of right failing checks)."""
        suffix = Path(self.cfg["tester_file"]).suffix
        parent = Path(self.cfg["tester_file"]).parent
        size = max(1, int(self.cfg.get("mutation_batch", 2)))
        end = time.time() + 60 * float(self.cfg.get("mutation_max_minutes", 120))
        killed, new_files = [], []
        for b in range(0, len(survivors), size):
            if self.minutes_left() < 20:
                break
            if end - time.time() < 300:
                self.log(f"mutation {n}: time for tests is up; no test tried for "
                         f"{', '.join(m['id'] for m in survivors[b:])}")
                break
            batch = survivors[b:b + size]
            file = str(parent / f"breaker_m{n}{chr(ord('a') + b // size)}{suffix}")
            if not fnmatch.fnmatch(file, self.cfg["breaker_glob"]):
                self.log(f"mutation {n}: {file} does not match breaker_glob; no tests for the survivors")
                break
            feedback, lost, rescue = "", "", 0.0
            for attempt in (1, 2):
                limit = min(float(self.cfg.get("mutation_test_minutes", 45)), max(5.0, (end - time.time()) / 60))
                message = self.tester_mutant_message(batch, file, feedback)
                title = f"mutation {n} tests {b // size + 1}" + (" again" if attempt > 1 else "")
                if rescue:
                    limit = min(limit, rescue)
                    message = self.tester_rescue_message(batch, file, lost)
                    title = f"mutation {n} tests {b // size + 1} follow-up"
                before = set(git(self.work, "ls-files", "--others", "--exclude-standard").split())
                out = self.call("tester", self.work, message, title, limit=limit, **self.seat("tester", n - 1))
                undone = self.revert_tracked()
                if undone:
                    self.log(f"mutation {n}: the tester changed {undone[:5]}; reverted")
                for f in set(git(self.work, "ls-files", "--others", "--exclude-standard").split()) - before:
                    if f != file and any(fnmatch.fnmatch(f, g) for g in (self.cfg["breaker_glob"],
                                                                          self.cfg["tester_file"])):
                        (self.work / f).unlink(missing_ok=True)
                if not (self.work / file).exists():
                    feedback = f"`{file}` was not written."
                    lost, rescue = out or "", self.rescue_left(out)
                    self.log(f"mutation {n}: {file} was not written")
                    continue
                cmd = self.test_cmd(file)
                one = [(Path(file).stem, cmd)]
                t = time.time()
                try:
                    r = run_cmd(cmd, cwd=self.work, timeout=self.cfg["test_timeout"])
                    out, code = r.stdout + r.stderr, r.returncode
                except subprocess.TimeoutExpired:
                    out, code = "timeout", 124
                took = time.time() - t
                if code != 0 and not FAILED.search(out) and not PASSED.search(out):
                    (self.work / file).unlink()
                    feedback = f"`{file}` does not build or run:\n{out[-2000:]}"
                    continue
                own = {f"{Path(file).stem}:{k}" for k, _ in FAILED.findall(out)} | ({Path(file).stem} if code else set())
                lim = {Path(file).stem: min(float(self.cfg["test_timeout"]), max(10.0, 5 * took))}
                hit = []
                for m in batch:
                    d = self.mutant_dir(m)
                    shutil.copy(self.work / file, d / file)
                    st = self.mutant_status(d, one, base | own, lim)[0]
                    # a crash or a hang counts as a kill (as in the mutation score) when the test passes on the accepted code
                    if st == "killed" or (st in ("crashed", "timeout") and code == 0):
                        hit.append(m["id"])
                    shutil.rmtree(d, ignore_errors=True)
                if not hit and not own:
                    (self.work / file).unlink()
                    feedback = (f"`{file}` passes on every one of these mutants too (output on the accepted code:\n"
                                f"{out[-1500:]})")
                    continue
                # a check that fails on the accepted code is kept even if it kills no mutant: the referees judge it
                git(self.work, "add", "--", file)
                git(self.work, "commit", "-qm", f"mihenk: mutation {n} tests ({', '.join(hit) or 'no kill'})")
                self.log(f"mutation {n}: {file} kills {', '.join(hit) or 'none of its mutants'}"
                         + (f"; fails on the accepted code: {', '.join(sorted(own))}" if own else ""))
                killed += hit
                new_files.append(file)
                break
            else:
                self.log(f"mutation {n}: no test kills {', '.join(m['id'] for m in batch)}")
        if not new_files:
            return killed, []
        stems = {Path(f).stem for f in new_files}
        fails = [(k, t) for k, t in self.score(self.work)[2] if k.split(":")[0] in stems]
        return killed, (self.validate_all(fails) if fails else [])

    def main(self):
        self.setup()
        self.set_stage("planning", 5, f"profile {self.forced_profile or 'auto'}")
        self.phase_plan()
        if self.plan["profile"] == "review":
            self.set_stage("review", 20, "reviewing codebase")
            self.phase_review()
            self.set_stage("done", 100, "review finished")
            return
        if self.plan.get("baseline"):
            # the plain single agent: one coder does the whole task, as a user would ask OpenCode directly
            msg = f"Do the task in {self.cfg['task']} completely. Verification command: {self.cfg['basic_test']}"
            self.log("baseline profile: one coder does the whole task")
            self.set_stage("coder", 15, "single-agent baseline")
            self.call("coder", self.work, msg, "coder", level=self.assess("coder", msg, "coder"))
            self.stage()
            git(self.work, "commit", "-qm", "mihenk: coder")
            self.set_stage("scoring", 90, "evaluating solution")
            p, t_, fails = self.score(self.work)
            self.external_score(self.work, "final")
            self.log(f"final {p}/{t_}, open failures {len(fails)}")
            self.set_stage("final-report", 95, "writing final report")
            self.final_report(p, t_, fails)
            self.set_stage("done", 100, f"final {p}/{t_}")
            return
        self.warn_single_model()
        if self.plan.get("ambiguity"):
            self.phase_ambiguity()
        tester = self.plan.get("tester", True)
        solvers = int(self.plan.get("solvers", 2)) > 0
        if tester and solvers and len(self.homes) > 1:
            # independent work at the same time: the solvers start from the specification and the basic test
            names = self.prepare_solvers()
            lvl_s = self.assess("solver", self.solver_message("a"), "solver")
            new_code = self.use_reference_model()
            if new_code:
                self.prepare_modeler()
            second = self.run_second_tester if self.plan.get("cross") else self.run_modeler
            jobs = ([(self.phase_tester, {})] + ([(second, {})] if new_code else [])
                    + [(self.run_solver, {"name": n, "msg": self.solver_message(n), "level": lvl_s}) for n in names])
            self.set_stage("build-and-test", 10, f"0/{len(jobs)} parallel jobs done")
            self.log(f"tester{', modeler' if new_code else ''} and {len(names)} solver(s) run at the same time")
            if len(jobs) > len(self.homes):
                self.log(f"{len(jobs)} jobs on {len(self.homes)} slots: {len(jobs) - len(self.homes)} of them start "
                         f"when a slot is free" + ('; "solvers": 1 in mihenk.json saves the second solver\'s time'
                                                   if len(names) > 1 and not self.plan.get("pair") else ""))
            self.parallel(jobs)
            self.phase_solvers(names=names)
        else:
            names = self.prepare_solvers() if solvers else None
            self.set_stage("build-and-test", 10, "sequential tester/modeler/solver phase")
            if tester and self.use_reference_model():
                self.prepare_modeler()
                self.phase_tester()
                self.set_stage("build-and-test", 22, "tester done")
                (self.run_second_tester if self.plan.get("cross") else self.run_modeler)()
                self.set_stage("build-and-test", 32, "modeler done")
            elif tester:
                self.phase_tester()
                self.set_stage("build-and-test", 25, "tester done")
            if solvers:
                lvl_s = self.assess("solver", self.solver_message("a"), "solver")
                for idx, n in enumerate(names, 1):
                    self.run_solver(n, self.solver_message(n), lvl_s)
                    self.set_stage("build-and-test", 32 + int(13 * idx / len(names)), f"solver {n} done")
                self.phase_solvers(names=names)
        self.save_state("loop")
        self.loop()
        self.finish()

    def finish(self):
        self.save_state("final")
        p, t, fails = self.score(self.work)
        self.external_score(self.work, "final")
        self.log_server()
        self.log(f"final {p}/{t}, open failures {len(fails)}, stuck {sorted(self.stuck)}")
        self.set_stage("final-report", 97, "writing final report")
        self.final_report(p, t, fails)
        self.log_models()
        self.set_stage("done", 100, f"final {p}/{t}")
        self.save_state("done")

    # ---------- checkpoint and resume ----------
    def driver_digest(self):
        """Hash of the driver and the role files: tells whether a resumed run continues with changed code."""
        h = hashlib.sha256(Path(__file__).resolve().read_bytes())
        for f in sorted(self.agents.glob("mihenk-*.md")):
            h.update(f.name.encode())
            h.update(f.read_bytes())
        return h.hexdigest()[:16]

    def save_state(self, phase):
        """Write <run>/state.json at a consistent point (no role running, the workspace committed). Written to a
        temporary file and renamed, so a stop during the write leaves the previous checkpoint intact."""
        if not (self.work / ".git").exists():
            return
        st = {"state_version": STATE_VERSION, "mihenk_version": MIHENK_VERSION, "driver": self.driver_digest(),
              "phase": phase, "stage": self.stage_name, "progress": self.progress,
              "elapsed_minutes": (time.time() - self.t0) / 60,
              "head": git(self.work, "rev-parse", "HEAD").strip(), "args": self.run_args,
              "attempts": self.attempts, "stuck": sorted(self.stuck), "disputed": sorted(self.disputed),
              "validated": sorted(self.validated), "level": self.level,
              "extra_bugs": [list(b) for b in self.extra_bugs], "extra_meta": self.extra_meta,
              "active_bug": self.active_bug, "vote_log": self.vote_log, "goal_checked": self.goal_checked,
              "worker_calls": self.worker_calls, "plan": self.plan, "known_totals": self.known_totals,
              "clean_rounds": self.clean_rounds, "breaker_round": self.breaker_round, "net_errors": self.net_errors,
              "breaker_bugs": sorted(self.breaker_bugs), "breaker_stuck_streak": self.breaker_stuck_streak,
              "breaker_started": self.breaker_started, "breaker_log": self.breaker_log,
              "resume_notes": self.resume_notes, "rechecked": sorted(self.rechecked),
              "regression_blocks": self.regression_blocks, "model_use": self.model_use,
              "swaps": self.swaps, "swap_seconds": self.swap_seconds, "pair_log": self.pair_log,
              "mutation_round": self.mutation_round, "mutation_log": self.mutation_log}
        tmp = self.dir / "state.json.tmp"
        tmp.write_text(json.dumps(st, indent=1))
        os.replace(tmp, self.dir / "state.json")

    @classmethod
    def from_state(cls, run_dir, minutes=None):
        """Rebuild a run from <run_dir>/state.json with the arguments it was started with."""
        path = Path(run_dir).resolve() / "state.json"
        if not path.exists():
            raise SystemExit(f"mihenk: no checkpoint in {path.parent}. A run is checkpointed once its solutions are "
                             f"chosen; start it again with `run` (the tester, modeler and solvers come from the cache).")
        st = json.loads(path.read_text())
        a = dict(st["args"], run_dir=str(path.parent))
        if minutes is not None:
            a["minutes"] = minutes
        r = cls(argparse.Namespace(**a))
        r.saved_state = st
        r.minutes_override = minutes
        return r

    def restore_state(self, st):
        if st.get("state_version", 0) > STATE_VERSION:
            raise SystemExit(f"mihenk: state.json was written by a newer mihenk (state_version "
                             f"{st.get('state_version')}); this driver reads up to {STATE_VERSION}")
        self.attempts = dict(st.get("attempts", {}))
        self.stuck = set(st.get("stuck", []))
        self.disputed = set(st.get("disputed", []))
        self.validated = set(st.get("validated", []))
        self.level = {k: int(v) for k, v in st.get("level", {}).items()}
        self.extra_bugs = [tuple(b) for b in st.get("extra_bugs", [])]
        self.extra_meta = dict(st.get("extra_meta", {}))
        self.active_bug = st.get("active_bug")
        self.vote_log = list(st.get("vote_log", []))
        self.goal_checked = bool(st.get("goal_checked", False))
        self.worker_calls = int(st.get("worker_calls", 0))
        self.plan = dict(st.get("plan") or DEFAULT_PLAN)
        self.known_totals = dict(st.get("known_totals", {}))
        self.clean_rounds = int(st.get("clean_rounds", 0))
        self.breaker_round = int(st.get("breaker_round", 1))
        self.net_errors = int(st.get("net_errors", 0))
        self.breaker_bugs = set(st.get("breaker_bugs", []))
        self.breaker_stuck_streak = int(st.get("breaker_stuck_streak", 0))
        self.breaker_started = st.get("breaker_started")
        self.breaker_log = list(st.get("breaker_log", []))
        self.stage_name = st.get("stage") or self.stage_name     # or the next checkpoint says "setup"
        self.progress = int(st.get("progress") or 0)
        self.resume_notes = list(st.get("resume_notes", []))
        self.rechecked = set(st.get("rechecked", []))
        self.regression_blocks = {k: int(v) for k, v in st.get("regression_blocks", {}).items()}
        self.model_use = dict(st.get("model_use", {}))
        self.swaps = int(st.get("swaps", 0))
        self.swap_seconds = float(st.get("swap_seconds", 0.0))
        self.pair_log = list(st.get("pair_log", []))
        self.mutation_round = int(st.get("mutation_round", 0))     # a 4.9 checkpoint has neither field
        self.mutation_log = list(st.get("mutation_log", []))
        known = {"state_version", "mihenk_version", "driver", "phase", "stage", "progress", "elapsed_minutes", "head",
                 "args", "attempts", "stuck", "disputed", "validated", "level", "extra_bugs", "extra_meta",
                 "active_bug", "vote_log", "goal_checked", "worker_calls", "plan", "known_totals", "clean_rounds",
                 "breaker_round", "net_errors", "breaker_bugs", "breaker_stuck_streak", "breaker_started",
                 "breaker_log", "resume_notes", "rechecked", "regression_blocks", "model_use", "swaps",
                 "swap_seconds", "pair_log", "mutation_round", "mutation_log"}
        unknown = sorted(set(st) - known)
        if unknown:
            self.log(f"WARNING: state.json has fields this driver does not know (ignored): {unknown}")

    def resume(self):
        """Continue a stopped run from its last checkpoint: the workspace goes back to the checkpoint's commit,
        the role files are installed from the current driver, and the loop continues with the saved counters.
        The role that was running when the run stopped starts again from the beginning."""
        st = self.saved_state
        elapsed = float(st.get("elapsed_minutes", 0.0))
        self.t0 = time.time() - elapsed * 60
        if self.minutes_override is not None:
            m = self.minutes_override
            self.deadline = time.time() + m * 60 if m > 0 else float("inf")
        else:
            m = float(st["args"].get("minutes") or 0)
            self.deadline = self.t0 + m * 60 if m > 0 else float("inf")
        self.setup(resume=True)
        self.restore_state(st)
        if diff := git(self.work, "diff", st["head"], "--", *self.cfg["editable"]).strip():
            (self.dir / "interrupted.patch").write_text(diff + "\n")
            self.interrupted = diff[:20000]
        git(self.work, "reset", "-q", "--hard", st["head"])
        left = self.clean_untracked()
        note = (f"resumed at minute {elapsed:.0f} from phase {st.get('phase')} ({st.get('stage')}), "
                f"commit {st['head'][:8]}")
        if st.get("driver") != self.driver_digest():
            old_v = st.get("mihenk_version", "?")
            note += ("; the driver or role files changed since the checkpoint "
                     + (f"(mihenk {old_v} -> {MIHENK_VERSION})" if old_v != MIHENK_VERSION
                        else f"(same version {MIHENK_VERSION})"))
        self.resume_notes.append(note)
        self.log(note + (f"; removed {len(left)} scratch file(s)" if left else "")
                 + ("; the interrupted worker's change is in interrupted.patch and goes to the next worker"
                    if self.interrupted else ""))
        if (self.plan.get("ambiguity") and not (self.work / ".mihenk" / "ambiguities.md").exists()
                and st.get("phase") == "loop"):
            # a run started before the reader existed: its list still helps the breakers and the workers
            self.phase_ambiguity()
        phase = st.get("phase")
        if phase == "loop":
            self.save_state("loop")
            self.loop()
            self.finish()
        elif phase in ("final", "done"):
            self.finish()
        else:
            raise SystemExit(f"mihenk: cannot resume from phase {phase!r}")

    def final_report(self, passed, total, fails):
        """The only user-facing text: written in the task's language by the reporter role."""
        start = git(self.work, "rev-list", "--max-parents=0", "HEAD").strip()
        facts = (f"Profile: {self.plan['profile']} ({self.plan.get('reason', '')})\n"
                 f"Tests passed: {passed}/{total}\nOpen failures: {[k for k, _ in fails][:10]}\n"
                 f"Given up on: {sorted(self.stuck)}\nExcluded wrong test checks: {sorted(self.disputed)}\n"
                 + (f"Vote / settle decisions:\n" + "\n".join(f"- {x}" for x in self.vote_log) + "\n"
                    if self.vote_log else "")
                 + ("Resumed:\n" + "\n".join(f"- {x}" for x in self.resume_notes) + "\n" if self.resume_notes else "")
                 + ("Mutation testing (experimental):\n" + "\n".join(f"- {x}" for x in self.mutation_log) + "\n"
                    if self.mutation_log else "")
                 + f"Commits:\n{git(self.work, 'log', '--oneline', f'{start}..HEAD')[:3000]}\n"
                 f"Diff summary:\n{git(self.work, 'diff', '--stat', start, 'HEAD')[:2000]}")
        self.call("reporter", self.work, f"Facts of this run:\n{facts}", "final report")
        rep_file = self.work / ".mihenk" / "report.md"
        if rep_file.exists():
            shutil.copy(rep_file, self.dir / "report.md")
            self.log(f"report written to {self.dir / 'report.md'}")


def last_word(out, words):
    """The verdict of a role: the last line that is exactly one of the words. A role's output also holds tool logs
    and quoted examples, so the first match can be one of those; the final answer comes last."""
    pat = r"^\W*(" + "|".join(map(re.escape, words)) + r")\W*$"
    found = re.findall(pat, out or "", re.M)
    return found[-1] if found else None


def git(path, *args):
    p = subprocess.run(["git", "-c", "user.name=mihenk", "-c", "user.email=mihenk@localhost", *args],
                       cwd=path, capture_output=True, text=True)
    benign = args[0] == "commit" and "nothing" in p.stdout + p.stderr   # nothing to commit is normal
    if p.returncode != 0 and not benign:
        print(f"mihenk: git {' '.join(args)[:120]} failed: {p.stderr.strip()[:300]}", file=sys.stderr, flush=True)
    return p.stdout


def main():
    ap = argparse.ArgumentParser(description="Mihenk driver")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("project")
    r.add_argument("--config")
    r.add_argument("--run-dir")
    r.add_argument("--minutes", type=float, default=240, help="time limit for the whole run; 0 means no limit")
    r.add_argument("--sandbox", action="store_true", help="run every role inside bubblewrap, seeing only its own directory")
    r.add_argument("--profile", choices=sorted(PROFILES), help="use this profile instead of asking the planner")
    r.add_argument("--question", help="for the review profile: the question (instead of the task file)")
    r.add_argument("--no-budget", action="store_true", help="no thinking budget (no proxy)")
    r.add_argument("--no-cache", action="store_true", help="always run the tester, even if a cached result matches")
    r.add_argument("--score-cmd", help="external scorer, run outside the sandbox after each accepted change; {dir} is replaced")
    s = sub.add_parser("resume", help="continue a stopped run from its last checkpoint (<run_dir>/state.json)")
    s.add_argument("run_dir")
    s.add_argument("--minutes", type=float,
                   help="new time limit counted from now (default: the original limit, counted from the run's start)")
    ap.add_argument("--version", action="version", version=f"mihenk {MIHENK_VERSION}")
    args = ap.parse_args()
    run = Run.from_state(args.run_dir, args.minutes) if args.cmd == "resume" else Run(args)
    signal.signal(signal.SIGTERM, run.stop_on_signal)
    signal.signal(signal.SIGINT, run.stop_on_signal)
    try:
        run.resume() if args.cmd == "resume" else run.main()
    except SystemExit as e:
        if isinstance(e.code, str):
            run.log(e.code.splitlines()[0])
            print(e.code, file=sys.stderr)
            return 2
        raise


if __name__ == "__main__":
    sys.exit(main())
