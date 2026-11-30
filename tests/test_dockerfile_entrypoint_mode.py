"""The image entrypoint must be installed with an exact, non-group-writable mode.

``chmod +x`` leaves the context file's other bits alone, so a 0664 checkout
produced a 0775 entrypoint in the image, which the release helper refuses.
"""

import re
from pathlib import Path

DOCKERFILE = Path(__file__).resolve().parent.parent / "Dockerfile"
ENTRYPOINT = "/usr/local/bin/entrypoint.sh"


def _instructions():
    text = DOCKERFILE.read_text(encoding="utf-8").replace("\\\n", " ")
    return [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def test_entrypoint_is_installed_with_exact_mode_0755():
    lines = _instructions()
    chmods = [
        line for line in lines
        if line.startswith("RUN ") and ENTRYPOINT in line and "chmod" in line
    ]
    copies = [line for line in lines if line.startswith("COPY ") and ENTRYPOINT in line]
    assert copies, "entrypoint COPY not found"
    via_copy = any(re.search(r"--chmod=0?755\b", c) for c in copies)
    via_run = any(re.search(r"chmod\s+0?755\s+" + re.escape(ENTRYPOINT), c) for c in chmods)
    assert via_copy or via_run, "entrypoint must get an exact 0755 mode"


def test_entrypoint_is_never_made_executable_with_symbolic_plus_x():
    for line in _instructions():
        if ENTRYPOINT in line and "chmod" in line:
            assert not re.search(r"chmod\s+(\+|[ugoa]*\+)x", line), line


def test_negative_control_symbolic_chmod_would_be_caught():
    bad = f"RUN chmod +x {ENTRYPOINT}"
    assert re.search(r"chmod\s+(\+|[ugoa]*\+)x", bad)
    assert not re.search(r"chmod\s+0?755\s+" + re.escape(ENTRYPOINT), bad)
