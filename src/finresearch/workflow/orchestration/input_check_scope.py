"""Hold verified static inputs stable for one local Windows pipeline operation."""

from contextlib import contextmanager
from contextvars import ContextVar
import os
import re
from pathlib import PurePosixPath

from finresearch.storage.local_paths import comparison_path

_current = ContextVar("static_input_scope", default=None)

# Win32 attributes and flags not exposed consistently by pywin32.
_REPARSE_POINT = 0x400
_DIRECTORY = 0x10
_BACKUP_SEMANTICS = 0x02000000
_OPEN_REPARSE_POINT = 0x00200000


def _static_entry(name):
    path = PurePosixPath(name)
    if (name != path.as_posix() or path.is_absolute() or ".." in path.parts
            or ":" in name or chr(92) in name):
        return False
    if (len(path.parts) == 4 and path.parts[:2] == ("storage", "pipeline_runs")
            and re.fullmatch(r"research-[a-f0-9]{32}", path.parts[2])):
        return path.name in {"pipeline.json", "pipeline_identity.json"}
    if len(path.parts) == 5 and path.parts[:3] == ("storage", "s3", "corpora"):
        return path.name == "ready.json"
    return (name == "environment/requirements.lock.txt"
            or len(path.parts) > 1 and (
                path.parts[0] == "src" and path.suffix == ".py"
                or path.parts[0] in {"configs", "protocols", "examples"} and path.suffix == ".json"
            ))


class _StaticInputs:
    def __init__(self):
        self.root = None
        self.handles = {}
        self.digests = {}
        self.readiness = None
        self.writer_projection = None
        self.disabled = False

    def close(self):
        for handle in reversed(tuple(self.handles.values())):
            handle.Close()
        self.handles.clear()
        self.digests.clear()
        self.readiness = None
        self.writer_projection = None
        self.root = None

    def _pin_path(self, path, *, directory):
        if path in self.handles:
            return
        import win32con
        import win32file
        flags = _OPEN_REPARSE_POINT | (_BACKUP_SEMANTICS if directory else 0)
        share_mode = win32con.FILE_SHARE_READ | (win32con.FILE_SHARE_WRITE if directory else 0)
        handle = win32file.CreateFile(
            str(path), win32con.GENERIC_READ, share_mode, None,
            win32con.OPEN_EXISTING, flags, None,
        )
        try:
            attrs = win32file.GetFileInformationByHandle(handle)[0]
            if attrs & _REPARSE_POINT or bool(attrs & _DIRECTORY) != directory:
                raise OSError("Not a regular static input path")
        except BaseException:
            handle.Close()
            raise
        self.handles[path] = handle

    def unchecked(self, root, locks):
        """Keep ordinary checks if the exact root, volume, or paths cannot be pinned."""
        if self.disabled or self.root is not None and root != self.root:
            return locks
        # Verified entries retain a write-denying handle and all ancestors
        # until the operation ends or external IO releases them. Do not rebuild
        # hundreds of Path objects just to discover the same handles again.
        requested = locks
        if self.digests:
            locks = {name: digest for name, digest in locks.items()
                     if name not in self.digests or self.digests[name] != digest}
            if not locks:
                return locks
        try:
            import pywintypes
            import win32api
        except ImportError:
            self.disabled = True
            return locks
        try:
            if self.root is None:
                anchor = comparison_path(root).anchor
                if not anchor or anchor.startswith("\\") or win32api.GetVolumeInformation(anchor)[-1] != "NTFS":
                    self.disabled = True
                    return locks
                # Hold every ancestor below the drive root, so replacing the
                # checkout or any named directory cannot redirect later reads.
                for directory in reversed(root.parents[:-1]):
                    self._pin_path(directory, directory=True)
                self._pin_path(root, directory=True)
                self.root = root
            for name in locks:
                if not _static_entry(name):
                    continue
                path = root / name
                for directory in reversed(path.parents[:len(PurePosixPath(name).parts) - 1]):
                    self._pin_path(directory, directory=True)
                self._pin_path(path, directory=False)
        except (OSError, pywintypes.error):
            self.close()
            self.disabled = True
            return requested  # Previously verified files are no longer pinned.
        return locks

    def verified(self, root, checked):
        if self.disabled or root != self.root:
            return
        self.digests.update((name, digest) for name, digest in checked.items()
                            if _static_entry(name) and root / name in self.handles)


@contextmanager
def static_input_scope():
    """Scope to local open/advance work, never the external provider call."""
    if os.name != "nt" or _current.get() is not None:
        yield
        return
    state = _StaticInputs()
    token = _current.set(state)
    try:
        yield
    finally:
        _current.reset(token)
        state.close()


def release_static_inputs():
    """Do not carry pinned files or prior verifications across external I/O."""
    state = _current.get()
    if state is not None:
        state.close()


def input_check_scope():
    return _current.get()
