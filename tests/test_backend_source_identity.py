from __future__ import annotations

from eeg.source_identity import (
    RepositorySourceIdentity,
    capture_backend_boot_identity,
    evaluate_hardware_source_identity,
)


def test_backend_boot_identity_is_captured_once_and_remains_immutable(tmp_path):
    observed = []

    def provider(repository):
        observed.append(repository)
        return RepositorySourceIdentity(commit="a" * 40, tracked_worktree_clean=True)

    boot = capture_backend_boot_identity(
        tmp_path,
        repository_identity_provider=provider,
        pid_provider=lambda: 321,
        clock=lambda: "2026-08-20T01:02:03+00:00",
    )

    assert len(observed) == 1
    assert boot.boot_source_commit == "a" * 40
    assert boot.boot_tracked_worktree_clean is True
    assert boot.backend_pid == 321
    assert boot.backend_started_at_utc == "2026-08-20T01:02:03+00:00"
    assert boot.repository_root == str(tmp_path.resolve())

    current = RepositorySourceIdentity(commit="b" * 40, tracked_worktree_clean=True)
    evidence = evaluate_hardware_source_identity(
        boot,
        current,
        checked_at_utc="2026-08-20T02:03:04+00:00",
    )

    assert boot.boot_source_commit == "a" * 40
    assert len(observed) == 1
    assert evidence["backend_boot_commit"] == "a" * 40
    assert evidence["repository_current_commit"] == "b" * 40
    assert evidence["source_identity_match"] is False
    assert evidence["hardware_validation_source_ready"] is False
    assert evidence["backend_pid"] == 321
    assert evidence["backend_started_at_utc"] == "2026-08-20T01:02:03+00:00"
    assert evidence["identity_checked_at_utc"] == "2026-08-20T02:03:04+00:00"


def test_unknown_git_identity_is_never_treated_as_a_match(tmp_path):
    boot = capture_backend_boot_identity(
        tmp_path,
        repository_identity_provider=lambda _repository: RepositorySourceIdentity(
            commit="not_recorded",
            tracked_worktree_clean=False,
        ),
        pid_provider=lambda: 1,
        clock=lambda: "2026-08-20T00:00:00+00:00",
    )
    evidence = evaluate_hardware_source_identity(
        boot,
        RepositorySourceIdentity(commit="not_recorded", tracked_worktree_clean=False),
    )

    assert evidence["source_identity_match"] is False
    assert evidence["hardware_validation_source_ready"] is False
