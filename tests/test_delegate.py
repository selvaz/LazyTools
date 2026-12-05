from unittest.mock import patch

import pytest

from lazytools.delegate import Handle, delegate


def test_read_only_forces_job():
    with patch("lazytools.delegate.launch.launch", return_value="job-1") as launch:
        handle = delegate("inspect", "/repo", profile="read-only")
    assert handle == Handle("job-1", "job")
    assert launch.call_args.kwargs["approach"] == "job"


def test_strict_cloud_refused():
    with pytest.raises(ValueError, match="strict"):
        delegate("change", "/repo", where="cloud", mode="strict")


@pytest.mark.parametrize("task", ["merge the default branch", "force push to main", "push to master branch"])
def test_default_branch_operations_are_hard_denied(task):
    with pytest.raises(ValueError, match="may not"):
        delegate(task, "/repo")


def test_wait_is_bounded():
    handle = Handle("missing", "job")
    with patch.object(Handle, "status", return_value={"status": "running"}):
        assert handle.wait(0)["timed_out"] is True
