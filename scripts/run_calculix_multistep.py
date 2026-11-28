"""运行 CalculiX 双步悬臂梁案例。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from scripts.run_multistep import main as run_multistep  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    return run_multistep(argv, backend="calculix")


if __name__ == "__main__":
    raise SystemExit(main())
