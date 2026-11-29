"""Human approval gate. Dry-run is the default everywhere; writing needs explicit approved ids.

Safety properties:
  * only patches whose ids were explicitly approved are applied;
  * every target is validated BEFORE anything is written: relative, no `..`, no symlink on the path,
    regular file, inside the repo, unchanged since the scan;
  * originals are backed up first; each write is atomic (temp file + os.replace);
  * if any write fails, files already written are restored from the backup and the error is raised;
  * the backup tree (.referee/backups/<stamp>/...) must be real directories inside the repository: a symlink,
    Windows junction or other redirecting reparse point anywhere in it is refused before anything is written,
    and undo/rollback never read backup content from outside the repository;
  * there is no code path that changes Flagsmith configuration.

Concurrency (threat: another process that can write inside the repository while REFEREE runs). Python's file APIs
are path-based, so a directory could be swapped between REFEREE's last check and an open or os.replace.
  * Windows (Phase 1.4.3): every directory from the repository root down to the one being written is pinned for the
    whole open/write/replace (_pinned_dirs: opened without delete sharing, so it cannot be deleted, renamed or
    replaced by a junction meanwhile) and verified to be a real directory inside the repository. This closes the
    Phase 1.3 residuals: an EMPTY file created at a redirected location, and os.replace delivering patched content
    through a directory moved away after verification (which also reported a successful apply).
  * Everywhere, as a second layer: every file REFEREE creates is verified right after the open and BEFORE any
    byte is written (_verify_created: same identity at the expected path, not hard-linked, inside the repository,
    no redirected component in the backup tree). On platforms without pinning (POSIX) this is the only layer, and
    the residuals above remain there.
"""
from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import shutil
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Callable, Iterable, Iterator, Optional

from .models import Patch
from .patches import sha256


class ApprovalError(RuntimeError):
    pass


def render_preview(patches: list[Patch]) -> str:
    if not patches:
        return "No automatic fixes available."
    parts = []
    for p in patches:
        parts.append(f"=== patch {p.patch_id} | {p.file} | rules: {', '.join(p.rule_ids)}\n{p.description}\n{p.diff}")
    return "\n".join(parts)


def _safe_target(root: Path, rel: str) -> Path:
    """Validate a patch path; return the real file path. Raises ApprovalError if unsafe."""
    rp = Path(rel)
    win = PureWindowsPath(rel)  # also on POSIX: a manifest must never carry a drive (`C:x`), UNC or root anchor
    if (rp.is_absolute() or ".." in rp.parts or ".." in win.parts or not rel or rel.startswith(("~", "\\", "/"))
            or win.drive or win.root):
        raise ApprovalError(f"Unsafe patch path (absolute or traversal): {rel!r}")
    cur = root
    for part in rp.parts:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            break  # reported below as not a regular file
        if _is_redirect(st):  # Phase 1.5 (P15-04): is_symlink() is False for junctions; refuse before any backup
            raise ApprovalError(f"Refusing to write through a symlink, junction or other redirect: {rel!r}")
    if not cur.is_file():
        raise ApprovalError(f"Patch target is not a regular file: {rel!r}")
    resolved = cur.resolve()
    if root != resolved and root not in resolved.parents:
        raise ApprovalError(f"Refusing to write outside the repository: {rel!r}")
    return cur


_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_NAME_SURROGATE = 0x20000000  # reparse tags that redirect to another path (symlinks, junctions, mount points)
_BACKUP_HELP = ("It is REFEREE's own backup folder: delete that link or file (never the link's target) so REFEREE "
                "can create a real directory inside the repository, then retry.")


def _is_redirect(st: os.stat_result) -> bool:
    attrs = getattr(st, "st_file_attributes", 0)
    return stat.S_ISLNK(st.st_mode) or (bool(attrs & _REPARSE_POINT)
                                        and bool(getattr(st, "st_reparse_tag", 0) & _NAME_SURROGATE))


