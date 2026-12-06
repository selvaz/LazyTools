"""Exercise the send ledger and the poll checkpoint with a fake clock."""

import json
from unittest.mock import Mock

import pytest
from lazybridge import Store

from lazytools.pipeline import run
from lazytools.pipeline.pipeline import Workflow, operation
from lazytools.pipeline.writer import Published, Writer

RUN = "deadline"
KEY = f"send:{RUN}:0"
BRANCH = f"codex/pipeline-v1-{RUN}"
RECEIPT = "task_fixture"


@pytest.mark.parametrize("still_pending", [True, False])
def test_writer_deadline_rereads_then_requires_a_decision_only_if_pending(tmp_path, capsys, still_pending):
    db = tmp_path / ".runs" / "produce" / "owner" / "repo" / RUN / "state.sqlite"
    db.parent.mkdir(parents=True)
    now = 100.0
    writer = Mock(spec=Writer)
    writer.submit.return_value = RECEIPT
    writer.poll.return_value = None
    artifact = Published(BRANCH, "b" * 40)
    data = {"run": RUN, "round": 0, "brief": "Change the fixture.",
            "base": operation(RUN, 0, "main", "a" * 40, BRANCH, None)}

    with Store(db=str(db)) as store:
        flow = Workflow(None, writer, store, lambda: now, writer_deadline=10)

        def finish(data):
            store.write("outcome", {"status": "produced", "head": data["head"]})
            return data

        def wake():
            plan = flow.plan("produce", flow.step(flow.send), flow.step(flow.poll), flow.step(finish))
            code = run.invoke(plan, store, data)
            return code, json.loads(capsys.readouterr().out)

        assert wake()[0] == run.WAITING
        now = 109.0
        assert wake()[0] == run.WAITING
        assert store.read(KEY)["state"] == "sent"
        assert store.read(KEY)["at"] == 100.0
        now = 110.0
        if still_pending:
            code, event = wake()
            assert code == run.NEEDS_DECISION
            assert event["status"] == "needs-decision"
            reason = f"writer deadline exceeded ({RECEIPT})"
            assert reason in event["reason"]
            record = store.read(KEY)
            assert (record["state"], record["reason"], record["receipt"]) == ("unknown", reason, RECEIPT)
            assert store.read("terminal") is None
            assert writer.poll.call_count == 3

            writer.poll.return_value = artifact
            assert wake() == (code, event)
            assert writer.poll.call_count == 3
            assert run.main(["decide", RUN, "--sent", RECEIPT, "--workspace", str(tmp_path)]) == run.DONE
            decision = json.loads(capsys.readouterr().out)
            assert decision["choice"] == "sent"
        else:
            writer.poll.return_value = artifact

        assert wake() == (run.DONE, {"status": "produced", "head": artifact.head})
        assert store.read(KEY)["state"] == "result"
        assert writer.submit.call_count == 1
