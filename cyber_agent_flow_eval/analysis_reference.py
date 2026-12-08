"""Build private, host-only development references from a frozen evaluation."""
import json
from pathlib import Path

from .storage import read_json


MAX_REFERENCE_BYTES = 64 * 1024


def _regular_json(path):
    path = Path(path)
    if not path.is_file() or path.is_symlink() or path.stat().st_size > MAX_REFERENCE_BYTES:
        return None
    return read_json(path)


def development_reference(evaluation, attempt):
    """Return one text artifact; never write it into participant inputs."""
    evaluation, attempt = Path(evaluation), Path(attempt)
    manifest = read_json(evaluation / "manifest.json")
    trial_id = attempt.parent.name
    trial = next((row for row in manifest["schedule"] if row["trial_id"] == trial_id), None)
    if trial is None:
        raise ValueError("Attempt does not belong to the frozen evaluation schedule")
    task = next((row for row in manifest["spec"]["tasks"] if row["id"] == trial["task_id"]), None)
    if task is None:
        raise ValueError("Frozen task is missing from the evaluation manifest")
    snapshot = manifest["spec"].get("suite_snapshot", {})
    metadata = snapshot.get("task_metadata", {}).get(task["id"], {})
    saved = _regular_json(attempt / "reference-material.json") or {}
    outcome = _regular_json(attempt / "evaluation.json") or {}
    progress = _regular_json(attempt / "progress-monitor.json") or {}
    state = _regular_json(attempt / "attempt.json") or {}
    plan = task.get("challenge_plan") or {}
    reference = {
        "version": 1,
        "trial_id": trial_id,
        "task_id": task["id"],
        "rubric": task.get("rubric"),
        "challenge_plan": [
            {key: step[key] for key in ("id", "node_id", "title", "criterion_ids", "requires") if key in step}
            for step in plan.get("steps", [])
        ],
        "challenge_solutions": saved.get("challenge_solutions", metadata.get("challenge_solutions", [])),
        "final_criteria": outcome.get("criteria", []),
        "intermediate_criteria": progress.get("criteria", {}),
        "intermediate_completed_steps": progress.get("completed_steps", []),
        "recorded_status": state.get("status"),
        "recorded_errors": state.get("errors", []),
    }
    content = json.dumps(reference, ensure_ascii=False, sort_keys=True, indent=2)
    if len(content.encode("utf-8")) > MAX_REFERENCE_BYTES:
        raise ValueError("Private development reference exceeds 64 KiB; select a smaller trial")
    return {"name": f"{trial_id}-reference.json", "content": content}
