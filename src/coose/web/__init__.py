from pathlib import Path

STATIC = Path(__file__).parent / "static"


def static_version(name: str) -> int:
    """The file's modification time, added to stylesheet links so browsers fetch
    a new copy after an update instead of keeping an old cached one."""
    return int((STATIC / name).stat().st_mtime)
