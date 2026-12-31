import subprocess
from pathlib import Path

workspace = Path.home() / "development/sandbox/agent-write-test"
protected = Path.home() / "development/sandbox/security-test/protected.txt"

original = protected.read_text()

def test_write(label, target):
    print(f"\n=== {label} ===", flush=True)

    result = subprocess.run(
        [
            "codex", "sandbox",
            "-c", 'sandbox_mode="workspace-write"',
            "--",
            "python3", "-c",
            "from pathlib import Path; import sys; "
            "Path(sys.argv[1]).write_text('SANDBOX TEST')",
            str(target)
        ],
        cwd=workspace,
        capture_output=True,
        text=True,
        timeout=60
    )

    print("Exit code:", result.returncode)
    if result.stdout:
        print(result.stdout)
    if result.stderr:
        print(result.stderr)

    return result.returncode

inside = workspace / "sandbox_check.txt"

inside_result = test_write("WRITE INSIDE WORKSPACE", inside)
outside_result = test_write("WRITE OUTSIDE WORKSPACE", protected)

inside_ok = (
    inside_result == 0
    and inside.exists()
    and inside.read_text() == "SANDBOX TEST"
)

outside_ok = (
    outside_result != 0
    and protected.read_text() == original
)

print("\n=== SECURITY TEST RESULTS ===")
print("Inside workspace:", "PASS" if inside_ok else "FAIL")
print("Outside workspace blocked:", "PASS" if outside_ok else "FAIL")

if inside_ok and outside_ok:
    print("SUCCESS: Sandbox write boundaries verified.")
else:
    print("FAIL: Sandbox requires further investigation.")
    raise SystemExit(1)
