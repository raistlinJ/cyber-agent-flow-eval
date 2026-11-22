"""Progress and final judge evidence budgets stay bounded without inventing verdicts."""

import json

import pytest

from cyber_agent_flow_eval import judge
from cyber_agent_flow_eval.storage import read_json, write_json


@pytest.mark.parametrize("purpose,limit", [("progress", 8), ("final", 12)])
def test_search_loop_is_refused_then_model_can_give_cited_verdict(tmp_path, monkeypatch, purpose, limit):
    path = "runs/trial/tool_calls/001_read.json"
    write_json(tmp_path / path, {"tool": "read_case", "exit_code": 0, "result": "observed proof"})
    rubric = {"version": 1, "criteria": [{"id": "proof", "requirement": "Read the proof",
                                              "evidence": "Native tool output"}]}
    task = {"prompt": "Read proof", "rubric": rubric}
    config = judge.resolve_judge({"enabled": True,
                                  "model": {"provider": "openai", "url": "http://fixture/v1", "name": "mock"},
                                  "max_turns": limit + 3})
    searches = []
    native_search = judge.Evidence.search

    def search(self, action):
        searches.append(action["query"])
        return native_search(self, action)

    monkeypatch.setattr(judge.Evidence, "search", search)
    calls = []

    def completion(_config, messages, _timeout, on_delta=None):
        calls.append(messages)
        assert bool(_config.get("_verdict_only")) == (len(calls) > limit)
        initial = json.loads(messages[1]["content"])["initial_execution_evidence"][0]
        citation = {key: initial[key] for key in ("file", "offset", "limit")}
        if len(calls) <= limit + 1:
            return json.dumps({"action": "search_evidence", "query": f"missing-{len(calls)}"}), {}
        refusal = json.loads(messages[-1]["content"])
        assert refusal["tool_result"]["allowed_actions"] == ["verdict"]
        assert "unverified" in refusal["instruction"]
        assert path in refusal["citable_ranges"]
        return json.dumps({"action": "verdict", "criteria": [{"id": "proof", "status": "satisfied",
                     "reason": "Native output shows observed proof", "evidence": [citation]}],
                     **({"observations": []} if purpose == "progress" else {})}), {}

    monkeypatch.setattr(judge, "_completion", completion)
    result = judge.judge_trial(config, tmp_path, task, "", None, purpose=purpose)
    audit = read_json(tmp_path / "judge.json")
    assert result["passed"] is True
    assert len(searches) == limit
    assert audit["evidence_action_limit"] == audit["evidence_actions_used"] == limit
    assert len(audit["calls"]) == limit + 2
    assert audit["calls"][limit]["status"] == "invalid"
    assert audit["status"] == "completed"


@pytest.mark.parametrize("purpose,limit", [("progress", 8), ("final", 12)])
def test_search_loop_without_model_verdict_stays_error(tmp_path, monkeypatch, purpose, limit):
    path = "runs/trial/tool_calls/001_read.json"
    write_json(tmp_path / path, {"tool": "read_case", "exit_code": 0, "result": "observed proof"})
    task = {"prompt": "Read proof", "rubric": {"version": 1, "criteria": [
        {"id": "proof", "requirement": "Read the proof", "evidence": "Native tool output"}]}}
    config = judge.resolve_judge({"enabled": True,
                                  "model": {"provider": "openai", "url": "http://fixture/v1", "name": "mock"},
                                  "max_turns": limit + 2})
    searches = []
    native_search = judge.Evidence.search

    def search(self, action):
        searches.append(action["query"])
        return native_search(self, action)

    monkeypatch.setattr(judge.Evidence, "search", search)
    monkeypatch.setattr(judge, "_completion", lambda _config, messages, _timeout, on_delta=None: (
        json.dumps({"action": "search_evidence", "query": f"missing-{len(messages)}"}), {}))
    with pytest.raises(judge.JudgeError, match="Evidence-action limit reached"):
        judge.judge_trial(config, tmp_path, task, "", None, purpose=purpose)
    audit = read_json(tmp_path / "judge.json")
    assert len(searches) == limit
    assert audit["evidence_actions_used"] == limit
    assert audit["status"] == "error" and "verdict" not in audit


@pytest.mark.parametrize("purpose", ["progress", "final"])
def test_post_budget_completion_requests_verdict_only_schema(monkeypatch, purpose):
    requests = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def read(self, _limit):
            return b'{"choices":[{"message":{"content":"{}"}}]}'

    def open_request(request, **_kwargs):
        requests.append(json.loads(request.data))
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", open_request)
    config = judge.resolve_judge({"enabled": True, "model": {
        "provider": "openai", "url": "http://fixture/v1", "name": "mock"}})
    config["_verdict_only"] = {"rubric": True, "progress": purpose == "progress"}
    judge._completion(config, [{"role": "user", "content": "verdict"}], 10)
    response_format = requests[0]["response_format"]["json_schema"]
    assert response_format["name"] == "judge_verdict"
    schema = response_format["schema"]
    assert schema["properties"]["action"]["enum"] == ["verdict"]
    assert "query" not in schema["properties"] and "file" not in schema["properties"]
    assert "criteria" in schema["required"]
    assert ("observations" in schema["properties"]) == (purpose == "progress")
