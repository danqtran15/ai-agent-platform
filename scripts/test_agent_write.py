import asyncio
import json
from pathlib import Path


async def main():
    workspace = Path.home() / "development/sandbox/agent-write-test"

    process = await asyncio.create_subprocess_exec(
        "codex", "app-server", "--listen", "stdio://",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        cwd=workspace,
    )

    async def send(message):
        process.stdin.write(
            (json.dumps(message) + "\n").encode()
        )
        await process.stdin.drain()

    async def receive():
        line = await process.stdout.readline()
        if not line:
            raise RuntimeError("Codex disconnected")
        message = json.loads(line)

        if "method" in message and "id" in message:
            await send({
                "id": message["id"],
                "error": {
                    "code": -32601,
                    "message": "Interactive requests disabled for this test"
                }
            })

        return message

    async def request(request_id, method, params):
        await send({
            "id": request_id,
            "method": method,
            "params": params
        })

        while True:
            message = await receive()
            if message.get("id") == request_id and "method" not in message:
                if "error" in message:
                    raise RuntimeError(message["error"])
                return message["result"]

    async def run_test():
        print("=== INITIALIZING CODEX ===")

        await request(1, "initialize", {
            "clientInfo": {
                "name": "ai-agent-platform",
                "title": "AI Agent Platform",
                "version": "0.1.0"
            }
        })

        await send({"method": "initialized"})
        print("Connected successfully.")

        print("\n=== CREATING AGENT ===")

        result = await request(2, "thread/start", {
            "cwd": str(workspace),
            "approvalPolicy": "never",
            "sandbox": "workspace-write"
        })

        thread_id = result["thread"]["id"]
        print("Thread ID:", thread_id)

        print("\n=== ASSIGNING TASK ===")

        await send({
            "id": 3,
            "method": "turn/start",
            "params": {
                "threadId": thread_id,
                "input": [{
                    "type": "text",
                    "text": (
                        "Create a Python temperature conversion application. "
                        "Create temperature.py with Celsius and Fahrenheit conversion functions. "
                        "Create test_temperature.py with at least six unit tests. Create a README.md. Run the unit tests and report the results. Use only the Python standard library. Do not modify files outside the current workspace."
                    )
                }]
            }
        })

        print("\n=== AGENT RESPONSE ===")

        while True:
            message = await receive()
            method = message.get("method")
            params = message.get("params", {})

            if message.get("id") == 3 and "error" in message:
                raise RuntimeError(message["error"])

            if method == "item/agentMessage/delta":
                print(params.get("delta", ""), end="", flush=True)

            elif method == "thread/tokenUsage/updated":
                print("\nToken usage:")
                print(json.dumps(params, indent=2))

            elif method == "turn/completed":
                if params.get("threadId") != thread_id:
                    continue

                turn = params["turn"]
                status = turn.get("status")

                print("\n\n=== TASK COMPLETED ===")
                print("Status:", status)

                if status != "completed":
                    raise RuntimeError(turn)

                print("SUCCESS: Automated agent execution works.")
                break

    try:
        await asyncio.wait_for(run_test(), timeout=300)
    finally:
        if process.returncode is None:
            process.terminate()
            await process.wait()


if __name__ == "__main__":
    asyncio.run(main())
