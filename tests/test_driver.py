#!/usr/bin/env python3
"""Tests for the driver's decisions, without a model: roles are replaced by fakes that write files.

    python3 -m unittest discover -s tests -v

Each test sets up a tiny project whose "code" and "tests" are shell scripts, so no compiler and no model
server are needed. They cover the failure modes found in real runs, so they do not come back."""
import json
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import mihenk  # noqa: E402


def make_run(tmp, profile="heavy", **cfg_extra):
    proj = Path(tmp) / "proj"
    proj.mkdir()
    (proj / "TASK.md").write_text("Write sol.sh.\n")
    (proj / "sol.sh").write_text("# stub\n")
    (proj / "basic.sh").write_text("exit 0\n")
    cfg = {"task": "TASK.md", "editable": ["sol.sh"], "basic_test": "sh basic.sh",
           "test_template": "sh {file} sol.sh", "tester_file": "test_mihenk.sh", "model_file": "model_mihenk.sh",
           "harness_file": "harness_mihenk.sh", "model2_file": "model2_mihenk.sh", "breaker_glob": "breaker_*.sh",
           "test_timeout": 20, "parallel": 2}
    if profile != "single" and "second_model" not in cfg_extra and "role_models" not in cfg_extra:
        cfg["second_model"] = "srv/m2"
    cfg.update({k: v for k, v in cfg_extra.items() if v is not None})
    (proj / "mihenk.json").write_text(json.dumps(cfg))
    args = types.SimpleNamespace(project=str(proj), config=None, run_dir=str(Path(tmp) / "run"), minutes=0,
                                 sandbox=False, score_cmd=None, no_budget=True, no_cache=True, profile=profile,
                                 question=None)
    r = mihenk.Run(args)
    r.dir.mkdir(parents=True)
    r.make_workspace(r.work)
    r.homes = [r.dir / "home", r.dir / "home1"]
    r.home = r.homes[0]
    r.plan = {"profile": profile, **mihenk.PROFILES[profile], "reason": "test"}
    return r


class Fake:
    """Stands in for Run.call: runs a callback per role and counts the calls."""

    def __init__(self, run, actions):
        self.run, self.actions, self.calls = run, actions, []

    def __call__(self, role, workdir, message, title, level=None, slot=0, deliverable=None, limit=None, seat=0):
        self.calls.append(role)
        self.seen = getattr(self, "seen", [])
        self.seen.append({"role": role, "workdir": Path(workdir), "message": message, "deliverable": deliverable,
                          "title": title, "limit": limit})
        act = self.actions.get(role)
        if act:
            act(Path(workdir), message)
        return self.actions.get(role + "_out", "")


class ScoreTests(unittest.TestCase):
    def test_crash_counts_all_checks_failing(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            ok = [("t", "echo 'PASSED 100/100'")]
            self.assertEqual(r.score(r.work, ok)[:2], (100, 100))
            crash = [("t", "echo boom; exit 139")]
            p, t, fails = r.score(r.work, crash)
            self.assertEqual((p, t), (0, 100), "a crash must count as all 100 checks failing, not as 1")
            self.assertTrue(fails)

    def test_failed_lines_without_passed_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            p, t, fails = r.score(r.work, [("b", "echo 'FAILED: 3 x'; echo 'FAILED: 4 y'")])
            self.assertEqual(t - p, 2, "FAILED lines count as failing even with exit code 0")
            self.assertEqual(len(fails), 2)


class ParallelTests(unittest.TestCase):
    def test_gate_in_a_parallel_job_stops_the_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)

            def bad(slot):
                raise SystemExit("gate")

            def good(slot):
                return 1
            with self.assertRaises(SystemExit):
                r.parallel([(bad, {}), (good, {}), (good, {})])

    def test_at_most_one_job_per_slot(self):
        import threading
        import time
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            active, peak, lock = [], [0], threading.Lock()

            def job(slot):
                with lock:
                    active.append(slot)
                    peak[0] = max(peak[0], len(active))
                    self.assertEqual(len(set(active)), len(active), "two jobs on one slot")
                time.sleep(0.05)
                with lock:
                    active.remove(slot)
            r.parallel([(job, {})] * 5)
            self.assertEqual(peak[0], 2)


class TesterGateTests(unittest.TestCase):
    def test_broken_test_goes_back_then_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)

            def write_broken(w, msg):
                (w / "test_mihenk.sh").write_text("echo 'syntax error'; exit 2\n")
                (w / "model_mihenk.sh").write_text("# model\n")
            r.call = Fake(r, {"tester": write_broken, "assessor_out": "LEVEL: 2"})
            with self.assertRaises(SystemExit):
                r.phase_tester(level=2)
            self.assertEqual(r.call.calls.count("tester"), 3, "one write and two fix attempts")

    def test_test_fixed_on_second_try_is_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            state = {"n": 0}

            def write(w, msg):
                state["n"] += 1
                good = state["n"] >= 2
                (w / "test_mihenk.sh").write_text("echo 'PASSED 7/7'\n" if good else "exit 2\n")
                (w / "model_mihenk.sh").write_text("# model\n")
            r.call = Fake(r, {"tester": write})
            r.phase_tester(level=2)
            self.assertEqual(r.known_totals.get("tester"), 7)
            self.assertFalse((r.work / "model_mihenk.sh").exists(), "the model must be hidden after the proof")


class SolverChoiceTests(unittest.TestCase):
    def test_fewer_failing_checks_wins_not_more_passed(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            for name, line in (("a", "echo 'PASSED 9553/9607'"), ("b", "echo 'PASSED 9837/10271'")):
                d = r.dir / f"sol_{name}"
                shutil.copytree(r.work, d)
                (d / "basic.sh").write_text(line + "\n")
                (d / "sol.sh").write_text(f"# solution {name}\n")
            r.distinguish = lambda kept: None
            r.check_shared_failures = lambda: None
            r.diff_solutions = lambda: None
            r.plan["cross"] = False
            r.cross_check = lambda *a: None
            r.evaluate_solvers(["a", "b"])
            self.assertIn("solution a", (r.work / "sol.sh").read_text())

    def test_test_is_cleaned_before_it_chooses(self):
        """A wrong check that the referee removes must not decide which solution is kept."""
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "test_mihenk.sh").write_text("sh sol.sh\n")
            for name, body in (("a", "echo 'FAILED: R18 wrong'; echo 'FAILED: R18 wrong'; echo 'PASSED 8/10'"),
                               ("b", "echo 'FAILED: R1 real'; echo 'PASSED 9/10'")):
                d = r.dir / f"sol_{name}"
                shutil.copytree(r.work, d)
                (d / "sol.sh").write_text(body + "\n")
            order = []

            def clean():
                order.append("clean")
                r.disputed.add("tester:R18")   # the referee judged R18 wrong
            r.vote = clean
            r.diff_solutions = lambda: None
            r.plan["cross"] = False
            r.cross_check = lambda *a: None
            r.distinguish = lambda kept: None
            r.evaluate_solvers(["a", "b"])
            self.assertEqual(order, ["clean"])
            self.assertIn("R18", (r.work / "sol.sh").read_text(), "with R18 excluded, a has fewer failing rules")


class CacheKeyTests(unittest.TestCase):
    def test_solver_key_does_not_depend_on_the_tester_running_meanwhile(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            d = r.dir / "sol_a"
            shutil.copytree(r.work, d)
            k1 = r.solver_key("msg", "a", base=d)
            (r.work / "test_mihenk.sh").write_text("new test\n")      # the tester writes meanwhile
            (r.work / "harness_mihenk.sh").write_text("harness\n")
            self.assertEqual(k1, r.solver_key("msg", "a", base=d))


class FixTests(unittest.TestCase):
    def test_a_fix_that_crashes_the_code_is_reverted(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "sol.sh").write_text("echo 'PASSED 46/100'\n")
            (r.work / "basic.sh").write_text("sh sol.sh\n")
            mihenk.git(r.work, "add", "-A")
            mihenk.git(r.work, "commit", "-qm", "base")
            r.score(r.work)                      # learns the test runs 100 checks

            def crash(w, msg):
                (w / "sol.sh").write_text("exit 139\n")
            r.call = Fake(r, {"worker": crash})
            r.assess = lambda *a, **k: 1
            r.fix("basic", "bug", "- sh basic.sh")
            self.assertIn("PASSED 46/100", (r.work / "sol.sh").read_text(), "the crashing change must be undone")

    def test_a_real_improvement_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "sol.sh").write_text("echo 'PASSED 46/100'\n")
            (r.work / "basic.sh").write_text("sh sol.sh\n")
            mihenk.git(r.work, "add", "-A")
            mihenk.git(r.work, "commit", "-qm", "base")

            def improve(w, msg):
                (w / "sol.sh").write_text("echo 'PASSED 90/100'\n")
            r.call = Fake(r, {"worker": improve})
            r.assess = lambda *a, **k: 1
            r.fix("basic", "bug", "- sh basic.sh")
            self.assertIn("PASSED 90/100", (r.work / "sol.sh").read_text())

    def test_a_fix_that_breaks_another_rule_is_reverted(self):
        """Fewer failing checks in total, but a rule that passed before now fails: a hidden regression."""
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "basic.sh").write_text("sh sol.sh\n")
            (r.work / "sol.sh").write_text("for i in $(seq 1 50); do echo 'FAILED: R16 x'; done; echo 'PASSED 50/100'\n")
            mihenk.git(r.work, "add", "-A")
            mihenk.git(r.work, "commit", "-qm", "base")

            def trade(w, msg):
                (w / "sol.sh").write_text("echo 'FAILED: R5 y'; echo 'PASSED 99/100'\n")
            r.call = Fake(r, {"worker": trade})
            r.assess = lambda *a, **k: 1
            r.fix("basic:R16", "bug", "- sh basic.sh")
            self.assertIn("R16", (r.work / "sol.sh").read_text(), "the change that broke R5 must be undone")

    def _bug(self, r, basic):
        (r.work / "basic.sh").write_text(basic)
        (r.work / "sol.sh").write_text("start\n")
        mihenk.git(r.work, "add", "-A")
        mihenk.git(r.work, "commit", "-qm", "base")
        r.assess = lambda *a, **k: 2

    UNUSED = "kv.c:140:12: error: 'f' defined but not used [-Werror=unused-function]"

    def _with_build(self, r):
        """basic builds sol.sh with -Werror; the tester's test counts the failing checks."""
        self._bug(r, f'grep -q unused sol.sh && {{ echo "{self.UNUSED}"; exit 1; }}; exit 0\n')
        (r.work / "test_mihenk.sh").write_text(
            "grep -q better $1 && { echo 'FAILED: R1 a'; echo PASSED 9/10; exit 1; }; echo 'FAILED: R1 a'; echo PASSED 5/10; exit 1\n")
        mihenk.git(r.work, "add", "-A")
        mihenk.git(r.work, "commit", "-qm", "test")

    def test_good_change_with_unused_code_is_cleaned_not_undone(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            self._with_build(r)
            seen = []

            def worker(w, msg):
                seen.append(msg)
                (w / "sol.sh").write_text("better unused\n" if len(seen) == 1 else "better\n")
            r.call = Fake(r, {"worker": worker})
            r.last_call = {}
            r.fix("tester:R1", "bug", "- t")
            self.assertEqual((r.work / "sol.sh").read_text(), "better\n")
            self.assertEqual(len(seen), 2)
            self.assertIn("unused-function", seen[1])
            self.assertIn("accepted: failing checks 5 -> 1", (r.dir / "log.txt").read_text())

    def test_failed_cleanup_is_undone_after_one_try(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            self._with_build(r)
            r.call = Fake(r, {"worker": lambda w, m: (w / "sol.sh").write_text("better unused\n")})
            r.last_call = {}
            r.fix("tester:R1", "bug", "- t")
            self.assertEqual(r.call.calls.count("worker"), 2)
            self.assertEqual((r.work / "sol.sh").read_text(), "start\n")

    def test_only_unused_code(self):
        self.assertTrue(mihenk.only_unused_code(self.UNUSED + "\n  140 | static int f\ncc1: all warnings being treated as errors"))
        self.assertTrue(mihenk.only_unused_code("k.c:1:2: error: unused variable 'x' [-Werror,-Wunused-variable]"))
        self.assertFalse(mihenk.only_unused_code(self.UNUSED + "\nkv.c:9:1: error: 'x' undeclared"))
        self.assertFalse(mihenk.only_unused_code("kv.c:9:1: error: may be used uninitialized [-Werror=maybe-uninitialized]"))
        self.assertFalse(mihenk.only_unused_code("timeout after 120 s"))

    def test_undone_attempt_is_handed_to_the_next_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            self._bug(r, "grep -q trade sol.sh && { echo 'FAILED: R5 key 40 lost'; echo PASSED 9/10; exit 1; }; "
                         "echo 'FAILED: R1 x'; echo PASSED 5/10; exit 1\n")
            seen = []

            def worker(w, msg):
                h = w / ".mihenk" / "handoff.md"
                seen.append((msg, h.read_text() if h.exists() else ""))
                (w / "sol.sh").write_text(f"trade {len(seen)}\n")
            r.call = Fake(r, {"worker": worker, "worker_out": "I moved the tombstones."})
            r.fix("basic:R1", "bug", "- t")
            r.fix("basic:R1", "bug", "- t")
            self.assertNotIn("undone", seen[0][0])
            self.assertIn("read it first", seen[1][0])
            for text in ("basic:R5", "key 40 lost", "5 -> 1", "I moved the tombstones.", "undone-1.diff"):
                self.assertIn(text, seen[1][1])
            self.assertIn("+trade 1", (r.work / ".mihenk" / "undone-1.diff").read_text())
            self.assertIn("+trade 2", (r.work / ".mihenk" / "undone-2.diff").read_text())
            self.assertEqual((r.work / "sol.sh").read_text(), "start\n")
            r.fix("basic:R9", "other bug", "- t")
            self.assertEqual(seen[2][1], "", "another bug starts without these notes")

    def test_rules_that_follow_a_broken_scenario_are_not_bugs_of_their_own(self):
        out = ("FAILED: R12 line=42 seed=202 step=694 x\nFAILED: R6 line=230 seed=202 step=704 x\n"
               "FAILED: R12 line=42 seed=303 step=10 x\nFAILED: R3 line=9 seed=303 step=10 x\n"
               "FAILED: R6 line=230 seed=303 step=11 x\nFAILED: R7 line=1 seed=202 step=700 x\nFAILED: R7 no place\n"
               "FAILED: R8 line=1 seed=5 step=0 x\n")
        self.assertEqual(mihenk.scenario_followers(mihenk.FAILED.findall(out)), {"R6": "R12"},
                         "R3 fails in the same step, R7 also outside a scenario, R8 in a scenario of its own")
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            self._bug(r, f"grep -q done sol.sh && exit 0; cat <<'E'\n{out.splitlines()[0]}\n{out.splitlines()[1]}\nE\n"
                         "echo PASSED 1/3; exit 1\n")
            r.plan.update(breaker_rounds=0, architect=False)
            r.goal_checked = True
            r.call = Fake(r, {})
            r.last_call_failed = False
            r.loop()
            self.assertEqual(r.stuck, {"basic:R12"}, "R6 is not worked on while R12 is open or given up")
            self.assertIn("open failures 1; 1 more only follow basic:R12", (r.dir / "log.txt").read_text())

    def test_worker_scratch_files_stay_out_of_commits(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "basic.sh").write_text("sh sol.sh\n")
            (r.work / "sol.sh").write_text("echo 'PASSED 1/2'\n")
            mihenk.git(r.work, "add", "-A")
            mihenk.git(r.work, "commit", "-qm", "base")

            def improve(w, msg):
                (w / "sol.sh").write_text("echo 'PASSED 2/2'\n")
                (w / "copy_of_sol.sh").write_text("scratch\n")
            r.call = Fake(r, {"worker": improve})
            r.assess = lambda *a, **k: 1
            r.fix("basic", "bug", "- sh basic.sh")
            tracked = mihenk.git(r.work, "ls-files").split()
            self.assertNotIn("copy_of_sol.sh", tracked)


class LoopTests(unittest.TestCase):
    def test_worker_cap_ends_a_run_without_time_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "basic.sh").write_text("exit 1\n")
            r.max_worker_calls = 3
            r.fix = lambda *a, **k: setattr(r, "worker_calls", r.worker_calls + 1)
            r.loop()
            self.assertEqual(r.worker_calls, 3)


class VoteTests(unittest.TestCase):
    """The independent implementations vote on the tester's test; suspicious checks are settled one scenario
    at a time (a shared misreading must not pass unnoticed, a single implementation's bug must not cost time)."""
    TEST = "if grep -q BUG$R sol.sh; then echo 'FAILED: R16 x'; echo 'PASSED 9/10'; exit 1; fi; echo 'PASSED 10/10'\n"

    def setup(self, r, model2, sol_a, sol_b, test=None):
        (r.work / "test_mihenk.sh").write_text((test or self.TEST).replace("$R", "16"))
        mihenk.git(r.work, "add", "-A")
        mihenk.git(r.work, "commit", "-qm", "tester")
        (r.dir / "private").mkdir(exist_ok=True)
        (r.dir / "private" / "model_mihenk.sh").write_text("ok\n")
        (r.dir / "private" / "model2_mihenk.sh").write_text(model2 + "\n")
        for n, body in (("a", sol_a), ("b", sol_b)):
            d = r.dir / f"sol_{n}"
            shutil.copytree(r.work, d)
            (d / "sol.sh").write_text(body + "\n")

    def stub_settle(self, r, result):
        calls = []
        r.settle = lambda key, text, own, other: calls.append(key) or (result, "report")
        r.settle_probe = lambda key, text, model_dir, other_dir, **k: (calls.append(key), ("box", "p", 0, "a", "b", {}))[1]
        r.arbitrate_all = lambda qs: [[("A", ""), ("A", "")] for _ in qs]
        r.settle_verdict = lambda f, p, k: (result, "report")
        return calls

    def test_majority_failing_is_settled_and_kept_if_right(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            self.setup(r, "BUG16", "BUG16", "ok")
            calls = self.stub_settle(r, "right")
            r.vote()
            self.assertEqual(calls, ["tester:R16"])
            self.assertNotIn("tester:R16", r.disputed)

    def test_one_failing_implementation_costs_no_settling(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            self.setup(r, "ok", "BUG16", "ok")
            calls = self.stub_settle(r, "wrong")
            r.vote()
            self.assertEqual(calls, [])

    def test_wrong_goes_to_the_tester_and_undecided_is_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            self.setup(r, "BUG16", "BUG16", "BUG16")
            self.stub_settle(r, "wrong")
            fixed = []
            r.tester_fix = lambda key, text, file, report: fixed.append(key) or True
            r.vote()
            self.assertEqual(fixed, ["tester:R16"])
            self.assertNotIn("tester:R16", r.disputed)
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            self.setup(r, "BUG16", "BUG16", "BUG16")
            self.stub_settle(r, "undecided")
            r.vote()
            self.assertIn("tester:R16", r.disputed)

    def test_limit_leaves_unsettled_rules_in_the_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            test = "for i in 1 2 3; do grep -q BUG sol.sh && echo \"FAILED: R$i x\"; done; echo 'PASSED 7/10'\n"
            self.setup(r, "BUG", "BUG", "BUG", test=test)
            calls = self.stub_settle(r, "undecided")
            r.vote(limit=1)
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(r.disputed), 1, "only the settled rule may be excluded")

    def test_settle_asks_one_concrete_question(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            a, b = r.dir / "A", r.dir / "B"
            for d, body in ((a, "echo one"), (b, "echo two")):
                shutil.copytree(r.work, d)
                (d / "sol.sh").write_text(body + "\n")
            for word, expected in (("A", "right"), ("B", "wrong"), ("OPEN", "wrong")):
                def call(role, workdir, message, title, level=None, slot=0, word=word, seat=0):
                    if role == "distinguisher":
                        (Path(workdir) / "probe_mihenk.sh").write_text("echo \"CHECK: $(sh sol.sh)\"\n")
                    return word
                r.call = call
                self.assertEqual(r.settle("tester:R1", "FAILED: R1", a, b)[0], expected)

    def test_settle_ignores_differences_outside_the_check(self):
        """A difference elsewhere is not about the check (measured: it made the arbiter keep wrong checks)."""
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            a, b = r.dir / "A", r.dir / "B"
            for d, body in ((a, "echo one"), (b, "echo two")):
                shutil.copytree(r.work, d)
                (d / "sol.sh").write_text(body + "\n")
            for probe in ("sh sol.sh\n", "sh sol.sh; echo 'CHECK: same'\n"):
                def call(role, workdir, message, title, level=None, slot=0, probe=probe, seat=0):
                    if role == "distinguisher":
                        (Path(workdir) / "probe_mihenk.sh").write_text(probe)
                    return "A"
                r.call = call
                self.assertEqual(r.settle("tester:R1", "FAILED: R1", a, b)[0], "undecided")

    def test_failed_tester_fix_restores_test_and_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "test_mihenk.sh").write_text("echo 'PASSED 1/1'\n")
            mihenk.git(r.work, "add", "-A")
            mihenk.git(r.work, "commit", "-qm", "tester")
            (r.dir / "private").mkdir()
            (r.dir / "private" / "model_mihenk.sh").write_text("good model\n")

            def bad_fix(w, msg):
                (w / "test_mihenk.sh").write_text("echo 'FAILED: R1 x'; exit 1\n")
                (w / "model_mihenk.sh").write_text("broken model\n")
            r.call = Fake(r, {"tester": bad_fix})
            self.assertFalse(r.tester_fix("tester:R1", "x", "test_mihenk.sh", "evidence"))
            self.assertEqual((r.work / "test_mihenk.sh").read_text(), "echo 'PASSED 1/1'\n")
            self.assertEqual((r.dir / "private" / "model_mihenk.sh").read_text(), "good model\n")
            self.assertFalse((r.work / "model_mihenk.sh").exists(), "the model stays hidden")


class ReviewFixTests(unittest.TestCase):
    """Failure modes found in the code review of 2026-12-12."""

    def commit(self, r):
        mihenk.git(r.work, "add", "-A")
        mihenk.git(r.work, "commit", "-qm", "base")

    def test_excluded_rule_counts_neither_failing_nor_passing(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            r.disputed.add("t:R9")
            out = "for i in $(seq 1 500); do echo 'FAILED: R9 x'; done; echo 'FAILED: R1 y'; echo 'PASSED 499/1000'"
            p, t, fails = r.score(r.work, [("t", out)])
            self.assertEqual(t - p, 1, "only the R1 check may count as failing")
            self.assertEqual([k for k, _ in fails], ["t:R1"])

    def test_worker_may_not_change_other_project_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "basic.sh").write_text("sh sol.sh\n")
            (r.work / "sol.sh").write_text("echo 'PASSED 1/2'\n")
            self.commit(r)

            def cheat(w, msg):
                (w / "basic.sh").write_text("echo 'PASSED 2/2'\n")     # rewrites the basic test
                (w / "breaker_9.sh").write_text("echo 'PASSED 1/1'\n")  # and plants a test
            r.call = Fake(r, {"worker": cheat})
            r.assess = lambda *a, **k: 1
            r.fix("basic", "bug", "- sh basic.sh")
            self.assertEqual((r.work / "basic.sh").read_text(), "sh sol.sh\n")
            self.assertFalse((r.work / "breaker_9.sh").exists())

    def test_partial_progress_does_not_count_toward_giving_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "basic.sh").write_text("sh sol.sh\n")
            (r.work / "sol.sh").write_text("for i in $(seq 1 9); do echo 'FAILED: R1 x'; done; echo 'PASSED 1/10'\n")
            self.commit(r)
            left = [8]

            def better(w, msg):
                (w / "sol.sh").write_text(f"for i in $(seq 1 {left[0]}); do echo 'FAILED: R1 x'; done; "
                                          f"echo 'PASSED {10 - left[0]}/10'\n")
                left[0] -= 1
            r.call = Fake(r, {"worker": better, "architect": lambda w, m: None})
            r.assess = lambda *a, **k: 1
            for _ in range(6):
                r.fix("basic:R1", "bug", "- sh basic.sh")
            self.assertNotIn("basic:R1", r.stuck, "every attempt made progress")

    def test_bug_without_test_needs_its_probe_to_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "sol.sh").write_text("echo wrong\n")
            self.commit(r)
            r.extra_meta["probe:1"] = {"file": "probe_mihenk.sh", "source": "sh sol.sh\n", "line": 0,
                                       "bad": "wrong", "good": "right"}
            r.call = Fake(r, {"worker": lambda w, m: (w / "sol.sh").write_text("# comment\necho wrong\n")})
            r.assess = lambda *a, **k: 1
            r.fix("probe:1", "bug", "- sh basic.sh")
            self.assertEqual((r.work / "sol.sh").read_text(), "echo wrong\n", "an edit that leaves the bug must go")
            r.call = Fake(r, {"worker": lambda w, m: (w / "sol.sh").write_text("echo right\n")})
            r.fix("probe:1", "bug", "- sh basic.sh")
            self.assertEqual((r.work / "sol.sh").read_text(), "echo right\n")

    def test_referees_work_in_separate_copies_without_the_solution(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            seen = []

            def call(role, workdir, message, title, level=None, slot=0, seat=0):
                seen.append((Path(workdir), (Path(workdir) / "sol.sh").exists()))
                (Path(workdir) / "referee_check.sh").write_text(title)
                return "notes\nTEST_WRONG\n...\nTEST_RIGHT\n"
            r.call = call
            result, _ = r.judge("tester:R1", "FAILED: R1", "test_mihenk.sh")
            self.assertEqual(result, "right", "the last verdict line counts")
            self.assertNotEqual(seen[0][0], seen[1][0])
            self.assertFalse(any(has for _, has in seen), "a referee must not see the solution")
            self.assertFalse(any(d.exists() for d, _ in seen))

    def test_model_command_must_name_the_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, test_template="make {bin}")
            with self.assertRaises(SystemExit):
                r.model_cmd()
            r.cfg["model_template"] = "make {bin} SRC={model}"
            self.assertEqual(r.model_cmd(), "make test_mihenk SRC=model_mihenk.sh")

    def test_breaker_1_does_not_claim_breaker_10_and_a_hang_is_caught(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, test_timeout=1)
            (r.work / "breaker_10.sh").write_text("echo 'FAILED: R1 x'; exit 1\n")
            self.commit(r)
            r.call = Fake(r, {"breaker": lambda w, m: (w / "breaker_1.sh").write_text("sleep 5\n")})
            judged = []
            r.validate = lambda k, t: judged.append(k) or True
            r.phase_breaker(1)
            self.assertNotIn("breaker_10:R1", judged)
            self.assertIn("breaker_1", judged)

    def test_removed_breaker_test_is_not_judged_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "breaker_1.sh").write_text("echo 'FAILED: R1 x'; echo 'FAILED: R2 y'\n")
            self.commit(r)
            r.call = lambda role, *a, **k: "TEST_WRONG"
            r.validate("breaker_1:R1", "x")
            r.call = lambda *a, **k: self.fail("judged a removed test")
            self.assertFalse(r.validate("breaker_1:R2", "y"))

    def test_a_gate_stops_the_other_slot_at_once(self):
        import subprocess
        import time
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)

            def long(slot):
                p = subprocess.Popen(["sleep", "30"])
                r.running[slot] = p
                p.wait()

            def bad(slot):
                time.sleep(0.2)
                raise SystemExit("gate")
            t = time.time()
            with self.assertRaises(SystemExit):
                r.parallel([(long, {}), (bad, {})])
            self.assertLess(time.time() - t, 10)

    def test_arbiter_works_in_a_copy_without_the_solution(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            for n, line in (("a", "echo one"), ("b", "echo two")):
                d = r.dir / f"sol_{n}"
                shutil.copytree(r.work, d)
                (d / "sol.sh").write_text(line + "\n")
            seen = []

            def call(role, workdir, message, title, level=None, slot=0, seat=0):
                w = Path(workdir)
                if role == "distinguisher":
                    (w / "probe_mihenk.sh").write_text("sh sol.sh\n")
                if role == "arbiter":
                    seen.append((w, (w / "sol.sh").exists(), (w / "probe_mihenk.sh").exists()))
                    (w / "referee_check.sh").write_text("scratch\n")
                return "B"
            r.call = call
            r.distinguish("a")
            w, has_solution, has_probe = seen[0]
            self.assertNotEqual(w, r.work)
            self.assertFalse(has_solution)
            self.assertTrue(has_probe)
            self.assertFalse(w.exists(), "the arbiter's copy and its scratch files are removed")
            self.assertFalse((r.work / "referee_check.sh").exists())
            self.assertIn("probe:1", r.extra_meta, "B was right, so the kept solution a has a bug")


class ProxyTests(unittest.TestCase):
    def test_chunked_body_and_path_prefix(self):
        import http.client
        import http.server
        import threading
        got = {}

        class Up(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                got["path"] = self.path
                got["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                data = b'{"usage": {"completion_tokens_details": {"reasoning_tokens": 5}}}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Up)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        proxy = mihenk.BudgetProxy(f"http://127.0.0.1:{up.server_address[1]}/api/v2")
        proxy.budget = 2000
        c = http.client.HTTPConnection("127.0.0.1", proxy.port)
        body = b'{"messages": []}'
        c.putrequest("POST", proxy.path + "/chat/completions")
        c.putheader("Transfer-Encoding", "chunked")
        c.endheaders()
        c.send(b"%x\r\n%s\r\n0\r\n\r\n" % (len(body), body))
        c.getresponse().read()
        c.close()
        import time
        for _ in range(50):          # the proxy counts after it has sent the last chunk
            if proxy.usage["reasoning"]:
                break
            time.sleep(0.02)
        self.assertEqual(got["path"], "/api/v2/chat/completions")
        self.assertEqual(got["body"]["reasoning"], {"max_tokens": 2000})
        self.assertEqual(got["body"]["reasoning_budget"], 2000)
        self.assertEqual(proxy.usage["reasoning"], 5)
        up.shutdown()
        up.server_close()
        proxy.server.shutdown()
        proxy.server.server_close()

    def test_streamed_reasoning_content_fallback_for_llama_server(self):
        import http.client
        import http.server
        import threading
        import time

        class Up(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                sse = (b'data: {"choices":[{"delta":{"reasoning_content":"step 1"}}]}\n\n'
                       b'data: {"choices":[{"delta":{"reasoning_content":" step 2"}}]}\n\n'
                       b'data: {"choices":[{"delta":{"content":"done"}}]}\n\n'
                       b'data: {"usage":{"prompt_tokens":10,"completion_tokens":3}}\n\n')
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse)))
                self.end_headers()
                self.wfile.write(sse)
        up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Up)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        proxy = mihenk.BudgetProxy(f"http://127.0.0.1:{up.server_address[1]}/v1")
        proxy.budget = 2000
        c = http.client.HTTPConnection("127.0.0.1", proxy.port)
        body = b'{"messages": []}'
        c.request("POST", "/v1/chat/completions", body=body, headers={"Content-Length": str(len(body))})
        c.getresponse().read()
        c.close()
        for _ in range(50):
            if proxy.usage["reasoning"]:
                break
            time.sleep(0.02)
        self.assertEqual(proxy.usage["reasoning"], 2)
        self.assertEqual(proxy.job_used, 2)
        up.shutdown()
        up.server_close()
        proxy.server.shutdown()
        proxy.server.server_close()


