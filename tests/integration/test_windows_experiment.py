import csv
import os
import sys

import pytest


@pytest.mark.skipif(os.name != "nt", reason="Проверка комплектного CBC для Windows.")
def test_native_cbc_finishes_reference_experiment(tmp_path):
    from app.tasks.windows_worker import process_tree

    # Барьер позволяет при таймауте остановить и CLI, и порождённый им CBC.
    bootstrap = "import sys; sys.stdin.buffer.read(1); from app.cli import main; main()"
    command = [sys.executable, "-c", bootstrap, "experiment", "--seed", "42",
               "--count", "500", "--output", str(tmp_path)]
    with process_tree(command, os.environ | {"PYTHONUTF8": "1"}) as process:
        assert process.wait(timeout=90) == 0
    with (tmp_path / "results.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 16
    base = {r["algorithm"]: (r["status"], r["z"]) for r in rows if r["scenario"] == "base"}
    assert base == {"greedy": ("greedy", "7440.26"), "milp": ("optimal", "12322.85")}
