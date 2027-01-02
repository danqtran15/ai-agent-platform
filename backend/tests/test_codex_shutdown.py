import asyncio
import signal
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from backend.app.core import codex_client
from backend.app.core.codex_client import AppServerExit, CodexClient, CodexError


pytestmark = pytest.mark.asyncio


def unconfirmed_process():
    return SimpleNamespace(
        pid=123,
        returncode=None,
        stdin=None,
        wait=AsyncMock(side_effect=TimeoutError),
        terminate=Mock(),
        kill=Mock(),
    )


async def reap_test_child(process):
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    await asyncio.wait_for(process.wait(), timeout=5)


async def test_disconnect_confirms_graceful_process_exit_once():
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import sys; sys.stdin.read()",
        stdin=asyncio.subprocess.PIPE,
    )
    client = CodexClient()
    client.process = process
    client.connected = True
    try:
        first, second = await asyncio.gather(client.disconnect(), client.disconnect())
        assert first == AppServerExit(process.pid, 0)
        assert second is None
        assert process.returncode == 0
        assert client.process is None
        assert not client.connected
    finally:
        await reap_test_child(process)


async def test_disconnect_verifies_forced_exit_of_a_local_process(monkeypatch):
    monkeypatch.setattr(codex_client, "APP_SERVER_STOP_TIMEOUT", 0.2)
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c",
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('ready', flush=True); time.sleep(30)",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )
    client = CodexClient()
    client.process = process
    try:
        assert await asyncio.wait_for(process.stdout.readline(), timeout=5) == b"ready\n"
        report = await asyncio.wait_for(client.disconnect(), timeout=5)
        assert report == AppServerExit(process.pid, -signal.SIGKILL)
        assert process.returncode == -signal.SIGKILL
        assert client.process is None
    finally:
        await reap_test_child(process)


async def test_unconfirmed_exit_retains_process_and_blocks_reconnect(monkeypatch):
    process = unconfirmed_process()
    spawn = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    client = CodexClient()
    client.process = process

    with pytest.raises(CodexError, match="exit is unconfirmed"):
        await client.disconnect()
    assert client.process is process
    assert process.wait.await_count == 3
    process.terminate.assert_called_once_with()
    process.kill.assert_called_once_with()

    with pytest.raises(CodexError, match="exit is unconfirmed"):
        await client.connect()
    spawn.assert_not_awaited()
    assert client.process is process

    process.returncode = -signal.SIGKILL
    assert await client.disconnect() == AppServerExit(process.pid, -signal.SIGKILL)
    assert client.process is None


async def test_signal_lookup_errors_do_not_count_as_exit_confirmation():
    process = unconfirmed_process()
    process.terminate.side_effect = ProcessLookupError
    process.kill.side_effect = ProcessLookupError
    client = CodexClient()
    client.process = process

    with pytest.raises(CodexError, match="exit is unconfirmed"):
        await client.disconnect()
    assert client.process is process
    assert process.wait.await_count == 3


async def test_cancelled_disconnect_keeps_the_same_process_for_retry():
    process = unconfirmed_process()
    waiting = asyncio.Event()

    async def wait_for_test():
        waiting.set()
        await asyncio.Event().wait()

    process.wait.side_effect = wait_for_test
    client = CodexClient()
    client.process = process
    closer = asyncio.create_task(client.disconnect())
    try:
        await asyncio.wait_for(waiting.wait(), timeout=5)
        closer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closer
    finally:
        if not closer.done():
            closer.cancel()
            await asyncio.gather(closer, return_exceptions=True)

    assert client.process is process
    process.returncode = 0
    assert await client.disconnect() == AppServerExit(process.pid, 0)
    assert client.process is None