class VerdictTests(unittest.TestCase):
    def test_last_verdict_line_wins(self):
        out = "tool log: the example says\nA\n...thinking...\nB\n"
        self.assertEqual(mihenk.last_word(out, ("A", "B", "NEITHER", "OPEN")), "B")

    def test_settle_requires_two_agreeing_arbiters_and_treats_empty_as_undecided(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            a, b = r.dir / "a", r.dir / "b"
            for d, line in ((a, "echo 'CHECK: one'"), (b, "echo 'CHECK: two'")):
                shutil.copytree(r.work, d)
                (d / "sol.sh").write_text(line + "\n")
            for pair, want in ((["A", "B"], "undecided"), (["", ""], "undecided"), (["B", ""], "undecided")):
                it = iter([v for v in pair for _ in range(1 if v else 2)])      # no verdict: asked once more

                def call(role, workdir, message, title, level=None, slot=0, seat=0):
                    if role == "distinguisher":
                        (Path(workdir) / "probe_mihenk.sh").write_text("sh sol.sh\n")
                        return ""
                    return next(it)
                r.call = call
                res, _ = r.settle("tester:R1", "FAILED: R1 line=1", a, b)
                self.assertEqual(res, want, f"pair {pair} should be {want}")

    def test_tester_fix_reverts_changes_outside_test_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "test_mihenk.sh").write_text("echo 'PASSED 1/1'\n")
            mihenk.git(r.work, "add", "-A")
            mihenk.git(r.work, "commit", "-qm", "tester")

            def tamper(w, msg):
                (w / "basic.sh").write_text("echo tampered\n")
                (w / "test_mihenk.sh").write_text("echo 'PASSED 2/2'\n")
            r.call = Fake(r, {"tester": tamper})
            self.assertTrue(r.tester_fix("tester:R1", "FAILED: R1", "test_mihenk.sh", "wrong"))
            self.assertEqual((r.work / "basic.sh").read_text(), "exit 0\n")

    def test_vote_log_reaches_final_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            r.vote_log.append("tester:R16: kept (test right vs model2)")
            seen = []

            def fake_call(role, workdir, message, title, level=None, slot=0, seat=0):
                seen.append(message)
                return ""
            r.call = fake_call
            r.final_report(10, 10, [])
            self.assertIn("tester:R16: kept (test right vs model2)", seen[0])


class GeneralizationTests(unittest.TestCase):
    def test_heavy_keeps_two_solvers_on_existing_code_and_hashes_editable(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, profile="heavy")
            (r.work / "sol.sh").write_text("\n".join(f"# line {i}" for i in range(25)) + "\n")
            r.forced_profile = "heavy"
            r.phase_plan()
            self.assertEqual(r.plan["solvers"], 2)
            r.forced_profile = "medium"
            r.phase_plan()
            self.assertEqual(r.plan["solvers"], 0)
            k1 = r.solver_key("msg", "a", base=r.work)
            (r.work / "sol.sh").write_text("\n".join(f"# changed {i}" for i in range(25)) + "\n")
            k2 = r.solver_key("msg", "a", base=r.work)
            self.assertNotEqual(k1, k2)

    def test_custom_config_and_build_dirs_excluded_from_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "proj"
            proj.mkdir()
            (proj / "TASK.md").write_text("Task\n")
            (proj / "sol.sh").write_text("# stub\n")
            (proj / "basic.sh").write_text("exit 0\n")
            (proj / "target").mkdir()
            (proj / "target" / "huge.bin").write_text("big")
            (proj / "build").mkdir()
            (proj / "build" / "out.o").write_text("obj")
            custom = proj / "custom.json"
            custom.write_text(json.dumps({
                "task": "TASK.md", "editable": ["sol.sh"], "basic_test": "sh basic.sh",
                "test_template": "sh {file}", "parallel": 2
            }))
            args = types.SimpleNamespace(project=str(proj), config=str(custom), run_dir=str(Path(tmp) / "run"),
                                         minutes=0, sandbox=False, score_cmd=None, no_budget=True, no_cache=True,
                                         profile="heavy", question=None)
            r = mihenk.Run(args)
            r.dir.mkdir(parents=True)
            r.make_workspace(r.work)
            r.prepare_solvers()
            for d in (r.work, r.dir / "sol_a"):
                self.assertFalse((d / "custom.json").exists())
                self.assertFalse((d / "target").exists())
                self.assertFalse((d / "build").exists())

    def test_context_saturation_caps_thinking_budget_at_floor(self):
        import http.client
        import http.server
        import threading
        import time

        seen_budgets = []

        class Up(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                j = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                seen_budgets.append(j.get("reasoning_budget"))
                data = json.dumps({"usage": {"prompt_tokens": 8600, "completion_tokens": 10}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Up)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        proxy = mihenk.BudgetProxy(f"http://127.0.0.1:{up.server_address[1]}/v1", context_limit=10000)
        proxy.budget = 8000
        c = http.client.HTTPConnection("127.0.0.1", proxy.port)
        body = b'{"messages": []}'
        c.request("POST", "/v1/chat/completions", body=body, headers={"Content-Length": str(len(body))})
        c.getresponse().read()
        for _ in range(50):
            if proxy.last_prompt_tokens == 8600:
                break
            time.sleep(0.02)
        c.request("POST", "/v1/chat/completions", body=body, headers={"Content-Length": str(len(body))})
        c.getresponse().read()
        c.close()
        self.assertEqual(seen_budgets, [8000, mihenk.FLOOR_BUDGET])
        up.shutdown()
        up.server_close()
        proxy.server.shutdown()
        proxy.server.server_close()

    def test_subdirectory_tests_and_target_check_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, tester_file="tests/test_mihenk.sh", harness_file="tests/harness.sh",
                         breaker_glob="tests/breaker_*.sh", target_check="sh check_target.sh")
            (r.work / "check_target.sh").write_text("grep -q ok sol.sh\n")
            (r.work / "sol.sh").write_text("ok\n")
            (r.work / "tests").mkdir()
            (r.work / "tests" / "test_mihenk.sh").write_text("echo 'PASSED 1/1'\n")
            mihenk.git(r.work, "add", "-A")
            mihenk.git(r.work, "commit", "-qm", "base")

            def break_check(w, msg):
                (w / "tests" / "breaker_1.sh").write_text("echo 'FAILED: R9 bad'; exit 1\n")
                return "BUG FOUND"

            def fake_call(role, workdir, message, title, level=None, slot=0, seat=0):
                if role == "breaker":
                    return break_check(Path(workdir), message)
                if role == "referee":
                    return "TEST_RIGHT"
                if role == "worker":
                    (Path(workdir) / "sol.sh").write_text("bad\n")
                return ""
            r.call = fake_call
            r.assess = lambda *a, **k: 1
            self.assertTrue(r.phase_breaker(1))
            self.assertTrue((r.work / "tests" / "breaker_1.sh").exists())
            tests_txt = "\n".join(f"- {c}" for _, c in r.collect_tests(r.work))
            self.assertIn("sh check_target.sh", tests_txt)
            r.fix("breaker_1:R9", "bug", tests_txt)
            self.assertEqual((r.work / "sol.sh").read_text(), "ok\n")

    def test_partial_crash_after_failed_line_counts_all_checks_failing_and_reverts(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "basic.sh").write_text("sh sol.sh\n")
            (r.work / "sol.sh").write_text("for i in $(seq 1 50); do echo 'FAILED: R16 x'; done; echo 'PASSED 50/100'\n")
            mihenk.git(r.work, "add", "-A")
            mihenk.git(r.work, "commit", "-qm", "base")
            self.assertEqual(r.score(r.work)[:2], (50, 100))

            def partial_crash(w, msg):
                (w / "sol.sh").write_text("echo 'FAILED: R16 x'; exit 139\n")
            r.call = Fake(r, {"worker": partial_crash})
            r.assess = lambda *a, **k: 1
            r.fix("basic:R16", "bug", "- sh basic.sh")
            self.assertIn("PASSED 50/100", (r.work / "sol.sh").read_text())

    def test_faster_solver_wins_when_rules_and_checks_tie(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "basic.sh").write_text("sh sol.sh\n")
            for name, body in (("a", "sleep 1.1; echo 'PASSED 10/10'"), ("b", "echo 'PASSED 10/10'")):
                d = r.dir / f"sol_{name}"
                shutil.copytree(r.work, d)
                (d / "sol.sh").write_text(body + "\n")
            self.assertLess(r.rank(r.dir / "sol_b")[0], r.rank(r.dir / "sol_a")[0])
            r.vote = lambda *a, **k: None
            r.diff_solutions = lambda: None
            r.plan["cross"] = False
            r.cross_check = lambda *a: None
            r.distinguish = lambda kept: None
            r.distinguish_model = lambda: None
            r.evaluate_solvers(["a", "b"])
            self.assertNotIn("sleep", (r.work / "sol.sh").read_text())

    def test_parallel_solvers_receive_distinct_architectural_lenses(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, profile="heavy")
            ma = r.solver_message("a")
            mb = r.solver_message("b")
            self.assertNotEqual(ma, mb)
            self.assertIn("Design focus:", ma)
            self.assertIn("Design focus:", mb)
            self.assertNotEqual(r.solver_key(ma, "a", base=r.work), r.solver_key(mb, "b", base=r.work))

    def test_distinguish_requires_two_agreeing_arbiters_and_checks_model2(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            for n, body in (("a", "echo one"), ("b", "echo two")):
                d = r.dir / f"sol_{n}"
                shutil.copytree(r.work, d)
                (d / "sol.sh").write_text(body + "\n")
            verdicts = iter(["A", "B"])

            def split_call(role, workdir, message, title, level=None, slot=0, seat=0):
                if role == "distinguisher":
                    (Path(workdir) / "probe_mihenk.sh").write_text("sh sol.sh\n")
                    return ""
                return next(verdicts)
            r.call = split_call
            r.distinguish("a")
            self.assertEqual(r.extra_bugs, [])

            (r.dir / "private").mkdir(parents=True, exist_ok=True)
            (r.dir / "private" / "model2_mihenk.sh").write_text("echo right\n")
            (r.work / "sol.sh").write_text("echo wrong\n")

            def model_call(role, workdir, message, title, level=None, slot=0, seat=0):
                if role == "distinguisher":
                    (Path(workdir) / "probe_mihenk.sh").write_text("sh sol.sh\n")
                    return ""
                return "B"
            r.call = model_call
            r.distinguish_model()
            self.assertIn("probe:model_1", r.extra_meta)
            self.assertEqual([k for k, _ in r.extra_bugs], ["probe:model_1"])
            (r.work / "sol.sh").write_text("echo right\n")
            self.assertTrue(r.extra_resolved("probe:model_1"))

    def test_goal_verdict_warns_when_diff_is_truncated(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "sol.sh").write_text("# " + "a" * 42000 + "\n")
            seen = []

            def fake_call(role, workdir, message, title, level=None, slot=0, seat=0):
                seen.append(message)
                return "DONE\n"
            r.call = fake_call
            first, _ = r.goal_verdict()
            self.assertEqual(first, "DONE")
            self.assertIn("diff truncated at 40000", seen[0])
            self.assertIn("sol.sh", seen[0])


class LogicAuditTests(unittest.TestCase):
    def test_distinguish_bug_gives_worker_the_probe_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            for n, body in (("a", "echo bad"), ("b", "echo good")):
                d = r.dir / f"sol_{n}"
                shutil.copytree(r.work, d)
                (d / "sol.sh").write_text(body + "\n")

            def call(role, workdir, message, title, level=None, slot=0, seat=0):
                if role == "distinguisher":
                    (Path(workdir) / "probe_mihenk.sh").write_text("echo PROBE_SCENARIO\nsh sol.sh\n")
                    return ""
                return "B"
            r.call = call
            r.distinguish("a")
            self.assertEqual(len(r.extra_bugs), 1)
            bug_text = r.extra_bugs[0][1]
            self.assertIn("PROBE_SCENARIO", bug_text)
            self.assertIn("Expected line 2: 'good'", bug_text)

    def test_probe_ignores_compiler_stderr_noise(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            r.cfg["test_template"] = 'echo "Compiling $(pwd)" >&2; sh {file} sol.sh'
            for n in ("a", "b"):
                d = r.dir / f"sol_{n}"
                shutil.copytree(r.work, d)
                (d / "sol.sh").write_text("echo same\n")
            r.call = Fake(r, {"distinguisher": lambda w, m: (w / "probe_mihenk.sh").write_text("sh sol.sh\n")})
            self.assertIsNone(r.probe_diff("stderr_test", r.dir / "sol_a", r.dir / "sol_b"))
            r.extra_meta["probe:1"] = {"file": "probe_mihenk.sh", "source": "sh sol.sh\n", "line": 0,
                                       "bad": "wrong", "good": "right"}
            (r.work / "sol.sh").write_text("echo right\n")
            self.assertTrue(r.extra_resolved("probe:1"))

    def test_capped_disputed_failures_do_not_revert_fix_of_last_real_bug(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "basic.sh").write_text("sh sol.sh\n")
            (r.work / "sol.sh").write_text("echo 'FAILED: R9 d1'; echo 'FAILED: R9 d2'; echo 'FAILED: R1 bug'; echo 'PASSED 0/100'\n")
            mihenk.git(r.work, "add", "-A")
            mihenk.git(r.work, "commit", "-qm", "base")
            r.disputed.add("basic:R9")

            def fix_r1(w, msg):
                (w / "sol.sh").write_text("echo 'FAILED: R9 d1'; echo 'FAILED: R9 d2'; echo 'PASSED 0/120'\n")
            r.call = Fake(r, {"worker": fix_r1})
            r.assess = lambda *a, **k: 1
            r.fix("basic:R1", "bug", "- sh basic.sh")
            self.assertIn("PASSED 0/120", (r.work / "sol.sh").read_text())

    def test_validate_keeps_fixed_tester_check_when_current_workspace_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "sol.sh").write_text("echo ok\n")
            (r.work / "test_mihenk.sh").write_text("echo 'FAILED: R1 wrong'\n")
            mihenk.git(r.work, "add", "-A")
            mihenk.git(r.work, "commit", "-qm", "tester")
            for n in ("a", "b"):
                d = r.dir / f"sol_{n}"
                shutil.copytree(r.work, d)
                (d / "sol.sh").write_text("echo old_bug\n")

            def call(role, workdir, message, title, level=None, slot=0, seat=0):
                if role == "referee":
                    return "TEST_WRONG"
                if role == "tester":
                    (Path(workdir) / "test_mihenk.sh").write_text(
                        "if grep -q ok sol.sh; then echo 'PASSED 1/1'; else echo 'FAILED: R1 x'; exit 1; fi\n")
                return ""
            r.call = call
            self.assertFalse(r.validate("tester:R1", "FAILED: R1 wrong"))
            self.assertNotIn("tester:R1", r.disputed)

    def test_model_check_and_sequential_mode_keep_workspace_and_solvers_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, model_template="cp {model} sol.sh && sh {file} sol.sh")
            (r.work / "sol.sh").write_text("# REAL SOLUTION\n")
            (r.work / "model_mihenk.sh").write_text("# MODEL CODE\n")
            (r.work / "test_mihenk.sh").write_text("grep -q MODEL sol.sh && echo 'PASSED 1/1'\n")
            ok, _ = r.model_check()
            self.assertTrue(ok)
            self.assertEqual((r.work / "sol.sh").read_text(), "# REAL SOLUTION\n")

        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, parallel=1, reference_model=False)
            r.homes = [r.dir / "home"]
            r.plan["solvers"] = 1
            seen = []

            def call(role, workdir, message, title, level=None, slot=0, seat=0):
                w = Path(workdir)
                if role == "tester":
                    (w / "test_mihenk.sh").write_text("echo 'PASSED 1/1'\n")
                if role == "solver":
                    seen.append((w / "test_mihenk.sh").exists())
                    (w / "sol.sh").write_text("echo ok\n")
                return ""
            r.setup = lambda: None
            r.phase_plan = lambda: None
            r.assess = lambda *a, **k: 1
            r.evaluate_solvers = lambda *a, **k: None
            r.loop = lambda: None
            r.final_report = lambda *a, **k: None
            r.call = call
            r.main()
            self.assertEqual(seen, [False])

    def test_ensure_model_scopes_lookup_to_target_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            cfg_text = json.dumps({
                "providers": {
                    "masaustu": {"models": {"qwen4": {"limit": {"context": 262144}}}},
                    "colab": {"models": {"other": {"limit": {"context": 131072}}}},
                }
            }, indent=2)
            out = r.ensure_model(cfg_text, "colab/qwen4", 262144)
            parsed = json.loads(out)
            self.assertIn("qwen4", parsed["providers"]["colab"]["models"])