def _inside(root: Path, path: Path) -> bool:
    real = os.path.normcase(os.path.realpath(path))
    base = os.path.normcase(str(root))
    return real == base or real.startswith(base.rstrip(os.sep) + os.sep)


def _check_dir(root: Path, path: Path) -> bool:
    """False if `path` does not exist; True if it is a real directory inside `root`; otherwise ApprovalError."""
    label = path.relative_to(root).as_posix()
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if _is_redirect(st):
        raise ApprovalError(f"{label} is a symlink, junction or other redirect; refusing to use it. {_BACKUP_HELP}")
    if not stat.S_ISDIR(st.st_mode):
        raise ApprovalError(f"{label} exists but is not a directory. {_BACKUP_HELP}")
    if not _inside(root, path):
        raise ApprovalError(f"{label} resolves outside the repository; refusing to use it. {_BACKUP_HELP}")
    return True


def _ensure_dir(root: Path, path: Path, exclusive: bool = False) -> None:
    """Create one directory level (parent must already be validated) and re-validate what is there afterwards."""
    if not exclusive and _check_dir(root, path):
        return
    try:
        os.mkdir(path)
    except FileExistsError:
        if exclusive:
            raise ApprovalError(f"{path.relative_to(root).as_posix()} already exists; refusing to reuse it.")
    if not _check_dir(root, path):
        raise ApprovalError(f"could not create {path.relative_to(root).as_posix()}")


def _ensure_tree(root: Path, base: Path, rel_parts: Iterable[str]) -> Path:
    cur = base
    for part in rel_parts:
        cur = cur / part
        _ensure_dir(root, cur)
    return cur


class _Relocated(ApprovalError):
    """A file REFEREE just created is not where it was created: a directory was swapped concurrently."""


# Windows directory pinning (Phase 1.4.3). While a directory is held open with FILE_LIST_DIRECTORY access and share
# mode READ|WRITE (no DELETE), every other attempt to delete or rename it fails with a sharing violation, and nothing
# can be put in its place; FILE_FLAG_OPEN_REPARSE_POINT opens a junction or symlink itself instead of following it.
# Measured on this platform: an attribute-only handle takes no part in share checks and does NOT block deletion, so
# FILE_LIST_DIRECTORY is required. REFEREE's own file creation and os.replace inside pinned directories still work.
_PIN_ACCESS = 0x0001 | 0x0080          # FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES
_PIN_SHARE = 0x0001 | 0x0002           # FILE_SHARE_READ | FILE_SHARE_WRITE (deliberately not FILE_SHARE_DELETE)
_PIN_FLAGS = 0x02000000 | 0x00200000   # FILE_FLAG_BACKUP_SEMANTICS (open a directory) | FILE_FLAG_OPEN_REPARSE_POINT
_OPEN_EXISTING = 3


