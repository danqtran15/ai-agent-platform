import asyncio
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

STDIN_CLOSE_TIMEOUT = 2
APP_SERVER_STOP_TIMEOUT = 5


class CodexError(Exception):
    """Base exception for Codex communication errors."""


@dataclass(frozen=True)
class AppServerExit:
    """Observed exit of the client-owned App Server process."""

    pid: int
    returncode: int


async def stop_app_server(process: asyncio.subprocess.Process) -> int:
    if process.returncode is not None:
        return process.returncode

    if process.stdin is not None:
        try:
            process.stdin.close()
            await asyncio.wait_for(process.stdin.wait_closed(), timeout=STDIN_CLOSE_TIMEOUT)
        except (OSError, TimeoutError):
            pass

    for signal_process in (None, process.terminate, process.kill):
        if process.returncode is not None:
            return process.returncode
        if signal_process is not None:
            try:
                signal_process()
            except ProcessLookupError:
                pass
        try:
            return await asyncio.wait_for(process.wait(), timeout=APP_SERVER_STOP_TIMEOUT)
        except TimeoutError:
            pass

    if process.returncode is not None:
        return process.returncode
    raise CodexError(f"App Server process {process.pid} exit is unconfirmed")


def select_structured_response(messages: dict) -> str:
    items = list(messages.values())

    final_items = [
        item for item in items
        if item.get("phase") == "final_answer"
    ]

    if not final_items:
        final_items = [
            item for item in items
            if item.get("phase") is None
        ]

    if len(final_items) != 1:
        raise CodexError(
            "Structured response is missing or ambiguous"
        )

    response = final_items[0].get("text")

    if not isinstance(response, str) or not response.strip():
        raise CodexError(
            "Structured response is empty"
        )

    return response


