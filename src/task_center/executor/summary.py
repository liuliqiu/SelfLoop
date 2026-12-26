"""Deterministic run summaries (no LLM, no network)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from task_center.timeutil import human_bytes, human_duration

_RSYNC_FILES = re.compile(r"Number of regular files transferred:\s*([\d,]+)")
_RSYNC_ALL_FILES = re.compile(r"Number of files:\s*([\d,]+)")
_RSYNC_TOTAL = re.compile(r"Total file size:\s*([\d.]+)\s*([KMGTP]?) bytes")
_RSYNC_SENT = re.compile(
    r"sent\s+([\d.]+)\s*([KMGTP]?) bytes.*?([\d.]+)\s*([KMGTP]?) bytes/sec",
    re.DOTALL,
)
_UNIT = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4, "P": 1024**5}


def _number(value: str) -> float:
    return float(value.replace(",", ""))


def _bytes(value: str, unit: str) -> int:
    return int(_number(value) * _UNIT.get(unit, 1))


def _last_error(stderr_text: str) -> str | None:
    for line in reversed(stderr_text.splitlines()):
        cleaned = line.strip()
        if cleaned:
            return cleaned[:200]
    return None


def _tail_text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _rsync_summary(
    *,
    executable: str,
    stdout_text: str,
    status: str,
    exit_code: int | None,
) -> dict[str, Any] | None:
    if Path(executable).name != "rsync":
        return None
    files_match = _RSYNC_FILES.search(stdout_text) or _RSYNC_ALL_FILES.search(stdout_text)
    total_match = _RSYNC_TOTAL.search(stdout_text)
    sent_match = _RSYNC_SENT.search(stdout_text)
    if not (files_match or total_match or sent_match):
        return None
    files = int(files_match.group(1).replace(",", "")) if files_match else None
    total = _bytes(total_match.group(1), total_match.group(2)) if total_match else None
    sent = _bytes(sent_match.group(1), sent_match.group(2)) if sent_match else None
    speed = _bytes(sent_match.group(3), sent_match.group(4)) if sent_match else None
    bullets: list[str] = []
    if files is not None:
        bullets.append(f"传输 {files:,} 个文件")
    if total is not None:
        bullets.append(f"总大小 {human_bytes(total)}")
    if speed:
        bullets.append(f"平均速度 {human_bytes(speed)}/s")
    elif sent:
        bullets.append(f"发送 {human_bytes(sent)}")
    if status == "success":
        headline = "rsync 同步完成"
    elif exit_code == 23:
        headline = "rsync 部分文件传输失败（退出码 23）"
    else:
        headline = "rsync 执行结束"
    return {
        "kind": "rsync",
        "headline": headline,
        "bullets": bullets,
        "metrics": {
            "files_transferred": files,
            "total_bytes": total,
            "sent_bytes": sent,
            "speed_bps": speed,
        },
        "error_excerpt": None,
    }


def build_summary(
    *,
    executable: str,
    status: str,
    exit_code: int | None,
    term_signal: int | None,
    duration_ms: int | None,
    timeout_seconds: int,
    stdout_tail: bytes,
    stderr_tail: bytes,
    stdout_lines: int,
    stderr_lines: int,
) -> tuple[dict[str, Any], str]:
    """Build a structured summary and a one-line text version."""
    stdout_text = _tail_text(stdout_tail)
    stderr_text = _tail_text(stderr_tail)
    duration = (duration_ms or 0) / 1000
    error = _last_error(stderr_text)
    if status == "success":
        headline = "执行成功"
        bullets = [f"用时 {human_duration(duration)}", "退出码 0", f"输出 {stdout_lines} 行"]
    elif status == "timed_out":
        headline = "执行超时"
        bullets = [
            f"超时阈值 {human_duration(timeout_seconds)}",
            f"已运行 {human_duration(duration)}",
        ]
    elif status == "cancelled":
        headline = "已取消"
        bullets = [f"运行 {human_duration(duration)}"]
    elif status == "interrupted":
        headline = "运行被中断"
        bullets = [f"已运行 {human_duration(duration)}", "服务重启或进程异常退出"]
    else:
        headline = "执行失败"
        if term_signal is not None:
            bullets = [f"被信号 {term_signal} 终止", f"用时 {human_duration(duration)}"]
        elif exit_code is not None:
            bullets = [f"退出码 {exit_code}", f"用时 {human_duration(duration)}"]
        else:
            bullets = [f"用时 {human_duration(duration)}"]
        if error:
            bullets.append(f"错误：{error}")
    # Ordinary successful-run stderr line counts stay in structured metrics
    # only; they are not user-facing summary text (issue #37).

    rsync = _rsync_summary(
        executable=executable,
        stdout_text=stdout_text,
        status=status,
        exit_code=exit_code,
    )
    if rsync is not None:
        if error:
            rsync["error_excerpt"] = error
        summary = rsync
    else:
        summary = {
            "kind": "generic",
            "headline": headline,
            "bullets": bullets,
            "metrics": {
                "exit_code": exit_code,
                "signal": term_signal,
                "duration_ms": duration_ms,
                "stdout_lines": stdout_lines,
                "stderr_lines": stderr_lines,
            },
            "error_excerpt": error,
        }
    summary_text = summary["headline"]
    if summary.get("bullets"):
        summary_text += "：" + "，".join(str(item) for item in summary["bullets"])
    return summary, summary_text
