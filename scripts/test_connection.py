import asyncio
import json


async def main():
    print("Starting Codex App Server...")

    process = await asyncio.create_subprocess_exec(
        "codex",
        "app-server",
        "--listen",
        "stdio://",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )

    async def send(message):
        process.stdin.write(
            (json.dumps(message) + "\n").encode()
        )
        await process.stdin.drain()

    try:
        await send({
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {
                    "name": "ai-agent-platform",
                    "title": "AI Agent Platform",
                    "version": "0.1.0"
                }
            }
        })

        while True:
            line = await asyncio.wait_for(
                process.stdout.readline(),
                timeout=30
            )

            if not line:
                raise RuntimeError("App Server disconnected")

            response = json.loads(line)

            if response.get("id") == 1:
                if "error" in response:
                    raise RuntimeError(response["error"])

                print("\nInitialization response:")
                print(json.dumps(response, indent=2))
                break

        await send({"method": "initialized"})

        print("\nSUCCESS: Python connected to Codex App Server.")

    finally:
        if process.returncode is None:
            process.terminate()
            await process.wait()


if __name__ == "__main__":
    asyncio.run(main())
