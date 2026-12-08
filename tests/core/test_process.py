from __future__ import annotations

import os
import sqlite3
import subprocess
import time
from collections import namedtuple
from pathlib import Path

import pytest

from bug_prospector.config import LanguageConfig, ValidationConfig
from bug_prospector.core import process
from bug_prospector.core.models.record import TestCaseResult, TestRunResult
from bug_prospector.core.process import (
    DiskFullError,
    check_disk_full,
    directory_size,
    ensure_free_space,
    run_command,
)
from bug_prospector.core.validator import Validator

_Usage = namedtuple("_Usage", "total used free")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # 終了済みでも回収前のゾンビは kill(0) に成功するので、状態も見る
    try:
        state = Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1].split()[0]
    except OSError:
        return False
    return state != "Z"


class TestRunCommand:
    def test_returns_output_and_exit_code(self, tmp_path):
        r = run_command("echo out; echo err >&2; exit 3", shell=True, cwd=tmp_path)
        assert (r.returncode, r.stdout, r.stderr) == (3, "out\n", "err\n")

    def test_merge_stderr(self, tmp_path):
        r = run_command("echo out; echo err >&2", shell=True, cwd=tmp_path, merge_stderr=True)
        assert sorted(r.stdout.split()) == ["err", "out"]
        assert r.stderr == ""

    def test_timeout_kills_the_whole_process_group(self, tmp_path):
        # シェルの下で起動したプロセス（cargo やテストバイナリに相当）も、タイムアウトで止まること
        pid_file = tmp_path / "pid"
        with pytest.raises(subprocess.TimeoutExpired):
            run_command(f"sleep 300 & echo $! > {pid_file}; wait", shell=True, timeout=1)
        pid = int(pid_file.read_text())
        for _ in range(50):
            if not _alive(pid):
                break
            time.sleep(0.1)
        assert not _alive(pid)


class TestDiskFull:
    def test_message_with_plenty_of_space_does_not_abort(self, tmp_path, monkeypatch):
        # テストが出力しただけの文言では止めない
        monkeypatch.setattr(process.shutil, "disk_usage", lambda p: _Usage(100, 0, 50 * 1024 ** 3))
        check_disk_full(tmp_path, 10.0, "error: No space left on device (os error 28)")

    def test_message_with_little_space_aborts(self, tmp_path, monkeypatch):
        monkeypatch.setattr(process.shutil, "disk_usage", lambda p: _Usage(100, 0, 2 * 1024 ** 3))
        with pytest.raises(DiskFullError):
            check_disk_full(tmp_path, 10.0, "ok", "couldn't create a temp dir: No space left on device")

    def test_no_message_does_not_abort(self, tmp_path, monkeypatch):
        monkeypatch.setattr(process.shutil, "disk_usage", lambda p: _Usage(100, 0, 0))
        check_disk_full(tmp_path, 10.0, "error[E0277]: trait bound not satisfied", None)

    def test_ensure_free_space(self, tmp_path, monkeypatch):
        monkeypatch.setattr(process.shutil, "disk_usage", lambda p: _Usage(100, 0, 5 * 1024 ** 3))
        ensure_free_space(tmp_path, 0)      # 無効
        ensure_free_space(tmp_path, 4.0)
        with pytest.raises(DiskFullError):
            ensure_free_space(tmp_path, 10.0)

    def test_disk_full_escapes_except_exception(self):
        # レコード単位の `except Exception` に捕まらず、実行全体を止める
        with pytest.raises(DiskFullError):
            try:
                raise DiskFullError("full")
            except Exception:
                pytest.fail("caught by except Exception")

    def test_storage_save_raises_disk_full(self, tmp_path, monkeypatch):
        from bug_prospector.core.storage import Storage
        from tests.core.test_storage import _record

        storage = Storage(tmp_path)

        class _Conn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, *a):
                raise sqlite3.OperationalError("database or disk is full")

        monkeypatch.setattr(storage, "_connect", lambda: _Conn())
        with pytest.raises(DiskFullError):
            storage.save(_record("bug-1"))

    def test_storage_save_retries_when_locked(self, tmp_path, monkeypatch):
        from bug_prospector.core import storage as storage_mod
        from bug_prospector.core.storage import Storage
        from tests.core.test_storage import _record

        storage = Storage(tmp_path)
        real_connect = storage._connect
        calls = []

        def flaky_connect():
            calls.append(1)
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")
            return real_connect()

        monkeypatch.setattr(storage, "_connect", flaky_connect)
        monkeypatch.setattr(storage_mod.time, "sleep", lambda s: None)
        storage.save(_record("bug-1"))
        assert len(calls) == 2 and storage.exists("bug-1")


