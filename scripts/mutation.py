"""Mutation testing of the files that decide who gets through; not part of the normal test run.

    python3 scripts/mutation.py [jwt_verify] [assertion] [limiter] [edge]

cosmic-ray (run through ``uvx``, so the service stays on the standard library) changes
each file in place and puts it back, so run it on a clean checkout with nothing else
using it. Which mutants survived:
``uvx --from cosmic-ray==8.10.0 cr-report build/mutation-<name>.sqlite --surviving-only``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOL = "cosmic-ray==8.10.0"
NAMES = ["jwt_verify", "assertion", "limiter", "edge"]


def main(names: list[str]) -> None:
    uvx = shutil.which("uvx") or str(Path.home() / ".local/bin/uvx")
    env = {**os.environ, "PYTHONPATH": f"{ROOT / 'src'}{os.pathsep}{ROOT / 'tests'}",
           "PYTHONDONTWRITEBYTECODE": "1"}
    (ROOT / "build").mkdir(exist_ok=True)

    def run(*command: str) -> None:
        subprocess.run([uvx, "--from", TOOL, *command], cwd=ROOT, env=env, check=True)

    for name in names or NAMES:
        config = f"mutation/{name}.toml"
        session = f"build/mutation-{name}.sqlite"
        run("cosmic-ray", "baseline", config)
        run("cosmic-ray", "init", "--force", config, session)
        run("cr-filter-operators", session, config)
        run("cosmic-ray", "exec", config, session)
        print(f"== {name}", flush=True)
        run("cr-rate", session)
        run("cr-report", session, "--surviving-only")


if __name__ == "__main__":
    main(sys.argv[1:])
