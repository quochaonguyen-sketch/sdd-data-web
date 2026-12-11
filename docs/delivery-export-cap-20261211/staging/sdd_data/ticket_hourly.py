"""Run the existing ticket sync silently inside its Vietnam daytime window."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys

VIETNAM = timezone(timedelta(hours=7))
ROOT = Path(__file__).resolve().parent.parent
SYNC_SCRIPT = ROOT / "snapshot_jobs" / "ticket-management-sync.py"


def run_budget(now):
    local = now.astimezone(VIETNAM)
    if not 6 <= local.hour < 22:
        return 0
    cutoff = local.replace(hour=22, minute=0, second=0, microsecond=0)
    return min(55 * 60, (cutoff - local).total_seconds())


def check():
    from .config import Settings
    from .clients import read_cookies
    settings = Settings.load()
    if not settings.supabase_url or not settings.supabase_key:
        raise RuntimeError("Ticket sync database is not configured")
    if not SYNC_SCRIPT.is_file():
        raise RuntimeError("Ticket sync script is missing")
    read_cookies(settings.cookie_file)
    return {"configured": True, "timezone": "Asia/Ho_Chi_Minh",
            "hours": list(range(6, 22)), "interval_minutes": 60}


def main():
    if sys.argv[1:] == ["--check"]:
        print(json.dumps(check()))
        return 0
    if sys.argv[1:]:
        raise ValueError("Only --check is supported")
    started = datetime.now(VIETNAM)
    budget = run_budget(started)
    if not budget:
        return 0
    log_dir = ROOT / "logs" / "tickets"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{started:%Y-%m-%d}.log"
    python = Path(sys.executable).with_name("python.exe") if sys.platform == "win32" else Path(sys.executable)
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(ROOT) + (os.pathsep + environment["PYTHONPATH"] if environment.get("PYTHONPATH") else "")
    status = {"started_at": started.isoformat(), "timeout_seconds": budget}
    with log_path.open("a", encoding="utf-8", buffering=1) as log:
        log.write(f"\nSTART {started.isoformat()}\n")
        try:
            result = subprocess.run([str(python), "-X", "utf8", str(SYNC_SCRIPT)],
                                    cwd=ROOT, stdout=log, stderr=log,
                                    env=environment,
                                    creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                                    timeout=budget, check=False)
            status.update(status="succeeded" if result.returncode == 0 else "failed", exit_code=result.returncode)
        except subprocess.TimeoutExpired:
            status.update(status="timed_out", exit_code=124)
            log.write("Stopped at the run time limit or 22:00 Vietnam cutoff.\n")
        except OSError:
            status.update(status="failed_to_start", exit_code=1)
            log.write("Could not start the ticket sync process.\n")
        status["finished_at"] = datetime.now(VIETNAM).isoformat()
        log.write(json.dumps(status) + "\n")
    status_path = log_dir / "latest.json"
    temporary = status_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(status, indent=2), encoding="utf-8")
    temporary.replace(status_path)
    return status["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
