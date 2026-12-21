import subprocess
import sys

from task_center import __version__


def test_python_m_task_center_version() -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "task_center", "version"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0
    assert __version__ in completed.stdout
