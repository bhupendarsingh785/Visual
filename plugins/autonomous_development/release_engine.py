"""Verified, deterministic release packaging for VISUAL development tasks.

Packages only an owner-review-ready task workspace. It never deploys or publishes.
"""
import hashlib
import json
import os
import re
import stat
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

from autonomous_development_engine import get_task, workspace_fingerprint
from orchestration_engine import current as orchestration_current

_SCHEMA = "visual.release-manifest.v1"
_MAX_FILES = 5000
_MAX_FILE_BYTES = 50 * 1024 * 1024
_MAX_TOTAL_BYTES = 200 * 1024 * 1024
_SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__",
              ".pytest_cache", ".mypy_cache", ".ruff_cache"}
_SECRET_NAMES = {".env", ".env.local", ".env.production", "id_rsa", "id_ed25519"}
_SECRET_SUFFIXES = {".pem", ".p12", ".pfx", ".key"}
_SECRET_PATTERNS = (
    re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(rb"AIza[0-9A-Za-z_-]{30,}"),
    re.compile(rb"gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}"),
    re.compile(rb"sk-[A-Za-z0-9_-]{20,}|gsk_[A-Za-z0-9]{30,}"),
    re.compile(rb"AKIA[0-9A-Z]{16}"),
    re.compile(rb"[0-9]{8,12}:[A-Za-z0-9_-]{30,}"),
)


def _home(home=None):
    return Path(home or os.environ.get("VISUAL_HOME") or Path.home() / ".visual").expanduser().resolve()


def _task_workspace(task_id, home=None):
    task = get_task(task_id, home)
    ws = Path(task["workspace"]).resolve()
    base = (_home(home) / "development").resolve()
    if not ws.is_relative_to(base) or ws.is_symlink() or not ws.is_dir():
        raise ValueError("task workspace boundary or directory validation failed")
    return task, ws


def _require_reviewed(task_id, home=None):
    state = orchestration_current(task_id, home)
    if not state or state.get("status") != "awaiting_owner_approval":
        raise PermissionError("release candidate requires completed Planner/Coder/Tester/Security Reviewer gates and owner review state")
    digest = workspace_fingerprint(task_id, home)
    if not state.get("workspace_sha256") or state["workspace_sha256"] != digest:
        raise ValueError("workspace changed after review; rerun validation, isolated tests and security review")
    return digest


def _is_secret_path(rel):
    p = PurePosixPath(rel)
    name = p.name.lower()
    return name in _SECRET_NAMES or p.suffix.lower() in _SECRET_SUFFIXES


def _collect(ws):
    entries = []
    total = 0
    for path in sorted(ws.rglob("*")):
        rel = path.relative_to(ws).as_posix()
        if path.is_symlink():
            raise ValueError("symlink found in release workspace: " + rel)
        if path.is_dir():
            if path.name in _SKIP_DIRS:
                continue
            continue
        if not path.is_file():
            raise ValueError("unsupported filesystem object in release workspace: " + rel)
        if any(part in _SKIP_DIRS for part in PurePosixPath(rel).parts):
            continue
        if _is_secret_path(rel):
            raise ValueError("credential/private-key filename blocked from release: " + rel)
        size = path.stat().st_size
        if size > _MAX_FILE_BYTES:
            raise ValueError("release file exceeds per-file size limit: " + rel)
        total += size
        if total > _MAX_TOTAL_BYTES:
            raise ValueError("release exceeds total uncompressed size limit")
        if len(entries) >= _MAX_FILES:
            raise ValueError("release exceeds file-count limit")
        data = path.read_bytes()
        if any(pattern.search(data) for pattern in _SECRET_PATTERNS):
            raise ValueError("secret-like credential material detected in: " + rel)
        entries.append({"path": rel, "size": size, "sha256": hashlib.sha256(data).hexdigest()})
    if not entries:
        raise ValueError("cannot package an empty workspace")
    return entries, total


def _safe_member(name):
    if not isinstance(name, str) or not name or "\\" in name:
        return False
    p = PurePosixPath(name)
    return not p.is_absolute() and all(part not in {"", ".", ".."} for part in p.parts)


