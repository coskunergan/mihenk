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
           "harness_file": "harness_mihenk.sh", "model2_file": "model2_mihenk.sh", "breaker_glob": "breaker_*.sh", "test_timeout": 20, "parallel": 2}
    cfg.update(cfg_extra)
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

    def __call__(self, role, workdir, message, title, level=None, slot=0):
        self.calls.append(role)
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
                def call(role, workdir, message, title, level=None, slot=0, word=word):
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
                def call(role, workdir, message, title, level=None, slot=0, probe=probe):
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

            def call(role, workdir, message, title, level=None, slot=0):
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

            def call(role, workdir, message, title, level=None, slot=0):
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
                it = iter(pair)

                def call(role, workdir, message, title, level=None, slot=0):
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

            def fake_call(role, workdir, message, title, level=None, slot=0):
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

            def fake_call(role, workdir, message, title, level=None, slot=0):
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

            def split_call(role, workdir, message, title, level=None, slot=0):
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

            def model_call(role, workdir, message, title, level=None, slot=0):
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

            def fake_call(role, workdir, message, title, level=None, slot=0):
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

            def call(role, workdir, message, title, level=None, slot=0):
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

            def call(role, workdir, message, title, level=None, slot=0):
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

            def call(role, workdir, message, title, level=None, slot=0):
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

            def fake_call(role, workdir, message, title, level=None, slot=0):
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

            def fake_call(role, workdir, message, title, level=None, slot=0):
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


if __name__ == "__main__":
    unittest.main()