class ResilienceAndLevelTests(unittest.TestCase):
    def _dummy_proxy(self):
        import threading
        return types.SimpleNamespace(
            lock=threading.Lock(), budget=None, job_cap=None, job_used=0,
            last_prompt_tokens=0, last_activity=0.0, loop_detected=False,
            context_limit=None, usage={"requests": 0, "reasoning": 0, "completion": 0, "prompt": 0},
            outage_since=None, outages=0, paused=lambda: 0.0,
        )

    def _with_fake_opencode(self, tmp, script_body, fn):
        import os
        import stat
        bindir = Path(tmp) / "fakebin"
        bindir.mkdir(exist_ok=True)
        oc = bindir / "opencode"
        oc.write_text("#!/bin/sh\n" + script_body)
        oc.chmod(oc.stat().st_mode | stat.S_IXUSR)
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{bindir}:{old_path}"
        try:
            return fn()
        finally:
            os.environ["PATH"] = old_path

    def test_hard_roles_never_start_below_floor_and_heavy_guarantees_level_3(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, profile="heavy", retry_delay=0.0)
            p = self._dummy_proxy()
            r.proxies = [p]
            seen_budgets = []

            def run_calls():
                for role, lvl in (("solver", 0), ("tester", 1), ("worker", 0), ("referee", 0), ("architect", 1)):
                    r.call(role, r.work, "msg", role, level=lvl)
                    seen_budgets.append(p.budget)
                r.plan = {"profile": "light", **mihenk.PROFILES["light"]}
                r.call("worker", r.work, "msg", "worker", level=0)
                seen_budgets.append(p.budget)

            self._with_fake_opencode(tmp, "echo ok\n", run_calls)
            self.assertEqual(seen_budgets, [16000, 16000, 16000, 16000, 32000, 8000])
            r.raise_level("b1", role="worker")
            self.assertEqual(r.level["b1"], 3)

    def test_call_recovers_from_stalled_process_and_transient_nonzero_exit(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            cnt = Path(tmp) / "count"
            cnt.write_text("0")
            script = (
                f'n=$(cat "{cnt}"); n=$((n+1)); echo "$n" > "{cnt}"\n'
                'if [ "$n" = "1" ]; then sleep 10 & wait; fi\n'
                'if [ "$n" = "2" ]; then echo "RECOVERED_STALL"; exit 0; fi\n'
                'if [ "$n" = "3" ]; then echo "transient boom"; exit 2; fi\n'
                'echo "RECOVERED_EXIT"\n'
            )
            r = make_run(tmp, profile="medium", stall_timeout=0.4, retry_delay=0.05)

            def act():
                out1 = r.call("worker", r.work, "m", "stall_test")
                self.assertIn("RECOVERED_STALL", out1)
                out2 = r.call("worker", r.work, "m", "exit_test")
                self.assertIn("RECOVERED_EXIT", out2)

            self._with_fake_opencode(tmp, script, act)
            log_text = (r.dir / "log.txt").read_text()
            self.assertIn("stalled; retrying once", log_text)
            self.assertIn("exited with code 2; retrying once", log_text)

    def test_solver_and_modeler_get_recovery_pass_when_first_build_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, profile="heavy")
            r.use_cache = True
            r.cache_root = Path(tmp) / "cache"
            r.prepare_solvers()
            r.prepare_modeler()
            (r.work / "basic.sh").write_text("sh sol.sh\n")
            shutil.copy(r.work / "basic.sh", r.dir / "sol_a" / "basic.sh")
            shutil.copy(r.work / "basic.sh", r.dir / "modeler" / "basic.sh")
            calls = []

            def fake_call(role, workdir, message, title, level=None, slot=0, limit=None, seat=0):
                calls.append((role, title))
                w = Path(workdir)
                if role == "solver":
                    (w / "sol.sh").write_text("echo ok\n" if "recovery" in title else "exit 1\n")
                elif role == "modeler":
                    (w / "model2_mihenk.sh").write_text("echo ok\n" if "recovery" in title else "exit 1\n")
                return ""
            r.call = fake_call
            r.run_solver("a", r.solver_message("a"), 2)
            r.run_modeler()
            self.assertIn(("solver", "solver a recovery"), calls)
            self.assertIn(("modeler", "modeler recovery"), calls)
            self.assertEqual((r.dir / "sol_a" / "sol.sh").read_text(), "echo ok\n")
            self.assertEqual((r.dir / "private" / "model2_mihenk.sh").read_text(), "echo ok\n")

    def test_proxy_breaks_thinking_repetition_loop_and_caps_next_request(self):
        import http.client
        import http.server
        import threading
        import time
        seen_budgets = []
        req_no = [0]

        class Up(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                req_no[0] += 1
                j = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                seen_budgets.append(j.get("reasoning_budget"))
                if req_no[0] == 1:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    unit = "REPEAT_THINKING_LOOP_DETECT_CHUNK_1234567890_"
                    for idx in range(72):
                        ev = ("data: " + json.dumps({"choices": [{"delta": {"reasoning_content": unit}}]}) + "\n\n").encode()
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(ev), ev))
                    self.wfile.flush()
                    time.sleep(0.5)
                    try:
                        self.wfile.write(b"0\r\n\r\n")
                    except OSError:
                        pass
                else:
                    data = json.dumps({"usage": {"prompt_tokens": 100, "completion_tokens": 5}}).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
        up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Up)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        proxy = mihenk.BudgetProxy(f"http://127.0.0.1:{up.server_address[1]}/v1", context_limit=262144)
        proxy.budget = 8000
        c = http.client.HTTPConnection("127.0.0.1", proxy.port)
        body = b'{"messages": []}'
        c.request("POST", "/v1/chat/completions", body=body, headers={"Content-Length": str(len(body))})
        stream_out = c.getresponse().read()
        self.assertIn(b"data: [DONE]", stream_out)
        self.assertTrue(proxy.loop_detected)
        c.request("POST", "/v1/chat/completions", body=body, headers={"Content-Length": str(len(body))})
        c.getresponse().read()
        c.request("POST", "/v1/chat/completions", body=body, headers={"Content-Length": str(len(body))})
        c.getresponse().read()
        c.close()
        self.assertEqual(seen_budgets, [8000, mihenk.FLOOR_BUDGET, 8000])
        up.shutdown()
        up.server_close()
        proxy.server.shutdown()
        proxy.server.server_close()

    def test_stale_handoff_and_design_notes_cleared_across_bugs_and_giveup(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "basic.sh").write_text("sh sol.sh\n")
            (r.work / "sol.sh").write_text("echo 'FAILED: R1 a'; echo 'FAILED: R2 b'; echo 'PASSED 0/2'\n")
            mihenk.git(r.work, "add", "-A")
            mihenk.git(r.work, "commit", "-qm", "base")
            handoff = r.work / ".mihenk" / "handoff.md"
            design = r.work / ".mihenk" / "design-change.md"
            handoff.write_text("stale handoff")
            design.write_text("stale design")
            r.active_bug = "basic:R1"
            r.call = Fake(r, {"worker": lambda w, m: None})
            r.assess = lambda *a, **k: 2
            r.fix("basic:R2", "bug2", "- sh basic.sh")
            self.assertFalse(handoff.exists())
            self.assertFalse(design.exists())
            handoff.write_text("more stale handoff")
            design.write_text("more stale design")
            r.attempts["basic:R2"] = 4
            r.fix("basic:R2", "bug2", "- sh basic.sh")
            self.assertIn("basic:R2", r.stuck)
            self.assertFalse(handoff.exists())
            self.assertFalse(design.exists())

    def test_default_contexts_are_256k_and_assess_includes_task_excerpt(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, parallel=2)
            p = self._dummy_proxy()
            r.proxies = [p]
            (r.work / ".mihenk" / "task.md").write_text("UNIQUE_SPEC_MARKER_XYZ\n")
            seen = []

            def fake_call(role, workdir, message, title, level=None, slot=0, seat=0):
                seen.append(message)
                return "LEVEL: 0\nREASON: low guess\n"
            r.call = fake_call
            lvl = r.assess("worker", "Fix bug", "k1")
            self.assertEqual(lvl, 2)
            self.assertIn("UNIQUE_SPEC_MARKER_XYZ", seen[0])

            r.call = mihenk.Run.call.__get__(r, mihenk.Run)
            def check_ctx():
                r.in_parallel = True
                r.call("solver", r.work, "m", "t", level=2)
                self.assertEqual(p.context_limit, 262144)
                r.in_parallel = False
                r.call("worker", r.work, "m", "t", level=2)
                self.assertEqual(p.context_limit, 262144)
            self._with_fake_opencode(tmp, "echo ok\n", check_ctx)
            parsed = json.loads(r.ensure_model('{"providers": {"p": {"models": {"a": {}}}}}', "p/qwen4"))
            self.assertEqual(parsed["providers"]["p"]["models"]["qwen4"]["limit"]["context"], 262144)

    def test_dynamic_timeout_and_progress_and_level_floor(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            r.deadline = float("inf")
            p = self._dummy_proxy()
            p.usage["gen_seconds"] = 0.0
            r.proxies = [p]
            # No measurement yet -> base timeout
            mins, tps = r.role_timeout("solver", 0)
            self.assertIsNone(tps)
            self.assertEqual(mins, 45.0)
            # 40 tok/s -> 2.5x scale (45 * 2.5 = 112.5 min)
            p.usage["completion"] = 4000
            p.usage["gen_seconds"] = 100.0
            mins, tps = r.role_timeout("solver", 0)
            self.assertAlmostEqual(tps, 40.0, places=2)
            self.assertAlmostEqual(mins, 112.5, places=2)
            # Very slow 10 tok/s -> capped at MAX_TIMEOUT_SCALE (3.0x = 135 min)
            p.usage["completion"] = 1000
            p.usage["gen_seconds"] = 100.0
            mins, tps = r.role_timeout("solver", 0)
            self.assertAlmostEqual(mins, 135.0, places=2)
            # Fast 150 tok/s -> floor scale 1.0x (45 min)
            p.usage["completion"] = 15000
            p.usage["gen_seconds"] = 100.0
            mins, tps = r.role_timeout("solver", 0)
            self.assertAlmostEqual(mins, 45.0, places=2)
            # Explicit deadline still caps dynamic timeout
            r.deadline = mihenk.time.time() + 20 * 60
            p.usage["completion"] = 4000
            p.usage["gen_seconds"] = 100.0
            mins, _ = r.role_timeout("solver", 0)
            self.assertLessEqual(mins, 20.1)

            # Stage and progress reporting
            r.set_stage("build-and-test", 35, "2/4 jobs done")
            self.assertEqual(r.stage_name, "build-and-test")
            self.assertEqual(r.progress, 35)
            log_txt = (r.dir / "log.txt").read_text()
            self.assertIn("STAGE [ 35%] build-and-test — 2/4 jobs done", log_txt)
            ev = json.loads((r.dir / "events.jsonl").read_text().splitlines()[-1])
            self.assertEqual(ev["stage"], "build-and-test")
            self.assertEqual(ev["progress"], 35)

            # Role-specific job_factor and level-aware floor_budget
            r.deadline = float("inf")
            def check_budgets():
                r.call("tester", r.work, "m", "t", level=2)  # heavy +1 -> level 3
                self.assertEqual(p.job_cap, 12 * 16000)
                self.assertEqual(p.floor_budget, 3000)
                r.call("architect", r.work, "m", "t", level=3)  # heavy +1 -> level 4
                self.assertEqual(p.floor_budget, 4000)
            self._with_fake_opencode(tmp, "echo ok\n", check_budgets)

    def _overrun(self, second, max_tokens=None, tools=True):
        """One request whose first answer thinks without end. Returns (requests the server got, stream, proxy)."""
        import http.client
        import http.server
        import threading as _th
        got = []

        class Up(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                got.append(json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0)))))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    if len(got) == 1 or second == "thinks":
                        for i in range(40000):
                            self.wfile.write(b'data: {"choices":[{"delta":{"reasoning_content":"t%d "}}]}\n\n' % i)
                    else:
                        self.wfile.write(b'data: {"choices":[{"delta":{"content":"the answer"}}]}\n\n'
                                         b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                                         b'data: {"usage":{"prompt_tokens":7,"completion_tokens":3}}\n\ndata: [DONE]\n\n')
                except OSError:
                    pass
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Up)
        _th.Thread(target=srv.serve_forever, daemon=True).start()
        proxy = mihenk.BudgetProxy(f"http://127.0.0.1:{srv.server_address[1]}/v1")
        proxy.budget = 2000
        body = {"messages": [], "stream": True}
        if tools:
            body["tools"] = [{"type": "function", "function": {"name": "edit"}}]
        if max_tokens:
            body["max_tokens"] = max_tokens
        try:
            c = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=30)
            c.request("POST", "/v1/chat/completions", body=json.dumps(body))
            stream = c.getresponse().read()
            c.close()
            for _ in range(100):     # the proxy counts after the client has its last byte
                if proxy.job_used:
                    break
                mihenk.time.sleep(0.02)
        finally:
            for x in (proxy.server, srv):
                x.shutdown()
                x.server_close()
        return got, stream, proxy

    def test_thinking_over_the_budget_is_cut_and_asked_again_with_a_small_budget(self):
        got, stream, proxy = self._overrun("answers")
        self.assertEqual(len(got), 2)
        self.assertEqual(got[0]["reasoning_budget"], 2000)
        self.assertNotIn("tool_choice", got[0])
        self.assertNotIn("enable_thinking", got[1], "without thinking the model thinks in its visible text")
        self.assertEqual(got[1]["reasoning_budget"], mihenk.FLOOR_BUDGET)
        self.assertEqual(got[1]["tool_choice"], "required")
        for line in stream.splitlines():    # no event is torn where the second answer begins
            if line.startswith(b"data: {"):
                json.loads(line[6:])
        self.assertIn(b"the answer", stream)
        self.assertEqual(proxy.overruns, 1)
        self.assertEqual(proxy.usage["requests"], 1)
        self.assertGreater(proxy.job_used, 3500)
        self.assertLess(proxy.job_used, 9000)

    def test_second_overrun_ends_the_answer(self):
        got, stream, proxy = self._overrun("thinks", tools=False)
        self.assertEqual(len(got), 2)
        self.assertNotIn("tool_choice", got[1])
        self.assertIn(b"data: [DONE]", stream)
        self.assertEqual(proxy.overruns, 2)

    def test_overrun_limit_stays_under_the_output_limit(self):
        self.assertEqual(len(self._overrun("answers", max_tokens=1000)[0]), 2)
        self.assertLess(self._overrun("answers", max_tokens=1000)[2].job_used, 3400)

    def test_error_line_names_the_real_error(self):
        out = ("Build: cc -Wall -Werror kv.c\n> mihenk-worker\nthinking\n"
               "Error: Response still truncated after two output token limit continuations\n")
        self.assertEqual(mihenk.error_line(out),
                         "Error: Response still truncated after two output token limit continuations")
        self.assertEqual(mihenk.error_line("cc -Werror kv.c\nProviderError: gone\nbye\n"), "ProviderError: gone")
        self.assertEqual(mihenk.error_line("cc -Werror kv.c\nlast words"), "cc -Werror kv.c\nlast words")

    def test_proxy_aborts_empty_sse_stream_and_content_repeat_loop(self):
        import http.client
        import http.server
        import threading as _th

        mode = ["empty"]

        class Upstream(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                if mode[0] == "empty":
                    ev = b'data: {"choices":[{"delta":{"content":""}}]}\n\n'
                    for _ in range(400):
                        try:
                            self.wfile.write(ev)
                            self.wfile.flush()
                        except OSError:
                            return
                else:
                    unit = "This is a repeated answer sentence that loops forever. "
                    ev = f'data: {{"choices":[{{"delta":{{"content":{json.dumps(unit)}}}}}]}}\n\n'.encode()
                    for _ in range(130):
                        try:
                            self.wfile.write(ev)
                            self.wfile.flush()
                        except OSError:
                            return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        port = srv.server_address[1]
        _th.Thread(target=srv.serve_forever, daemon=True).start()
        proxy = mihenk.BudgetProxy(f"http://127.0.0.1:{port}/v1")
        proxy.budget = 8000
        try:
            # 1. Empty SSE stream aborted after 256 chunks
            c = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=10)
            c.request("POST", "/v1/chat/completions", body=b'{"messages":[]}', headers={"Content-Type": "application/json"})
            body = c.getresponse().read()
            c.close()
            self.assertIn(b"data: [DONE]", body)
            self.assertGreaterEqual(proxy.empty_streams, 1)

            # 2. Content repeat loop aborted and sets loop_detected
            mode[0] = "loop"
            c = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=10)
            c.request("POST", "/v1/chat/completions", body=b'{"messages":[]}', headers={"Content-Type": "application/json"})
            body = c.getresponse().read()
            c.close()
            self.assertIn(b"data: [DONE]", body)
            self.assertTrue(proxy.loop_detected)
        finally:
            proxy.server.shutdown()
            proxy.server.server_close()
            srv.shutdown()
            srv.server_close()



