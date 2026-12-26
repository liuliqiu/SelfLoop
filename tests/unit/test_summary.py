from task_center.executor.summary import build_summary


def test_generic_success_summary() -> None:
    summary, text = build_summary(
        executable="echo",
        status="success",
        exit_code=0,
        term_signal=None,
        duration_ms=1200,
        timeout_seconds=60,
        stdout_tail=b"hello\n",
        stderr_tail=b"",
        stdout_lines=1,
        stderr_lines=0,
    )
    assert summary["kind"] == "generic"
    assert summary["headline"] == "执行成功"
    assert "执行成功" in text


def test_success_stderr_line_count_not_in_summary_text() -> None:
    summary, text = build_summary(
        executable="echo",
        status="success",
        exit_code=0,
        term_signal=None,
        duration_ms=1200,
        timeout_seconds=60,
        stdout_tail=b"hello\n",
        stderr_tail=b"warning\n",
        stdout_lines=19,
        stderr_lines=1,
    )
    assert "错误输出" not in text
    assert "错误输出" not in "".join(str(item) for item in summary["bullets"])
    assert summary["metrics"]["stderr_lines"] == 1


def test_generic_failure_contains_error() -> None:
    summary, text = build_summary(
        executable="false",
        status="failed",
        exit_code=1,
        term_signal=None,
        duration_ms=100,
        timeout_seconds=60,
        stdout_tail=b"",
        stderr_tail=b"something broke\n",
        stdout_lines=0,
        stderr_lines=1,
    )
    assert summary["headline"] == "执行失败"
    assert summary["error_excerpt"] == "something broke"
    assert "something broke" in text


def test_rsync_stats_summary() -> None:
    stdout = b"""Number of files: 3 (reg: 2, dir: 1)
Number of regular files transferred: 2
Total file size: 12.34G bytes
sent 1.23G bytes  received 45.6K bytes  12.34M bytes/sec
total size is 12.34G  speedup is 10.00
"""
    summary, text = build_summary(
        executable="/usr/bin/rsync",
        status="success",
        exit_code=0,
        term_signal=None,
        duration_ms=5000,
        timeout_seconds=60,
        stdout_tail=stdout,
        stderr_tail=b"",
        stdout_lines=5,
        stderr_lines=0,
    )
    assert summary["kind"] == "rsync"
    assert summary["metrics"]["files_transferred"] == 2
    assert summary["metrics"]["total_bytes"] > 0
    assert "2" in text
