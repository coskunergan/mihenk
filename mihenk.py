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

The project directory holds the task, the interface files and a mihenk.json config (see README).
Python standard library only.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROLE_TIMEOUT = {"tester": 30, "solver": 30, "worker": 25, "breaker": 25, "architect": 20, "referee": 15}  # minutes
ANSI = re.compile(r"\x1b\[[0-9;]*m")
PASSED = re.compile(r"PASSED\s+(\d+)\s*/\s*(\d+)")
FAILED = re.compile(r"^FAILED:\s*(\S+)(.*)$", re.M)


class Run:
    def __init__(self, args):
        self.project = Path(args.project).resolve()
        cfg_path = Path(args.config) if args.config else self.project / "mihenk.json"
        self.cfg = json.loads(cfg_path.read_text())
        self.cfg.setdefault("model", "masaustu/qwen4#low")
        self.cfg.setdefault("tester_file", "test_mihenk.c")
        self.cfg.setdefault("model_file", "model_mihenk.c")
        self.cfg.setdefault("breaker_glob", "breaker_*.c")
        self.cfg.setdefault("test_timeout", 120)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self.dir = Path(args.run_dir or Path.home() / "mihenk-runs" / stamp).resolve()
        self.work = self.dir / "work"
        self.home = self.dir / "home"
        self.agents = Path(__file__).resolve().parent / "agents"
        self.deadline = time.time() + args.minutes * 60
        self.sandbox = args.sandbox
        self.score_cmd = args.score_cmd
        self.use_cache = not getattr(args, "no_cache", False)
        self.cache_root = Path.home() / "mihenk-runs" / "cache"
        self.t0 = time.time()
        self.attempts = {}   # bug key -> number of worker attempts
        self.stuck = set()      # bug keys given up on
        self.disputed = set()   # test checks the referee judged wrong and the tester could not fix
        self.validated = set()  # test checks the referee already judged
        self.tests = []      # list of (name, command)

    # ---------- logging ----------
    def log(self, msg, **data):
        line = f"{time.strftime('%H:%M:%S')} [{int((time.time() - self.t0) / 60):3d} min] {msg}"
        print(line, flush=True)
        with open(self.dir / "log.txt", "a") as f:
            f.write(line + "\n")
        with open(self.dir / "events.jsonl", "a") as f:
            f.write(json.dumps({"t": round(time.time() - self.t0), "msg": msg, **data}) + "\n")

    def minutes_left(self):
        return (self.deadline - time.time()) / 60

    # ---------- setup ----------
    def setup(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        cfg_dir = self.home / ".config" / "opencode"
        (cfg_dir / "agents").mkdir(parents=True, exist_ok=True)
        user_cfg = Path.home() / ".config" / "opencode" / "opencode.jsonc"
        if user_cfg.exists():
            text = user_cfg.read_text()
            i = text.index("{") + 1
            deny = '\n  "permissions": [{"action": "websearch", "resource": "*", "effect": "deny"}],'
            (cfg_dir / "opencode.jsonc").write_text(text[:i] + deny + text[i:])
        for f in self.agents.glob("mihenk-*.md"):
            text = f.read_text()
            if f.stem in ("mihenk-tester", "mihenk-referee"):
                # these roles judge the specification, never the solution
                deny = "".join(f'  - action: read\n    resource: "{e}"\n    effect: deny\n' for e in self.cfg["editable"])
                end = text.index("\n---", 3)
                text = text[:end] + "\n" + deny.rstrip("\n") + text[end:]
            (cfg_dir / "agents" / f.name).write_text(text)
        cache = Path.home() / ".cache" / "opencode"
        if cache.exists() and not (self.home / ".cache" / "opencode").exists():
            shutil.copytree(cache, self.home / ".cache" / "opencode", symlinks=True)
        self.make_workspace(self.work)
        self.log("setup", run_dir=str(self.dir), project=str(self.project))

    def make_workspace(self, path):
        shutil.copytree(self.project, path, ignore=shutil.ignore_patterns("mihenk.json", ".git"))
        (path / ".mihenk").mkdir(exist_ok=True)
        shutil.copy(self.project / self.cfg["task"], path / ".mihenk" / "task.md")
        git(path, "init", "-q")
        (path / ".git" / "info").mkdir(parents=True, exist_ok=True)
        (path / ".git" / "info" / "exclude").write_text("*.o\n" + "\n".join(self.cfg.get("ignore", [])) + "\n")
        git(path, "add", "-A")
        git(path, "commit", "-qm", "mihenk: start")

    # ---------- running roles ----------
    def call(self, role, workdir, message, title):
        """Run one role with OpenCode in a fresh session. Returns the final report text."""
        minutes = min(ROLE_TIMEOUT[role], max(1, self.minutes_left()))
        cmd = ["opencode", "run", "--standalone", "--auto", "--agent", f"mihenk-{role}",
               "-m", self.cfg["model"], "--title", title, message]
        env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8", "TERM": "dumb"}
        if self.sandbox:
            cmd = self.bwrap(workdir) + cmd
            env["HOME"] = "/home/mihenk"
            cwd = None
        else:
            cwd = workdir
        self.log(f"{role} start: {title}")
        t = time.time()
        try:
            p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=minutes * 60)
            out = ANSI.sub("", p.stdout + p.stderr)
        except subprocess.TimeoutExpired as e:
            out = ANSI.sub("", (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or ""))
            out += f"\n[mihenk: {role} stopped after {minutes:.0f} minutes]"
        (self.dir / "reports").mkdir(exist_ok=True)
        name = f"{int(time.time() - self.t0):06d}-{role}.txt"
        (self.dir / "reports" / name).write_text(out)
        self.log(f"{role} done in {(time.time() - t) / 60:.1f} min", report=out[-600:])
        for f in Path(workdir).glob("referee_*"):
            f.unlink()  # the referee's scratch programs never enter the project
        return out

    def bwrap(self, workdir):
        return ["bwrap", "--die-with-parent", "--unshare-pid", "--ro-bind", "/", "/", "--dev", "/dev",
                "--proc", "/proc", "--tmpfs", "/home", "--tmpfs", "/tmp",
                *(["--tmpfs", "/data"] if Path("/data").exists() else []),
                "--bind", str(self.home), "/home/mihenk",
                *(["--ro-bind", str(Path.home() / ".opencode"), "/home/mihenk/.opencode"]
                  if (Path.home() / ".opencode").exists() else []),
                "--bind", str(workdir), "/home/mihenk/proje", "--chdir", "/home/mihenk/proje",
                "--clearenv", "--setenv", "HOME", "/home/mihenk",
                "--setenv", "PATH", "/home/mihenk/.opencode/bin:/usr/local/bin:/usr/bin:/bin",
                "--setenv", "LANG", "C.UTF-8", "--setenv", "TERM", "dumb"]

    # ---------- tests and score ----------
    def test_cmd(self, file):
        stem = Path(file).stem
        return self.cfg["test_template"].format(file=file, bin=stem)

    def collect_tests(self, path):
        tests = [("basic", self.cfg["basic_test"])]
        tests += [(name, cmd) for name, cmd in self.cfg.get("extra_tests", [])]
        if (path / self.cfg["tester_file"]).exists():
            tests.append(("tester", self.test_cmd(self.cfg["tester_file"])))
        for f in sorted(path.glob(self.cfg["breaker_glob"])):
            tests.append((f.stem, self.test_cmd(f.name)))
        return tests

    def score(self, path, tests=None):
        """Run every test. Returns (passed, total, failures) where failures is a list of (key, text)."""
        passed = total = 0
        failures = []
        for name, cmd in tests or self.collect_tests(path):
            try:
                p = subprocess.run(cmd, shell=True, cwd=path, capture_output=True, text=True,
                                   timeout=self.cfg["test_timeout"])
                out, code = p.stdout + p.stderr, p.returncode
            except subprocess.TimeoutExpired:
                out, code = f"timeout after {self.cfg['test_timeout']} s", 124
            m = PASSED.findall(out)
            if m:
                a, b = map(int, m[-1])
            else:
                a, b = (1 if code == 0 else 0), 1
            passed, total = passed + a, total + b
            fails = FAILED.findall(out)
            if fails:
                seen = set()
                for rule, rest in fails:
                    key = f"{name}:{rule}"
                    if key in seen or key in self.disputed:
                        continue
                    seen.add(key)
                    failures.append((key, f"$ {cmd}\nFAILED: {rule}{rest}"))
            elif code != 0 and name not in self.disputed:
                failures.append((f"{name}", f"$ {cmd}\n{out[-1500:]}"))
        return passed, total, failures

    def external_score(self, path, label):
        if not self.score_cmd:
            return
        p = subprocess.run(self.score_cmd.format(dir=path), shell=True, capture_output=True, text=True)
        self.log(f"external score ({label}): {(p.stdout.strip().splitlines() or ['?'])[-1]}")

    # ---------- phases ----------
    def tester_key(self, message):
        """Everything the tester's output depends on: its role file, the job message, the model,
        and every project file it can see (the editable files are still stubs at this point)."""
        h = hashlib.sha256()
        h.update((self.agents / "mihenk-tester.md").read_bytes())
        h.update(message.encode())
        h.update(self.cfg["model"].encode())
        for f in sorted(self.project.rglob("*")):
            if f.is_file() and f.name != "mihenk.json":
                h.update(str(f.relative_to(self.project)).encode())
                h.update(f.read_bytes())
        return h.hexdigest()[:16]

    def phase_tester(self):
        f, m = self.cfg["tester_file"], self.cfg["model_file"]
        model_cmd = self.model_cmd()
        message = (f"Write the test into `{f}` and the reference model into `{m}`.\n"
                   f"The test is built and run against the solution with: {self.test_cmd(f)}\n"
                   f"Prove it against your model with: {model_cmd}")
        cache = self.cache_root / f"tester-{self.tester_key(message)}"
        if self.use_cache and (cache / f).exists() and (cache / m).exists():
            shutil.copy(cache / f, self.work / f)
            shutil.copy(cache / m, self.work / m)
            self.log(f"tester reused from cache {cache.name} (same role file, task, model and job)")
        else:
            self.call("tester", self.work, message, "tester")
            if (self.work / f).exists() and (self.work / m).exists():
                cache.mkdir(parents=True, exist_ok=True)
                shutil.copy(self.work / f, cache / f)
                shutil.copy(self.work / m, cache / m)
        if not (self.work / f).exists():
            self.log("tester wrote no test file; continuing with the basic test only")
            return
        self.check_model()
        git(self.work, "add", "-A")
        git(self.work, "commit", "-qm", "mihenk: tester")

    def solver_key(self, message, slot):
        """A solver's output depends on its role file, the job message, the model, the project files,
        the tester's test and its slot (a or b: two independent runs)."""
        h = hashlib.sha256()
        h.update((self.agents / "mihenk-solver.md").read_bytes())
        h.update(message.encode())
        h.update(self.cfg["model"].encode())
        h.update(slot.encode())
        for f in sorted(self.work.rglob("*")):
            rel = f.relative_to(self.work)
            if f.is_file() and rel.parts[0] not in (".git", ".mihenk") and str(rel) not in self.cfg["editable"]:
                h.update(str(rel).encode())
                h.update(f.read_bytes())
        return h.hexdigest()[:16]

    def phase_solvers(self):
        tests_txt = "\n".join(f"- {c}" for _, c in self.collect_tests(self.work))
        msg = (f"Write the solution in: {', '.join(self.cfg['editable'])}.\n"
               f"Basic test: {self.cfg['basic_test']}\n"
               f"Other tests you may run:\n{tests_txt}")
        results = []
        for name in ("a", "b"):
            d = self.dir / f"sol_{name}"
            if d.exists():
                shutil.rmtree(d)
            shutil.copytree(self.work, d)
            cache = self.cache_root / f"solver-{self.solver_key(msg, name)}"
            files = list(self.cfg["editable"]) + [".mihenk/solution-notes.md"]
            if self.use_cache and all((cache / Path(f).name).exists() for f in self.cfg["editable"]):
                for f in files:
                    if (cache / Path(f).name).exists():
                        shutil.copy(cache / Path(f).name, d / f)
                self.log(f"solver {name} reused from cache {cache.name}")
            else:
                self.call("solver", d, msg, f"solver {name}")
                cache.mkdir(parents=True, exist_ok=True)
                for f in files:
                    if (d / f).exists():
                        shutil.copy(d / f, cache / Path(f).name)
            p, t, _ = self.score(d)
            self.log(f"solver {name}: {p}/{t}")
            self.external_score(d, f"solver {name}")
            results.append((p, name, d))
        best = max(results)
        for f in self.cfg["editable"]:
            shutil.copy(best[2] / f, self.work / f)
        notes = best[2] / ".mihenk" / "solution-notes.md"
        if notes.exists():
            shutil.copy(notes, self.work / ".mihenk" / "solution-notes.md")
        git(self.work, "add", "-A")
        git(self.work, "commit", "-qm", f"mihenk: solver {best[1]} ({best[0]})")
        self.log(f"kept solver {best[1]}", scores={n: p for p, n, _ in results})
        self.diff_solutions()
        self.check_shared_failures()

    def model_cmd(self):
        """The test command with the editable source replaced by the tester's model."""
        cmd = self.test_cmd(self.cfg["tester_file"])
        return cmd.replace(self.cfg["editable"][0], self.cfg["model_file"], 1)

    def check_model(self):
        """The test must pass on the tester's own model. Then the model leaves the project,
        so that no solver can copy it."""
        m = self.work / self.cfg["model_file"]
        if not m.exists():
            self.log("tester wrote no model file")
            return
        p = subprocess.run(self.model_cmd(), shell=True, cwd=self.work, capture_output=True, text=True,
                           timeout=self.cfg["test_timeout"])
        out = p.stdout + p.stderr
        fails = len(FAILED.findall(out))
        self.log(f"tester test on its own model: exit {p.returncode}, {fails} failures, "
                 f"{(PASSED.findall(out) or [('?', '?')])[-1]}")
        private = self.dir / "private"
        private.mkdir(exist_ok=True)
        shutil.move(str(m), private / m.name)
        git(self.work, "add", "-A")
        git(self.work, "commit", "-qm", "mihenk: tester")

    def validate(self, key, text):
        """Ask the referee whether a failing check follows the specification.
        Returns True if the test is right. A wrong tester check goes back to the tester once;
        a wrong breaker test is removed."""
        if key in self.validated:
            return key not in self.disputed
        self.validated.add(key)
        test = key.split(":")[0]
        file = self.cfg["tester_file"] if test == "tester" else next(
            (p.name for p in self.work.glob(self.cfg["breaker_glob"]) if p.stem == test), test)
        report = self.call("referee", self.work,
                           f"Test file: {file}\nFailing check:\n{text}", f"referee {key}")
        iw, ir = report.find("TEST_WRONG"), report.find("TEST_RIGHT")
        wrong = iw != -1 and (ir == -1 or iw < ir)
        self.log(f"referee {key}: {'test wrong' if wrong else 'test right'}")
        if not wrong:
            return True
        if test == "tester":
            self.call("tester", self.work,
                      f"A referee checked your test against the specification and found this check wrong:\n{text}\n\n"
                      f"Referee:\n{report[:1500]}\n\nFix only this check in `{file}` so that it enforces exactly "
                      f"what the specification requires. Keep everything else.", f"tester fix {key}")
            git(self.work, "checkout", "-q", "HEAD", "--", *self.cfg["editable"])
            git(self.work, "add", "-A")
            git(self.work, "commit", "-qm", f"mihenk: tester fix {key}")
            still = key in {k for k, _ in self.score(self.dir / "sol_a")[2]} and \
                key in {k for k, _ in self.score(self.dir / "sol_b")[2]}
            if still:
                self.disputed.add(key)
                self.log(f"{key} still fails both solutions after the tester fix; excluded from the gate")
        else:
            git(self.work, "rm", "-q", "-f", file)
            git(self.work, "commit", "-qm", f"mihenk: remove wrong breaker test {file}")
            self.disputed.add(test)
            self.log(f"removed wrong breaker test {file}")
        return False

    def check_shared_failures(self, limit=6):
        """A check that BOTH independent solutions fail may be a wrong test. Let the referee look first."""
        for d in ("sol_a", "sol_b"):
            for f in [self.cfg["tester_file"]]:
                if (self.work / f).exists():
                    shutil.copy(self.work / f, self.dir / d / f)
        fa = dict(self.score(self.dir / "sol_a")[2])
        fb = dict(self.score(self.dir / "sol_b")[2])
        shared = [k for k in fa if k in fb and k.startswith("tester:")]
        self.log(f"checks failed by both solutions: {len(shared)}", keys=shared)
        for k in shared[:limit]:
            if self.minutes_left() < 30:
                break
            self.validate(k, fa[k])

    def diff_solutions(self):
        """Differential check: tests that one solution passes and the other fails point at bugs."""
        tests = self.collect_tests(self.work)
        a = {k for k, _ in self.score(self.dir / "sol_a", tests)[2]}
        b = {k for k, _ in self.score(self.dir / "sol_b", tests)[2]}
        self.log("differential", only_a_fails=sorted(a - b), only_b_fails=sorted(b - a), both_fail=sorted(a & b))

    def fix(self, key, text, tests_txt):
        n = self.attempts.get(key, 0)
        design = self.work / ".mihenk" / "design-change.md"
        if n == 2:
            self.call("architect", self.work,
                      f"This bug resisted two fix attempts.\n{text}\n\n"
                      f"Handoff notes are in .mihenk/handoff.md if present. All test commands:\n{tests_txt}",
                      f"architect {key}")
        if n >= 4:
            self.stuck.add(key)
            self.log(f"giving up on {key}")
            return
        extra = " Apply the design change in .mihenk/design-change.md." if design.exists() and n >= 2 else ""
        before, total, _ = self.score(self.work)
        report = self.call("worker", self.work,
                           f"Fix this bug.{extra}\n{text}\n\n"
                           f"Finish criterion: the failure above no longer appears.\n"
                           f"Also run every test command, nothing else may break:\n{tests_txt}",
                           f"worker {key} #{n + 1}")
        self.attempts[key] = n + 1
        # tests are not the worker's to change
        if git(self.work, "status", "--porcelain", *self.protected()).strip():
            git(self.work, "checkout", "-q", "HEAD", "--", *self.protected())
            self.log("worker changed a test file; reverted")
        after, total2, fails = self.score(self.work)
        if after > before:
            git(self.work, "add", "-A")
            git(self.work, "commit", "-qm", f"mihenk: fix {key} ({after}/{total2})")
            self.log(f"accepted: {before} -> {after}/{total2}")
            self.external_score(self.work, "after fix")
            if key not in {k for k, _ in fails}:
                self.attempts.pop(key, None)
                if design.exists():
                    design.unlink()
        else:
            git(self.work, "checkout", "-q", "HEAD", "--", *self.cfg["editable"])
            self.log(f"reverted: {before} -> {after}")
        if re.search(r"contradict|not required by the spec|specification does not", report, re.I) \
                and key not in self.validated and not self.validate(key, text):
            self.attempts.pop(key, None)
            return
        if "DESIGN QUESTION:" in report and self.attempts.get(key, 0) < 2:
            self.attempts[key] = 2   # go to the architect next

    def protected(self):
        return [f for f in [self.cfg["tester_file"]] + [p.name for p in self.work.glob(self.cfg["breaker_glob"])]
                if (self.work / f).exists()]

    def phase_breaker(self, round_no):
        before = {p.name for p in self.work.glob(self.cfg["breaker_glob"])}
        report = self.call("breaker", self.work,
                           f"Find a violation the current tests miss. Name your test file breaker_{round_no}.c.\n"
                           f"It is built and run with: {self.test_cmd(f'breaker_{round_no}.c')}",
                           f"breaker {round_no}")
        new = {p.name for p in self.work.glob(self.cfg["breaker_glob"])} - before
        git(self.work, "checkout", "-q", "HEAD", "--", *self.cfg["editable"])  # breaker is read-only on the source
        if new:
            git(self.work, "add", "-A")
            git(self.work, "commit", "-qm", f"mihenk: breaker {round_no}")
        _, _, fails = self.score(self.work)
        found = [(k, t) for k, t in fails if any(k.startswith(Path(n).stem) for n in new)]
        found = [k for k, t in found if self.validate(k, t)]
        self.log(f"breaker {round_no}: {'bug found' if found else 'nothing found'}", new_files=sorted(new),
                 says_bug="BUG FOUND" in report)
        return bool(found)

    def loop(self):
        clean_rounds, breaker_round = 0, 1
        while self.minutes_left() > 5:
            passed, total, fails = self.score(self.work)
            fails = [(k, t) for k, t in fails if k not in self.stuck]
            self.log(f"score {passed}/{total}, open failures {len(fails)}")
            if fails:
                clean_rounds = 0
                tests_txt = "\n".join(f"- {c}" for _, c in self.collect_tests(self.work))
                self.fix(*fails[0], tests_txt)
                continue
            if clean_rounds >= 2:
                self.log("done: all tests pass and two breaker rounds found nothing")
                return
            if self.phase_breaker(breaker_round):
                clean_rounds = 0
            else:
                clean_rounds += 1
            breaker_round += 1
        self.log("time limit reached")

    def main(self):
        self.setup()
        self.phase_tester()
        self.phase_solvers()
        self.loop()
        p, t, fails = self.score(self.work)
        self.external_score(self.work, "final")
        self.log(f"final {p}/{t}, open failures {len(fails)}, stuck {sorted(self.stuck)}")


def git(path, *args):
    return subprocess.run(["git", "-c", "user.name=mihenk", "-c", "user.email=mihenk@localhost", *args],
                          cwd=path, capture_output=True, text=True).stdout


def main():
    ap = argparse.ArgumentParser(description="Mihenk driver")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("project")
    r.add_argument("--config")
    r.add_argument("--run-dir")
    r.add_argument("--minutes", type=float, default=240)
    r.add_argument("--sandbox", action="store_true", help="run every role inside bubblewrap, seeing only its own directory")
    r.add_argument("--no-cache", action="store_true", help="always run the tester, even if a cached result matches")
    r.add_argument("--score-cmd", help="external scorer, run outside the sandbox after each accepted change; {dir} is replaced")
    args = ap.parse_args()
    Run(args).main()


if __name__ == "__main__":
    sys.exit(main())
