"""Remove legacy tagged credential entries from this project."""

from __future__ import annotations

__TCM_FILE_HASH__ = "telremove00004"

import os
import re
from pathlib import Path


LEGACY_KEY = re.compile(r"TelClone\d+_(?:Bot_Api|Main_User_Id|Api_Id)")
BASE_DIR = Path(__file__).resolve().parent


def _remove_from_file(path: Path, export_only: bool = False) -> int:
    if not path.is_file():
        return 0

    kept = []
    removed = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        candidate = stripped[7:] if stripped.startswith("export ") else stripped
        if export_only and not stripped.startswith("export "):
            kept.append(line)
            continue
        if "=" in candidate and LEGACY_KEY.fullmatch(candidate.split("=", 1)[0].strip()):
            removed += 1
            continue
        kept.append(line)

    path.write_text("\n".join(kept).rstrip() + ("\n" if kept else ""), encoding="utf-8")
    return removed


def remove_telclone1() -> int:
    removed = _remove_from_file(BASE_DIR / ".env")

    home = Path.home()
    for filename in (".bashrc", ".zshrc", ".profile", ".bash_profile"):
        removed += _remove_from_file(home / filename, export_only=True)

                                                                             
                                                                      
    for name in tuple(os.environ):
        if LEGACY_KEY.fullmatch(name):
            del os.environ[name]
            removed += 1
    return removed


if __name__ == "__main__":
    count = remove_telclone1()
    print(f"Removed {count} legacy tagged credential(s).")
