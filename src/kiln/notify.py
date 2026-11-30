"""Tell the human something needs them: a desktop notification plus the terminal bell.

Local only: nothing is sent to any outside service.
"""

from __future__ import annotations

import os
import shutil
import subprocess


def desktop(title: str, message: str, *, urgent: bool = False) -> bool:
    """Show a desktop notification if the system can (Linux notify-send). Never raises."""
    exe = shutil.which("notify-send")
    if exe is None or os.environ.get("KILN_NO_NOTIFY"):
        return False
    try:
        subprocess.run(
            [exe, "--app-name=kiln", f"--urgency={'critical' if urgent else 'normal'}",
             title, message[:300]],
            timeout=5, check=False, capture_output=True,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return False
    return True
