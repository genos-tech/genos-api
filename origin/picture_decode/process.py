"""Run `child` for one picture: one at a time on the machine, held in memory and time.

The server processes take the same turn for a large picture that they decode themselves
(`turn_for`)."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from origin.picture_decode import child

logger = logging.getLogger(__name__)

# The most data the child holds. The largest picture that is decoded fits; see the
# measurements in `origin/tests/test_picture_decode.py`.
MEMORY_BYTES = 768 * 1024 * 1024
# Addresses are also held for code and for memory that is only set aside.
ADDRESS_SPACE_BYTES = 3 * 1024 * 1024 * 1024
SECONDS = 30
# The longest an upload waits for its turn.
WAIT_SECONDS = 20
# A picture of more pixels than this is decoded in a server process only in its turn.
# One of fewer takes little enough for every thread to decode one at once.
PIXELS_WITHOUT_A_TURN = 4_000_000
# The most requests of one server process that wait for or hold a turn, whichever decodes:
# fewer than its threads, so the rest of them answer other requests.
_waiting = threading.BoundedSemaphore(6)
# One lock for every server process on the machine.
LOCK_PATH = os.path.join(tempfile.gettempdir(), "genos-picture-decode.lock")


class NotDecoded(Exception):
    """The picture was not decoded: it could not be, it took too much, or it had no turn."""


class Busy(NotDecoded):
    """Not tried, or stopped from outside: the same file may be decoded another time."""


class TooLarge(NotDecoded):
    """More pixels than are decoded."""


def _locked(wait: float) -> int:
    """The lock file, open and locked. Raises `Busy`, also where it cannot be had."""
    try:
        lock = os.open(LOCK_PATH, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            until = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return lock
                except BlockingIOError:
                    if time.monotonic() >= until:
                        raise Busy("others are being decoded") from None
                    time.sleep(0.05)
        except BaseException:
            os.close(lock)
            raise
    except OSError as exc:
        logger.warning("picture not decoded: no turn: %s", exc)
        raise Busy("no turn: the lock file") from exc


@contextmanager
def _turn(wait: float) -> Iterator[None]:
    if not _waiting.acquire(blocking=False):
        raise Busy("others are waiting")
    try:
        lock = _locked(wait)
        try:
            yield
        finally:
            os.close(lock)  # which gives the turn up
    finally:
        _waiting.release()


@contextmanager
def turn_for(pixels: int, wait: float | None = None) -> Iterator[None]:
    """The turn a server process holds while it decodes a picture of `pixels`, where one
    is needed: one large picture is decoded at a time on the machine. Waits as `decode`
    does. Raises `Busy`."""
    if pixels <= PIXELS_WITHOUT_A_TURN:
        yield
        return
    with _turn(WAIT_SECONDS if wait is None else wait):
        yield


def _environment() -> dict[str, str]:
    """What the child starts with: none of the server's settings or secrets."""
    env = {"MALLOC_ARENA_MAX": "2", "PATH": os.defpath}
    if "LD_LIBRARY_PATH" in os.environ:
        env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
    return env


def decode(task: str, data: bytes, *, wait: float | None = None, **options) -> bytes | None:
    """What `child` makes of `data` for `task`, or None when there is nothing to change
    or make. Waits `wait` seconds for its turn (`WAIT_SECONDS`). Raises `NotDecoded`."""
    asked = json.dumps(
        {"task": task, "memory": MEMORY_BYTES, "address_space": ADDRESS_SPACE_BYTES, **options}
    )
    command = [sys.executable, "-I", str(Path(child.__file__)), asked]
    with _turn(WAIT_SECONDS if wait is None else wait):
        try:
            run = subprocess.run(  # noqa: S603 - our own program, and no shell
                command, input=data, capture_output=True, timeout=SECONDS, env=_environment()
            )
        except subprocess.TimeoutExpired:  # `run` has killed it
            logger.warning("picture not decoded: over %s seconds", SECONDS)
            raise NotDecoded("over the time limit") from None
        except OSError as exc:
            logger.warning("picture not decoded: no child process: %s", exc)
            raise Busy("no child process") from exc
    if run.returncode == child.DONE:
        return run.stdout
    if run.returncode == child.KEEP:
        return None
    said = run.stderr.decode(errors="replace")
    if run.returncode == child.TOO_LARGE:
        raise TooLarge(said)
    if run.returncode < 0:
        said = signal.Signals(-run.returncode).name
    logger.warning("picture not decoded: %s", said)
    # The system ends a process this way when the machine is short of memory: the
    # process's own limit does not.
    raise (Busy if run.returncode == -signal.SIGKILL else NotDecoded)(said)