def _rel_name(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix() or "."
    except ValueError:
        return path.name


@contextlib.contextmanager
def _pinned_dirs(root: Path, directory: Path) -> Iterator[None]:
    """Pin every directory from `root` down to `directory` for the duration of the block, then verify each is a real,
    non-redirected directory inside the repository. Closes the window between REFEREE's last check and a path-based
    open or os.replace: on Windows the chain can no longer be swapped for a junction or moved away meanwhile.
    Elsewhere this is a no-op and _verify_created remains the protection (see module docstring)."""
    if os.name != "nt":
        yield
        return
    import _winapi
    try:
        parts = directory.relative_to(root).parts
    except ValueError:
        raise _Relocated(f"{directory.name} is outside the repository; refusing to write there.") from None
    handles: list[int] = []
    try:
        for d in [root, *(root.joinpath(*parts[:i + 1]) for i in range(len(parts)))]:
            try:
                handles.append(_winapi.CreateFile(str(d), _PIN_ACCESS, _PIN_SHARE, 0, _OPEN_EXISTING, _PIN_FLAGS, 0))
            except OSError as exc:
                raise ApprovalError(f"could not lock {_rel_name(root, d)} against concurrent changes "
                                    f"({_describe(exc, root)}); nothing was written.") from exc
            st = os.lstat(d)
            if _is_redirect(st) or not stat.S_ISDIR(st.st_mode) or not _inside(root, d):
                raise _Relocated(f"{_rel_name(root, d)} is a symlink, junction or other redirect, or was changed "
                                 "concurrently; refusing to write through it. Nothing was written.")
        yield
    finally:
        for h in reversed(handles):
            _winapi.CloseHandle(h)


def _describe(exc: BaseException, root: Optional[Path] = None) -> str:
    """Short, path-safe description of an error: OS reason plus a repository-relative name, never an absolute path."""
    if isinstance(exc, OSError) and exc.strerror:
        name = exc.filename
        if name and root is not None:
            try:
                name = Path(os.path.realpath(name)).relative_to(root).as_posix()
            except ValueError:
                name = Path(str(name)).name
        elif name:
            name = Path(str(name)).name
        return f"{exc.strerror}: {name}" if name else exc.strerror
    return str(exc)


def _verify_created(root: Path, path: Path, fd: int, tree_from: Optional[Path] = None) -> None:
    """Called right after REFEREE created `path` and BEFORE any byte is written through `fd`.

    Fails unless the opened file is still the entry at `path` (same identity), is not hard-linked, and `path`
    resolves inside the repository; with `tree_from`, every directory from there down must also still be a real,
    non-redirected directory. This turns a directory swapped between the last check and the open into a refusal
    instead of a write outside the repository. It cannot prevent the (empty) file from having been created at the
    redirected location, and it does not protect against a swap AFTER this check (see module docstring)."""
    fst = os.fstat(fd)
    try:
        lst = os.lstat(path)
    except FileNotFoundError:
        lst = None
    moved = (lst is None or (lst.st_dev, lst.st_ino) != (fst.st_dev, fst.st_ino) or fst.st_nlink != 1
             or not _inside(root, path))
    if not moved and tree_from is not None:
        cur = tree_from
        for part in path.parent.relative_to(tree_from).parts:
            cur = cur / part
            st = os.lstat(cur)
            if _is_redirect(st) or not stat.S_ISDIR(st.st_mode):
                moved = True
                break
    if moved:
        raise _Relocated(f"{path.relative_to(root).as_posix() if path.is_relative_to(root) else path.name} was not "
                         "where REFEREE created it: a directory was changed concurrently. Nothing was written to it. "
                         "Stop any process modifying the repository and retry.")


def _discard_tmp(tmp: str) -> Optional[str]:
    """Remove a temporary file REFEREE created. Only a regular, non-redirected file is ever removed; a temp file made
    read-only by copymode/copystat is made writable first. Returns None on success, else the reason it remains."""
    try:
        st = os.lstat(tmp)
    except FileNotFoundError:
        return None
    if _is_redirect(st) or not stat.S_ISREG(st.st_mode):
        return "it is no longer a regular file"
    try:
        os.unlink(tmp)
    except PermissionError:
        try:
            os.chmod(tmp, stat.S_IREAD | stat.S_IWRITE)
            os.unlink(tmp)
        except OSError as exc:
            return exc.strerror or str(exc)
    except OSError as exc:
        return exc.strerror or str(exc)
    return None


def _cleanup_failed_tmp(root: Path, tmp: str, exc: BaseException) -> None:
    """Except-block helper: remove the temp file (unless it may be elsewhere) and re-raise honestly."""
    if isinstance(exc, _Relocated):
        raise exc  # never delete by path once the location is untrusted
    left = _discard_tmp(tmp)
    if left is not None:
        raise ApprovalError(f"{_describe(exc, root)}; additionally the temporary file "
                            f"{Path(tmp).name} could not be removed ({left}).") from exc
    raise exc


def _write_new(path: Path, data: bytes, root: Optional[Path] = None, tree_from: Optional[Path] = None) -> None:
    """Create a NEW file; never follows or overwrites an existing entry (symlink, junction or file). With `root`,
    the created file is verified to be in place before any byte is written (see _verify_created)."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with _pinned_dirs(root, path.parent) if root is not None else contextlib.nullcontext():
        fd = os.open(path, flags, 0o600)
        with os.fdopen(fd, "wb") as fh:
            if root is not None:
                _verify_created(root, path, fh.fileno(), tree_from)
            fh.write(data)


def _replace_in(root: Path, directory: Path, name: str, data: bytes) -> None:
    """Atomically replace directory/name; os.replace swaps a planted link instead of writing through it. The directory
    chain stays pinned from the temp file's creation through the replace (Phase 1.4.3)."""
    with _pinned_dirs(root, directory):
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".referee-", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                _verify_created(root, Path(tmp), fh.fileno(), root / ".referee")
                fh.write(data)
            os.replace(tmp, directory / name)
        except BaseException as exc:
            _cleanup_failed_tmp(root, tmp, exc)


def _backup_file(root: Path, stamp_dir: Path, rel: str) -> Path:
    """Path of a stored backup, validated: every component a real directory/file inside the repository."""
    cur = stamp_dir / "files"
    parts = Path(rel).parts
    for i, part in enumerate(parts):
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            raise ApprovalError(f"backup of {rel!r} is missing; refusing to restore.") from None
        last = i == len(parts) - 1
        if _is_redirect(st) or (stat.S_ISREG(st.st_mode) if last else stat.S_ISDIR(st.st_mode)) is False:
            raise ApprovalError(f"backup of {rel!r} is not a regular file inside the backup folder; refusing to restore.")
        if last and st.st_nlink > 1:  # REFEREE's own backups are never hard-linked; a link could expose outside content
            raise ApprovalError(f"backup of {rel!r} is hard-linked to another file; refusing to restore.")
    if not _inside(root, cur):
        raise ApprovalError(f"backup of {rel!r} resolves outside the repository; refusing to restore.")
    return cur


# --- guarded replacement (Phase 1.6, closes the P15-02 residual on Windows) --------------------------------------------
_GENERIC_READ, _DELETE_ACCESS, _SYNCHRONIZE = 0x80000000, 0x00010000, 0x00100000
_SHARE_READ, _SHARE_WRITE, _SHARE_DELETE = 0x1, 0x2, 0x4
_OPEN_EXISTING, _OPEN_REPARSE_POINT = 3, 0x00200000
_FILE_RENAME_INFO_EX, _RENAME_REPLACE_IF_EXISTS, _RENAME_POSIX_SEMANTICS = 22, 0x1, 0x2
_ERROR_SHARING_VIOLATION = 32
_RENAME_UNSUPPORTED = {1, 50, 87}  # ERROR_INVALID_FUNCTION, ERROR_NOT_SUPPORTED, ERROR_INVALID_PARAMETER (e.g. FAT)


@functools.lru_cache(maxsize=1)
def _kernel32():
    import ctypes
    from ctypes import wintypes as w
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = w.HANDLE
    k.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    k.SetFileInformationByHandle.restype = w.BOOL
    k.SetFileInformationByHandle.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD]
    k.CloseHandle.argtypes = [w.HANDLE]
    return ctypes, k, w.HANDLE(-1).value


