import os

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
FIXTURES = os.path.join(ROOT, "tests", "fixtures")


def fixture(*parts: str) -> str:
    with open(os.path.join(FIXTURES, *parts), encoding="utf-8") as fh:
        return fh.read()


def gpus(n: int, name: str = "NVIDIA L4", mib: int = 23034, cc: str = "8.9") -> list:
    return [{"index": i, "name": name, "memory_mib": mib, "compute_cap": cc,
             "uuid": f"GPU-0000000{i}-2222-3333-4444-555555555555"} for i in range(n)]
