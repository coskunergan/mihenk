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
           "test_template": "sh {file}", "tester_file": "test_mihenk.sh", "model_file": "model_mihenk.sh",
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
            r.check_shared_failures = clean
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


class CrossCheckTests(unittest.TestCase):
    """The tester's test against an independent model: a shared misreading must not pass unnoticed."""

    def setup_models(self, r, test_body, own_ok=True):
        (r.work / "test_mihenk.sh").write_text(test_body)
        (r.dir / "private").mkdir(exist_ok=True)
        (r.dir / "private" / "model_mihenk.sh").write_text("MODEL=own\n")
        (r.dir / "private" / "model2_mihenk.sh").write_text("MODEL=independent\n")
        mihenk.git(r.work, "add", "-A")
        mihenk.git(r.work, "commit", "-qm", "tester")

    # the test reads which model it runs against from the first file on its command line
    TEST = ("case \"$0\" in *) ;; esac\n"
            "if grep -q independent model2_mihenk.sh 2>/dev/null; then echo 'FAILED: R16 x'; echo 'PASSED 9/10'; exit 1; fi\n"
            "echo 'PASSED 10/10'\n")

    def referees(self, r, verdicts):
        outs = iter(verdicts)
        r.call = Fake(r, {})
        r.call.actions["referee_out"] = None

        def call(role, workdir, message, title, level=None, slot=0):
            r.call.calls.append(role)
            return next(outs) if role == "referee" else ""
        r.call = call
        r.call.calls = []
        return r.call

    def test_both_referees_say_right_keeps_the_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            self.setup_models(r, self.TEST)
            calls = self.referees(r, ["TEST_RIGHT", "TEST_RIGHT"])
            r.cross_check()
            self.assertNotIn("tester:R16", r.disputed)
            self.assertEqual(calls.calls.count("referee"), 2)

    def test_split_referees_exclude_the_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            self.setup_models(r, self.TEST)
            self.referees(r, ["TEST_RIGHT", "TEST_WRONG"])
            r.cross_check()
            self.assertIn("tester:R16", r.disputed)

    def test_both_wrong_sends_the_check_back_to_the_tester(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            self.setup_models(r, self.TEST)
            self.referees(r, ["TEST_WRONG", "TEST_WRONG"])
            fixed = []
            r.tester_fix = lambda key, text, file, report: fixed.append(key) or True
            r.cross_check()
            self.assertEqual(fixed, ["tester:R16"])
            self.assertNotIn("tester:R16", r.disputed)

    def test_no_difference_no_referee(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp)
            self.setup_models(r, "echo 'PASSED 10/10'\n")
            calls = self.referees(r, [])
            r.cross_check()
            self.assertEqual(calls.calls, [])


if __name__ == "__main__":
    unittest.main()