def _open_write_denied(path: Path, label: str) -> int:
    """A read-only fd for `path` while every writer is denied. Delete is shared so that REFEREE's own POSIX-semantics
    rename can replace the file. A file already open for writing elsewhere is refused (sharing violation)."""
    import msvcrt
    ctypes, k, invalid = _kernel32()
    h = k.CreateFileW(str(path), _GENERIC_READ, _SHARE_READ | _SHARE_DELETE, None, _OPEN_EXISTING, _OPEN_REPARSE_POINT,
                      None)
    if h is None or h == invalid:
        err = ctypes.get_last_error()
        if err == _ERROR_SHARING_VIOLATION:
            raise ApprovalError(f"{label} is open for writing in another program; close it and retry. "
                                "It was not overwritten.")
        raise ctypes.WinError(err)
    try:
        return msvcrt.open_osfhandle(h, os.O_RDONLY)
    except BaseException:
        k.CloseHandle(h)
        raise


def _sha_fd(fd: int) -> str:
    os.lseek(fd, 0, os.SEEK_SET)
    h = hashlib.sha256()
    while chunk := os.read(fd, 1 << 20):
        h.update(chunk)
    return h.hexdigest()


def _posix_rename(src: Path, dst: Path) -> None:
    """Rename src over dst with POSIX semantics (SetFileInformationByHandle/FileRenameInfoEx, Windows 10 1709+ on
    NTFS): permitted while dst is held open with delete sharing, unlike os.replace (MoveFileExW)."""
    ctypes, k, invalid = _kernel32()
    h = k.CreateFileW(str(src), _DELETE_ACCESS | _SYNCHRONIZE, _SHARE_READ | _SHARE_WRITE | _SHARE_DELETE, None,
                      _OPEN_EXISTING, 0, None)
    if h is None or h == invalid:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        name = str(dst).encode("utf-16-le")
        ptr = ctypes.sizeof(ctypes.c_void_p)       # FILE_RENAME_INFO: Flags, RootDirectory, FileNameLength, FileName
        root_off = ptr                              # Flags (4 bytes) padded to pointer alignment
        len_off = root_off + ptr
        name_off = len_off + 4
        buf = ctypes.create_string_buffer(max(name_off + len(name) + 2, 3 * ptr + 8))
        ctypes.c_uint32.from_buffer(buf, 0).value = _RENAME_REPLACE_IF_EXISTS | _RENAME_POSIX_SEMANTICS
        ctypes.c_void_p.from_buffer(buf, root_off).value = None
        ctypes.c_uint32.from_buffer(buf, len_off).value = len(name)
        ctypes.memmove(ctypes.addressof(buf) + name_off, name, len(name))
        if not k.SetFileInformationByHandle(h, _FILE_RENAME_INFO_EX, buf, len(buf)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        k.CloseHandle(h)


def _replace_checked(tmp: Path, target: Path, expected: Optional[set[str]], label: str) -> None:
    """Replace `target` with `tmp`. With `expected`, refuse unless target's content is one of `expected` at the moment
    of replacement. Windows: the target is held with writers denied from the fingerprint check through a
    POSIX-semantics rename, and its identity (volume + file id) is re-verified, so an in-place writer gets an error
    instead of having its edit discarded. Elsewhere, or on a volume without POSIX rename: re-check, then os.replace;
    an edit landing between the two is not detected (residual). Residual on Windows: another program DELETING or
    RENAMING the target between the identity check and the rename (delete must be shared for the rename to work)."""
    if expected is None:
        os.replace(tmp, target)
        return
    changed = ApprovalError(f"{label} changed while REFEREE was applying; it was not overwritten.")
    if os.name == "nt":
        fd = _open_write_denied(target, label)
        try:
            if _sha_fd(fd) not in expected:
                raise changed
            held, now = os.fstat(fd), os.lstat(target)
            if (held.st_dev, held.st_ino) != (now.st_dev, now.st_ino):
                raise changed
            try:
                _posix_rename(tmp, target)
                return
            except OSError as exc:
                if getattr(exc, "winerror", None) not in _RENAME_UNSUPPORTED:
                    raise
        finally:
            os.close(fd)
    if _file_sha(target) not in expected:
        raise changed
    os.replace(tmp, target)


def _restore(root: Path, src: Path, target: Path, expected: Optional[set[str]] = None) -> None:
    """Put the backup's exact bytes and metadata back at `target` via temp file + os.replace. Replacing the directory
    entry (instead of writing into the existing file) never writes through a hard link to a file elsewhere. Both the
    target's and the backup file's directory chains stay pinned while the backup is read and the target replaced."""
    with _pinned_dirs(root, target.parent), _pinned_dirs(root, src.parent):
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".referee-", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                _verify_created(root, Path(tmp), fh.fileno())
                fh.write(src.read_bytes())
            shutil.copystat(src, tmp)
            _replace_checked(Path(tmp), target, expected, target.relative_to(root).as_posix())
        except BaseException as exc:
            _cleanup_failed_tmp(root, tmp, exc)


def _atomic_write(target: Path, content: str, root: Optional[Path] = None,
                  expected_sha: Optional[str] = None) -> None:
    """Temp file + os.replace. With `root`, the target's directory chain stays pinned from the temp file's creation
    through the replace (Phase 1.4.3). With `expected_sha`, the target is re-checked immediately before the replace
    and the write is refused if it changed meanwhile (Phase 1.5, P15-02: such an edit used to be lost while apply
    reported success). Residual: an edit landing between that check and os.replace itself is not detected."""
    with _pinned_dirs(root, target.parent) if root is not None else contextlib.nullcontext():
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".referee-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                if root is not None:
                    _verify_created(root, Path(tmp), fh.fileno())
                fh.write(content)
            shutil.copymode(target, tmp)
            name = target.relative_to(root).as_posix() if root is not None else target.name
            _replace_checked(Path(tmp), target, None if expected_sha is None else {expected_sha}, name)
        except BaseException as exc:
            _cleanup_failed_tmp(root or target.parent, tmp, exc)


def _file_sha(path: Path) -> str:
    """SHA-256 of the file's raw bytes. For valid UTF-8 this equals patches.sha256() of the text read with
    newline="" (the encoding round-trips exactly); a file that is no longer valid UTF-8 simply does not match,
    instead of raising UnicodeDecodeError."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def apply_patches(root: Path, patches: list[Patch], approved_ids: Iterable[str]) -> list[str]:
    root = Path(root).resolve()
    approved = set(approved_ids)
    if not approved:
        raise ApprovalError("No patches approved; nothing applied.")
    by_id = {p.patch_id: p for p in patches}
    if len(by_id) != len(patches):
        raise ApprovalError("Duplicate patch ids; refusing to apply.")
    missing = approved - set(by_id)
    if missing:
        raise ApprovalError(f"Approved id(s) not found among proposed patches: {sorted(missing)}")
    chosen = [by_id[i] for i in sorted(approved)]
    if len({p.file for p in chosen}) != len(chosen):
        raise ApprovalError("Two patches target the same file; refusing to apply.")

    targets: dict[str, Path] = {}
    for p in chosen:  # validate everything before touching anything
        targets[p.patch_id] = _safe_target(root, p.file)
        if _file_sha(targets[p.patch_id]) != p.original_sha256:
            raise ApprovalError(f"{p.file} changed since the scan; re-run the scan.")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    ref_dir = root / ".referee"
    base = ref_dir / "backups"
    # Validate the existing backup tree BEFORE creating anything: no write may go through a redirect.
    _check_dir(root, ref_dir)
    _check_dir(root, base)
    _ensure_dir(root, ref_dir)
    _ensure_dir(root, base)
    bdir = base / stamp
    _ensure_dir(root, bdir, exclusive=True)
    manifest = [{"file": p.file, "sha_before": p.original_sha256, "sha_after": sha256(p.new_content)} for p in chosen]
    try:
        _ensure_dir(root, bdir / "files")
        for p in chosen:  # backups first: new files only, in freshly validated directories
            parent = _ensure_tree(root, bdir / "files", Path(p.file).parts[:-1])
            dest = parent / Path(p.file).name
            # Phase 1.5 (P15-01): back up exactly the bytes verified against the approved fingerprint; a file read
            # again later could already hold a concurrent edit that the patch would then silently overwrite.
            data = targets[p.patch_id].read_bytes()
            if hashlib.sha256(data).hexdigest() != p.original_sha256:
                raise ApprovalError(f"{p.file} changed since the scan; re-run the scan.")
            _write_new(dest, data, root, ref_dir)
            shutil.copystat(targets[p.patch_id], dest)
        _write_new(bdir / "manifest.json", json.dumps({"state": "in_progress", "applied": manifest}, indent=2).encode(),
                   root, ref_dir)
    except BaseException as exc:
        if _check_dir(root, bdir):
            # remove the partial backup; only our own real folder, and rmtree unlinks (never descends) junctions
            shutil.rmtree(bdir)
        if isinstance(exc, ApprovalError):
            raise
        raise ApprovalError(f"Backup failed ({_describe(exc, root)}); nothing was changed.") from exc

    written: list[Patch] = []
    try:
        for p in chosen:
            _atomic_write(targets[p.patch_id], p.new_content, root, p.original_sha256)
            written.append(p)
    except BaseException as exc:
        why = _describe(exc, root)
        try:
            _check_dir(root, bdir)  # never restore from a backup folder that was swapped for a redirect
            sources = [(p, _backup_file(root, bdir, p.file)) for p in written]
        except ApprovalError as unsafe:
            left = ", ".join(p.file for p in written) or "none"
            raise ApprovalError(f"Write failed ({why}) and rollback was refused because the backup folder is no "
                                f"longer safe ({unsafe}). Files left patched: {left}. Restore them from version "
                                f"control.") from exc
        restored: list[str] = []
        edited: list[str] = []
        for p, src in sources:  # roll back what was already written
            # Phase 1.5 (P15-06): a file edited after REFEREE patched it is left as edited, not silently replaced
            if _file_sha(targets[p.patch_id]) != sha256(p.new_content):
                edited.append(p.file)
                continue
            try:
                _restore(root, src, targets[p.patch_id], {sha256(p.new_content)})
            except BaseException as rexc:
                left = [q.file for q, _ in sources if q.file not in restored]
                raise ApprovalError(
                    f"Write failed ({why}) and rollback is incomplete: could not restore {p.file} "
                    f"({_describe(rexc, root)}). Restored: {', '.join(restored) or 'none'}. Files left patched: "
                    f"{', '.join(left)}. The backup is kept in .referee/backups/{bdir.name}; fix the cause, then run "
                    f"`referee undo`.") from exc
            restored.append(p.file)
        if edited:  # keep the backup (manifest still lists every file) so `referee undo --force` can recover
            raise ApprovalError(
                f"Write failed ({why}). Rolled back: {', '.join(restored) or 'none'}. Not rolled back because they "
                f"were edited after REFEREE patched them: {', '.join(edited)}. The backup is kept in "
                f".referee/backups/{bdir.name}; review those files, then run `referee undo --force` to restore the "
                f"originals if wanted.") from exc
        _replace_in(root, bdir, "manifest.json", json.dumps({"state": "rolled_back", "applied": []}, indent=2).encode())
        bdir.rename(bdir.with_name(bdir.name + ".undone"))
        raise ApprovalError(f"Write failed ({why}); all changes were rolled back.") from exc
    _check_dir(root, bdir)
    _replace_in(root, bdir, "manifest.json", json.dumps({"state": "complete", "applied": manifest}, indent=2).encode())
    return [m["file"] for m in manifest]


def undo_last(root: Path, force: bool = False) -> list[str]:
    root = Path(root).resolve()
    ref_dir = root / ".referee"
    base = ref_dir / "backups"
    # Backup content is copied INTO the repository: it must come from real directories inside the repository.
    if not (_check_dir(root, ref_dir) and _check_dir(root, base)):
        raise ApprovalError("No backups to restore.")
    stamps = []
    with os.scandir(base) as it:
        for e in it:
            if e.name.endswith(".undone"):
                continue
            st = os.lstat(e.path)
            if _is_redirect(st):
                raise ApprovalError(f".referee/backups/{e.name} is a symlink, junction or other redirect; "
                                    f"refusing to restore from it. {_BACKUP_HELP}")
            if stat.S_ISDIR(st.st_mode):
                stamps.append(e.name)
    if not stamps:
        raise ApprovalError("No backups to restore.")
    latest = base / sorted(stamps)[-1]
    _check_dir(root, latest)
    try:
        mst = os.lstat(latest / "manifest.json")
    except FileNotFoundError:
        raise ApprovalError(f"backup {latest.name} has no manifest; refusing to restore.") from None
    if (_is_redirect(mst) or not stat.S_ISREG(mst.st_mode) or mst.st_nlink > 1
            or not _inside(root, latest / "manifest.json")):
        raise ApprovalError("backup manifest is not a regular, non-hard-linked file inside the repository; "
                            "refusing to restore.")
    try:
        manifest = json.loads((latest / "manifest.json").read_text(encoding="utf-8"))["applied"]
        if not isinstance(manifest, list) or not all(
                isinstance(m, dict) and all(isinstance(m.get(k), str) for k in ("file", "sha_before", "sha_after"))
                for m in manifest):
            raise ValueError("unexpected structure")
    except (ValueError, KeyError, TypeError, UnicodeDecodeError, RecursionError) as e:
        raise ApprovalError(f"backup manifest {latest.name}/manifest.json is malformed ({e}); refusing to restore.") from None
    sources = {}
    for m in manifest:  # accepts before/after state so an interrupted run can also be recovered
        target = _safe_target(root, m["file"])
        sources[m["file"]] = _backup_file(root, latest, m["file"])
        # Phase 1.5 (P15-03): never restore a backup that is not the recorded original. --force only overrides
        # edits made after REFEREE's change, never a corrupt or substituted backup.
        if _file_sha(sources[m["file"]]) != m["sha_before"]:
            raise ApprovalError(f"the backup of {m['file']} does not match the original recorded when it was taken; "
                                "refusing to restore it. Restore the file from version control.")
        if not force and _file_sha(target) not in {m["sha_after"], m["sha_before"]}:
            raise ApprovalError(f"{m['file']} was edited after REFEREE's change; use --force to overwrite.")
    restored: list[str] = []
    for m in manifest:
        try:
            _restore(root, sources[m["file"]], _safe_target(root, m["file"]),
                     None if force else {m["sha_after"], m["sha_before"]})
        except BaseException as exc:
            if isinstance(exc, ApprovalError) and not isinstance(exc, _Relocated):
                why = str(exc)
            else:
                why = _describe(exc, root)
            pending = [x["file"] for x in manifest if x["file"] not in restored]
            raise ApprovalError(
                f"Undo stopped: could not restore {m['file']} ({why}). Restored: {', '.join(restored) or 'none'}. "
                f"Not restored: {', '.join(pending)}. The backup is kept; fix the cause and run `referee undo` "
                f"again.") from exc
        restored.append(m["file"])
    latest.rename(latest.with_name(latest.name + ".undone"))
    return [m["file"] for m in manifest]


def interactive_review(patches: list[Patch], ask: Callable[[str], str] = input,
                       out: Callable[[str], None] = print) -> list[str]:
    """Show each patch and collect explicit y/N approval. Anything but 'y' rejects."""
    approved = []
    for p in patches:
        out(f"\n=== {p.file} ({', '.join(p.rule_ids)}): {p.description}\n{p.diff}")
        if ask(f"Apply patch {p.patch_id}? [y/N] ").strip().lower() == "y":
            approved.append(p.patch_id)
        else:
            out("  rejected.")
    return approved
