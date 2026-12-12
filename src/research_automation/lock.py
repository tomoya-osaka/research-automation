"""二重起動の防止。

flock を使うので、プロセスが落ちればロックは OS が外す（古いロックが残らない）。
start / resume は自分でロックを取ってから準備をし、ループの子プロセスに
ロックのファイル記述子をそのまま渡す。親は記述子を閉じるだけで、ロックは外さない。
"""

from __future__ import annotations

import fcntl
import os
import time
from pathlib import Path


class LockHeld(Exception):
    pass


class SessionLock:
    def __init__(self, path: Path, fd: int | None = None):
        self.path = path
        self.fd = fd

    def acquire(self, attempts: int = 5) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        for i in range(attempts):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                # status が一瞬だけ共有ロックを取っていることがあるので、少し待ってやり直す
                if i == attempts - 1:
                    os.close(fd)
                    raise LockHeld(f"このセッションは別のプロセスが使っています（PID {read_lock_pid(self.path)}）")
                time.sleep(0.1)
        self.fd = fd
        self.write_pid(os.getpid())

    def write_pid(self, pid: int) -> None:
        assert self.fd is not None
        os.ftruncate(self.fd, 0)
        os.lseek(self.fd, 0, os.SEEK_SET)
        os.write(self.fd, f"{pid}\n".encode())

    def hand_over(self) -> int:
        """子プロセスに渡すための記述子を返す。"""
        assert self.fd is not None
        os.set_inheritable(self.fd, True)
        return self.fd

    def close_without_unlock(self) -> None:
        """子プロセスに渡した後、親の記述子だけを閉じる（flock は子が持ち続ける）。"""
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def release(self) -> None:
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None


def lock_is_held(path: Path) -> bool:
    if not path.exists():
        return False
    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def read_lock_pid(path: Path) -> int | None:
    try:
        text = path.read_text().strip()
        return int(text) if text else None
    except (OSError, ValueError):
        return None
