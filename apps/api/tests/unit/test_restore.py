"""scripts/restore.sh against a `docker` that only records what it was asked to do."""

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "restore.sh"
FAKE = """#!/usr/bin/env bash
echo "$*" >>"$CALLS"
[[ "$*" != *"$FAILS"* ]]
"""


def restore(tmp_path: Path, fails: str) -> tuple[int, str]:
    docker, calls = tmp_path / "docker", tmp_path / "calls"
    docker.write_text(FAKE)
    docker.chmod(0o755)
    (tmp_path / "x.dump").write_text("dump")
    done = subprocess.run(
        [str(SCRIPT), str(tmp_path / "x.dump"), "yes"],
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "CALLS": str(calls), "FAILS": fails},
        capture_output=True,
        timeout=30,
    )
    return done.returncode, calls.read_text()


def test_a_file_that_is_not_a_dump_stops_nothing(tmp_path: Path):
    code, calls = restore(tmp_path, "pg_restore --list")
    assert code != 0 and calls.count("\n") == 1


def test_a_failed_load_keeps_the_database_and_starts_the_application_again(tmp_path: Path):
    code, calls = restore(tmp_path, "-d relay_restore")
    assert code == 1
    assert "DROP DATABASE relay WITH" not in calls and "FLUSHDB" not in calls
    assert calls.splitlines()[-1] == "compose start edge gateway api worker"


def test_the_database_is_replaced_only_after_a_load_with_the_application_stopped(tmp_path: Path):
    code, calls = restore(tmp_path, "no such call")
    assert code == 0
    steps = ["compose stop", "-d relay_restore", "DROP DATABASE relay WITH", "FLUSHDB", "up -d"]
    found = [calls.index(step) for step in steps]
    assert found == sorted(found)
