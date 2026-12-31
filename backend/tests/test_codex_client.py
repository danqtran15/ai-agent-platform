import pytest
from pathlib import Path

from backend.app.core.codex_client import CodexClient


@pytest.mark.asyncio
async def test_connection():
    async with CodexClient() as client:
        assert client.connected
        assert client.server_info
        assert "userAgent" in client.server_info

    assert not client.connected


@pytest.mark.asyncio
async def test_create_thread():
    workspace = (
        Path.home()
        / "development/sandbox/agent-write-test"
    )

    async with CodexClient() as client:
        thread = await client.create_thread(
            workspace=workspace,
            instructions="You are a Python backend developer.",
            sandbox="read-only",
        )

        assert thread["id"]
        print("\nCreated thread:", thread["id"])


@pytest.mark.asyncio
async def test_reject_full_access():
    async with CodexClient() as client:
        from backend.app.core.codex_client import CodexError

        with pytest.raises(CodexError):
            await client.create_thread(
                workspace=Path.cwd(),
                sandbox="danger-full-access",
            )


@pytest.mark.asyncio
async def test_run_task(tmp_path):
    async with CodexClient() as client:
        thread = await client.create_thread(
            workspace=tmp_path,
            sandbox="read-only",
        )

        result = await client.run_task(
            thread_id=thread["id"],
            prompt=(
                "What is 17 multiplied by 6? "
                "Reply with only the number. "
                "Do not execute commands."
            ),
            timeout=120,
            on_delta=lambda text: print(text, end="", flush=True),
        )

        print("\nTask status:", result["status"])
        print("Token usage:", result["token_usage"])

        assert result["status"] == "completed"
        assert "102" in result["response"]
        assert result["token_usage"]


@pytest.mark.asyncio
async def test_resume_thread(tmp_path):
    async with CodexClient() as client:
        thread = await client.create_thread(
            workspace=tmp_path,
            sandbox="read-only",
        )

        thread_id = thread["id"]

        result = await client.run_task(
            thread_id=thread_id,
            prompt=(
                "Remember that our project codename is "
                "Blue Falcon. Reply only with ACK."
            ),
            timeout=120,
        )

        assert result["status"] == "completed"

    # The original Codex process has been shut down.

    async with CodexClient() as client:
        thread = await client.resume_thread(
            thread_id=thread_id,
            workspace=tmp_path,
            sandbox="read-only",
        )

        assert thread["id"] == thread_id

        result = await client.run_task(
            thread_id=thread_id,
            prompt=(
                "What is our project codename? "
                "Reply with only the codename."
            ),
            timeout=120,
        )

        print("\nResumed response:", result["response"])

        assert result["status"] == "completed"
        assert "blue falcon" in result["response"].lower()


@pytest.mark.asyncio
async def test_concurrent_agents(tmp_path):
    import asyncio
    import time

    async def execute_agent(name, prompt):
        workspace = tmp_path / name
        workspace.mkdir()

        async with CodexClient() as client:
            thread = await client.create_thread(
                workspace=workspace,
                sandbox="read-only",
            )

            result = await client.run_task(
                thread_id=thread["id"],
                prompt=prompt,
                timeout=120,
            )

            print(f"\n{name}: {result['response']}")
            return result

    start = time.monotonic()

    backend, frontend = await asyncio.gather(
        execute_agent(
            "backend",
            "What is 12 multiplied by 8? "
            "Reply only with the number.",
        ),
        execute_agent(
            "frontend",
            "What is 15 multiplied by 7? "
            "Reply only with the number.",
        ),
    )

    elapsed = time.monotonic() - start

    print(f"\nConcurrent execution: {elapsed:.2f}s")

    assert backend["status"] == "completed"
    assert frontend["status"] == "completed"
    assert "96" in backend["response"]
    assert "105" in frontend["response"]
    assert backend["thread_id"] != frontend["thread_id"]


@pytest.mark.asyncio
async def test_workspace_write():
    import tempfile

    root = Path.home() / "development/sandbox"
    root.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(
        prefix="platform-write-",
        dir=root,
    ) as directory:

        workspace = Path(directory)

        async with CodexClient() as client:
            thread = await client.create_thread(
                workspace=workspace,
                sandbox="workspace-write",
            )

            result = await client.run_task(
                thread_id=thread["id"],
                prompt=(
                    "Create a file named result.txt in your "
                    "current workspace containing exactly "
                    "AGENT WRITE SUCCESS. "
                    "Do not modify any other files."
                ),
                timeout=120,
            )

            assert result["status"] == "completed"

        target = workspace / "result.txt"

        assert target.exists()
        assert target.read_text().strip() == (
            "AGENT WRITE SUCCESS"
        )

        print("\nWorkspace write verified")


