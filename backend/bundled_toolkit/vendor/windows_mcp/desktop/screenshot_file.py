"""Write a captured screenshot to disk for the Snapshot/Screenshot save_path option."""

import os
from datetime import datetime
from pathlib import Path


def save_screenshot(screenshot_bytes: bytes | None, save_path: str) -> str:
    """Write the returned PNG to *save_path* and return the absolute file path.

    *save_path* must be absolute (``~`` and environment variables are expanded).
    An existing directory, or a path ending in a separator, gets a timestamped
    ``screenshot-*.png`` name. Existing files are never overwritten.
    """
    if not screenshot_bytes:
        raise ValueError("No screenshot was captured, so nothing could be saved.")
    raw = save_path.strip()
    if not raw:
        raise ValueError("save_path must not be empty.")
    expanded = os.path.expandvars(os.path.expanduser(raw))
    path = Path(expanded)
    if not path.is_absolute():
        raise ValueError(f"save_path must be an absolute path, got {save_path!r}.")
    # The trailing-separator test runs on the EXPANDED string (#964 review):
    # `set SAVE_DIR=%USERPROFILE%\captures\` expands to a directory intent
    # that the unexpanded argument does not show, and the dir may not exist
    # yet (no is_dir() hit either) — without this the file lands beside it
    # as `<dir>.png`.
    if expanded.endswith(("/", "\\")) or path.is_dir():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        path = path / f"screenshot-{stamp}.png"
    elif path.suffix.lower() != ".png":
        path = path.with_name(path.name + ".png")
    path.parent.mkdir(parents=True, exist_ok=True)
    # "xb" refuses to replace a file that is already there.
    try:
        file = open(path, "xb")
    except OSError:
        # The exclusive open itself failed (a file is already there):
        # nothing was created, nothing to clean up.
        raise
    try:
        with file:
            file.write(screenshot_bytes)
    except OSError:
        # open() CREATED the file before the write or close failed; remove
        # it so a retry with the same save_path is not blocked by a partial
        # PNG (#964 review). Pre-existing files never reach this path.
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return str(path.resolve())
