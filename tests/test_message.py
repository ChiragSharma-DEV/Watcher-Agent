"""Unit tests for watcher_agent.message dataclasses and JSON serialization."""

import pytest
from watcher_agent.message import (
    CodingInstruction,
    ExecutionResult,
    ImplementationPlan,
    ReviewDecision,
)


def test_coding_instruction_serialization():
    instr = CodingInstruction(
        instruction_id="instr-123",
        task="Implement factorial",
        files_to_modify=["src/math.py"],
        expected_changes="Add factorial function",
        acceptance_criteria="pytest passes",
        working_directory="/tmp/test",
        context={"step": 1},
    )
    json_str = instr.to_json()
    assert "instr-123" in json_str
    assert "Implement factorial" in json_str

    deserialized = CodingInstruction.from_json(json_str)
    assert deserialized.instruction_id == "instr-123"
    assert deserialized.task == "Implement factorial"
    assert deserialized.files_to_modify == ["src/math.py"]
    assert deserialized.context == {"step": 1}


def test_execution_result_serialization():
    result = ExecutionResult(
        instruction_id="instr-123",
        success=True,
        exit_code=0,
        stdout="done",
        stderr="",
        git_diff="diff --git a/src/math.py ...",
        test_results="1 passed",
        error="",
    )
    json_str = result.to_json()
    assert "instr-123" in json_str

    deserialized = ExecutionResult.from_json(json_str)
    assert deserialized.instruction_id == "instr-123"
    assert deserialized.success is True
    assert deserialized.exit_code == 0
    assert "diff --git" in deserialized.git_diff


def test_implementation_plan_serialization():
    plan = ImplementationPlan(
        plan_id="plan-456",
        task="Add feature",
        analysis="Analysis text",
        steps=["Step 1", "Step 2"],
        files_to_modify=["feature.py"],
        acceptance_criteria="All tests pass",
        max_correction_cycles=3,
    )
    json_str = plan.to_json()
    assert "plan-456" in json_str

    deserialized = ImplementationPlan.from_json(json_str)
    assert deserialized.plan_id == "plan-456"
    assert deserialized.steps == ["Step 1", "Step 2"]
    assert deserialized.max_correction_cycles == 3


def test_review_decision_serialization():
    decision = ReviewDecision(
        instruction_id="instr-123",
        approved=False,
        feedback="Test failed",
        required_fixes=["Fix assertion in line 10"],
        git_diff_reviewed="diff content",
        test_results_reviewed="FAILED test",
    )
    json_str = decision.to_json()
    assert "Fix assertion in line 10" in json_str
    assert "Test failed" in json_str
