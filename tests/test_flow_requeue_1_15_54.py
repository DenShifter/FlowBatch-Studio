"""1.15.54: a Flow scene that keeps failing goes to the end of the queue at most 3 times, then it is failed."""
import pytest

from flowbatch import web_server
from flowbatch.web_server import WebState


def _state(tmp_path, scenes=2):
    state = WebState(tmp_path / "workspace")
    body = "".join(f"SCENE {n:03d} | 00:0{n-1}–00:0{n} | 1 sec\nPROMPT: Scene {n}.\n" for n in range(1, scenes + 1))
    state.save_upload("master", "master.txt", body.encode())
    state.start_flow_queue()
    return state


def test_the_limit_is_three_passes():
    assert web_server.FLOW_MAX_REQUEUE_PASSES == 3
    assert web_server.FLOW_RETRY_DELAY_SECONDS == 60


def test_a_scene_is_requeued_three_times_and_then_failed(tmp_path):
    state = _state(tmp_path, scenes=1)
    for expected_pass in (1, 2, 3):
        prompt = state.next_flow_prompt()
        assert prompt["number"] == 1
        result = state.requeue_flow_scene(1, lease_id=prompt["lease_id"], message="save failed")
        assert result["requeued"] is True
        assert result["requeue_count"] == expected_pass
        assert result["pending"] == 1
    prompt = state.next_flow_prompt()
    result = state.requeue_flow_scene(1, lease_id=prompt["lease_id"], message="save failed again")
    assert result["requeued"] is False
    assert result["status"] == "done_with_errors"
    snapshot = state.flow_queue_snapshot()
    assert snapshot["errors"][0]["number"] == 1
    assert snapshot["errors"][0]["status"] == "failed"
    assert len(snapshot["requeued"]) == 3


def test_a_requeued_scene_goes_to_the_end_and_the_next_scene_starts_at_once(tmp_path):
    state = _state(tmp_path, scenes=2)
    first = state.next_flow_prompt()
    assert first["number"] == 1
    state.requeue_flow_scene(1, lease_id=first["lease_id"], message="")
    assert state.next_flow_prompt()["number"] == 2  # no pause: the queue moves on immediately


def test_a_stale_lease_does_not_change_the_queue(tmp_path):
    state = _state(tmp_path, scenes=1)
    state.next_flow_prompt()
    result = state.requeue_flow_scene(1, lease_id="not-the-lease", message="late report")
    assert result["ignored"] is True and result["lease_expired"] is True
    assert state.flow_queue_snapshot()["pending"] == 0
    assert state.flow_queue_snapshot()["requeued"] == []


def test_another_scene_number_is_refused(tmp_path):
    state = _state(tmp_path, scenes=2)
    prompt = state.next_flow_prompt()
    with pytest.raises(ValueError):
        state.requeue_flow_scene(2, lease_id=prompt["lease_id"], message="")


def test_a_non_repeatable_error_is_failed_at_once_and_not_requeued(tmp_path):
    state = _state(tmp_path, scenes=1)
    prompt = state.next_flow_prompt()
    reported = state.report_flow_result(1, "error", "Flow refused the prompt.", retryable=False, attempt=0)
    assert reported["requeued"] is False
    assert reported["status"] == "done_with_errors"
    assert state.flow_queue_snapshot()["requeued"] == []
    assert prompt["number"] == 1


def test_a_repeatable_error_after_the_retry_is_requeued_not_failed(tmp_path):
    state = _state(tmp_path, scenes=1)
    state.next_flow_prompt()
    state.report_flow_result(1, "error", "first", retryable=True, attempt=0)
    with state.flow_lock:
        for row in state.flow_pending:
            row["ready_at"] = 0.0
    state.next_flow_prompt()
    reported = state.report_flow_result(1, "error", "again", retryable=True, attempt=1)
    assert reported["requeued"] is True
    assert reported["status"] == "running"


def test_a_stopped_queue_does_not_requeue(tmp_path):
    state = _state(tmp_path, scenes=1)
    state.next_flow_prompt()
    state.stop_flow_queue()
    reported = state.report_flow_result(1, "error", "late", retryable=True, attempt=0)
    assert reported.get("requeued") in (False, None)
    assert state.flow_queue_snapshot()["requeued"] == []


def test_a_new_queue_start_clears_the_requeue_history(tmp_path):
    state = _state(tmp_path, scenes=1)
    prompt = state.next_flow_prompt()
    state.requeue_flow_scene(1, lease_id=prompt["lease_id"], message="x")
    assert state.flow_queue_snapshot()["requeued"]
    state.stop_flow_queue()
    state.start_flow_queue()
    assert state.flow_queue_snapshot()["requeued"] == []
