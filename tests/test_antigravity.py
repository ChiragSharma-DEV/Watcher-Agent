"""Unit tests for AntigravityAgent reasoning, planning, review, and loop prevention."""

import os
import tempfile
import pytest
from watcher_agent.antigravity import AntigravityAgent
from watcher_agent.message import CodingInstruction, ExecutionResult, ReviewDecision


def test_analyze_and_plan():
    ag = AntigravityAgent()
    plan = ag.analyze_and_plan("Add add(a, b) function to `math.py`")

    assert plan.plan_id
    assert "math.py" in plan.files_to_modify
    assert len(plan.steps) > 0
    assert "add" in plan.analysis


def test_create_instruction():
    ag = AntigravityAgent()
    ag.analyze_and_plan("Implement `src/service.py`")
    instr = ag.create_instruction()

    assert instr.instruction_id
    assert "src/service.py" in instr.files_to_modify
    assert "src/service.py" in instr.task or "Implement" in instr.task


def test_review_approves_when_diff_and_tests_pass():
    ag = AntigravityAgent()
    instr = CodingInstruction(
        instruction_id="i1",
        task="Test task",
        files_to_modify=["a.py"],
    )
    res = ExecutionResult(
        instruction_id="i1",
        success=True,
        exit_code=0,
        git_diff="diff --git a/a.py b/a.py\n+x = 1\n",
        test_results="1 passed in 0.01s",
    )
    decision = ag.review(instr, res)
    assert decision.approved is True
    assert ag.approve(decision) is True
    assert len(decision.required_fixes) == 0


def test_review_rejects_empty_git_diff():
    ag = AntigravityAgent()
    instr = CodingInstruction(instruction_id="i1", task="Test task")
    res = ExecutionResult(
        instruction_id="i1",
        success=True,
        exit_code=0,
        git_diff="",  # No changes made
        test_results="1 passed",
    )
    decision = ag.review(instr, res)
    assert decision.approved is False
    assert "No Git diff produced" in decision.feedback


def test_review_rejects_failed_tests():
    ag = AntigravityAgent()
    instr = CodingInstruction(instruction_id="i1", task="Test task")
    res = ExecutionResult(
        instruction_id="i1",
        success=True,
        exit_code=0,
        git_diff="diff --git a/a.py ...",
        test_results="FAILED test_something.py::test_fail - AssertionError",
    )
    decision = ag.review(instr, res)
    assert decision.approved is False
    assert any("failing tests" in f.lower() for f in decision.required_fixes)


def test_request_fixes_creates_corrective_instruction():
    ag = AntigravityAgent(max_correction_cycles=3)
    instr = CodingInstruction(
        instruction_id="i1",
        task="Fix calculation in `calc.py`",
        files_to_modify=["calc.py"],
    )
    decision = ReviewDecision(
        instruction_id="i1",
        approved=False,
        feedback="Test failed with AssertionError",
        required_fixes=["Correct logic on line 5"],
        git_diff_reviewed="diff...",
        test_results_reviewed="FAILED",
    )
    fix_instr = ag.request_fixes(instr, decision, cycle=0)
    assert fix_instr is not None
    assert "FIX:" in fix_instr.task
    assert "Correct logic on line 5" in fix_instr.task
    assert fix_instr.files_to_modify == ["calc.py"]


def test_loop_prevention_at_cycle_limit():
    ag = AntigravityAgent(max_correction_cycles=2)
    instr = CodingInstruction(instruction_id="i1", task="Task")
    decision = ReviewDecision(
        instruction_id="i1",
        approved=False,
        feedback="Still failed",
        required_fixes=["Fix it"],
    )

    # cycle 0 < 2 -> should allow fix
    fix0 = ag.request_fixes(instr, decision, cycle=0)
    assert fix0 is not None

    # cycle 1 < 2 -> should allow fix
    fix1 = ag.request_fixes(instr, decision, cycle=1)
    assert fix1 is not None

    # cycle 2 >= 2 -> MUST terminate, return None to prevent infinite loop
    fix2 = ag.request_fixes(instr, decision, cycle=2)
    assert fix2 is None


def test_approved_decision_returns_no_fix():
    ag = AntigravityAgent()
    instr = CodingInstruction(instruction_id="i1", task="Task")
    decision = ReviewDecision(instruction_id="i1", approved=True)
    fix = ag.request_fixes(instr, decision, cycle=0)
    assert fix is None