def _atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def build_release(task_id, home=None):
    """Build a deterministic ZIP + manifest + SHA-256 sidecar after review gates."""
    workspace_sha = _require_reviewed(task_id, home)
    task, ws = _task_workspace(task_id, home)
    entries, total = _collect(ws)
    manifest = {
        "schema": _SCHEMA,
        "task_id": task_id,
        "title": task["title"],
        "kind": task["kind"],
        "source_workspace_sha256": workspace_sha,
        "file_count": len(entries),
        "uncompressed_bytes": total,
        "files": entries,
    }
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    out = _home(home) / "releases" / task_id
    out.mkdir(parents=True, exist_ok=True)
    archive = out / "release.zip"
    fd, temp_name = tempfile.mkstemp(prefix="release.", suffix=".zip.tmp", dir=str(out))
    os.close(fd)
    try:
        with zipfile.ZipFile(temp_name, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            for entry in entries:
                source = ws / PurePosixPath(entry["path"])
                info = zipfile.ZipInfo(entry["path"], date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.create_system = 3
                info.external_attr = (stat.S_IFREG | 0o644) << 16
                zf.writestr(info, source.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
            info = zipfile.ZipInfo("RELEASE-MANIFEST.json", date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            zf.writestr(info, manifest_bytes, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
        os.replace(temp_name, archive)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
    package_hash = _sha256(archive)
    _atomic_write(out / "RELEASE-MANIFEST.json", manifest_bytes)
    _atomic_write(out / "release.zip.sha256", (package_hash + "  release.zip\n").encode("ascii"))
    verification = verify_release(task_id, home)
    if not verification["ok"]:
        raise ValueError("release package verification failed: " + "; ".join(verification["errors"][:5]))
    return {
        "status": "verified_candidate",
        "task_id": task_id,
        "archive": str(archive),
        "manifest": str(out / "RELEASE-MANIFEST.json"),
        "sha256_file": str(out / "release.zip.sha256"),
        "package_sha256": package_hash,
        "file_count": len(entries),
        "uncompressed_bytes": total,
        "verification": verification,
        "note": "Candidate package only; publication, installation and deployment still require owner approval.",
    }


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_release(task_id, home=None):
    """Verify sidecar, archive structure, CRC, manifest and every packaged file hash."""
    out = _home(home) / "releases" / task_id
    archive = out / "release.zip"
    manifest_path = out / "RELEASE-MANIFEST.json"
    checksum_path = out / "release.zip.sha256"
    errors = []
    if not archive.is_file() or not manifest_path.is_file() or not checksum_path.is_file():
        return {"ok": False, "errors": ["release archive, manifest or checksum sidecar missing"]}
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        sidecar = checksum_path.read_text(encoding="ascii").strip().split()
        actual_archive_hash = _sha256(archive)
        if len(sidecar) != 2 or sidecar[1] != "release.zip" or sidecar[0] != actual_archive_hash:
            errors.append("archive SHA-256 sidecar mismatch")
        if manifest.get("schema") != _SCHEMA or manifest.get("task_id") != task_id:
            errors.append("manifest schema/task identity mismatch")
        expected = {item["path"]: item for item in manifest.get("files", [])}
        if len(expected) != manifest.get("file_count") or not expected:
            errors.append("manifest file inventory is invalid")
        if not zipfile.is_zipfile(archive):
            errors.append("release is not a valid ZIP archive")
        else:
            with zipfile.ZipFile(archive, "r") as zf:
                infos = zf.infolist()
                names = [i.filename for i in infos]
                if len(names) != len(set(names)):
                    errors.append("duplicate ZIP member names")
                if len(infos) > _MAX_FILES + 1:
                    errors.append("ZIP member count exceeds limit")
                # Bound archive expansion before testzip() reads/decompresses members.
                preflight_total = 0
                preflight_ok = True
                for info in infos:
                    if not _safe_member(info.filename):
                        errors.append("unsafe ZIP member path: " + info.filename[:160])
                        preflight_ok = False
                    if info.file_size > _MAX_FILE_BYTES:
                        errors.append("ZIP member exceeds size limit: " + info.filename[:160])
                        preflight_ok = False
                    preflight_total += info.file_size
                    if preflight_total > _MAX_TOTAL_BYTES + 1024 * 1024:
                        errors.append("ZIP uncompressed size exceeds limit")
                        preflight_ok = False
                        break
                    if info.file_size and (info.compress_size == 0 or info.file_size / max(1, info.compress_size) > 500):
                        errors.append("suspicious ZIP compression ratio: " + info.filename[:160])
                        preflight_ok = False
                if preflight_ok and zf.testzip() is not None:
                    errors.append("ZIP CRC check failed")
                if names.count("RELEASE-MANIFEST.json") != 1:
                    errors.append("embedded release manifest missing or duplicated")
                else:
                    embedded = zf.read("RELEASE-MANIFEST.json")
                    if embedded != manifest_path.read_bytes():
                        errors.append("embedded and external manifests differ")
                actual_names = set(names) - {"RELEASE-MANIFEST.json"}
                if actual_names != set(expected):
                    errors.append("archive file inventory differs from manifest")
                total = 0
                for info in infos:
                    if not _safe_member(info.filename):
                        errors.append("unsafe ZIP member path: " + info.filename[:160])
                        continue
                    mode = (info.external_attr >> 16) & 0o170000
                    if mode == stat.S_IFLNK:
                        errors.append("symlink member blocked: " + info.filename[:160])
                        continue
                    if info.file_size > _MAX_FILE_BYTES:
                        errors.append("ZIP member exceeds size limit: " + info.filename[:160])
                        continue
                    total += info.file_size
                    if total > _MAX_TOTAL_BYTES + 1024 * 1024:
                        errors.append("ZIP uncompressed size exceeds limit")
                        break
                    if info.filename == "RELEASE-MANIFEST.json" or info.filename not in expected:
                        continue
                    data = zf.read(info.filename)
                    item = expected[info.filename]
                    if len(data) != item.get("size") or hashlib.sha256(data).hexdigest() != item.get("sha256"):
                        errors.append("file hash/size mismatch: " + info.filename[:160])
    except Exception as exc:
        errors.append("verification exception: " + str(exc)[:300])
    return {"ok": not errors, "errors": errors, "package_sha256": _sha256(archive) if archive.is_file() else None}
