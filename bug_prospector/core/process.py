"""
外部コマンドの実行と、実行を続けられない環境異常（ディスク不足）の検知。

subprocess.run(shell=True, timeout=...) はタイムアウト時に直接の子（/bin/sh）しか止めないため、
その下の cargo やテストバイナリが孤児として残り、CPU を使い続ける。run_command は子を新しい
セッション（プロセスグループ）で起動し、タイムアウトや中断のときはグループごと止める。
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
from pathlib import Path

# ビルド・テスト出力やOSエラーに現れる、ディスク不足を示す文言
_DISK_FULL = re.compile(r"No space left on device|os error 28|\bENOSPC\b|database or disk is full")


class DiskFullError(BaseException):
    """
    ディスク不足で処理を続けられない。

    レコード単位の失敗（error）として記録して先へ進むと、以降のレコードもすべて同じ理由で
    失敗し、誤った結果が保存されていくため、実行全体を止める。レコードごとの
    `except Exception` に捕まらないよう、KeyboardInterrupt と同じく BaseException から派生させる。
    """


def run_command(
    cmd: str | list[str],
    *,
    cwd: Path | str | None = None,
    timeout: float | None = None,
    shell: bool = False,
    merge_stderr: bool = False,
    input: str | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    """
    subprocess.run(capture_output=True, text=True) 相当。子を新しいセッションで起動し、タイムアウト
    （subprocess.TimeoutExpired を送出）・中断（KeyboardInterrupt 等）のときはプロセスグループ全体を
    SIGKILL で止めてから例外を送出する。merge_stderr=True なら標準エラーを標準出力にまとめる。
    env は今の環境変数に上書きで足す（None なら今の環境のまま）。
    """
    proc = subprocess.Popen(
        cmd, shell=shell, cwd=cwd,
        env={**os.environ, **env} if env is not None else None,
        stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(input=input, timeout=timeout)
    except BaseException:
        _kill_group(proc)
        raise
    return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr if not merge_stderr else "")


def _kill_group(proc: subprocess.Popen) -> None:
    """proc のプロセスグループ全体を止め、proc を回収する。"""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.communicate(timeout=10)
    except Exception:
        pass


def check_disk_full(path: Path, min_free_gb: float, *texts: str | None) -> None:
    """
    コマンドの出力にディスク不足の文言があり、実際に path のファイルシステムの空きも少ない
    （min_free_gb 未満。最低でも 1 GB 未満）なら DiskFullError を送出する。テストが出力する文字列だけで
    誤って止めないよう、空き容量も確かめる。
    """
    for text in texts:
        if not text:
            continue
        m = _DISK_FULL.search(text)
        if m is None:
            continue
        free_gb = shutil.disk_usage(path).free / 1024 ** 3
        if free_gb < max(min_free_gb, 1.0):
            raise DiskFullError(
                f"disk full: command output contains {m.group(0)!r} and only {free_gb:.1f} GB is free on "
                f"the filesystem of {path}"
            )
        return


def ensure_free_space(path: Path, min_free_gb: float) -> None:
    """path のあるファイルシステムの空きが min_free_gb 未満なら DiskFullError（0 以下なら確認しない）。"""
    if min_free_gb <= 0:
        return
    free_gb = shutil.disk_usage(path).free / 1024 ** 3
    if free_gb < min_free_gb:
        raise DiskFullError(
            f"only {free_gb:.1f} GB free on the filesystem of {path} (validation.min_free_disk_gb={min_free_gb})"
        )


def directory_size(path: Path) -> int:
    """path 以下のファイルサイズの合計（バイト）。シンボリックリンクはたどらない。無ければ 0。"""
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total
