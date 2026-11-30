"""Regression coverage for read-only candidate execution and Git diagnostics."""
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from scripts import migration_release_contract as migration

ROOT = Path(__file__).resolve().parents[1]


def test_candidate_helper_preserves_stdin_and_runner_identity(tmp_path):
    # Substitute a fake docker executable, not a production container. The
    # exact real-image contract execution is mandatory in the Build job.
    fake = tmp_path / "docker"
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\ncat\n')
    fake.chmod(0o755)
    import os
    env = dict(os.environ, PATH=str(tmp_path) + ":" + os.environ["PATH"],
               GITHUB_WORKSPACE=str(ROOT), IMAGE_REF="fixture")
    out = subprocess.run(
        ["bash", "-c", 'source scripts/release_candidate_python.sh; candidate_python verifier.py --snapshot-stdin'],
        cwd=ROOT, env=env, input='{"columns": []}', text=True, capture_output=True, check=True,
    ).stdout
    assert "--rm\n-i\n--network\nnone\n" in out
    assert "--user\n" + str(os.getuid()) + ":" + str(os.getgid()) in out
    assert ",dst=/workspace,readonly" in out
    assert '{"columns": []}' in out


@pytest.mark.parametrize(("stderr", "expected"), [
    ("fatal: detected dubious ownership in repository", "checkout ownership mismatch"),
    ("fatal: bad object abc", "missing exact commit in checkout"),
    ("private arbitrary detail", "git diff failed"),
])
def test_git_diff_error_is_sanitized_and_fail_closed(stderr, expected):
    with patch.object(migration.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", stderr)):
        with pytest.raises(ValueError, match=expected) as error:
            migration._git_paths("a" * 40, "b" * 40)
    assert "private arbitrary detail" not in str(error.value)