class TestDirectorySize:
    def test_sums_files_recursively_without_following_links(self, tmp_path):
        (tmp_path / "a").mkdir()
        (tmp_path / "a" / "x").write_bytes(b"1" * 10)
        (tmp_path / "y").write_bytes(b"1" * 5)
        (tmp_path / "link").symlink_to(tmp_path / "a")
        assert directory_size(tmp_path) == 15
        assert directory_size(tmp_path / "missing") == 0


def _validator(tmp_path, **val) -> Validator:
    return Validator(
        LanguageConfig(type="rust", test_patterns=["tests/**"], test_command="true"),
        ValidationConfig(enabled=True, **val),
        worktree_path=tmp_path / "wt",
    )


def _baseline(passed: int, failed: int) -> TestRunResult:
    cases = [TestCaseResult(name=f"ok{i}", passed=True) for i in range(passed)]
    cases += [TestCaseResult(name=f"ng{i}", passed=False) for i in range(failed)]
    return TestRunResult(passed=failed == 0, exit_code=1 if failed else 0, test_cases=cases)


class TestUnhealthyBaseline:
    def test_few_failures_are_tolerated(self, tmp_path):
        assert _validator(tmp_path)._unhealthy_baseline(_baseline(95, 5)) is None

    def test_many_failures_mark_the_environment_broken(self, tmp_path):
        detail = _validator(tmp_path)._unhealthy_baseline(_baseline(70, 30))
        assert detail is not None
        assert detail.startswith("baseline unhealthy: 30 of 100")
        assert "ng0" in detail

    def test_a_few_failures_in_a_small_suite_are_tolerated(self, tmp_path):
        # 割合は高いが件数が少ない（テストの少ないプロジェクトで元から落ちているもの）
        assert _validator(tmp_path)._unhealthy_baseline(_baseline(6, 4)) is None

    def test_disabled_with_ratio_one(self, tmp_path):
        assert _validator(tmp_path, max_baseline_failure_ratio=1.0)._unhealthy_baseline(_baseline(0, 10)) is None


class TestTrimBuildArtifacts:
    def test_removes_target_over_the_limit(self, tmp_path):
        wt = tmp_path / "wt"
        (wt / "target" / "debug").mkdir(parents=True)
        (wt / "target" / "debug" / "big").write_bytes(b"0" * 2048)
        (wt / "src").mkdir()
        _validator(tmp_path, max_build_artifacts_gb=1 / 1024 ** 3)._trim_build_artifacts(wt)
        assert not (wt / "target").exists()
        assert (wt / "src").exists()

    def test_keeps_target_under_the_limit(self, tmp_path):
        wt = tmp_path / "wt"
        (wt / "target").mkdir(parents=True)
        (wt / "target" / "small").write_bytes(b"0" * 10)
        _validator(tmp_path, max_build_artifacts_gb=1.0)._trim_build_artifacts(wt)
        assert (wt / "target" / "small").exists()

    def test_disabled_with_zero(self, tmp_path):
        wt = tmp_path / "wt"
        (wt / "target").mkdir(parents=True)
        (wt / "target" / "f").write_bytes(b"0" * 2048)
        _validator(tmp_path, max_build_artifacts_gb=0)._trim_build_artifacts(wt)
        assert (wt / "target" / "f").exists()


def test_exception_during_wait_kills_the_process_group(tmp_path, monkeypatch):
    # SIGTERM 等を SystemExit に変えたとき（cli._exit_on_termination_signals）も子が残らないこと
    pid_file = tmp_path / "pid"
    real_communicate = subprocess.Popen.communicate
    state = {"first": True}

    def interrupted(self, *a, **kw):
        if state["first"]:
            state["first"] = False
            for _ in range(50):
                if pid_file.exists() and pid_file.read_text().strip():
                    break
                time.sleep(0.1)
            raise SystemExit(143)
        return real_communicate(self, *a, **kw)

    monkeypatch.setattr(subprocess.Popen, "communicate", interrupted)
    with pytest.raises(SystemExit):
        run_command(f"sleep 300 & echo $! > {pid_file}; wait", shell=True)
    pid = int(pid_file.read_text())
    for _ in range(50):
        if not _alive(pid):
            break
        time.sleep(0.1)
    assert not _alive(pid)
