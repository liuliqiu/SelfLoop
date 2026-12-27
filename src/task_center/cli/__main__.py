"""Allow running the CLI with ``python -m task_center.cli`` (used by schedules)."""

from task_center.cli import app

if __name__ == "__main__":
    app()
