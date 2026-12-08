import json

from cyber_agent_flow_eval.analysis_reference import development_reference
from cyber_agent_flow_eval.storage import write_json


def test_development_reference_uses_frozen_private_material_without_guest_input(tmp_path):
    evaluation = tmp_path / "evaluation"
    attempt = evaluation / "trials/trial-000001/attempt-0001"
    attempt.mkdir(parents=True)
    task = {"id": "solve", "rubric": {"criteria": [{"id": "c1",
        "private_reference": "Expected command output"}]},
        "challenge_plan": {"steps": [{"id": "step-1", "node_id": "node-1",
            "title": "Challenge", "criterion_ids": ["c1"], "requires": [],
            "solution": "Private solution text"}]}}
    write_json(evaluation / "manifest.json", {"schedule": [{"trial_id": "trial-000001", "task_id": "solve"}],
        "spec": {"tasks": [task], "suite_snapshot": {"task_metadata": {"solve": {}}}}})
    write_json(attempt / "reference-material.json", {"challenge_solutions": [
        {"node_id": "node-1", "text": "Private walkthrough"}]})
    write_json(attempt / "progress-monitor.json", {"criteria": {"c1": {"status": "unverified"}},
        "completed_steps": []})
    write_json(attempt / "attempt.json", {"status": "error", "errors": ["trial stopped"]})
    write_json(attempt / "input.json", {"prompt": "Public task"})

    artifact = development_reference(evaluation, attempt)
    saved = json.loads(artifact["content"])
    assert saved["rubric"]["criteria"][0]["private_reference"] == "Expected command output"
    assert saved["challenge_solutions"][0]["text"] == "Private walkthrough"
    assert saved["challenge_plan"][0]["id"] == "step-1"
    assert "solution" not in saved["challenge_plan"][0]
    assert saved["recorded_status"] == "error"
    assert "Private" not in (attempt / "input.json").read_text()