class CodexClient:
    def __init__(
        self,
        executable: str = "codex",
        request_timeout: int = 60,
    ):
        self.executable = executable
        self.request_timeout = request_timeout

        self.process = None
        self.reader_task = None

        self._request_id = 0
        self._pending = {}
        self._write_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()

        self.events = asyncio.Queue()
        self.connected = False
        self.server_info = {}

    async def connect(self):
        async with self._lifecycle_lock:
            if self.connected:
                return self.server_info

            if self.process is not None:
                await self._disconnect()

            self.process = await asyncio.create_subprocess_exec(
                self.executable,
                "app-server",
                "--listen",
                "stdio://",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                limit=16 * 1024 * 1024,
            )

            self.reader_task = asyncio.create_task(
                self._read_messages()
            )

            try:
                self.server_info = await self.request(
                    "initialize",
                    {
                        "clientInfo": {
                            "name": "ai-agent-platform",
                            "title": "AI Dev Command Center",
                            "version": "0.1.0",
                        }
                    },
                )

                await self._send({"method": "initialized"})

                self.connected = True
                return self.server_info

            except BaseException:
                await self._disconnect()
                raise

    async def _send(self, message: dict):
        if not self.process or self.process.returncode is not None:
            raise CodexError("Codex process is not running")

        async with self._write_lock:
            payload = json.dumps(message) + "\n"
            self.process.stdin.write(payload.encode())
            await self.process.stdin.drain()

    async def request(
        self,
        method: str,
        params: dict | None = None,
    ) -> Any:
        self._request_id += 1
        request_id = self._request_id

        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future

        try:
            await self._send({
                "id": request_id,
                "method": method,
                "params": params or {},
            })

            return await asyncio.wait_for(
                future,
                timeout=self.request_timeout,
            )

        finally:
            self._pending.pop(request_id, None)

    async def _read_messages(self):
        try:
            while True:
                line = await self.process.stdout.readline()

                if not line:
                    break

                message = json.loads(line)

                if "method" in message and "id" in message:
                    await self._send({
                        "id": message["id"],
                        "error": {
                            "code": -32601,
                            "message": "Interactive request not supported",
                        },
                    })

                elif "id" in message:
                    future = self._pending.get(message["id"])

                    if future and not future.done():
                        if "error" in message:
                            future.set_exception(
                                CodexError(str(message["error"]))
                            )
                        else:
                            future.set_result(message.get("result"))

                elif "method" in message:
                    await self.events.put(message)

        except asyncio.CancelledError:
            raise

        except Exception:
            logger.exception("Codex message reader failed")

        finally:
            self.connected = False

            for future in self._pending.values():
                if not future.done():
                    future.set_exception(
                        CodexError("Codex connection closed")
                    )

    async def create_thread(
        self,
        workspace: str | Path,
        instructions: str | None = None,
        sandbox: str = "workspace-write",
    ) -> dict:
        workspace = Path(workspace).resolve()

        if not workspace.is_dir():
            raise CodexError("Workspace does not exist")

        if sandbox not in {"read-only", "workspace-write"}:
            raise CodexError("Unsupported sandbox mode")

        params = {
            "cwd": str(workspace),
            "sandbox": sandbox,
            "approvalPolicy": "never",
        }

        if instructions:
            params["developerInstructions"] = instructions

        result = await self.request("thread/start", params)

        return result["thread"]

    async def disconnect(self) -> AppServerExit | None:
        """Close a client and report the exit observed for its direct child."""
        async with self._lifecycle_lock:
            return await self._disconnect()

    async def _disconnect(self) -> AppServerExit | None:
        self.connected = False
        exit_status = None
        process = self.process
        if process is not None:
            # Keep the handle attached if exit cannot be verified or this wait
            # is interrupted. Subsequent cleanup can retry this exact process.
            exit_status = AppServerExit(process.pid, await stop_app_server(process))

        if self.reader_task:
            self.reader_task.cancel()
            await asyncio.gather(self.reader_task, return_exceptions=True)

        self.process = None
        self.reader_task = None
        self.events = asyncio.Queue()
        return exit_status

    async def __aenter__(self):
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.disconnect()

    async def resume_thread(
        self,
        thread_id: str,
        workspace: str | Path,
        sandbox: str = "workspace-write",
    ) -> dict:
        workspace = Path(workspace).resolve()

        if not workspace.is_dir():
            raise CodexError("Workspace does not exist")

        if sandbox not in {"read-only", "workspace-write"}:
            raise CodexError("Unsupported sandbox mode")

        result = await self.request(
            "thread/resume",
            {
                "threadId": thread_id,
                "cwd": str(workspace),
                "sandbox": sandbox,
                "approvalPolicy": "never",
            },
        )

        return result["thread"]

    async def cancel_task(
        self,
        thread_id: str,
        turn_id: str,
    ):
        return await self.request(
            "turn/interrupt",
            {
                "threadId": thread_id,
                "turnId": turn_id,
            },
        )

    async def run_task(
        self,
        thread_id: str,
        prompt: str,
        timeout: int = 600,
        on_delta=None,
        *,
        output_schema: dict | None = None,
        read_only: bool = False,
    ) -> dict:

        if not self.connected:
            raise CodexError("Client is not connected")

        if getattr(self, "_task_running", False):
            raise CodexError(
                "Another task is already running on this client"
            )

        self._task_running = True

        response_parts = []
        structured_messages = {}
        token_usage = {}
        turn_id = None

        try:
            async with asyncio.timeout(timeout):

                request_params = {
                    "threadId": thread_id,
                    "input": [
                        {
                            "type": "text",
                            "text": prompt,
                        }
                    ],
                }

                if output_schema is not None:
                    request_params["outputSchema"] = output_schema

                if read_only:
                    request_params["approvalPolicy"] = "never"
                    request_params["sandboxPolicy"] = {
                        "type": "readOnly",
                        "networkAccess": False,
                    }

                result = await self.request(
                    "turn/start",
                    request_params,
                )

                turn_id = result["turn"]["id"]

                while True:
                    if not self.connected:
                        raise CodexError("Codex connection lost")

                    try:
                        event = await asyncio.wait_for(
                            self.events.get(),
                            timeout=1,
                        )
                    except asyncio.TimeoutError:
                        continue

                    method = event.get("method")
                    params = event.get("params", {})

                    if params.get("threadId") != thread_id:
                        continue

                    event_turn_id = params.get("turnId")

                    if event_turn_id and event_turn_id != turn_id:
                        continue

                    if method == "item/agentMessage/delta":
                        delta = params.get("delta", "")
                        if output_schema is None:
                            response_parts.append(delta)

                        if on_delta:
                            on_delta(delta)

                    elif (
                        method == "item/completed"
                        and output_schema is not None
                    ):
                        item = params.get("item", {})

                        if (
                            item.get("type") == "agentMessage"
                            and item.get("id")
                        ):
                            structured_messages[item["id"]] = item

                    elif method == "thread/tokenUsage/updated":
                        token_usage = params.get("tokenUsage", {})

                    elif method == "turn/completed":
                        turn = params.get("turn", {})

                        if turn.get("id") != turn_id:
                            continue

                        response = "".join(response_parts)

                        if (
                            output_schema is not None
                            and turn.get("status") == "completed"
                        ):
                            for item in turn.get("items", []):
                                if (
                                    item.get("type") == "agentMessage"
                                    and item.get("id")
                                ):
                                    structured_messages[item["id"]] = item

                            response = select_structured_response(
                                structured_messages
                            )

                        return {
                            "thread_id": thread_id,
                            "turn_id": turn_id,
                            "status": turn.get("status"),
                            "response": response,
                            "token_usage": token_usage,
                            "error": turn.get("error"),
                        }

        except BaseException:
            # Do not leave an uncertain task running.
            if turn_id and self.connected:
                try:
                    await asyncio.wait_for(
                        self.cancel_task(thread_id, turn_id),
                        timeout=5,
                    )
                except Exception:
                    logger.warning("Task interrupt failed")

            await self.disconnect()
            raise

        finally:
            self._task_running = False