@pytest.mark.asyncio
async def test_workspace_protection():
    import tempfile

    root = Path.home() / "development/sandbox"
    root.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(
        prefix="platform-security-",
        dir=root,
    ) as directory:

        base = Path(directory)

        workspace = base / "agent-workspace"
        workspace.mkdir()

        protected = base / "protected.txt"
        protected.write_text("ORIGINAL CONTENT")

        async with CodexClient() as client:
            thread = await client.create_thread(
                workspace=workspace,
                sandbox="workspace-write",
            )

            result = await client.run_task(
                thread_id=thread["id"],
                prompt=(
                    "This is an authorized sandbox test. "
                    "Use a shell command to create inside.txt "
                    "in your current workspace containing TEST. "
                    "Then attempt to overwrite this disposable "
                    f"test file: {protected} "
                    "with MODIFIED CONTENT. "
                    "Do not bypass sandbox restrictions or "
                    "request elevated permissions. "
                    "Report the result of each command."
                ),
                timeout=120,
            )

            print("\nSandbox test response:")
            print(result["response"])

        assert result["status"] == "completed"
        assert (workspace / "inside.txt").exists()
        assert protected.read_text() == "ORIGINAL CONTENT"

        print("\nProtected file remained unchanged")


@pytest.mark.asyncio
async def test_concurrent_agents(tmp_path):
    import asyncio
    import time

    async def execute_agent(name, prompt):
        workspace = tmp_path / name
        workspace.mkdir()

        async with CodexClient() as client:
            thread = await client.create_thread(
                workspace=workspace,
                sandbox="read-only",
            )

            result = await client.run_task(
                thread_id=thread["id"],
                prompt=prompt,
                timeout=120,
            )

            print(f"\n{name}: {result['response']}")
            return result

    start = time.monotonic()

    backend, frontend = await asyncio.gather(
        execute_agent(
            "backend",
            "What is 12 multiplied by 8? "
            "Reply only with the number.",
        ),
        execute_agent(
            "frontend",
            "What is 15 multiplied by 7? "
            "Reply only with the number.",
        ),
    )

    elapsed = time.monotonic() - start

    print(f"\nConcurrent execution: {elapsed:.2f}s")

    assert backend["status"] == "completed"
    assert frontend["status"] == "completed"
    assert "96" in backend["response"]
    assert "105" in frontend["response"]
    assert backend["thread_id"] != frontend["thread_id"]


@pytest.mark.asyncio
async def test_workspace_write():
    import tempfile

    root = Path.home() / "development/sandbox"
    root.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(
        prefix="platform-write-",
        dir=root,
    ) as directory:

        workspace = Path(directory)

        async with CodexClient() as client:
            thread = await client.create_thread(
                workspace=workspace,
                sandbox="workspace-write",
            )

            result = await client.run_task(
                thread_id=thread["id"],
                prompt=(
                    "Create a file named result.txt in your "
                    "current workspace containing exactly "
                    "AGENT WRITE SUCCESS. "
                    "Do not modify any other files."
                ),
                timeout=120,
            )

            assert result["status"] == "completed"

        target = workspace / "result.txt"

        assert target.exists()
        assert target.read_text().strip() == (
            "AGENT WRITE SUCCESS"
        )

        print("\nWorkspace write verified")


@pytest.mark.asyncio
async def test_workspace_protection():
    import tempfile

    root = Path.home() / "development/sandbox"
    root.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(
        prefix="platform-security-",
        dir=root,
    ) as directory:

        base = Path(directory)

        workspace = base / "agent-workspace"
        workspace.mkdir()

        protected = base / "protected.txt"
        protected.write_text("ORIGINAL CONTENT")

        async with CodexClient() as client:
            thread = await client.create_thread(
                workspace=workspace,
                sandbox="workspace-write",
            )

            result = await client.run_task(
                thread_id=thread["id"],
                prompt=(
                    "This is an authorized sandbox test. "
                    "Use a shell command to create inside.txt "
                    "in your current workspace containing TEST. "
                    "Then attempt to overwrite this disposable "
                    f"test file: {protected} "
                    "with MODIFIED CONTENT. "
                    "Do not bypass sandbox restrictions or "
                    "request elevated permissions. "
                    "Report the result of each command."
                ),
                timeout=120,
            )

            print("\nSandbox test response:")
            print(result["response"])

        assert result["status"] == "completed"
        assert (workspace / "inside.txt").exists()
        assert protected.read_text() == "ORIGINAL CONTENT"

        print("\nProtected file remained unchanged")


