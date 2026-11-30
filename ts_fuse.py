"""
ts_fuse.py
----------
TimeShift: VirtualTSFile - read-only FUSE file system with one growing
file that the player opens (spec chapter 7).

Part of MvT_TV.
"""

from __future__ import annotations

import errno
import os
import re
import subprocess
import threading
import time
from pathlib import Path

import mvt_common
from mvt_common import dprint, tr
from ts_storage import HybridStorage


class VirtualTSFile:
    """Read-only FUSE file system with one growing file (spec chapter 7).

    The file always represents the storage of the current session. Its size is
    the published position; reads at the end wait for new data instead of
    returning EOF while the session runs. Kernel caching is disabled
    (entry/attr timeout 0, direct_io) so the player always sees fresh data.
    """

    FILE_NAME = "timeshift.ts"
    FILE_INODE = 2

    # Inputs: mount_root.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self, mount_root: Path) -> None:
        self.mount_root = mount_root
        self.mountpoint = mount_root / f"fuse-{os.getpid()}"
        self.storage: HybridStorage | None = None
        self.handles: dict[int, HybridStorage | None] = {}
        self.next_handle = 1
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.ready = threading.Event()
        self.error: BaseException | None = None
        self.trio_token = None
        self.mounted = False

    # Inputs: none.
    # Returns: Path.
    # Purpose: Path of the virtual file that the player opens.
    @property
    def path(self) -> Path:
        return self.mountpoint / self.FILE_NAME

    # Inputs: storage.
    # Returns: None.
    # Purpose: Present the storage of a new session (None: empty file).
    def attach(self, storage: HybridStorage | None) -> None:
        with self.lock:
            self.storage = storage

    # Inputs: none.
    # Returns: None.
    # Purpose: Remove stale mountpoints of earlier crashed runs.
    def _cleanup_stale(self) -> None:
        self.mount_root.mkdir(parents=True, exist_ok=True)
        for path in self.mount_root.glob("fuse-*"):
            match = re.fullmatch(r"fuse-(\d+)", path.name)
            if not match or (int(match.group(1)) != os.getpid() and Path(f"/proc/{match.group(1)}").exists()):
                continue
            subprocess.run(["fusermount3", "-u", "-z", str(path)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            try:
                path.rmdir()
            except OSError:
                pass

    # Inputs: none.
    # Returns: None.
    # Purpose: Mount the file system in its own trio thread.
    def mount(self) -> None:
        if self.mounted:
            return
        try:
            import pyfuse3
            import trio
        except ImportError as exc:
            raise RuntimeError(
                tr("Text0150", error=exc)) from exc
        self._cleanup_stale()
        self.mountpoint.mkdir(parents=True, exist_ok=True)
        operations = _make_fuse_operations(self, pyfuse3, trio)
        options = set(pyfuse3.default_options)
        options.discard("default_permissions")
        options |= {f"fsname={mvt_common.APP_NAME}", "ro", "noatime"}
        self.ready.clear()
        self.error = None

        def run() -> None:
            async def main() -> None:
                self.trio_token = trio.lowlevel.current_trio_token()
                self.ready.set()
                await pyfuse3.main()

            try:
                pyfuse3.init(operations, str(self.mountpoint), options)
            except BaseException as exc:
                self.error = exc
                self.ready.set()
                return
            try:
                trio.run(main)
            except BaseException as exc:
                self.error = exc
            finally:
                try:
                    pyfuse3.close(unmount=True)
                except BaseException:
                    pass
                self.ready.set()

        self.thread = threading.Thread(target=run, name="MvT-TV-FUSE", daemon=True)
        self.thread.start()
        self.ready.wait(10)
        if self.error is not None or self.trio_token is None:
            raise RuntimeError(tr("Text0151", error=self.error))
        self.mounted = True
        dprint(f"[FUSE] eingehängt: {self.path}", flush=True)

    # Inputs: none.
    # Returns: None.
    # Purpose: Stop the FUSE main loop and unmount the file system.
    def unmount(self) -> None:
        if not self.mounted:
            return
        self.mounted = False
        import pyfuse3
        import trio
        try:
            trio.from_thread.run_sync(pyfuse3.terminate, trio_token=self.trio_token)
        except BaseException:
            pass
        if self.thread is not None:
            self.thread.join(timeout=5)
        if self.thread is not None and self.thread.is_alive():
            subprocess.run(["fusermount3", "-u", "-z", str(self.mountpoint)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        try:
            self.mountpoint.rmdir()
        except OSError:
            pass


# Inputs: vfile, pyfuse3, trio.
# Returns: pyfuse3.Operations.
# Purpose: Build the FUSE operation handlers (pyfuse3 is imported lazily).
def _make_fuse_operations(vfile: VirtualTSFile, pyfuse3, trio):
    import stat as stat_module

    class Operations(pyfuse3.Operations):
        async def getattr(self, inode, ctx=None):
            attr = pyfuse3.EntryAttributes()
            now = time.time_ns()
            if inode == pyfuse3.ROOT_INODE:
                attr.st_mode = stat_module.S_IFDIR | 0o555
                attr.st_nlink = 2
                attr.st_size = 0
            elif inode == vfile.FILE_INODE:
                storage = vfile.storage
                attr.st_mode = stat_module.S_IFREG | 0o444
                attr.st_nlink = 1
                attr.st_size = storage.snapshot().published_position if storage else 0
            else:
                raise pyfuse3.FUSEError(errno.ENOENT)
            attr.st_ino = inode
            attr.st_uid = os.getuid()
            attr.st_gid = os.getgid()
            attr.st_blksize = 128 * 1024
            attr.st_blocks = (attr.st_size + 511) // 512
            attr.st_atime_ns = attr.st_mtime_ns = attr.st_ctime_ns = now
            attr.entry_timeout = 0
            attr.attr_timeout = 0
            return attr

        async def lookup(self, parent_inode, name, ctx=None):
            if parent_inode == pyfuse3.ROOT_INODE and name == VirtualTSFile.FILE_NAME.encode():
                return await self.getattr(vfile.FILE_INODE)
            raise pyfuse3.FUSEError(errno.ENOENT)

        async def opendir(self, inode, ctx):
            if inode != pyfuse3.ROOT_INODE:
                raise pyfuse3.FUSEError(errno.ENOTDIR)
            return inode

        async def readdir(self, fh, start_id, token):
            if start_id == 0:
                pyfuse3.readdir_reply(token, VirtualTSFile.FILE_NAME.encode(),
                                      await self.getattr(vfile.FILE_INODE), 1)

        async def releasedir(self, fh):
            return

        async def access(self, inode, mode, ctx):
            return not mode & os.W_OK

        async def open(self, inode, flags, ctx):
            if inode != vfile.FILE_INODE:
                raise pyfuse3.FUSEError(errno.EISDIR)
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_TRUNC | os.O_APPEND):
                raise pyfuse3.FUSEError(errno.EACCES)
            with vfile.lock:
                handle = vfile.next_handle
                vfile.next_handle += 1
                # A handle stays bound to the session it was opened in.
                vfile.handles[handle] = vfile.storage
            return pyfuse3.FileInfo(fh=handle, direct_io=True, keep_cache=False)

        async def read(self, fh, off, size):
            storage = vfile.handles.get(fh)
            if storage is None:
                return b""
            try:
                return await trio.to_thread.run_sync(
                    storage.read, off, size, abandon_on_cancel=True)
            except OSError as exc:
                raise pyfuse3.FUSEError(exc.errno or errno.EIO)

        async def release(self, fh):
            with vfile.lock:
                vfile.handles.pop(fh, None)

        async def statfs(self, ctx):
            data = pyfuse3.StatvfsData()
            data.f_bsize = data.f_frsize = 4096
            data.f_namemax = 255
            return data

    return Operations()
