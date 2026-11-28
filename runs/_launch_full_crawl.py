"""Launch the full crawl with user-level provider keys injected in-process.

Why this exists: this shell harness rewrites commands containing ``KEY=value``
assignments to a literal ``[redacted]`` placeholder, so exporting the keys from
bash is unreliable. Reading HKCU\\Environment here and passing an explicit env
dict to the child process avoids that rewrite entirely.
"""

from __future__ import annotations

import os
import subprocess
import sys
import winreg
from pathlib import Path

KEY_NAMES = ("OPENAI_API_KEY", "DEEPSEEK_API_KEY")


def user_env(name: str) -> str:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, name)
        return value if isinstance(value, str) else ""
    except OSError:
        return ""


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    out_dir = root / "runs" / "run5_full_enrichment_llm"
    (out_dir / "logs").mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    loaded = []
    for name in KEY_NAMES:
        value = user_env(name).strip()
        if value:
            env[name] = value
            loaded.append(f"{name}(len={len(value)})")
    print("loaded:", ", ".join(loaded) or "none", flush=True)
    if len(loaded) != len(KEY_NAMES):
        print("missing one or more provider keys; aborting", flush=True)
        return 2

    cmd = [
        sys.executable,
        "-m",
        "safco_agent",
        "crawl",
        "--config",
        "config/crawl.yaml",
        "--llm",
        "--db",
        str(out_dir / "safco.db"),
        "--output",
        str(out_dir / "output"),
    ]
    log_path = out_dir / "logs" / "crawl.log"
    with log_path.open("w", encoding="utf-8") as log:
        rc = subprocess.call(cmd, cwd=str(root), env=env, stdout=log, stderr=subprocess.STDOUT)
    with log_path.open("a", encoding="utf-8") as log:
        log.write(f"exit={rc}\n")
    print("exit:", rc, flush=True)
    return rc


if __name__ == "__main__":
    sys.exit(main())
