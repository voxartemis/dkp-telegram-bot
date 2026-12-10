"""Build and verify a source-only deployment archive; never package credentials."""

from __future__ import annotations

import gzip
import hashlib
import json
import tarfile
from pathlib import Path, PurePosixPath

SOURCE_DIRECTORIES = ("app", "migrations", "docs")
SOURCE_FILES = (
    "Dockerfile",
    "docker-compose.yml",
    "alembic.ini",
    "pyproject.toml",
    "uv.lock",
    "README.md",
    "AGENTS.md",
    ".dockerignore",
    ".env.example",
)
EXCLUDED_PARTS = {"__pycache__", ".git", ".venv", "secrets", "data", ".env"}


def allowed(relative: PurePosixPath) -> bool:
    if relative.is_absolute() or ".." in relative.parts:
        return False
    if set(relative.parts) & EXCLUDED_PARTS:
        return False
    if relative.suffix.lower() in {".pyc", ".pyo", ".pem", ".key"}:
        return False
    if relative.name.startswith(".env") and relative.name != ".env.example":
        return False
    return (
        len(relative.parts) == 1 and relative.name in SOURCE_FILES
    ) or relative.parts[0] in SOURCE_DIRECTORIES


def sources(root: Path) -> list[tuple[Path, str]]:
    candidates = [root / name for name in SOURCE_FILES]
    for name in SOURCE_DIRECTORIES:
        directory = root / name
        if not directory.is_dir() or directory.is_symlink():
            raise ValueError(f"Invalid source directory: {name}")
        candidates.extend(directory.rglob("*"))
    result = []
    for source in candidates:
        relative = source.relative_to(root).as_posix()
        if not allowed(PurePosixPath(relative)):
            continue
        if source.is_symlink():
            raise ValueError(f"Symlink is not permitted in deployment sources: {relative}")
        if source.is_dir():
            continue
        if not source.is_file() or not source.resolve().is_relative_to(root):
            raise ValueError(f"Invalid source file: {relative}")
        result.append((source, relative))
    return sorted(result, key=lambda item: item[1])


def build(root: Path) -> dict:
    root = root.resolve()
    entries = sources(root)
    output = root / "dist" / "blackwood-bot-deploy.tar.gz"
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    try:
        with temporary.open("wb") as raw:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed:
                with tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as archive:
                    for source, name in entries:
                        info = tarfile.TarInfo(name)
                        info.size = source.stat().st_size
                        info.mode = 0o644
                        info.mtime = 0
                        info.uid = info.gid = 0
                        with source.open("rb") as content:
                            archive.addfile(info, content)
        with tarfile.open(temporary, "r:gz") as archive:
            members = archive.getmembers()
            expected = [name for _, name in entries]
            if [member.name for member in members] != expected:
                raise ValueError("Archive manifest does not match the explicit source allowlist")
            if any(not member.isfile() or not allowed(PurePosixPath(member.name)) for member in members):
                raise ValueError("Archive includes a forbidden or non-regular member")
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    return {
        "path": str(output),
        "files": len(entries),
        "bytes": output.stat().st_size,
        "sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
        "credentials_and_runtime_data_excluded": True,
    }


if __name__ == "__main__":
    print(json.dumps(build(Path(__file__).resolve().parents[1]), ensure_ascii=False, indent=2))