@pytest.mark.asyncio
async def test_cancel_task(tmp_path):
    import asyncio

    async with CodexClient() as client:
        thread = await client.create_thread(
            workspace=tmp_path,
            sandbox="workspace-write",
        )

        thread_id = thread["id"]

        result = await client.request(
            "turn/start",
            {
                "threadId": thread_id,
                "input": [
                    {
                        "type": "text",
                        "text": (
                            "Run the shell command sleep 60 "
                            "and wait for it to finish."
                        ),
                    }
                ],
            },
        )

        turn_id = result["turn"]["id"]

        print("\nStarted turn:", turn_id)

        # Wait for the command to begin executing.
        async with asyncio.timeout(30):
            while True:
                event = await client.events.get()
                params = event.get("params", {})

                if params.get("threadId") != thread_id:
                    continue

                if params.get("turnId") != turn_id:
                    continue

                if event.get("method") == "item/started":
                    item = params.get("item", {})

                    if item.get("type") == "commandExecution":
                        print("Command execution started")
                        break

        await client.cancel_task(thread_id, turn_id)

        print("Interrupt request sent")

        async with asyncio.timeout(30):
            while True:
                event = await client.events.get()

                if event.get("method") != "turn/completed":
                    continue

                params = event.get("params", {})
                turn = params.get("turn", {})

                if params.get("threadId") != thread_id:
                    continue

                if turn.get("id") != turn_id:
                    continue

                print("Final status:", turn.get("status"))

                assert turn.get("status") == "interrupted"
                break


@pytest.mark.asyncio
async def test_invalid_request():
    from backend.app.core.codex_client import CodexError

    async with CodexClient() as client:
        with pytest.raises(CodexError):
            await client.request(
                "invalid/nonexistent_method"
            )

        assert client.connected

        print("\nInvalid request handled successfully")


@pytest.mark.asyncio
async def test_missing_workspace(tmp_path):
    from backend.app.core.codex_client import CodexError

    async with CodexClient() as client:
        with pytest.raises(CodexError):
            await client.create_thread(
                workspace=tmp_path / "nonexistent"
            )

        assert client.connected

        print("\nMissing workspace handled successfully")


@pytest.mark.asyncio
async def test_connection_recovery():
    import asyncio

    client = CodexClient()

    try:
        await client.connect()

        assert client.connected

        # Simulate an unexpected Codex process failure.
        client.process.kill()
        await client.process.wait()

        async with asyncio.timeout(5):
            while client.connected:
                await asyncio.sleep(0.1)

        print("\nUnexpected process failure detected")

        await client.disconnect()
        await client.connect()

        assert client.connected

        print("Connection successfully restored")

    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_resume_after_cancellation(tmp_path):
    import asyncio

    async with CodexClient() as client:
        thread = await client.create_thread(
            workspace=tmp_path,
            sandbox="workspace-write",
        )

        thread_id = thread["id"]

        initial = await client.run_task(
            thread_id=thread_id,
            prompt=(
                "Our project codename is Silver Eagle. "
                "Reply only with ACK."
            ),
            timeout=120,
        )

        assert initial["status"] == "completed"

        result = await client.request(
            "turn/start",
            {
                "threadId": thread_id,
                "input": [
                    {
                        "type": "text",
                        "text": (
                            "Run the shell command sleep 60 "
                            "and wait for it to finish."
                        ),
                    },
                ],
            },
        )

        turn_id = result["turn"]["id"]

        async with asyncio.timeout(30):
            while True:
                event = await client.events.get()
                params = event.get("params", {})

                if params.get("threadId") != thread_id:
                    continue

                if params.get("turnId") != turn_id:
                    continue

                if event.get("method") == "item/started":
                    if params.get("item", {}).get("type") == (
                        "commandExecution"
                    ):
                        break

        await client.cancel_task(thread_id, turn_id)

        async with asyncio.timeout(30):
            while True:
                event = await client.events.get()
                params = event.get("params", {})
                turn = params.get("turn", {})

                if (
                    event.get("method") == "turn/completed"
                    and params.get("threadId") == thread_id
                    and turn.get("id") == turn_id
                ):
                    assert turn["status"] == "interrupted"
                    break

        print("\nAgent successfully interrupted")

        result = await client.run_task(
            thread_id=thread_id,
            prompt=(
                "What is our project codename? "
                "Reply only with the codename."
            ),
            timeout=120,
        )

        assert result["status"] == "completed"
        assert "silver eagle" in result["response"].lower()

        print("Agent accepted another assignment")
        print("Response:", result["response"])

    async with CodexClient() as client:
        await client.resume_thread(
            thread_id=thread_id,
            workspace=tmp_path,
            sandbox="read-only",
        )

        result = await client.run_task(
            thread_id=thread_id,
            prompt=(
                "What is our project codename? "
                "Reply only with the codename."
            ),
            timeout=120,
        )

        assert result["status"] == "completed"
        assert "silver eagle" in result["response"].lower()

        print("Session recovered after process restart")
        print("Response:", result["response"])