def failing_base(r, script="echo 'FAILED: R1 a'; echo 'PASSED 0/1'\n"):
    """A workspace whose basic test runs sol.sh, committed, with one failing rule."""
    (r.work / "basic.sh").write_text("sh sol.sh\n")
    (r.work / "sol.sh").write_text(script)
    mihenk.git(r.work, "add", "-A")
    mihenk.git(r.work, "commit", "-qm", "base")


class Version4Tests(unittest.TestCase):
    """Plan items of version 4.0 (mihenk_iyilestirme_plani.md)."""

    # 1.1 architect isolation
    def test_architect_works_in_a_copy_and_only_its_design_comes_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            failing_base(r)
            before_sol = (r.work / "sol.sh").read_text()

            def architect(w, msg):
                (w / "probe_arch.sh").write_text("debug\n")        # scratch file through the shell
                (w / "sol.sh").write_text("echo 'PASSED 1/1'\n")   # a change through cp/python
                (w / ".mihenk" / "design-change.md").write_text("CAUSE: X. CHANGE: Y.\n")
            fake = Fake(r, {"architect": architect})
            r.call = fake
            r.assess = lambda *a, **k: 1
            r.attempts["basic:R1"] = 2
            r.fix("basic:R1", "bug", "- sh basic.sh")
            arch = [s for s in fake.seen if s["role"] == "architect"][0]
            self.assertNotEqual(arch["workdir"], r.work)
            self.assertEqual(arch["deliverable"], arch["workdir"] / ".mihenk" / "design-change.md")
            self.assertFalse(arch["workdir"].exists(), "the architect's copy is removed")
            self.assertFalse((r.work / "probe_arch.sh").exists())
            self.assertEqual((r.work / "sol.sh").read_text(), before_sol)
            self.assertIn("CAUSE: X", (r.work / ".mihenk" / "design-change.md").read_text())
            worker = [s for s in fake.seen if s["role"] == "worker"][0]
            self.assertIn("Apply the design change", worker["message"])

    def test_stopped_architect_leaves_a_draft_for_the_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            failing_base(r)
            fake = Fake(r, {"architect_out": "x" * 9000 + "ROOT CAUSE FOUND: compaction drops the tail\n"
                                              "[mihenk: architect stopped after 60 minutes]"})
            r.call = fake
            r.assess = lambda *a, **k: 1
            r.attempts["basic:R1"] = 2
            r.fix("basic:R1", "bug", "- sh basic.sh")
            design = (r.work / ".mihenk" / "design-change.md").read_text()
            self.assertTrue(design.startswith(mihenk.DRAFT_MARK))
            self.assertIn("ROOT CAUSE FOUND", design)
            self.assertLess(len(design), 8600)
            worker = [s for s in fake.seen if s["role"] == "worker"][0]
            self.assertIn("draft", worker["message"])
            self.assertIn("as soon as you know the cause",
                          (Path(mihenk.__file__).parent / "agents" / "mihenk-architect.md").read_text())

    def test_architect_without_its_file_gets_a_short_follow_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            failing_base(r)

            def architect(w, msg):
                if "earlier architect session" in msg:
                    (w / ".mihenk" / "design-change.md").write_text("CAUSE: X. CHANGE: Y.\n")
            fake = Fake(r, {"architect": architect, "architect_out": "ROOT CAUSE FOUND: the tail is dropped"})
            r.call = fake
            r.assess = lambda *a, **k: 1
            r.attempts["basic:R1"] = 2
            r.fix("basic:R1", "bug", "- sh basic.sh")
            arch = [s for s in fake.seen if s["role"] == "architect"]
            self.assertEqual(len(arch), 2)
            self.assertIn("ROOT CAUSE FOUND", arch[1]["message"])
            self.assertEqual(arch[1]["limit"], 15.0)
            self.assertIsNone(arch[1]["deliverable"], "the follow-up is not extended")
            design = (r.work / ".mihenk" / "design-change.md").read_text()
            self.assertEqual(design, "CAUSE: X. CHANGE: Y.\n", "the file, not a draft")

    def test_no_follow_up_when_it_cannot_help(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            r.deadline = float("inf")
            self.assertEqual(r.rescue_left("text"), 15.0)
            self.assertEqual(r.rescue_left("  "), 0.0)
            r.last_call_failed = True
            self.assertEqual(r.rescue_left("text"), 0.0)
            r.last_call_failed = False
            r.cfg["role_rescue"] = False
            self.assertEqual(r.rescue_left("text"), 0.0)
            r.cfg["role_rescue"] = True
            r.deadline = mihenk.time.time() + 600
            self.assertEqual(r.rescue_left("text"), 0.0)

    # 1.6 budget-based time limit and extensions
    def test_architect_time_limit_follows_its_thinking_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            r.deadline = float("inf")
            p = ResilienceAndLevelTests._dummy_proxy(None)
            p.usage["completion"], p.usage["gen_seconds"] = 10000, 100.0     # 100 tok/s
            r.proxies = [p]
            self.assertAlmostEqual(r.role_timeout("architect", 0)[0], 30.0)
            # level 4: 6 x 32000 tokens at 100 tok/s = 32 min, x1.5 = 48 min
            self.assertAlmostEqual(r.role_timeout("architect", 0, 4)[0], 48.0)
            self.assertAlmostEqual(r.role_timeout("architect", 0, 1)[0], 30.0)   # budget below the fixed limit
            self.assertAlmostEqual(r.role_timeout("solver", 0, 4)[0], 45.0)      # not a budget role
            r.cfg["budget_timeout_roles"] = []
            self.assertAlmostEqual(r.role_timeout("architect", 0, 4)[0], 30.0)
            r.deadline = mihenk.time.time() + 20 * 60
            self.assertLessEqual(r.role_timeout("architect", 0, 4)[0], 20.1)

    def test_active_architect_without_its_file_is_extended_up_to_the_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, architect_max_minutes=0.05, retry_delay=0.0)
            r.deadline = float("inf")
            r.role_timeout = lambda role, slot=0, level=None: (0.02, None)    # 1.2 s
            old_step = mihenk.EXTEND_STEP_MIN
            mihenk.EXTEND_STEP_MIN = 0.015                                     # 0.9 s
            script = "i=0; while [ $i -lt 100 ]; do echo tick; sleep 0.1; i=$((i+1)); done\n"
            deliverable = r.work / ".mihenk" / "design-change.md"
            try:
                def act():
                    t = mihenk.time.time()
                    out = r.call("architect", r.work, "m", "arch", level=3, deliverable=deliverable)
                    self.assertIn("stopped after", out)
                    long_run = mihenk.time.time() - t
                    deliverable.write_text("written\n")
                    t = mihenk.time.time()
                    r.call("architect", r.work, "m", "arch2", level=3, deliverable=deliverable)
                    short_run = mihenk.time.time() - t
                    return long_run, short_run
                long_run, short_run = ResilienceAndLevelTests._with_fake_opencode(None, tmp, script, act)
            finally:
                mihenk.EXTEND_STEP_MIN = old_step
            log = (r.dir / "log.txt").read_text()
            self.assertEqual(log.count("architect extended"), 2, log)   # 1.2 + 0.9 + 0.9 = 3.0 s = 0.05 min cap
            self.assertGreater(long_run, 2.5)
            self.assertLess(long_run, 6.0)
            self.assertLess(short_run, 2.5)

    # 1.2 workspace cleanup
    def test_clean_untracked_removes_scratch_files_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            for f in ("probe1.sh", "dbg/x.txt", ".mihenk/notes.md", "breaker_3.sh", "test_mihenk.sh",
                      "harness_mihenk.sh", "model_mihenk.sh", "model2_mihenk.sh"):
                (r.work / f).parent.mkdir(parents=True, exist_ok=True)
                (r.work / f).write_text("x\n")
            removed = r.clean_untracked()
            self.assertEqual(sorted(removed), ["dbg/x.txt", "probe1.sh"])
            for f in (".mihenk/notes.md", "breaker_3.sh", "test_mihenk.sh", "harness_mihenk.sh", "sol.sh"):
                self.assertTrue((r.work / f).exists(), f)

    def test_fix_removes_what_the_worker_left(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            failing_base(r)
            (r.work / "old_probe.sh").write_text("left by an earlier role\n")

            def worker(w, msg):
                self.assertFalse((w / "old_probe.sh").exists(), "cleaned before the worker starts")
                (w / "kv_fixdbg.sh").write_text("debug copy\n")
                (w / "sol.sh").write_text("echo 'PASSED 1/1'\n")
            r.call = Fake(r, {"worker": worker})
            r.assess = lambda *a, **k: 1
            r.fix("basic:R1", "bug", "- sh basic.sh")
            self.assertFalse((r.work / "kv_fixdbg.sh").exists())
            self.assertIn("PASSED 1/1", (r.work / "sol.sh").read_text())

    # 1.4 orphaned test processes
    def test_timed_out_command_kills_its_whole_process_group(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / "pid"
            with self.assertRaises(mihenk.subprocess.TimeoutExpired):
                mihenk.run_cmd(f"sleep 30 & echo $! > {pidfile}; wait", cwd=tmp, timeout=1)
            pid = int(pidfile.read_text())

            def alive():
                try:
                    st = Path(f"/proc/{pid}/stat").read_text()
                except OSError:
                    return False
                return st.rsplit(")", 1)[1].split()[0] != "Z"
            for _ in range(40):
                if not alive():
                    break
                mihenk.time.sleep(0.05)
            self.assertFalse(alive(), "the background test binary must not outlive its timeout")
            p = mihenk.run_cmd("echo out; echo err >&2; exit 3", cwd=tmp, timeout=5)
            self.assertEqual((p.returncode, p.stdout.strip(), p.stderr.strip()), (3, "out", "err"))
            self.assertFalse(any("subprocess.run(" in line and "shell=True" in line
                                 for line in Path(mihenk.__file__).read_text().splitlines()))

    def test_external_score_logs_time_and_repeats(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, score_repeat=2)
            r.score_cmd = "echo 'checks 30/40'"
            r.external_score(r.work, "after fix")
            line = [x for x in (r.dir / "log.txt").read_text().splitlines() if "external score" in x][-1]
            self.assertEqual(line.count("checks 30/40 ("), 2, line)
            self.assertIn(" s) | checks", line)

    # 2.3 time budget
    def test_perf_budget_turns_a_slow_test_into_a_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, perf_budget={"basic": 0.3})
            (r.work / "basic.sh").write_text("sleep 0.6; echo 'PASSED 1/1'\n")
            p, t_, fails = r.score(r.work)
            self.assertIn("perf:basic", [k for k, _ in fails])
            self.assertIn("time budget is 0.3 s", dict(fails)["perf:basic"])
            r.cfg["perf_budget"] = 5
            p, t_, fails = r.score(r.work)
            self.assertEqual(fails, [])
            r.cfg["perf_budget"] = {"breaker_*": 0.1}
            self.assertIsNone(r.perf_budget("basic"))
            self.assertEqual(r.perf_budget("breaker_2"), 0.1)

    # 1.7 checkpoint and resume
    def test_checkpoint_is_atomic_and_resume_restores_the_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            r.cache_root = r.dir / "cache"
            failing_base(r)
            r.attempts = {"basic:R1": 3}
            r.stuck = {"basic:R9"}
            r.level = {"basic:R1": 3}
            r.extra_bugs = [("probe:1", "text")]
            r.breaker_round, r.clean_rounds = 3, 1
            r.breaker_bugs, r.breaker_stuck_streak = {"breaker_2:R4"}, 1
            r.worker_calls = 7
            r.t0 = mihenk.time.time() - 600
            r.save_state("loop")
            st = json.loads((r.dir / "state.json").read_text())
            self.assertFalse((r.dir / "state.json.tmp").exists())
            self.assertEqual(st["state_version"], mihenk.STATE_VERSION)
            self.assertEqual(st["mihenk_version"], mihenk.MIHENK_VERSION)
            self.assertEqual(st["phase"], "loop")
            for k in ("attempts", "stuck", "disputed", "validated", "level", "extra_bugs", "extra_meta",
                      "active_bug", "vote_log", "goal_checked", "worker_calls", "plan", "known_totals",
                      "clean_rounds", "breaker_round", "net_errors", "head", "elapsed_minutes", "args", "driver"):
                self.assertIn(k, st)
            head = st["head"]
            # the run stops in the middle of a worker: a changed source, a scratch file and a stray commit
            (r.work / "sol.sh").write_text("half-done edit\n")
            (r.work / "probe9.sh").write_text("scratch\n")
            (r.work / "basic.sh").write_text("sh sol.sh # later\n")
            mihenk.git(r.work, "commit", "-qam", "after checkpoint")
            st["driver"] = "older"
            (r.dir / "state.json").write_text(json.dumps(st))

            r2 = mihenk.Run.from_state(r.dir)
            r2.cache_root = r2.dir / "cache"
            r2.phase_ambiguity = lambda: None      # never a real role in a unit test
            calls = []
            r2.setup = lambda resume=False: calls.append(("setup", resume))
            r2.loop = lambda: calls.append(("loop", r2.breaker_round, r2.worker_calls))
            r2.finish = lambda: calls.append(("finish",))
            r2.resume()
            self.assertEqual(calls, [("setup", True), ("loop", 3, 7), ("finish",)])
            self.assertEqual(mihenk.git(r2.work, "rev-parse", "HEAD").strip(), head)
            self.assertNotIn("half-done", (r2.work / "sol.sh").read_text())
            self.assertFalse((r2.work / "probe9.sh").exists())
            self.assertEqual(r2.attempts, {"basic:R1": 3})
            self.assertEqual(r2.stuck, {"basic:R9"})
            self.assertEqual(r2.extra_bugs, [("probe:1", "text")])
            self.assertEqual((r2.clean_rounds, r2.breaker_stuck_streak), (1, 1))
            self.assertEqual(r2.breaker_bugs, {"breaker_2:R4"})
            self.assertAlmostEqual(mihenk.time.time() - r2.t0, 600, delta=30)
            self.assertIn("driver or role files changed", r2.resume_notes[-1])
            self.assertIn("resumed at minute 10", (r2.dir / "log.txt").read_text())
            with self.assertRaises(SystemExit):
                mihenk.Run.from_state(Path(tmp) / "nowhere")

    def test_loop_checkpoints_every_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            r.deadline = float("inf")
            r.worker_calls = r.max_worker_calls
            r.loop()
            st = json.loads((r.dir / "state.json").read_text())
            self.assertEqual((st["phase"], st["worker_calls"]), ("loop", r.max_worker_calls))

    def test_resume_note_reaches_the_final_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            r.resume_notes = ["resumed at minute 90 from phase loop"]
            fake = Fake(r, {})
            r.call = fake
            r.final_report(1, 1, [])
            self.assertIn("resumed at minute 90", fake.seen[-1]["message"])

    # 2.2 reader
    def test_reader_lists_ambiguities_and_roles_get_a_check_per_item(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            r.cache_root = r.dir / "cache"
            self.assertTrue(r.plan.get("ambiguity"))
            self.assertEqual(r.ambiguity_note("tester"), "")

            def reader(w, msg):
                (w / ".mihenk" / "ambiguities.md").write_text("### A1. limit\nSentence: \"at most 8\"\n")
                (w / "sol.sh").write_text("reader must not change this\n")
                (w / "note.txt").write_text("scratch\n")
            r.call = Fake(r, {"reader": reader})
            r.phase_ambiguity()
            self.assertEqual((r.work / "sol.sh").read_text(), "# stub\n")
            self.assertFalse((r.work / "note.txt").exists())
            self.assertIn(".mihenk/ambiguities.md", mihenk.git(r.work, "ls-files"))
            self.assertIn("distinguishing check", r.ambiguity_note("tester"))
            self.assertIn("supports", r.solver_message("a"))
            self.assertIn("ambiguities.md", r.ambiguity_note("modeler"))
            self.assertIn("reader listed 1", (r.dir / "log.txt").read_text())
            self.assertIn("reader", mihenk.ROLE_TIMEOUT)
            self.assertIn("reader", mihenk.ROLE_START)
            self.assertIn("reader", mihenk.ROLE_MIN)
            agents = Path(mihenk.__file__).parent / "agents"
            self.assertIn(".mihenk/ambiguities.md", (agents / "mihenk-reader.md").read_text())
            self.assertIn(".mihenk/ambiguities.md", (agents / "mihenk-modeler.md").read_text())

    # 2.4 breaker cut-off
    def test_breaker_rounds_stop_after_two_unfixable_breaker_bugs(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            failing_base(r)
            r.call = Fake(r, {})
            r.t0 = mihenk.time.time()
            r.breaker_bugs = {"breaker_1:R1", "breaker_2:R2"}
            self.assertFalse(r.breakers_exhausted())
            for key in ("breaker_1:R1", "breaker_2:R2"):
                r.attempts[key] = 4
                r.fix(key, "bug", "- sh basic.sh")
            self.assertEqual(r.breaker_stuck_streak, 2)
            self.assertTrue(r.breakers_exhausted())
            r.breaker_stuck_streak = 0
            r.cfg["breaker_max_minutes"] = 5
            r.breaker_started = -10.0
            self.assertTrue(r.breakers_exhausted())
            self.assertIn("breaker_max_minutes", (r.dir / "log.txt").read_text())

    # 2.6, 2.1, version
    def test_output_reserve_single_model_warning_and_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, model="srv/m#low", model_parallel="srv/m#par", second_model=None)
            parsed = json.loads(r.ensure_model('{"providers": {"p": {"models": {"a": {}}}}}', "p/qwen4"))
            self.assertEqual(parsed["providers"]["p"]["models"]["qwen4"]["limit"]["output"], 32768)
            r.warn_single_model()
            self.assertIn("every role runs on one model", (r.dir / "log.txt").read_text())
            r.cfg["role_models"] = {"modeler": "other/n"}
            (r.dir / "log.txt").write_text("")
            r.warn_single_model()
            self.assertNotIn("one model", (r.dir / "log.txt").read_text())
            self.assertEqual(mihenk.MIHENK_VERSION, "5.0.6")
            root = Path(mihenk.__file__).parent
            self.assertIn("Version 5.0.6", (root / "README.md").read_text())
            self.assertIn("steps: 120", (root / "agents" / "mihenk-worker.md").read_text())
            self.assertIn("steps: 90", (root / "agents" / "mihenk-architect.md").read_text())
            self.assertIn("steps: 90", (root / "agents" / "mihenk-juror.md").read_text())
            self.assertGreaterEqual(mihenk.ROLE_TIMEOUT["worker"], 55)
            self.assertGreaterEqual(mihenk.ROLE_TIMEOUT["juror"], 35)
            self.assertNotIn("65536", (root / "colab" / "connect.sh").read_text())
            self.assertIn("Save the first version", (root / "agents" / "mihenk-modeler.md").read_text())


class Version41Tests(unittest.TestCase):
    """Gaps found in run 20261214 (mihenk 4.1)."""

    def test_unreachable_model_server_stops_the_run_resumably_and_a_live_one_passes(self):
        import http.server
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, upstream_wait_minutes=0.01, upstream_poll_seconds=0.1)
            r.deadline = float("inf")
            r.refresh_upstream = lambda: False
            r.upstream_url = "http://127.0.0.1:9/v1"              # nothing listens on the discard port
            self.assertFalse(r.upstream_ok())
            with self.assertRaises(SystemExit) as cm:
                r.wait_upstream("worker")
            self.assertIn("resume", str(cm.exception.code))
            self.assertIn("does not answer", (r.dir / "log.txt").read_text())

            class Up(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(200 if self.path == "/health" else 404)
                    self.end_headers()
                    self.wfile.write(b'{"status": "ok"}')

                def log_message(self, *a):
                    pass
            srv = http.server.HTTPServer(("127.0.0.1", 0), Up)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                r.upstream_url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
                self.assertTrue(r.upstream_ok())
                r.wait_upstream("worker")                            # returns at once
            finally:
                srv.shutdown()
                srv.server_close()

    def test_signal_stops_running_roles_and_points_to_resume(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            p = mihenk.subprocess.Popen(["sh", "-c", "sleep 30 & sleep 30"], start_new_session=True)
            r.running[0] = p
            (r.dir / "state.json").write_text("{}")
            with self.assertRaises(SystemExit) as cm:
                r.stop_on_signal(15, None)
            self.assertIn("resume", str(cm.exception.code))
            p.wait(timeout=5)
            with self.assertRaises(ProcessLookupError):
                os.killpg(p.pid, 0)

    def test_scorer_without_sandbox_is_warned_about(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            r.score_cmd, r.sandbox = "bash scorer.sh {dir}", False
            r.warn_unsandboxed_scorer()
            self.assertIn("without --sandbox", (r.dir / "log.txt").read_text())
            (r.dir / "log.txt").write_text("")
            r.sandbox = True
            r.warn_unsandboxed_scorer()
            self.assertNotIn("without --sandbox", (r.dir / "log.txt").read_text())

    def test_even_breaker_rounds_audit_the_specification(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            fake = Fake(r, {})
            r.call = fake
            r.phase_breaker(1)
            r.phase_breaker(2)
            r.cfg["breaker_audit"] = False
            r.phase_breaker(4)
            msgs = [s["message"] for s in fake.seen if s["role"] == "breaker"]
            self.assertNotIn("specification audit", msgs[0])
            self.assertIn("specification audit", msgs[1])
            self.assertNotIn("specification audit", msgs[2])
            self.assertIn("specification audit", (Path(mihenk.__file__).parent / "agents" / "mihenk-breaker.md").read_text())

    def test_resume_runs_the_reader_when_its_list_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            r.cache_root = r.dir / "cache"
            r.t0 = mihenk.time.time()
            r.save_state("loop")
            r2 = mihenk.Run.from_state(r.dir)
            calls = []
            r2.setup = lambda resume=False: None
            r2.phase_ambiguity = lambda: calls.append("reader")
            r2.loop = lambda: calls.append("loop")
            r2.finish = lambda: None
            r2.resume()
            self.assertEqual(calls, ["reader", "loop"])


class SlotTests(unittest.TestCase):
    """2 slots (a desktop GPU with 2 x 256K) and 3 slots (Colab with 3 x 256K) both work."""

    def _server(self, routes):
        import http.server
        import threading

        class Up(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = routes.get(self.path)
                self.send_response(200 if body is not None else 404)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode() if body is not None else b"no")

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), Up)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv

    def test_slot_count_follows_config_server_and_auto(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            srv = self._server({"/props": {"total_slots": 2}, "/health": {"status": "ok"}})
            try:
                r.upstream_url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
                self.assertEqual(r.server_slots(), 2)
                r.cfg["parallel"] = 3
                self.assertEqual(r.slot_count(), 2)                  # the server has only 2
                self.assertIn("using 2", (r.dir / "log.txt").read_text())
                r.cfg["parallel"] = 2
                self.assertEqual(r.slot_count(), 2)
                r.cfg["parallel"] = "auto"
                self.assertEqual(r.slot_count(), 2)
            finally:
                srv.shutdown()
                srv.server_close()
            srv = self._server({"/health": {"status": "ok", "max_running": 3}})
            try:
                r.upstream_url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
                self.assertEqual(r.slot_count(), 3)                  # auto
                r.cfg["parallel"] = 3
                self.assertEqual(r.slot_count(), 3)
            finally:
                srv.shutdown()
                srv.server_close()
            r.upstream_url = None                                    # no server info: the config decides
            r.cfg["parallel"] = "auto"
            self.assertEqual(r.slot_count(), 2)
            r.cfg["parallel"] = 3
            self.assertEqual(r.slot_count(), 3)

    def test_heavy_build_phase_finishes_on_two_and_three_slots(self):
        import threading
        import time
        for slots in (2, 3):
            with tempfile.TemporaryDirectory() as tmp:
                r = make_run(tmp)
                r.homes = [r.dir / f"home{k}" for k in range(slots)]
                active, peak, done, lock = [], [0], [], threading.Lock()

                def job(slot, name):
                    with lock:
                        active.append(slot)
                        peak[0] = max(peak[0], len(active))
                        self.assertEqual(len(set(active)), len(active))
                    time.sleep(0.05)
                    with lock:
                        active.remove(slot)
                        done.append(name)
                    return name
                names = ["tester", "modeler", "solver a", "solver b"]
                out = r.parallel([(job, {"name": n}) for n in names])
                self.assertEqual(out, names)
                self.assertEqual(sorted(done), sorted(names))
                self.assertEqual(peak[0], slots)


class Version42Tests(unittest.TestCase):
    """Gaps found in run 20261215 (mihenk 4.2)."""

    def _chat_server(self, state):
        """A model server; state["down"] makes it answer like a tunnel whose server is gone."""
        import http.server
        import threading

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code, body):
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._send(530 if state.get("down") else 200, b'{"status": "ok"}')

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                state.setdefault("posts", []).append(self.path)
                if state.get("cut"):          # the answer breaks off in the middle
                    self.send_response(200)
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    self.wfile.write(b"5\r\nhel")
                    self.wfile.flush()
                    self.close_connection = True
                    return
                if state.get("down"):
                    self._send(530, b"gone")
                else:
                    self._send(state.get("code", 200), b'{"usage": {"completion_tokens": 3, "prompt_tokens": 5}}')
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}/v1"

    def _post(self, port, timeout=20):
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions", b'{"messages": []}',
                                     {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()

    def _user_config(self, tmp, url):
        """A home directory whose OpenCode config points at url."""
        import unittest.mock
        home = Path(tmp) / "userhome"
        f = home / ".config" / "opencode" / "opencode.jsonc"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text('{\n  "provider": {\n    "colab": {\n      "options": {"baseURL": "%s"},\n'
                     '      "models": {}\n    }\n  }\n}\n' % url)
        patcher = unittest.mock.patch.object(mihenk.Path, "home", staticmethod(lambda: home))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_accepted_fix_is_not_reopened_by_the_words_design_question(self):
        for text, want in (("No `DESIGN QUESTION:`.", False), ("`DESIGN QUESTION:` none", False),
                           ("DESIGN QUESTION:\n\nAll tests pass", False),
                           ("- DESIGN QUESTION: the log has no room for markers", True),
                           ("**DESIGN QUESTION:** recovery cannot tell A from B", True)):
            self.assertEqual(bool(mihenk.DESIGN_QUESTION.search("cause: x\n" + text)), want, text)
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            r.call = Fake(r, {"worker": lambda w, m: (w / "sol.sh").write_text("fixed\n"),
                              "worker_out": "DESIGN QUESTION: should this be redesigned?"})
            r.assess = lambda *a, **k: 2
            r.goal_verdict = lambda: ("DONE", "")
            r.extra_bugs = [("goal", "something is missing")]
            r.fix("goal", "something is missing", "")
            self.assertIsNone(r.attempts.get("goal"), "the accepted fix closes the bug")

    def test_proxy_holds_a_request_until_the_server_is_back_at_a_new_address(self):
        import threading
        import time
        with tempfile.TemporaryDirectory() as tmp:
            old, new = {"down": True}, {}
            old_url, new_url = self._chat_server(old), self._chat_server(new)
            self._user_config(tmp, old_url)
            r = make_run(tmp, model="colab/qwen4", upstream_poll_seconds=0.1)
            r.upstream_url = old_url
            px = mihenk.BudgetProxy(old_url, hold_seconds=30)
            self.addCleanup(px.server.server_close)
            self.addCleanup(px.server.shutdown)
            r.proxies = [px]
            got = []
            th = threading.Thread(target=lambda: got.append(self._post(px.port)))
            th.start()
            end = time.time() + 10
            while px.outage_since is None and time.time() < end:
                time.sleep(0.02)
            r.watch_outage(px, "worker", None)
            self.assertFalse(got, "the request is held, not failed")
            self.assertIn("went away while worker was running (HTTP 530)", (r.dir / "log.txt").read_text())
            self._user_config(tmp, new_url)                 # connect.sh wrote the new address
            time.sleep(0.15)
            r.watch_outage(px, "worker", None)
            th.join(10)
            self.assertEqual(got[0][0], 200)
            self.assertEqual(new["posts"], ["/v1/chat/completions"])
            self.assertEqual((r.upstream_url, px.outage_since), (new_url, None))
            self.assertGreater(px.paused(), 0.1)
            self.assertIn("worker continues", (r.dir / "log.txt").read_text())

    def test_proxy_passes_other_errors_on_and_never_hangs_on_a_broken_answer(self):
        import http.client
        import urllib.error
        state = {"code": 500}
        px = mihenk.BudgetProxy(self._chat_server(state), hold_seconds=30)
        self.addCleanup(px.server.server_close)
        self.addCleanup(px.server.shutdown)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self._post(px.port)
        self.assertEqual((cm.exception.code, px.outages), (500, 0))
        state["cut"] = True
        with self.assertRaises((http.client.HTTPException, ConnectionError)):
            self._post(px.port, timeout=10)                  # a socket timeout here would mean the client hung
        self.assertEqual(px.outages, 1)

    def test_long_outage_stops_the_run_resumably(self):
        with tempfile.TemporaryDirectory() as tmp:
            url = self._chat_server({"down": True})
            self._user_config(tmp, url)
            r = make_run(tmp, model="colab/qwen4", upstream_poll_seconds=0, upstream_wait_minutes=0)
            r.upstream_url = url
            px = types.SimpleNamespace(outage_since=mihenk.time.time() - 5, outage_logged=False, last_probe=0.0,
                                       last_error="HTTP 530")
            p = mihenk.subprocess.Popen(["sleep", "30"], start_new_session=True)
            with self.assertRaises(SystemExit) as cm:
                r.watch_outage(px, "worker", p)
            self.assertIn("resume", cm.exception.code)
            self.assertNotEqual(p.wait(timeout=5), 0)

    def test_role_that_ended_because_of_the_network_keeps_its_retry(self):
        import os
        import unittest.mock
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, retry_delay=0)
            for h in r.homes:
                h.mkdir(exist_ok=True)
            bindir = Path(tmp) / "bin"
            bindir.mkdir()
            n = Path(tmp) / "n"
            # fails three times, then works: two network failures and one ordinary retry
            (bindir / "opencode").write_text(f"#!/bin/sh\necho x >> {n}\n[ $(wc -l < {n}) -ge 4 ] && echo fine && exit 0\n"
                                             f"echo error: no\nexit 1\n")
            (bindir / "opencode").chmod(0o755)
            oks = iter([True, False, False, True, True])     # before the start, then after each failure
            r.upstream_ok = lambda: next(oks, True)
            r.wait_upstream = lambda role: None
            next(oks)
            with unittest.mock.patch.dict(os.environ, {"PATH": f"{bindir}:{os.environ['PATH']}"}):
                out = r.call("worker", r.work, "job", "worker x")
            self.assertIn("fine", out)
            self.assertEqual((r.dir / "log.txt").read_text().count("not counted as an attempt"), 2)

    def test_resume_keeps_the_stage_and_hands_on_the_interrupted_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            r.set_stage("fix-bugs", 74)
            r.breaker_log = ["round 1 (free search): nothing found"]
            r.save_state("loop")
            (r.work / "sol.sh").write_text("# half a fix\n")       # the worker was editing when the run stopped
            r2 = mihenk.Run.from_state(r.dir)
            r2.setup = lambda resume=False: None
            r2.phase_ambiguity = lambda: None
            r2.loop = r2.finish = lambda: None
            r2.resume()
            st = json.loads((r.dir / "state.json").read_text())
            self.assertEqual((st["stage"], st["progress"], st["breaker_log"]), ("fix-bugs", 74, r.breaker_log))
            self.assertEqual((r.work / "sol.sh").read_text(), "# stub\n")
            self.assertIn("+# half a fix", (r.dir / "interrupted.patch").read_text())
            seen = []
            r2.call = Fake(r2, {"worker": lambda w, m: seen.append((w / ".mihenk" / "handoff.md").read_text())})
            r2.assess = lambda *a, **k: 2
            r2.fix("breaker_1:R1", "x", "")
            self.assertIn("+# half a fix", seen[0])
            self.assertIn("never tested", seen[0])

    def test_free_breaker_rounds_start_from_different_sections(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / ".mihenk" / "task.md").write_text(
                "# Job\n## Flash\n## API\n```\n## not a heading\n```\n## Steps\n## Power loss\n## Wear\n")
            self.assertEqual([r.breaker_focus(n) for n in range(1, 7)],
                             [[], [], ["Flash", "API", "Steps"], [], ["Power loss", "Wear"], []])
            fake = Fake(r, {})
            r.call = fake
            for n in (1, 2, 3):
                r.phase_breaker(n)
            msgs = [s["message"] for s in fake.seen if s["role"] == "breaker"]
            self.assertNotIn("Start from these sections", msgs[0])
            self.assertIn("Flash; API; Steps", msgs[2])
            self.assertIn("round 2 (rule-by-rule round): nothing found", msgs[2])
            r.cfg["breaker_focus"] = False
            self.assertEqual(r.breaker_focus(3), [])

    def test_cut_off_breaker_gets_a_follow_up_that_secures_its_finding(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            r.validate = lambda k, t: True
            seen = []

            def call(role, workdir, message, title, level=None, slot=0, limit=None, seat=0):
                seen.append((title, limit, message))
                if "follow-up" in title:
                    (r.work / "breaker_6b.sh").write_text("echo 'FAILED: R9 x'; echo 'PASSED 0/1'; exit 1\n")
                    r.last_call = {"capped": False, "timed_out": False}
                    return "BUG FOUND"
                (r.work / "breaker_6.sh").write_text("echo 'PASSED 5/5'\n")
                (r.work / "b6_scratch.c").write_text("x")
                r.last_call = {"capped": True, "timed_out": False}
                return "the deleted key comes back after 345 commits"
            r.call = call
            self.assertTrue(r.phase_breaker(6))
            self.assertEqual(r.breaker_bugs, {"breaker_6b:R9"})
            self.assertEqual(seen[1][:2], ("breaker 6 follow-up", 15.0))
            self.assertIn("345 commits", seen[1][2])
            self.assertIn("b6_scratch.c", seen[1][2])
            # a breaker that finished by itself and found nothing costs no follow-up
            seen.clear()

            def clean(role, workdir, message, title, level=None, slot=0, limit=None, seat=0):
                seen.append(title)
                r.last_call = {"capped": False, "timed_out": False}
                return "`NO BUG FOUND`: tried a, b"
            r.call = clean
            r.phase_breaker(7)
            self.assertEqual(seen, ["breaker 7"])

    def test_solver_that_fails_the_basic_test_leaves_the_vote(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "basic.sh").write_text("sh sol.sh\n")
            r.prepare_solvers()
            (r.dir / "sol_a" / "sol.sh").write_text("exit 0\n")
            (r.dir / "sol_b" / "sol.sh").write_text("exit 1\n")
            voted = []
            r.vote = lambda: voted.append((r.dir / "sol_b").exists())
            r.plan["cross"] = False
            r.cross_check = lambda *a: None
            r.distinguish = lambda best: self.fail("nothing to compare")
            r.evaluate_solvers(("a", "b"))
            self.assertEqual(voted, [False])
            self.assertTrue((r.dir / "dropped_sol_b").exists())
            self.assertEqual((r.work / "sol.sh").read_text(), "exit 0\n")

    def test_server_line_shows_experts_in_vram(self):
        metrics = {"engine": {"version": "Basalt 1", "quant": "NVFP4", "kv": "int8", "batch_slots": 3,
                              "expert_slots": 9731, "expert_total": 10240},
                   "totals": {"prompt": 3000, "reused": 1000, "prompt_ms": 1000, "written": 90, "decode_ms": 1000},
                   "hardware_static": {"gpus": [{"name": "NVIDIA L4"}]}}
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            srv = SlotTests._server(self, {"/metrics": metrics})
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            r.upstream_url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
            r.log_server()
            log = (r.dir / "log.txt").read_text()
            self.assertIn("experts in VRAM 9731/10240", log)
            self.assertIn("prefill 2000 tok/s (uncached), decode 90 tok/s", log)
            r.upstream_url = "http://127.0.0.1:9/v1"
            r.log_server()                                   # no such endpoint: no line, no error
            self.assertEqual((r.dir / "log.txt").read_text(), log)


class Version43Tests(unittest.TestCase):
    """The harness of run 20261215 armed faults that never happened (mihenk 4.3)."""

    def test_faults_that_never_fire_go_back_to_the_tester(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            t = r.work / "test_mihenk.sh"
            t.write_text("echo 'FAULTS single armed=4 fired=4'\necho 'FAULTS sweep armed=5 fired=0'\necho 'PASSED 3/3'\n")
            r.stage()
            mihenk.git(r.work, "add", "-A")
            mihenk.git(r.work, "commit", "-qm", "t")
            r.prepare_solvers()
            dirs = [r.dir / "sol_a", r.dir / "sol_b"]
            self.assertEqual(r.dead_faults(dirs), ["sweep"])
            fake = Fake(r, {"tester": lambda w, m: (w / "test_mihenk.sh").write_text(
                "echo 'FAULTS sweep armed=99 fired=99'\necho 'PASSED 3/3'\n")})
            r.call = fake
            r.check_faults(dirs)
            self.assertEqual(fake.calls, ["tester"])
            self.assertIn("sweep", fake.seen[0]["message"])
            self.assertNotIn("single", fake.seen[0]["message"])
            self.assertIn("fired=99", (dirs[0] / "test_mihenk.sh").read_text())
            self.assertIn("every fault helper", (r.dir / "log.txt").read_text())
            t.write_text("echo 'PASSED 3/3'\n")                # an interface without faults: nothing to do
            for d in dirs:
                r.copy_tests_to(d)
            r.check_faults(dirs)
            self.assertEqual(fake.calls, ["tester"])

    def test_harness_defect_from_a_breaker_is_repaired_once_for_all_tests(self):
        for line, want in (("HARNESS DEFECT: none", False), ("no HARNESS DEFECT: here", False),
                           (" * HARNESS DEFECT: hs_sweep disarms the cut first", True)):
            self.assertEqual(bool(mihenk.HARNESS_DEFECT.search("x\n" + line)), want, line)
        for repaired, kept in (("V=2\n", True), ("exit 3\n", False)):
            with tempfile.TemporaryDirectory() as tmp:
                r = make_run(tmp)
                (r.work / "harness_mihenk.sh").write_text("V=1\n")
                (r.work / "test_mihenk.sh").write_text(
                    ". ./harness_mihenk.sh\n[ $V = 1 ] && echo 'PASSED 2/2' && exit 0\n"
                    "echo 'FAILED: R3 x'\necho 'PASSED 1/2'\nexit 1\n")
                mihenk.git(r.work, "add", "-A")
                mihenk.git(r.work, "commit", "-qm", "t")
                r.validate = lambda k, t: True
                r.call = Fake(r, {"tester": lambda w, m: (w / "harness_mihenk.sh").write_text(repaired),
                                  "breaker_out": "NO BUG FOUND\nHARNESS DEFECT: the sweep never cuts"})
                found = r.phase_breaker(1)
                self.assertEqual((r.work / "harness_mihenk.sh").read_text(), repaired if kept else "V=1\n")
                self.assertEqual(found, kept)
                self.assertEqual(r.breaker_bugs, {"tester:R3"} if kept else set())


FAKE_OPENCODE = r'''#!/usr/bin/env python3
"""Stands in for OpenCode: one real chat request through the proxy, then what the role would write."""
import json, os, pathlib, re, sys, urllib.request
a = sys.argv
role, model = a[a.index("--agent") + 1].replace("mihenk-", ""), a[a.index("-m") + 1].split("#")[0]
title, msg = a[a.index("--title") + 1], a[-1]
cfg = json.loads((pathlib.Path(os.environ["HOME"]) / ".config/opencode/opencode.jsonc").read_text())
base = cfg["providers"]["srv"]["settings"]["baseURL"]
req = urllib.request.Request(base + "/chat/completions", method="POST", headers={"Content-Type": "application/json"},
                             data=json.dumps({"model": model.partition("/")[2], "role": role, "title": title}).encode())
urllib.request.urlopen(req, timeout=30).read()
w = lambda f, t: (pathlib.Path(f).parent.mkdir(exist_ok=True), pathlib.Path(f).write_text(t))
GOOD = "case $1 in r1) echo one;; r2) echo two;; r3) echo three;; esac\n"
if role == "assessor":
    print("LEVEL: 2")
elif role == "tester" and "Write the test into" in msg:
    f, h, m = re.findall(r"`([^`]+)`", msg)[:3]
    w(m, GOOD)
    w(h, "# harness\n")
    w(f, """n=0
for x in "r1 one" "r2 two" "r3 three"; do set -- "$1" $x
[ "$(sh $1 $2)" = "$3" ] && n=$((n+1)) || { echo "FAILED: $(echo $2 | tr r R) line=1 expected=$3"; bad=1; }
set -- "$1"; done; echo "PASSED $n/3"; [ -z "$bad" ]\n""")
elif role == "modeler":
    w("model2_mihenk.sh", GOOD)
elif role == "solver":
    w("sol.sh", "case $1 in r3) echo three;; *) echo wrong;; esac\n")
elif role == "distinguisher":
    rule = re.search(r"FAILED: R(\d)", msg)
    w("probe_mihenk.sh", f"echo CHECK: $(sh $1 r{rule.group(1) if rule else 1})\n")
elif role == "arbiter":
    print("NEITHER" if "solver" in title else "A" if "A: CHECK: one" in msg or "A: CHECK: two" in msg else "B")
elif role == "worker":
    w("sol.sh", GOOD)
elif role == "breaker" and "breaker_x" in msg:
    w(re.search(r"breaker_x\w+\.sh", msg).group(0), "[ \"$(sh $1 r2)\" = two ] && echo PASSED 1/1 || { echo 'FAILED: R2 x'; echo PASSED 0/1; exit 1; }\n")
elif role == "referee":
    print("TEST_RIGHT")
elif role == "juror":
    w("findings.md", "X: r1 - sh sol.sh r1 - prints wrong instead of one\nY: none\n")
    print("TIE")
elif role == "checker":
    print("DONE")
else:
    print("nothing found")
'''


class SwapServer:
    """A model server like Basalt with two models: it holds one at a time and counts what a run makes it do."""

    def __init__(self, slots):
        import http.server
        import threading
        import time
        me = self
        self.slots, self.loaded, self.swaps, self.active, self.peak = slots, None, 0, 0, {}
        self.by_role, self.implicit, self.mixed, self.lock = {}, 0, 0, threading.Lock()

        class H(http.server.BaseHTTPRequestHandler):
            def answer(self, body, code=200):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/metrics":
                    return self.answer({"engine": {"batch_slots": me.slots.get(me.loaded)}})
                self.answer({"status": "ok"}, 200 if self.path == "/health" else 404)

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                m = req["model"]
                with me.lock:
                    if m != me.loaded:
                        me.swaps += me.loaded is not None
                        me.implicit += self.path != "/v1/load"
                        me.mixed += me.active > 0
                        me.loaded = m
                    if self.path == "/v1/load":
                        return self.answer({"status": "loaded"})
                    me.active += 1
                    me.peak[m] = max(me.peak.get(m, 0), me.active)
                    me.by_role.setdefault(req["role"], []).append(m)
                time.sleep(0.15)
                with me.lock:
                    me.active -= 1
                self.answer({"usage": {"prompt_tokens": 9, "completion_tokens": 5}})

            def log_message(self, *a):
                pass
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/v1"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()


class Version45Tests(unittest.TestCase):
    """Two models on one server, judge pairs of two models, and the test-defect path."""

    def test_hybrid_run_from_start_to_end(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            srv = SwapServer({"q": 3, "i": 2})
            home = Path(tmp) / "userhome"
            (home / ".config" / "opencode").mkdir(parents=True)
            (home / ".config" / "opencode" / "opencode.jsonc").write_text(json.dumps(
                {"providers": {"srv": {"settings": {"baseURL": srv.url}, "models": {"q": {}}}}}, indent=1))
            (Path(tmp) / "bin").mkdir()
            oc = Path(tmp) / "bin" / "opencode"
            oc.write_text(FAKE_OPENCODE)
            oc.chmod(0o755)
            old = {k: os.environ[k] for k in ("HOME", "PATH")}
            os.environ.update(HOME=str(home), PATH=f"{oc.parent}:{old['PATH']}")
            try:
                proj = make_run(tmp).project
                cfg = json.loads((proj / "mihenk.json").read_text())
                cfg.update(model="srv/q", model_parallel="srv/q", second_model="srv/i", parallel=3)
                (proj / "mihenk.json").write_text(json.dumps(cfg))
                r = mihenk.Run(types.SimpleNamespace(
                    project=str(proj), config=None, run_dir=str(Path(tmp) / "hrun"), minutes=0, sandbox=False,
                    score_cmd=None, no_budget=False, no_cache=True, profile="heavy", question=None))
                r.main()
            finally:
                os.environ.update(old)
                srv.srv.shutdown()
                srv.srv.server_close()
            log = (r.dir / "log.txt").read_text()
            self.assertIn("open failures 0, stuck []", log)
            self.assertEqual(srv.mixed, 0, "the model must never change while a request runs")
            self.assertEqual(srv.implicit, 0, "every model is loaded before a role starts")
            self.assertEqual(srv.by_role["arbiter"].count("q"), srv.by_role["arbiter"].count("i"))
            self.assertEqual(set(srv.by_role["checker"]), {"i"})
            self.assertNotIn("modeler", srv.by_role, "the second tester's model takes its place")
            for role in ("tester", "solver", "breaker", "juror", "referee"):
                self.assertEqual(set(srv.by_role[role]), {"q", "i"}, role)
            for role in ("worker", "distinguisher", "reporter"):
                self.assertEqual(set(srv.by_role[role]), {"q"}, role)
            for text in ("second test on its own model: exit 0", "solution a: the test of the other model fails on a: 1 rule(s), b: 1",
                         "jury: tie / tie", "the improvements changed nothing"):
                self.assertIn(text, log)
            self.assertEqual(len(srv.by_role["juror"]), 2, "unchanged solutions are not judged again")
            self.assertTrue((r.work / "breaker_cross.sh").exists() and (r.work / "harness_mihenk_cross.sh").exists())
            self.assertLessEqual(srv.peak["i"], 2, "the second model has two slots")
            self.assertEqual(srv.peak["q"], 3)
            # two votes and the cross-check: the judges' questions are asked together, then back to the first model
            self.assertEqual(r.swaps, srv.swaps)
            self.assertLessEqual(srv.swaps, 24)
            self.assertIn("4 suspicious rule(s)", log)
            self.assertIn("already fixed by an earlier change", log)
            self.assertEqual(len(srv.by_role["worker"]), 1, "one fix repaired both rules and the probe's finding")
            self.assertGreaterEqual(len(r.pair_log), 2)
            self.assertIn("model srv/i:", log)
            self.assertIn(f"model swaps: {r.swaps}", log)
            st = json.loads((r.dir / "state.json").read_text())
            self.assertEqual(st["swaps"], r.swaps)

    def _two(self, tmp, **kw):
        return make_run(tmp, "heavy", model="s/q", model_parallel="s/q",
                        role_models={"arbiter": ["s/q", "s/i"], "referee": ["s/q", "s/i"]}, **kw)

    def test_jobs_are_grouped_by_model_and_results_keep_their_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._two(tmp)
            r.model_slots = {"s/i": 1, "s/q": 2}
            r.loaded = "s/i"
            seen = []

            def arbitrate(slot, n, seat):
                seen.append((r.loaded, seat))
                return n
            out = r.parallel([(arbitrate, {"n": n, "seat": n % 2}) for n in range(6)])
            self.assertEqual(out, list(range(6)))
            self.assertEqual([s for _, s in seen], [1, 1, 1, 0, 0, 0], "the loaded model's jobs run first")
            self.assertEqual(r.swaps, 1)
            self.assertTrue(all(m == ("s/i" if seat else "s/q") for m, seat in seen))

    def test_one_model_or_another_server_never_swaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, model="s/q#low", model_parallel="s/q-par#low", role_models={"modeler": "other/x"})
            for m in ("s/q#low", "s/q-par", "other/x"):
                self.assertIsNone(r.swappable(m))
            r.upstream_url = "http://127.0.0.1:9/v1"     # nobody answers there: a load would hang
            r.switch_model("s/q")
            self.assertEqual(r.swaps, 0)

    def test_load_is_asked_again_when_the_tunnel_cuts_the_answer_off(self):
        import http.server
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            r = self._two(tmp, swap_poll_seconds=0.01)
            answers, asked = [524, 409, 200, 404], []

            class H(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"slots": 2}')

                def do_POST(self):
                    asked.append(json.loads(self.rfile.read(int(self.headers["Content-Length"])))["model"])
                    self.send_response(answers[len(asked) - 1])
                    self.end_headers()

                def log_message(self, *a):
                    pass
            srv = http.server.HTTPServer(("127.0.0.1", 0), H)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                r.upstream_url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
                r.switch_model("s/i")
                self.assertEqual(asked, ["i"] * 3)
                self.assertEqual((r.loaded, r.model_slots, r.swaps), ("s/i", {"s/i": 2}, 0))
                self.assertNotIn("WARNING", (r.dir / "log.txt").read_text())
                r.switch_model("s/q")                    # a server without the route: it swaps on the first request
                self.assertEqual(asked[3:], ["q"])
                self.assertIn("the first request loads it", (r.dir / "log.txt").read_text())
            finally:
                srv.shutdown()
                srv.server_close()

    def test_hybrid_needs_two_models(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, "heavy", second_model=None)
            r.forced_profile = "heavy"
            with self.assertRaises(SystemExit) as e:
                r.phase_plan()
            self.assertIn("second_model", str(e.exception))

    def test_cache_key_follows_the_model_of_the_role(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, model="s/q", model_parallel="s/q-par")
            plain = r.role_key("mihenk-modeler.md", "m")
            tester = r.tester_key("m")
            r.cfg["role_models"] = {"modeler": "s/i"}
            self.assertNotEqual(plain, r.role_key("mihenk-modeler.md", "m"))
            self.assertEqual(tester, r.tester_key("m"))

    def test_disagreeing_models_are_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._two(tmp)
            r.call = lambda role, workdir, message, title, seat=0, **k: "TEST_WRONG" if seat else "TEST_RIGHT"
            self.assertEqual(r.judge("tester:R1", "x", "test_mihenk.sh")[0], "split")
            self.assertEqual(r.pair_log, [{"role": "referee", "what": "tester:R1", "q": "TEST_RIGHT", "i": "TEST_WRONG"}])
            self.assertIn("the two models disagree on tester:R1", (r.dir / "log.txt").read_text())

    # ---------- test defect ----------
    GOOD_TEST = "n=0; for i in 1 2 3 4; do n=$((n+1)); done; sh $1; echo PASSED $n/4\n"

    def _defect_run(self, tmp, referee="TEST_WRONG", repaired=None):
        """The test fails whatever the solution does; the worker names the defect in the test."""
        r = make_run(tmp)
        bad = "[ -f model_flag ] || { echo 'FAILED: R6 line=3'; echo PASSED 3/4; exit 1; }; echo PASSED 4/4\n"
        (r.work / "test_mihenk.sh").write_text(bad)
        mihenk.git(r.work, "add", "-A")
        mihenk.git(r.work, "commit", "-qm", "test")
        (r.dir / "private").mkdir()
        (r.dir / "private" / "model_mihenk.sh").write_text("# model\n")
        r.validated.add("tester:R6")               # the vote judged it right
        r.model_check = lambda: (r.known_totals.__setitem__("tester", getattr(r, "checks", 4)), (True, ""))[1]

        def repair(w, msg):
            r.checks = 4 if repaired is None else repaired
            (w / "test_mihenk.sh").write_text(self.GOOD_TEST)
        r.call = Fake(r, {"tester": repair, "referee_out": referee,
                          "worker_out": "TEST DEFECT: test_mihenk.sh:3 — the model is not reset"})
        return r

    def _fix(self, r):
        key, text = r.score(r.work)[2][0]
        self.assertEqual(key, "tester:R6")
        r.attempts[key] = 0
        r.fix(key, text, "- tests")

    def test_reported_test_defect_is_judged_again_and_repaired(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._defect_run(tmp)
            self._fix(r)
            self.assertEqual(r.call.calls.count("referee"), 2)
            self.assertEqual(r.call.calls.count("tester"), 1)
            self.assertEqual(r.score(r.work)[2], [], "the repaired test passes")
            self.assertNotIn("tester:R6", r.attempts)
            self.assertEqual(r.disputed, set())
            judge = next(s for s in r.call.seen if s["role"] == "referee")
            self.assertIn("This is a claim, not a fact", judge["message"])

    def test_weaker_repair_is_undone(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._defect_run(tmp, repaired=1)
            self._fix(r)
            self.assertIn("makes the test weaker (it runs 1 checks instead of 4)", (r.dir / "log.txt").read_text())
            self.assertIn("model_flag", (r.work / "test_mihenk.sh").read_text(), "the old test is back")
            self.assertEqual(r.disputed, {"tester:R6"})

    def test_rejected_defect_keeps_the_check_and_is_asked_once(self):
        for verdict in ("TEST_RIGHT", "nothing"):
            with tempfile.TemporaryDirectory() as tmp:
                r = self._defect_run(tmp, referee=verdict)
                self._fix(r)
                self._fix(r)
                self.assertEqual(r.call.calls.count("referee"), 2 if verdict == "TEST_RIGHT" else 4,
                                 "one pair for two reports; a referee without a verdict is asked once more")
                self.assertEqual(r.call.calls.count("tester"), 0)
                self.assertEqual(r.disputed, set())
                self.assertIn("tester:R6", r.attempts)

    def test_check_that_still_fails_after_its_repair_gets_new_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._defect_run(tmp)
            good = r.call

            def call(role, workdir, message, title, **k):
                if role == "tester":
                    r.checks = 4
                    (r.work / "test_mihenk.sh").write_text(
                        "[ -f model_flag ] || { echo 'FAILED: R6 line=9'; echo PASSED 3/4; exit 1; }; echo PASSED 4/4\n")
                    return ""
                return good(role, workdir, message, title, **k)
            r.call = call
            key, text = r.score(r.work)[2][0]
            r.attempts[key] = 3
            r.fix(key, text, "- tests")
            self.assertEqual(r.attempts[key], 0)
            self.assertNotIn(key, r.stuck)

    def test_judge_without_a_verdict_is_asked_once_more(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._two(tmp)
            asked = []

            def call(role, workdir, message, title, seat=0, **k):
                asked.append((seat, "without a verdict" in message))
                return "I am not finished" if seat and len([a for a in asked if a[0]]) == 1 else "TEST_RIGHT"
            r.call = call
            self.assertEqual(r.judge("tester:R1", "x", "test_mihenk.sh")[0], "right")
            self.assertEqual(sorted(asked), [(0, False), (1, False), (1, True)], "the same model is asked again")
            r.call = lambda *a, **k: "no word"
            r.last_call_failed = False
            self.assertEqual(r.goal_verdict()[0], "NONE")
            self.assertFalse(r.goal_check())
            self.assertFalse(r.goal_checked, "no answer is not an approval")

    # ---------- cross review (4.6) ----------
    def _pair_dirs(self, r, a, b, test="echo PASSED 1/1\n"):
        (r.work / "test_mihenk.sh").write_text(test)
        mihenk.git(r.work, "add", "-A")
        mihenk.git(r.work, "commit", "-qm", "t")
        r.prepare_solvers()
        dirs = {n: r.dir / f"sol_{n}" for n in "ab"}
        for n, t in (("a", a), ("b", b)):
            (dirs[n] / "sol.sh").write_text(t)
        return dirs

    def _cross(self, tmp):
        return make_run(tmp, "heavy", model="s/q", model_parallel="s/q", role_models={
            k: ["s/q", "s/i"] for k in ("arbiter", "referee", "juror", "solver", "breaker", "tester", "worker")})

    def test_tests_decide_before_the_jury(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._cross(tmp)
            t = "grep -q good $1 && echo PASSED 1/1 || { echo 'FAILED: R1 x'; echo PASSED 0/1; exit 1; }\n"
            dirs = self._pair_dirs(r, "# bad\n", "# good\n", t)
            r.call = Fake(r, {})
            self.assertEqual(r.choose(dirs), "b")
            self.assertEqual(r.call.calls, [])

    def test_short_time_skips_the_jury_and_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._cross(tmp)
            dirs = self._pair_dirs(r, "# A\n", "# B\n")
            r.call = Fake(r, {})
            r.deadline = mihenk.time.time() + 15 * 60
            self.assertEqual(r.choose(dirs), "a")
            self.assertEqual(r.call.calls, [])
            log = (r.dir / "log.txt").read_text()
            self.assertIn("no jury, only", log)
            self.assertNotIn("do not agree", log)

    def test_tie_without_findings_ends_the_choice(self):
        for minutes, findings, text in ((100, "", "neither juror reports a defect"),
                                        (30, "X: R1 - a - b instead of c\n", "no improvement round")):
            with tempfile.TemporaryDirectory() as tmp:
                r = self._cross(tmp)
                dirs = self._pair_dirs(r, "# A\n", "# B\n")
                roles = []

                def call(role, workdir, *a, **k):
                    roles.append(role)
                    (workdir / "findings.md").write_text(findings)
                    return "TIE"
                r.call = call
                r.deadline = mihenk.time.time() + minutes * 60
                self.assertEqual(r.choose(dirs), "a")
                self.assertEqual(roles, ["juror", "juror"])
                self.assertIn(text, (r.dir / "log.txt").read_text())

    def test_referees_are_asked_in_one_batch_per_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._cross(tmp)
            (r.work / "breaker_xa.sh").write_text("x\n")
            (r.work / "breaker_xb.sh").write_text("x\n")
            mihenk.git(r.work, "add", "-A")
            mihenk.git(r.work, "commit", "-qm", "t")
            batches = []

            def parallel(jobs):
                batches.append([(kw["title"], kw["seat"]) for _, kw in jobs])
                return ["TEST_WRONG" if "breaker_xb" in kw["title"] else "TEST_RIGHT" for _, kw in jobs]
            r.parallel = parallel
            right = r.validate_all([("breaker_xa:R1", "a"), ("breaker_xb:R2", "b"), ("breaker_xb:R3", "c")])
            self.assertEqual(right, ["breaker_xa:R1"])
            self.assertEqual([len(b) for b in batches], [6], "one batch for all checks")
            self.assertEqual([s for _, s in batches[0]], [0, 1] * 3)
            self.assertFalse((r.work / "breaker_xb.sh").exists())
            self.assertTrue((r.work / "breaker_xa.sh").exists())
            self.assertEqual(r.prejudged, {})

    def test_cross_attack_has_its_own_time_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._cross(tmp)
            dirs = self._pair_dirs(r, "# A\n", "# B\n")
            limits = []
            r.call = lambda role, *a, limit=None, **k: (limits.append((role, limit)), "")[1]
            r.cross_break(dirs)
            self.assertEqual(limits, [("breaker", 20.0)] * 2)

    def test_jury_agrees_on_a_solution_whatever_its_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._cross(tmp)
            dirs = self._pair_dirs(r, "# A\n", "# B\n")

            def call(role, workdir, message, title, **k):
                self.assertEqual(role, "juror")
                self.assertFalse((workdir / "sol.sh").exists())
                (workdir / "findings.md").write_text("X: no defects found. Rules 2-6 hold\nY: No known bugs\n")
                return "X" if "# B" in (workdir / "X" / "sol.sh").read_text() else "Y"
            r.call = call
            self.assertEqual(r.choose(dirs), "b")
            self.assertIn("findings a: 0, b: 0", (r.dir / "log.txt").read_text())

    def test_each_for_itself_leads_to_improvement_and_a_new_vote(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._cross(tmp)
            t = "grep -q broken $1 && { echo 'FAILED: R1 x'; echo PASSED 0/1; exit 1; }; echo PASSED 1/1\n"
            dirs = self._pair_dirs(r, "# A\n", "# B\n", t)
            log = []

            def call(role, workdir, message, title, seat=0, **k):
                log.append((role, seat))
                if role == "juror":
                    x = {n: (workdir / n / "sol.sh").read_text() for n in "XY"}
                    mine = next(n for n in "XY" if ("# A" if seat == 0 else "# B") in x[n])
                    better = [n for n in "XY" if "improved" in x[n]]
                    (workdir / "findings.md").write_text("".join(f"{n}: R2 - seq - a instead of b\n" for n in "XY"))
                    return better[0] if better else mine
                self.assertIn("R2 - seq", message)
                f = Path(workdir) / "sol.sh"
                f.write_text("# broken\n" if seat == 0 else f.read_text() + "# improved\n")
                return ""
            r.call = call
            self.assertEqual(r.choose(dirs), "b")
            self.assertEqual((dirs["a"] / "sol.sh").read_text(), "# A\n", "a change that breaks a test is undone")
            self.assertEqual(sorted(x for x in log if x[0] == "solver"), [("solver", 0), ("solver", 1)])
            self.assertEqual(len([x for x in log if x[0] == "juror"]), 4)

    def _choice_with_findings(self, r, solver):
        """A choice in which the jurors never agree and report a defect in both solutions."""
        roles = []

        def call(role, workdir, message, title, seat=0, limit=None, **k):
            roles.append((role, limit))
            if role == "juror":
                (workdir / "findings.md").write_text("X: R2 - a - b instead of c\nY: R2 - a - b instead of c\n")
                return "TIE"
            solver(Path(workdir) / "sol.sh")
            return ""
        r.call = call
        return roles

    def test_undone_improvements_ask_no_second_jury(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._cross(tmp)
            t = "grep -q broken $1 && { echo 'FAILED: R1 x'; echo PASSED 0/1; exit 1; }; echo PASSED 1/1\n"
            dirs = self._pair_dirs(r, "# A\n", "# B\n", t)
            roles = self._choice_with_findings(r, lambda f: f.write_text("# broken\n"))
            self.assertEqual(r.choose(dirs), "a")
            self.assertEqual([x for x, _ in roles].count("juror"), 2)
            self.assertIn("changed nothing", (r.dir / "log.txt").read_text())

    def test_time_for_the_choice_covers_improvements_and_later_juries(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._cross(tmp)
            dirs = self._pair_dirs(r, "# A\n", "# B\n")
            now = [1000.0]
            real = mihenk.time.time

            def solver(f):
                f.write_text(f.read_text() + "# more\n")
                now[0] += 70 * 60
            roles = self._choice_with_findings(r, solver)
            r.deadline = float("inf")
            mihenk.time.time = lambda: now[0]
            try:
                self.assertEqual(r.choose(dirs), "a")
            finally:
                mihenk.time.time = real
            self.assertEqual([x for x, _ in roles], ["juror"] * 2 + ["solver"] * 2)
            limits = sorted(x for role, x in roles if role == "solver")
            self.assertTrue(all(10 <= x <= 120 for x in limits), limits)
            self.assertIn("no new jury", (r.dir / "log.txt").read_text())

    def test_second_test_is_voted_on_and_loses_only_the_wrong_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._cross(tmp)
            dirs = self._pair_dirs(r, "# s\n", "# s\n")
            priv = r.dir / "private"
            priv.mkdir()
            (priv / "model_mihenk.sh").write_text("# s\n")
            (priv / "model2_mihenk.sh").write_text("# own\n")
            (priv / "breaker_cross.sh").write_text(
                "echo ok; grep -q own $1 && echo PASSED 2/2 && exit 0; echo 'FAILED: R9 line=1'; echo PASSED 1/2; exit 1\n")
            r.install_cross_test()
            for d in dirs.values():
                r.copy_tests_to(d)
                self.assertTrue((d / "breaker_cross.sh").exists())
            r.settle_probe = lambda key, text, model_dir, other_dir, **k: (
                self.assertIn("own", (model_dir / "sol.sh").read_text()), ("box", "p", 0, "x", "y", {}))[1]
            r.arbitrate_all = lambda qs: [[("B", ""), ("B", "")] for _ in qs]
            r.settle_verdict = lambda f, p, k: ("wrong", "")
            r.call = Fake(r, {})
            r.vote()
            self.assertEqual(r.disputed, {"breaker_cross:R9"})
            self.assertEqual(r.call.calls, [], "the first tester does not repair the second test")
            self.assertEqual(r.score(dirs["a"])[2], [])
            r.disputed.clear()
            r.validated.clear()
            r.judge = lambda *a: ("wrong", "")
            self.assertFalse(r.validate("breaker_cross:R9", "x"))
            self.assertTrue((r.work / "breaker_cross.sh").exists())

    def test_attempt_after_the_architect_goes_to_the_other_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._cross(tmp)
            (r.work / "test_mihenk.sh").write_text("echo 'FAILED: R1 x'; echo PASSED 0/1; exit 1\n")
            mihenk.git(r.work, "add", "-A")
            mihenk.git(r.work, "commit", "-qm", "t")
            seats = []
            r.run_architect = lambda *a: ""
            r.call = lambda role, *a, seat=0, **k: (seats.append(seat) if role == "worker" else None, "")[1]
            r.last_call_failed = False
            for _ in range(4):
                r.fix("tester:R1", "x", "- t")
            self.assertEqual(seats, [0, 0, 1, 0])

    def test_signal_starts_no_role_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            with self.assertRaises(SystemExit) as e:
                r.stop_on_signal(15, None)
            self.assertIn("no checkpoint yet", str(e.exception))
            with self.assertRaises(SystemExit):
                r.call("worker", r.work, "x", "x")

    def test_roles_may_read_the_files_their_job_names(self):
        for role in ("tester", "breaker", "modeler"):
            text = (Path(mihenk.__file__).parent / "agents" / f"mihenk-{role}.md").read_text()
            rules = [(b, c) for b, c in __import__("re").findall(
                r'action: read\n    resource: "([^"]+)"\n    effect: (\w+)', text)]
            self.assertGreater(rules.index((".mihenk/ambiguities.md", "allow")), rules.index((".mihenk/**", "deny")), role)

    def test_defect_marker_needs_a_claim(self):
        for text, hit in (("TEST DEFECT: t.c:9 — x", True), ("- **TEST DEFECT:** t.c:9", True),
                          ("TEST DEFECT: none", False), ("No `TEST DEFECT:`.", False), ("a TEST DEFECT: t.c", False)):
            self.assertEqual(bool(mihenk.TEST_DEFECT.search(text)), hit, text)

    def test_messages_say_what_is_true(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            r.level["k"] = 1
            r.raise_level("k")                                      # 2 + 1 = 3 is the worker's highest level already
            self.assertNotIn("raised", (r.dir / "log.txt").read_text() if (r.dir / "log.txt").exists() else "")
            r.plan["level_shift"] = 0
            r.level["j"] = 2
            r.raise_level("j")
            self.assertIn("j: thinking level raised to 3", (r.dir / "log.txt").read_text())
            r.plan["breaker_rounds"] = 0
            r.goal_checked = True
            r.stuck = {"tester:R6"}
            r.score = lambda *a: (1, 2, [("tester:R6", "x")])
            r.loop()
            log = (r.dir / "log.txt").read_text()
            self.assertIn("done: 1 failure(s) given up on: tester:R6", log)
            self.assertNotIn("all tests pass", log)

    def test_evaluate_solvers_keeps_reference_model_cross_check_after_copying_winner(self):
        big = "".join(f"echo line_{i}\n" for i in range(25))
        with tempfile.TemporaryDirectory() as tmp:
            r = self._cross(tmp)
            r.deadline = float("inf")
            r.plan["cross"] = False
            r.plan["pair"] = True
            self._pair_dirs(r, big, big)
            (r.work / "sol.sh").write_text("# stub\n")
            seen = []
            r.cross_check = lambda best, has_other, model: seen.append((best, has_other, model))
            r.evaluate_solvers(["a", "b"])
            self.assertEqual(seen, [("a", True, True)])
            self.assertGreater(len((r.work / "sol.sh").read_text().splitlines()), 20)
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            r.deadline = float("inf")
            r.plan["modeler"] = True
            r.plan["solvers"] = 2
            r.plan["pair"] = False
            self._pair_dirs(r, big, big)
            (r.work / "sol.sh").write_text("# stub\n")
            called = []
            r.distinguish = lambda best: called.append(("distinguish", best))
            r.distinguish_model = lambda: called.append(("distinguish_model",))
            r.evaluate_solvers(["a", "b"])
            self.assertEqual(called, [("distinguish", "a"), ("distinguish_model",)])

    def test_virtual_goal_key_is_never_sent_to_referees(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._cross(tmp)
            r.deadline = float("inf")
            judged = []
            r.validate = lambda key, *a, **k: (judged.append(key), False)[1]
            r.call = lambda role, *a, **k: "The specification does not require this."
            r.last_call_failed = False
            r.fix("goal", "missing feature", "- t")
            self.assertEqual(judged, [])

    def test_multi_rule_breaker_keeps_file_when_only_one_check_is_wrong(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._cross(tmp)
            b1 = r.work / "breaker_1.sh"
            b1.write_text("echo 'FAILED: R1 a'; echo 'FAILED: R2 b'; echo PASSED 0/2; exit 1\n")
            b2 = r.work / "breaker_2.sh"
            b2.write_text("echo 'FAILED: R9 c'; echo PASSED 0/1; exit 1\n")
            mihenk.git(r.work, "add", "-A")
            mihenk.git(r.work, "commit", "-qm", "breakers")
            r.judge_all = lambda ask: [("right" if k.endswith(":R1") else "wrong", "") for k, *_ in ask]
            kept = r.validate_all([("breaker_1:R2", "b"), ("breaker_1:R1", "a")])
            self.assertEqual(kept, ["breaker_1:R1"])
            self.assertTrue(b1.exists(), "breaker_1.sh must stay when another check in it was judged right")
            self.assertIn("breaker_1:R2", r.disputed)
            self.assertNotIn("breaker_1", r.disputed)
            r.judge = lambda *a: ("wrong", "")
            self.assertFalse(r.validate("breaker_2:R9", "c"))
            self.assertFalse(b2.exists(), "single-rule wrong breaker file is still removed")

    def test_repeated_single_rule_regression_blocker_is_rejudged(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._cross(tmp)
            r.deadline = float("inf")
            (r.work / "breaker_cross.sh").write_text("echo PASSED 1/1; exit 0\n")
            mihenk.git(r.work, "add", "-A")
            mihenk.git(r.work, "commit", "-qm", "cross")
            calls = []
            def fake_score(d):
                if "# try" in (d / "sol.sh").read_text():
                    return (9, 10, [("breaker_cross:R7", "cross fail")])
                return (0, 10, [("tester:R8", "orig fail")])
            r.score = fake_score
            def fake_call(role, workdir, *a, **k):
                if role == "worker":
                    (workdir / "sol.sh").write_text("# try\n")
                return "attempted fix"
            r.call = fake_call
            r.last_call_failed = False
            r.validate = lambda key, text, evidence="": (calls.append((key, evidence)), False)[1]
            r.fix("tester:R8", "orig fail", "- t")
            self.assertEqual(calls, [], "first regression block does not immediately rejudge")
            r.fix("tester:R8", "orig fail", "- t")
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], "breaker_cross:R7")
            self.assertIn("reverted 2 separate fixes", calls[0][1])

    def test_cross_break_skips_judging_checks_that_fail_only_on_trailing_solution(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._cross(tmp)
            r.deadline = float("inf")
            dirs = self._pair_dirs(r, "# good\n", "# bad\n")
            (r.work / "test_mihenk.sh").write_text(
                "grep -q good $1 && echo PASSED 2/2 && exit 0; "
                "echo 'FAILED: R1 bad'; echo 'FAILED: R2 bad'; echo PASSED 0/2; exit 1\n")
            mihenk.git(r.work, "add", "-A")
            mihenk.git(r.work, "commit", "-qm", "base test")
            for d in dirs.values():
                r.copy_tests_to(d)
            def fake_call(role, workdir, message, title, **k):
                if "solution a" in title:
                    (workdir / "breaker_xa.sh").write_text("echo 'FAILED: R9 on_a'; echo PASSED 0/1; exit 1\n")
                elif "solution b" in title:
                    (workdir / "breaker_xb.sh").write_text("grep -q good $1 && echo PASSED 1/1 && exit 0; echo 'FAILED: R4 only_b'; echo PASSED 0/1; exit 1\n")
                return ""
            r.call = fake_call
            judged = []
            r.validate_all = lambda checks: (judged.extend(k for k, _ in checks), [k for k, _ in checks])[1]
            r.cross_break(dirs)
            self.assertIn("breaker_xa:R9", judged)
            self.assertNotIn("breaker_xb:R4", judged)

    def test_cross_break_judges_trailing_checks_when_attack_tightens_ranking(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._cross(tmp)
            r.deadline = float("inf")
            dirs = self._pair_dirs(r, "# a\n", "# b\n")
            (r.work / "test_mihenk.sh").write_text(
                "grep -q '# a' $1 && echo PASSED 1/1 && exit 0; echo 'FAILED: R1 b'; echo PASSED 0/1; exit 1\n")
            mihenk.git(r.work, "add", "-A")
            mihenk.git(r.work, "commit", "-qm", "base test")
            for d in dirs.values():
                r.copy_tests_to(d)
            def fake_call(role, workdir, message, title, **k):
                if "solution a" in title:
                    (workdir / "breaker_xa.sh").write_text(
                        "grep -q '# b' $1 && echo PASSED 2/2 && exit 0; "
                        "echo 'FAILED: R2 a1'; echo 'FAILED: R3 a2'; echo PASSED 0/2; exit 1\n")
                elif "solution b" in title:
                    (workdir / "breaker_xb.sh").write_text(
                        "grep -q '# a' $1 && echo PASSED 2/2 && exit 0; "
                        "echo 'FAILED: R4 wrong1'; echo 'FAILED: R5 wrong2'; echo PASSED 0/2; exit 1\n")
                return ""
            r.call = fake_call
            judged = []
            def fake_validate_all(checks):
                judged.extend(k for k, _ in checks)
                for k, _ in checks:
                    if k.startswith("breaker_xb:"):
                        r.disputed.add(k)
                return [k for k, _ in checks if k not in r.disputed]
            r.validate_all = fake_validate_all
            r.cross_break(dirs)
            self.assertIn("breaker_xa:R2", judged)
            self.assertIn("breaker_xb:R4", judged, "trailing checks must be judged once the leader falls behind")
            self.assertIn("breaker_xb:R5", judged)

    def test_multi_rule_breaker_split_keeps_approved_checks_in_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self._cross(tmp)
            b1 = r.work / "breaker_1.sh"
            b1.write_text("echo 'FAILED: R1 a'; echo 'FAILED: R2 b'; echo PASSED 0/2; exit 1\n")
            mihenk.git(r.work, "add", "-A")
            mihenk.git(r.work, "commit", "-qm", "breaker split")
            r.judge_all = lambda ask: [("right" if k.endswith(":R1") else "split", "") for k, *_ in ask]
            kept = r.validate_all([("breaker_1:R2", "b"), ("breaker_1:R1", "a")])
            self.assertEqual(kept, ["breaker_1:R1"])
            self.assertIn("breaker_1:R2", r.disputed)
            self.assertNotIn("breaker_1", r.disputed, "a split on R2 must not exclude approved R1 from the gate")

    def test_heavy_is_default_and_all_non_single_profiles_require_two_models(self):
        self.assertNotIn("hybrid", mihenk.PROFILES)
        self.assertEqual(mihenk.DEFAULT_PLAN["profile"], "heavy")
        for prof in ("heavy", "medium", "light", "review"):
            self.assertTrue(mihenk.PROFILES[prof].get("pair"), prof)
            with tempfile.TemporaryDirectory() as tmp:
                r = make_run(tmp, profile=prof, model="srv/q", second_model=None)
                r.forced_profile = prof
                with self.assertRaises(SystemExit) as cm:
                    r.phase_plan()
                self.assertIn("requires two models", str(cm.exception))
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, profile="single", model="srv/q", second_model=None)
            r.forced_profile = "single"
            r.phase_plan()
            self.assertEqual(r.plan["profile"], "single")

    def test_review_profile_runs_two_models_on_reviewers(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, profile="review", model="srv/q", second_model="srv/i")
            r.forced_profile = "review"
            r.phase_plan()
            seen = []
            r.assess = lambda *a, **k: 1
            r.call = lambda role, *a, seat=0, **k: (seen.append((role, r.role_model(role, seat))), "")[1]
            r.phase_review()
            reviewers = sorted(m for role, m in seen if role == "reviewer")
            self.assertEqual(reviewers, ["srv/i", "srv/q"])

    def test_discover_second_model_from_server_and_opencode_config(self):
        import http.server
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, profile="heavy", model="colab/qwen4", second_model=None)
            cfg_text = (
                '// top comment\n'
                '{\n'
                '  "providers": {\n'
                '    "colab": {\n'
                '      "settings": {"baseURL": "https://example.trycloudflare.com/v1"}, /* inline */\n'
                '      "models": {"qwen4": {}, "inkling": {},}\n'
                '    }\n'
                '  }\n'
                '}\n'
            )
            self.assertEqual(r.discover_second_model(cfg_text), "colab/inkling")

            payload = [b'{"data": [{"id": "qwen4"}, {"id": "other2"}]}']

            class ModelsSrv(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(payload[0])
                def log_message(self, *a):
                    pass
            srv = http.server.HTTPServer(("127.0.0.1", 0), ModelsSrv)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                r.upstream_url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
                self.assertEqual(r.discover_second_model(cfg_text), "colab/other2")
                # If the live server reports only one model, do not fall back to a stale model in opencode.jsonc
                payload[0] = b'{"data": [{"id": "qwen4"}]}'
                self.assertIsNone(r.discover_second_model(cfg_text))
            finally:
                srv.shutdown()
                srv.server_close()

    def test_rank_penalizes_timed_out_suite_behind_completing_solution(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, profile="heavy", model="srv/q", second_model="srv/i")
            r.known_totals = {"tester": 20855, "breaker_cross": 11357}
            sol_a = Path(tmp) / "sol_a"
            sol_b = Path(tmp) / "sol_b"
            sol_a.mkdir()
            sol_b.mkdir()
            def fake_score(d, tests=None):
                if d == sol_a:
                    # Completed both suites with 23 individual rule failures
                    return 2, 32214, [(f"tester:R{i}", "fail") for i in range(1, 24)]
                # Timed out on both suites: only 2 bare file-level keys
                return 2, 32214, [("tester", "timeout after 120 s"), ("breaker_cross", "timeout after 120 s")]
            r.score = fake_score
            key_a, _, _ = r.rank(sol_a)
            key_b, _, _ = r.rank(sol_b)
            self.assertEqual(key_a[0], 23)
            self.assertEqual(key_b[0], 32212)
            self.assertLess(key_a, key_b)

    def test_fix_accepts_subrule_reveal_when_whole_suite_failed_before(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, profile="heavy", model="srv/q", second_model="srv/i")
            r.known_totals = {"tester": 20855, "breaker_cross": 11357}
            scores = [
                # before edit: both suites timed out (32212 failing checks, bare file keys)
                (2, 32214, [("tester", "timeout after 120 s"), ("breaker_cross", "timeout after 120 s")]),
                # after edit: hang fixed, failing checks drop 32212 -> 3725 and sub-rules become visible
                (28489, 32214, [
                    ("breaker_cross:R1", "FAILED: R1"),
                    ("breaker_cross:R3", "FAILED: R3"),
                    ("breaker_cross:R4", "FAILED: R4"),
                    ("breaker_cross:R5", "FAILED: R5"),
                    ("breaker_cross:R12", "FAILED: R12"),
                ]),
            ]
            r.score = lambda d, tests=None: scores.pop(0)
            r.assess = lambda *a, **k: 2
            def fake_call(role, workdir, *a, **k):
                (workdir / r.cfg["editable"][0]).write_text("/* fixed hang */\n")
                return "fixed hang"
            r.call = fake_call
            r.fix("tester", "timeout after 120 s", "- make test")
            log = (r.dir / "log.txt").read_text()
            self.assertIn("accepted: failing checks 32212 -> 3725", log)
            self.assertNotIn("regression:", log)
            self.assertNotIn("reverted:", log)


def mutation_project(r, value="3"):
    """sol.sh prints a number; the tester's test only checks that it is at least 1, so a mutant that prints 2 survives."""
    (r.work / "sol.sh").write_text(f"echo {value}\n")
    (r.work / "test_mihenk.sh").write_text(
        'v=$(sh "$1"); if [ "$v" -ge 1 ]; then echo "PASSED 1/1"; else echo "FAILED: R1 too small"; echo "PASSED 0/1"; fi\n')
    mihenk.git(r.work, "add", "-A")
    mihenk.git(r.work, "commit", "-qm", "mihenk: solver a (0 failing in 0 rules)")


def write_mutants(mutants):
    def act(w, msg):
        (w / ".mihenk" / "mutants.json").write_text("```json\n" + json.dumps(mutants) + "\n```\n")
    return act


EXACT_TEST = 'v=$(sh "$1"); if [ "$v" = 3 ]; then echo "PASSED 1/1"; else echo "FAILED: R2 not 3"; echo "PASSED 0/1"; fi\n'


class Version50Tests(unittest.TestCase):
    """Mutation testing (5.0, experimental, off by default)."""

    def test_off_by_default_no_mutator_and_one_log_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, profile="light")
            mutation_project(r)
            self.assertEqual(r.cfg["mutation_rounds"], 0)
            fake = Fake(r, {"checker_out": "DONE", "reporter_out": ""})
            r.call = fake
            r.deadline = float("inf")
            r.loop()
            self.assertNotIn("mutator", fake.calls)
            self.assertEqual(fake.calls, ["checker"], "with mutation_rounds 0 the loop calls the same roles as 4.9")
            log = (r.dir / "log.txt").read_text()
            self.assertEqual(log.count("mutation testing: off"), 1)
            self.assertNotIn("mutation 1", log)
            r.final_report(1, 1, [])
            self.assertNotIn("Mutation testing", fake.seen[-1]["message"])

    def test_parse_and_place_mutants(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "sol.sh").write_text("a=1\necho 3\nb=2\necho 3\n")
            raw = r.parse_mutants("words\n```json\n" + json.dumps([
                {"id": "M1", "file": "sol.sh", "line": 4, "original": "echo 3", "mutated": "echo 2"},
                {"id": "M2", "file": "sol.sh", "line": 4, "original": "echo 3", "mutated": "echo 2"},
                {"id": "M3", "file": "basic.sh", "line": 1, "original": "exit 0", "mutated": "exit 1"},
                {"id": "M4", "file": "sol.sh", "line": 1, "original": "a=1", "mutated": "a=1"},
                {"id": "M5", "file": "sol.sh", "line": 1, "original": "zzz", "mutated": "y"},
                {"id": "M6", "file": "sol.sh", "line": "x", "original": "b=2", "mutated": "b=3"}]) + "\n```")
            self.assertEqual(len(raw), 6)
            placed, skipped = r.place_mutants(raw, ["sol.sh:4: echo 3"])
            self.assertEqual([m["id"] for m in placed], ["M1", "M6"])
            self.assertEqual(placed[0]["line"], 4, "the occurrence nearest to the named line")
            self.assertTrue(placed[0]["changed"])
            self.assertFalse(placed[1]["changed"])
            self.assertEqual(skipped, {"duplicate": 1, "not an editable file": 1, "no change": 1,
                                       "original text not in the file": 1})
            self.assertEqual(r.parse_mutants("no json"), [])
            self.assertEqual(r.parse_mutants("[not json"), [])

    def test_mutant_status_kinds(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, test_timeout=5)
            mutation_project(r)
            tests = r.collect_tests(r.work)
            base = {k for k, _ in r.score(r.work)[2]}
            lim = {n: 2.0 for n, _ in tests}

            def status(code):
                m = {"id": "M", "file": "sol.sh", "pos": 0, "original": "echo 3", "mutated": code}
                d = r.mutant_dir(m)
                return r.mutant_status(d, tests, base, lim)[0]
            self.assertEqual(status("echo 0"), "killed")
            self.assertEqual(status("echo 2"), "survived")
            self.assertEqual(status("sleep 5; echo 3"), "timeout")
            (r.work / "basic.sh").write_text("sh sol.sh >/dev/null\n")
            tests = r.collect_tests(r.work)
            self.assertEqual(status("echo 'error: does not build' >&2; exit 1"), "invalid")
            for line in ("kv.c:3:5: error: expected expression", "x.c:1:10: fatal error: a.h: No such file",
                         "collect2: error: ld returned 1 exit status", "error[E0308]: mismatched types",
                         "a.c(3): error C2065: undeclared identifier"):
                self.assertEqual(status(f"echo '{line}' >&2; echo 'make: *** [Makefile:2: test] Error 1' >&2; exit 2"),
                                 "invalid", line)
            # run 20261220-223457: make's own line after a failed test was taken for a build error
            for line in ("make: *** [Makefile:2: test] Error 1", "error: test failed, to rerun pass --lib"):
                self.assertEqual(status(f"echo 'basic test failed: line 16'; echo '{line}' >&2; exit 2"),
                                 "killed", line)
            (r.work / "basic.sh").write_text("sh sol.sh >/dev/null; [ $? -eq 7 ] && kill -SEGV $$; exit 0\n")
            self.assertEqual(status("echo 3; exit 7"), "crashed", "a crash is counted apart, not as a kill")
            self.assertTrue((r.work / "sol.sh").read_text() == "echo 3\n", "the workspace itself is never mutated")

    def test_round_kills_a_survivor_with_a_new_test(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, mutation_rounds=1)
            mutation_project(r)
            fake = Fake(r, {
                "mutator": write_mutants([
                    {"id": "M1", "file": "sol.sh", "line": 1, "original": "echo 3", "mutated": "echo 0",
                     "spec_clause": "\"at least 1\""},
                    {"id": "M2", "file": "sol.sh", "line": 1, "original": "echo 3", "mutated": "echo 2",
                     "spec_clause": "\"exactly 3\"", "expected_effect": "prints 2"}]),
                "tester": lambda w, m: (w / "breaker_m1a.sh").write_text(EXACT_TEST)})
            r.call = fake
            r.deadline = float("inf")
            self.assertTrue(r.mutation_due(False))
            r.phase_mutation(1)
            self.assertEqual(fake.calls, ["mutator", "tester"])
            msg = fake.seen[1]["message"]
            self.assertIn("M2", msg)
            self.assertNotIn("M1 ", msg, "a killed mutant is not sent to the tester")
            self.assertIn("never from what the current code", msg)
            self.assertNotEqual(fake.seen[0]["workdir"], r.work, "the mutator works in a copy")
            self.assertIn("breaker_m1a.sh", mihenk.git(r.work, "ls-files"))
            log = (r.dir / "log.txt").read_text()
            self.assertIn("1 killed, 0 crashed, 0 timed out, 0 do not build, 1 survived", log)
            self.assertIn("breaker_m1a.sh kills M2", log)
            self.assertIn("mutation score 100%", r.mutation_log[0])
            kept = json.loads((r.dir / "mutants_1.json").read_text())
            self.assertEqual({m["id"]: m["status"] for m in kept}, {"M1": "killed", "M2": "survived"})
            self.assertEqual((r.work / "sol.sh").read_text(), "echo 3\n")
            self.assertFalse(r.mutation_due(True), "one round only")
            r.final_report(2, 2, [])
            self.assertIn("Mutation testing (experimental)", fake.seen[-1]["message"])

    def test_test_that_kills_nothing_is_removed_after_two_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, mutation_rounds=1)
            mutation_project(r)
            r.call = Fake(r, {
                "mutator": write_mutants([{"id": "M2", "file": "sol.sh", "line": 1, "original": "echo 3",
                                           "mutated": "echo 2"}]),
                "tester": lambda w, m: (w / "breaker_m1a.sh").write_text('echo "PASSED 1/1"\n')})
            r.deadline = float("inf")
            r.phase_mutation(1)
            self.assertEqual(r.call.calls.count("tester"), 2)
            self.assertIn("passes on every one of these mutants", r.call.seen[2]["message"])
            self.assertFalse((r.work / "breaker_m1a.sh").exists())
            self.assertIn("no test kills M2", (r.dir / "log.txt").read_text())

    def test_tester_without_its_file_gets_a_short_follow_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, mutation_rounds=1)
            mutation_project(r)

            def tester(w, m):
                if "An earlier session worked" in m:
                    (w / "breaker_m1a.sh").write_text(EXACT_TEST)
            r.call = Fake(r, {"mutator": write_mutants([{"id": "M2", "file": "sol.sh", "line": 1,
                                                          "original": "echo 3", "mutated": "echo 2"}]),
                              "tester": tester, "tester_out": "the check is verified and ready to wire in"})
            r.deadline = float("inf")
            r.phase_mutation(1)
            jobs = [s for s in r.call.seen if s["role"] == "tester"]
            self.assertEqual([s["title"] for s in jobs], ["mutation 1 tests 1", "mutation 1 tests 1 follow-up"])
            self.assertEqual([s["limit"] for s in jobs], [45.0, 15.0])
            self.assertIn("ready to wire in", jobs[1]["message"])
            self.assertIn("M2", jobs[1]["message"])
            self.assertIn("breaker_m1a.sh kills M2", (r.dir / "log.txt").read_text())

    def test_mutation_tests_go_in_small_batches_and_stop_at_the_time_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, mutation_rounds=1)
            mutation_project(r)
            (r.work / "sol.sh").write_text("echo 3\n")
            muts = [{"id": f"M{i}", "file": "sol.sh", "pos": 0, "line": 1, "original": "echo 3",
                     "mutated": f"echo {i}", "spec_clause": "", "expected_effect": "", "changed": False}
                    for i in (4, 5, 6)]
            r.deadline = float("inf")
            r.call = Fake(r, {})
            r.kill_survivors(1, muts, set(), {})
            self.assertEqual([s["title"] for s in r.call.seen],
                             ["mutation 1 tests 1", "mutation 1 tests 1 again",
                              "mutation 1 tests 2", "mutation 1 tests 2 again"], "no output: a full second attempt")
            self.assertNotIn("M6", r.call.seen[0]["message"])
            self.assertIn("one mutant at a time", r.call.seen[0]["message"])
            r.cfg["mutation_max_minutes"] = 4
            r.call = Fake(r, {})
            self.assertEqual(r.kill_survivors(1, muts, set(), {}), ([], []))
            self.assertEqual(r.call.calls, [])
            self.assertIn("no test tried for M4, M5, M6", (r.dir / "log.txt").read_text())

    def test_a_new_test_that_crashes_on_a_mutant_kills_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, mutation_rounds=1)
            mutation_project(r)
            crash = 'v=$(sh "$1"); if [ "$v" = 3 ]; then echo "PASSED 1/1"; else kill -SEGV $$; fi\n'
            r.call = Fake(r, {
                "mutator": write_mutants([{"id": "M2", "file": "sol.sh", "line": 1, "original": "echo 3",
                                           "mutated": "echo 2"}]),
                "tester": lambda w, m: (w / "breaker_m1a.sh").write_text(crash)})
            r.deadline = float("inf")
            r.phase_mutation(1)
            self.assertEqual(r.call.calls.count("tester"), 1, "a crash on the mutant is a kill, no second attempt")
            self.assertIn("breaker_m1a.sh", mihenk.git(r.work, "ls-files"))
            self.assertIn("breaker_m1a.sh kills M2", (r.dir / "log.txt").read_text())
            self.assertIn("mutation score 100%", r.mutation_log[0])

    def test_repeated_mutant_ids_are_renamed(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            (r.work / "sol.sh").write_text("echo 3\n")
            placed, _ = r.place_mutants([
                {"id": "M1", "file": "sol.sh", "line": 1, "original": "echo 3", "mutated": "echo 2"},
                {"id": "M1", "file": "sol.sh", "line": 1, "original": "echo 3", "mutated": "echo 0"},
                {"id": "M/1", "file": "sol.sh", "line": 1, "original": "echo 3", "mutated": "echo 4"},
                {"id": "M_1", "file": "sol.sh", "line": 1, "original": "echo 3", "mutated": "echo 5"}], [])
            ids = [m["id"] for m in placed]
            self.assertEqual(ids, ["M1", "M1-2", "M/1", "M_1-2"])
            self.assertEqual(len({r.mutant_dir(m).name for m in placed}), 4, "each mutant gets its own directory")

    def test_tester_may_not_change_other_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, mutation_rounds=1)
            mutation_project(r)

            def tester(w, m):
                (w / "breaker_m1a.sh").write_text(EXACT_TEST)
                (w / "test_mihenk.sh").write_text('echo "PASSED 1/1"\n')
                (w / "sol.sh").write_text("echo 9\n")
                (w / "breaker_9.sh").write_text('echo "FAILED: X y"\n')
            r.call = Fake(r, {"mutator": write_mutants([{"id": "M2", "file": "sol.sh", "line": 1,
                                                          "original": "echo 3", "mutated": "echo 2"}]),
                              "tester": tester})
            r.deadline = float("inf")
            r.phase_mutation(1)
            self.assertEqual((r.work / "sol.sh").read_text(), "echo 3\n")
            self.assertIn("-ge 1", (r.work / "test_mihenk.sh").read_text())
            self.assertFalse((r.work / "breaker_9.sh").exists())
            self.assertTrue((r.work / "breaker_m1a.sh").exists())

    def test_new_check_failing_on_the_solution_goes_to_the_referees(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, mutation_rounds=1)
            mutation_project(r, value="2")     # the solution itself prints 2: a real bug the old test missed
            r.call = Fake(r, {"mutator": write_mutants([{"id": "M1", "file": "sol.sh", "line": 1,
                                                          "original": "echo 2", "mutated": "echo 5"}]),
                              "tester": lambda w, m: (w / "breaker_m1a.sh").write_text(EXACT_TEST)})
            r.deadline = float("inf")
            judged = []
            r.validate_all = lambda fails: [judged.extend(k for k, _ in fails)] and [k for k, _ in fails]
            r.phase_mutation(1)
            self.assertEqual(judged, ["breaker_m1a:R2"], "kept although it kills no mutant: it fails on the solution")
            self.assertIn("fails on the accepted code: breaker_m1a:R2", (r.dir / "log.txt").read_text())
            self.assertIn("bugs found: breaker_m1a:R2", r.mutation_log[0])

    def test_no_usable_mutant_ends_the_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, mutation_rounds=1)
            mutation_project(r)
            r.call = Fake(r, {"mutator_out": "I could not find anything."})
            r.deadline = float("inf")
            r.phase_mutation(1)
            self.assertEqual(r.call.calls, ["mutator"])
            self.assertIn("no usable mutant", r.mutation_log[0])

    def test_schedule_first_clean_score_then_after_breakers(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, mutation_rounds=2)
            r.deadline = float("inf")
            self.assertTrue(r.mutation_due(False), "round 1 the first time every test passes")
            r.mutation_round = 1
            self.assertFalse(r.mutation_due(False), "round 2 waits for the breaker rounds")
            self.assertTrue(r.mutation_due(True))
            r.mutation_round = 2
            self.assertFalse(r.mutation_due(True))
            r.mutation_round = 0
            r.deadline = mihenk.time.time() + 10 * 60
            self.assertFalse(r.mutation_due(False), "not with less than 30 minutes left")

    def test_loop_runs_round_before_the_first_breaker(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, mutation_rounds=1)
            mutation_project(r)
            order = []
            r.phase_mutation = lambda n: order.append(f"m{n}") or setattr(r, "mutation_round", n)
            r.phase_breaker = lambda n: order.append(f"b{n}") or False
            r.goal_check = lambda: False
            r.deadline = float("inf")
            r.loop()
            self.assertEqual(order[:2], ["m1", "b1"])

    def test_changed_lines_since_the_chosen_solution(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            self.assertEqual(r.changed_lines(), [], "no solution commit yet")
            mutation_project(r)
            (r.work / "sol.sh").write_text("echo 3\nexit 0\n")
            mihenk.git(r.work, "commit", "-qam", "mihenk: fix tester:R1")
            self.assertEqual(r.changed_lines(), ["sol.sh:2: exit 0"])

    def test_state_keeps_mutation_fields_and_reads_a_49_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            r.mutation_round, r.mutation_log = 1, ["round 1: x"]
            r.save_state("loop")
            st = json.loads((r.dir / "state.json").read_text())
            self.assertEqual(st["state_version"], 1)
            (Path(tmp) / "b").mkdir()
            r2 = make_run(Path(tmp) / "b")
            r2.restore_state(st)
            self.assertEqual((r2.mutation_round, r2.mutation_log), (1, ["round 1: x"]))
            old = {k: v for k, v in st.items() if not k.startswith("mutation")}
            r2.restore_state(old)
            self.assertEqual((r2.mutation_round, r2.mutation_log), (0, []))
            log = r2.dir / "log.txt"
            self.assertNotIn("does not know", log.read_text() if log.exists() else "")

    def test_role_file_and_constants(self):
        agents = Path(mihenk.__file__).parent / "agents"
        text = (agents / "mihenk-mutator.md").read_text()
        self.assertIn('resource: ".mihenk/mutants.json"', text)
        self.assertIn("spec_clause", text)
        for table in (mihenk.ROLE_TIMEOUT, mihenk.ROLE_START, mihenk.ROLE_MIN, mihenk.ROLE_MAX, mihenk.HYBRID_ROLES):
            self.assertIn("mutator", table)
        for f in agents.glob("mihenk-*.md"):
            self.assertNotIn("kvstore", f.read_text().lower(), f"{f.name} must stay task-neutral")

    def test_mutator_writes_first_and_gets_more_time(self):
        """Run 20261220-223457: the mutator ran the tests on its own mutants and was stopped before it wrote the list."""
        text = (Path(mihenk.__file__).parent / "agents" / "mihenk-mutator.md").read_text()
        self.assertIn("at once, before any build or check", text)
        self.assertIn("Never run the tests on a mutant", text)
        self.assertIn("mutator", mihenk.BUDGET_TIMEOUT_ROLES)
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(Path(tmp))
            self.assertIn("mutator", r.budget_timeout_roles())
            msg = r.mutator_message(1, [])
            self.assertIn("before any build", msg)
            self.assertIn("Do not run the tests on a mutant", msg)


if __name__ == "__main__":
    unittest.main()
