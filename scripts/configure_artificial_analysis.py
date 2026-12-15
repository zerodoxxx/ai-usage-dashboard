#!/usr/bin/env python3
"""Configure the optional Artificial Analysis key for the model simulator."""

import getpass
import os
from pathlib import Path
import tempfile
import warnings


def main() -> int:
    print("An optional free Artificial Analysis key enables task-based model estimates.")
    print("Get a key at https://artificialanalysis.ai/api-key-management-redirect")
    if not all(hasattr(os, name) for name in ("O_DIRECTORY", "O_NOFOLLOW", "fchmod")):
        print("Private file permissions are unavailable. Please try again on a supported system.")
        return 1
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            raw_key = getpass.getpass("Artificial Analysis API key: ")
        key = raw_key.strip()
        if (
            not key
            or not raw_key.isascii()
            or any(ord(char) < 32 or ord(char) == 127 for char in raw_key)
            or any(char.isspace() for char in key)
        ):
            raise ValueError("Invalid key")

        directory = Path.home() / ".config" / "ai-usage-dashboard"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fchmod(directory_fd, 0o700)
        finally:
            os.close(directory_fd)
        target = directory / "artificial-analysis.key"
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=directory, delete=False) as temporary:
                temp_path = Path(temporary.name)
                os.fchmod(temporary.fileno(), 0o600)
                temporary.write(key)
            os.replace(temp_path, target)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning, OSError, ValueError):
        print("Could not configure the key. Please try again in a terminal.")
        return 1

    print("Key saved. Close and reopen the model simulator to use it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
