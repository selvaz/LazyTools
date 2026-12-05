import io
import json
from subprocess import CompletedProcess

import pytest

from lazytools.pipeline.writer import Base, CodexThread, ConfigurationError, Published, RateLimited, Stop

THREAD = "123e4567-e89b-42d3-a456-426614174000"
BASE = Base("main", "a" * 40, "pipeline/example", None, "operation")


class Process:
    pid = 123

    def __init__(self, stdout, event, *, code=None, stderr=b""):
        self.code = code
        self.stdin = io.BytesIO()
        stdout.write(event)
        stdout.flush()
        if stderr:
            self.stderr = stderr

    def poll(self):
        return self.code


class Git:
    def __init__(self, root, published=None):
        self.root = root
        self.result = published

    def published(self, base, *, pushed=False):
        assert pushed
        return self.result


def writer(tmp_path, event, *, code=None, stderr=b"", published=None, shell=None):
    def spawn(argv, **kwargs):
        if stderr:
            kwargs["stderr"].write(stderr)
            kwargs["stderr"].flush()
        return Process(kwargs["stdout"], event, code=code)

    return CodexThread("codex", "asenvcfg_legacy", Git(tmp_path, published), lambda: 0,
                       spawn=spawn, shell=shell or (lambda *a, **k: None))


def test_submit_parses_thread_and_prompt_rules(tmp_path):
    seen = {}

    def spawn(argv, **kwargs):
        seen["argv"] = argv
        process = Process(kwargs["stdout"], json.dumps({"type": "thread.started", "thread_id": THREAD}).encode() + b"\n")
        original = process.stdin.close
        process.stdin.close = lambda: (seen.setdefault("prompt", process.stdin.getvalue().decode()), original())[1]
        return process

    cloud = CodexThread("codex", "asenvcfg_old", Git(tmp_path), lambda: 0, spawn=spawn)
    assert cloud.submit("Do it", BASE) == THREAD
    assert "--env" not in seen["argv"]
    prompt = seen["prompt"]
    for phrase in ("ONLY to branch pipeline/example", "Never force push", "Never push to any other branch",
                   "Never open, edit or merge a PR", "plain push only", "FINAL_HEAD=<sha>"):
        assert phrase in prompt


def test_submit_auth_and_rate_limit(tmp_path):
    with pytest.raises(ConfigurationError):
        writer(tmp_path, b"", code=1, stderr=b"401 unauthorized").submit("x", BASE)
    with pytest.raises(RateLimited):
        writer(tmp_path, b"", code=1, stderr=b"429 rate limit").submit("x", BASE)


def test_submit_unknown_early_exit(tmp_path):
    with pytest.raises(Stop, match="outcome unknown"):
        writer(tmp_path, b"", code=2, stderr=b"bad invocation").submit("x", BASE)


def test_poll_published_wins(tmp_path):
    cloud = writer(tmp_path, b"", published="b" * 40)
    assert cloud.poll(THREAD, BASE) == Published(BASE.branch, "b" * 40)


def write_record(tmp_path, *events, alive=False):
    path = tmp_path / "run-abcd.jsonl"
    path.write_text("\n".join(json.dumps(x) for x in ({"type": "thread.started", "thread_id": THREAD}, *events)))
    path.with_suffix(".pid").write_text(str(1 if alive else 99999999))
    return path


def test_poll_pending_and_failed(tmp_path):
    cloud = writer(tmp_path, b"")
    write_record(tmp_path, {"type": "turn.started"}, alive=True)
    assert cloud.poll(THREAD, BASE) is None
    (tmp_path / "run-abcd.jsonl").write_text("\n".join(map(json.dumps, [
        {"type": "thread.started", "thread_id": THREAD}, {"type": "turn.failed"}
    ])))
    with pytest.raises(Stop, match=r"turn\.failed"):
        cloud.poll(THREAD, BASE)


@pytest.mark.parametrize("terminal", [True, False])
def test_poll_resumes_completed_or_gone(tmp_path, terminal):
    events = [{"type": "turn.completed"}] if terminal else [{"type": "turn.started"}]
    write_record(tmp_path, *events)
    response = b'{"type":"item.completed","item":{"type":"agent_message","text":"finished"}}\n'
    def shell(*args, **kwargs):
        return CompletedProcess(args, 0, response, b"")
    cloud = writer(tmp_path, b"", shell=shell)
    with pytest.raises(Stop, match="finished without pushing"):
        cloud.poll(THREAD, BASE)
