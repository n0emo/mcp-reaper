#!/usr/bin/env python3
"""Exercise the MCP executable against an isolated, real REAPER project."""

import argparse
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import platform
from queue import Empty, Full, Queue
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from threading import Event, Lock, Thread
import time
import uuid
from weakref import WeakSet

import qualification


ROOT = Path(__file__).resolve().parents[1]
PROJECT_NAME = "MCP test.rpp"
TRACK_NAME = "Synth Δ 漢字"
WAIT_SECONDS = 10
# A fresh Windows resource tree installs bundled resources before scripts run.
STARTUP_WAIT_SECONDS = 90 if os.name == "nt" else WAIT_SECONDS
WINDOWS_CREATE_SUSPENDED = 0x00000004
STARTUP_DIAGNOSTIC_LIMIT = 65536
NATIVE_PHASES = (
    "prepare", "spawn", "profile_loaded", "probe_started", "bridge_registered", "mcp_ready",
    "load", "cleanup",
)
NATIVE_TARGETS = (
    "x86_64-unknown-linux-gnu", "aarch64-unknown-linux-gnu", "x86_64-pc-windows-msvc",
    "aarch64-pc-windows-msvc", "aarch64-apple-darwin",
)
WORKFLOW_AREAS = (
    "projects_timeline", "tracks_mixing", "items_takes_sources", "midi", "fx_automation",
    "transport_input", "render_audio", "ui_scripts_extensions",
)


def prepare_profile(scratch, *, skip_resource_install=False):
    """Create an isolated profile with local registration and bundled resources."""
    if os.environ.get("REAPER_RESOURCE_DIR"):
        resources = Path(os.environ["REAPER_RESOURCE_DIR"])
    elif sys.platform == "darwin":
        resources = Path.home() / "Library/Application Support/REAPER"
    elif os.name == "nt":
        resources = Path(os.environ.get("APPDATA", Path.home())) / "REAPER"
    else:
        resources = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "REAPER"
    if sys.platform != "darwin":
        for pattern in ("reaper-vstplugins*.ini", "reaper-clap*.ini"):
            for cache in resources.glob(pattern):
                if cache.is_file():
                    shutil.copyfile(cache, scratch / cache.name)
    # An isolated resource tree without the machine's registration opens a
    # modal evaluation/registration window that blocks startup scripts.  Copy
    # only this machine's local license state into the disposable profile.
    for name in ("reaper-license.rk", "reaper-reginfo2.ini"):
        registration = resources / name
        if registration.is_file():
            shutil.copyfile(registration, scratch / name)
    if skip_resource_install:
        # Windows copies its bundled resources on the first launch of a fresh
        # resource tree.  Callers that need no stock plug-ins can reuse the
        # installed revision marker to keep the disposable startup bounded.
        revision = resources / "reaper-install-rev.txt"
        if revision.is_file():
            shutil.copyfile(revision, scratch / revision.name)
    return write_private_profile(scratch)


def write_private_profile(resource):
    """Write the INI shared by disposable native test hosts."""
    ini = resource / "reaper.ini"
    # Keep media items online when the disposable REAPER window loses focus so
    # desktop focus changes do not trigger unsolicited AudioAccessorStateChanged
    # aborts during multi-second audio analysis or waveform export suites.
    settings = "[reaper]\nnewprojdo=0\nofflineinact=0\nvstpathlinux=\n"
    if sys.platform == "darwin":
        # Keep REAPER's default VST compatibility flags (0x0345), with its
        # portable-install "do not scan system paths" flags (0xe000). Empty
        # user paths then leave REAPER's own bundled VSTs available to scan.
        vst_compatibility = 0x0345 | 0xe000
        settings += f"vstfullstate={vst_compatibility}\nvst_scan=0\nvstpath_arm64=\nvstpath64=\n"
        seed_private_au_bridge_caches(resource)
        # The explicit block size marks the device as configured. Selecting
        # no input or output uses REAPER's dummy audio device on macOS.
        settings += "audiocfgopen=0\ncoreaudiobs=512\ncoreaudioindevnew=<none>\ncoreaudiooutdevnew=<none>\n"
    elif sys.platform.startswith("linux"):
        # Linux has its own driver selection key; audiomode is ignored there.
        settings += ("linux_audio_mode=2\nlinux_audio_srate=44100\nlinux_audio_bsize=256\n"
                     "linux_audio_nch_in=2\nlinux_audio_nch_out=2\n")
    elif os.name == "nt":
        # Windows selects the audio system in [audioconfig].  "audiomode" was
        # never a Windows key; leaving it unset made REAPER choose real
        # hardware and open a modal device-error prompt.  Mode 4 is the dummy
        # driver, which never asks for a device.
        settings += ("audiocfgopen=0\n[audioconfig]\nmode=4\nallow_sr_override=1\n"
                     "dummy_srate=44100\ndummy_blocksize=1024\n")
    ini.write_text(settings, encoding="utf-8")
    return ini


def seed_private_au_bridge_caches(resource):
    if sys.platform != "darwin":
        return
    # The native AU inventory still sees macOS-registered components.
    # Empty bridge caches prevent a separate scan of bridged AUs.
    for name in ("reaper-auplugins_arm64-bc.ini", "reaper-auplugins64-bc.ini"):
        try:
            (resource / name).touch(exist_ok=False)
        except FileExistsError:
            pass


def _windows_job(process):
    """Assign a child to a private job object so fixture descendants can be killed together."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
        kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.QueryInformationJobObject.argtypes = (
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID)
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        if not kernel32.AssignProcessToJobObject(job, wintypes.HANDLE(int(process._handle))):
            kernel32.CloseHandle(job)
            return None
        return kernel32, job
    except Exception:
        return None


def _windows_job_active_processes(kernel32, job):
    import ctypes

    class BasicAccounting(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
            ("ThisPeriodTotalUserTime", ctypes.c_int64), ("ThisPeriodTotalKernelTime", ctypes.c_int64),
            ("TotalPageFaultCount", ctypes.c_uint32), ("TotalProcesses", ctypes.c_uint32),
            ("ActiveProcesses", ctypes.c_uint32), ("TotalTerminatedProcesses", ctypes.c_uint32),
        ]

    accounting = BasicAccounting()
    if not kernel32.QueryInformationJobObject(
            job, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None):
        raise OSError("QueryInformationJobObject failed")
    return accounting.ActiveProcesses


@contextmanager
def _windows_job_shutdown_handles(kernel32, job, deadline):
    """Close job admission and retain handles to members before terminating it."""
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    kernel32.SetInformationJobObject.argtypes = (
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.IsProcessInJob.argtypes = (
        wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL))
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)

    # This private job has no other limits. Reject every new member so an
    # existing process cannot create a descendant after the snapshot.
    limits = BasicLimits()
    limits.LimitFlags = 0x8  # JOB_OBJECT_LIMIT_ACTIVE_PROCESS; limit is zero.
    if not kernel32.SetInformationJobObject(job, 2, ctypes.byref(limits), ctypes.sizeof(limits)):
        raise ctypes.WinError(ctypes.get_last_error())

    capacity = max(16, _windows_job_active_processes(kernel32, job))

    class ProcessIdList(ctypes.Structure):
        _fields_ = [("NumberOfAssignedProcesses", wintypes.DWORD),
                    ("NumberOfProcessIdsInList", wintypes.DWORD),
                    ("ProcessIdList", ctypes.c_size_t * capacity)]

    members = ProcessIdList()
    if not kernel32.QueryInformationJobObject(
            job, 3, ctypes.byref(members), ctypes.sizeof(members), None):
        raise ctypes.WinError(ctypes.get_last_error())
    with ExitStack() as handles:
        retained = []
        for pid in members.ProcessIdList[:members.NumberOfProcessIdsInList]:
            if time.monotonic() >= deadline:
                raise TimeoutError("Windows job member snapshot exceeded the shutdown deadline")
            # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION. Never signal
            # a process selected by PID; only the retained job is terminated.
            handle = kernel32.OpenProcess(0x00101000, False, pid)
            if not handle:
                error = ctypes.get_last_error()
                if error == 87:  # The member already exited (ERROR_INVALID_PARAMETER).
                    continue
                raise ctypes.WinError(error)
            handles.callback(kernel32.CloseHandle, handle)
            belongs = wintypes.BOOL()
            if not kernel32.IsProcessInJob(handle, job, ctypes.byref(belongs)):
                raise ctypes.WinError(ctypes.get_last_error())
            if belongs.value:
                retained.append(handle)
        yield retained


def _resume_windows_child(process):
    """Resume the newly created child through its retained CreateProcess handle."""
    import ctypes
    from ctypes import wintypes

    # Popen closes the primary-thread handle from CreateProcess. At this point
    # the child's initial thread is still suspended and no user code has run.
    resume = ctypes.WinDLL("ntdll").NtResumeProcess
    resume.argtypes = (wintypes.HANDLE,)
    resume.restype = ctypes.c_long  # NTSTATUS
    status = resume(int(process._handle))
    if status < 0:
        raise OSError(f"Could not resume the owned Windows child (NTSTATUS 0x{status & 0xFFFFFFFF:08X}).")


def _windows_windows(process_id):
    """Return bounded details on visible auxiliary windows of the exact host."""
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = (callback_type, wintypes.LPARAM)
        user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
        user32.IsWindowVisible.argtypes = (wintypes.HWND,)
        user32.IsWindowEnabled.argtypes = (wintypes.HWND,)
        user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
        user32.GetClassNameW.argtypes = user32.GetWindowTextW.argtypes
        found = []

        @callback_type
        def callback(hwnd, _lparam):
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value != process_id or not user32.IsWindowVisible(hwnd):
                return True
            kind = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, kind, len(kind))
            if kind.value == "REAPERwnd":
                return True  # The main title includes local registration information.
            title = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, title, len(title))
            found.append({"title": title.value, "class": kind.value,
                          "enabled": bool(user32.IsWindowEnabled(hwnd))})
            return len(found) < 16

        user32.EnumWindows(callback, 0)
        return found
    except Exception:
        return []


def _open_startup_diagnostic(path):
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    if os.name != "nt":
        return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))

    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel32.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    get_info = kernel32.GetFileInformationByHandleEx
    get_info.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)

    # GENERIC_READ, share read/write/delete, OPEN_EXISTING, OPEN_REPARSE_POINT.
    handle = create(str(path), 0x80000000, 7, None, 3, 0x00200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        attributes_and_tag = (wintypes.DWORD * 2)()
        if not get_info(handle, 9, ctypes.byref(attributes_and_tag), ctypes.sizeof(attributes_and_tag)):
            raise ctypes.WinError(ctypes.get_last_error())
        if attributes_and_tag[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError(errno.ELOOP, "reparse point", path)
        descriptor = msvcrt.open_osfhandle(handle, flags)
    except BaseException:
        kernel32.CloseHandle(handle)
        raise
    return descriptor


def _startup_stat_fields(info):
    return {"dev": info.st_dev, "ino": info.st_ino, "size": info.st_size,
            "mtime_ns": info.st_mtime_ns, "ctime_ns": info.st_ctime_ns}


def read_bounded_startup_file(path, limit=STARTUP_DIAGNOSTIC_LIMIT):
    """Read only a bounded prefix of an unlinked, regular startup file."""
    try:
        observed = path.lstat()
    except FileNotFoundError:
        return {"exists": False}
    except OSError as error:
        return {"exists": True, "unsafe": f"lstat: {error}"}
    if stat.S_ISLNK(observed.st_mode):
        return {"exists": True, "unsafe": "symbolic link"}
    if not stat.S_ISREG(observed.st_mode):
        return {"exists": True, "unsafe": "not a regular file", "original_bytes": observed.st_size}
    if observed.st_nlink != 1:
        return {"exists": True, "unsafe": "hard link"}
    try:
        descriptor = _open_startup_diagnostic(path)
    except OSError as error:
        return {"exists": True, "unsafe": "symbolic link" if error.errno == errno.ELOOP else f"open: {error}"}
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            return {"exists": True, "unsafe": "not a regular file", "original_bytes": before.st_size}
        if before.st_nlink != 1 or not os.path.samestat(observed, before):
            return {"exists": True, "unsafe": "linked or replaced before read"}
        chunks = []
        remaining = limit
        while remaining:
            chunk = os.read(descriptor, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        after = os.fstat(descriptor)
        if after.st_nlink != 1:
            return {"exists": True, "unsafe": "linked during read"}
        data = b"".join(chunks)
        first, last = _startup_stat_fields(before), _startup_stat_fields(after)
        return {"exists": True, "data": data, "original_bytes": after.st_size,
                "retained_bytes": len(data), "truncated": after.st_size > len(data),
                "concurrent_change": first != last or before.st_mode != after.st_mode,
                "stat_before": first, "stat_after": last}
    except OSError as error:
        return {"exists": True, "unsafe": f"read: {error}"}
    finally:
        os.close(descriptor)


def _retain_launch_failure(logs, windows):
    root = Path(os.environ.get("MCP_REAPER_EVIDENCE_DIR") or ROOT / "native-evidence")
    retained = []
    try:
        root.mkdir(parents=True, exist_ok=True)
        destination = Path(tempfile.mkdtemp(prefix="reaper-failure-", dir=root))
        for log in logs:
            data = read_bounded_startup_file(log).get("data")
            if data:
                path = destination / log.name
                path.write_bytes(data)
                retained.append(path)
        if windows:
            path = destination / "windows.json"
            path.write_text(json.dumps(windows, ensure_ascii=True) + "\n", encoding="utf-8")
            retained.append(path)
        if not retained:
            destination.rmdir()
    except OSError as error:
        print(f"Could not retain all REAPER failure diagnostics: {error}", file=sys.stderr)
    if retained:
        print("REAPER failure diagnostics:", *(str(path) for path in retained), sep="\n",
              file=sys.stderr)


def _posix_process_rows(*, timeout=5.0):
    """Return pid -> {pgid, sid, start_epoch} or None when identity cannot be read."""
    if os.name != "posix":
        return None
    try:
        result = subprocess.run(
            ["ps", "-axo", "pid=,pgid=,lstart="], capture_output=True, text=True,
            env={**os.environ, "LC_ALL": "C"}, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    rows = {}
    for line in result.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid, pgid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        text = parts[2].strip()
        try:
            started = datetime.strptime(text, "%a %b %d %H:%M:%S %Y").timestamp()
        except ValueError:
            started = None
        rows[pid] = {"pgid": pgid, "start_epoch": started, "start_text": text}
    return rows


class OwnedProcess:
    """A child process the test created and may therefore signal.

    The launcher never searches the process table for a name, title or spool entry. POSIX
    children lead their own session/process group; Windows children are assigned to a
    private job object. A signal is sent only after the recorded identity still matches.
    """

    def __init__(self, process, *, label="", group=True):
        self._process = process
        self.label = label
        self.pid = process.pid
        self.scope = None
        self.pgid = None
        self._job = None
        self.session_id = None
        self.leader_start = None
        self.leader_start_text = None
        self.created_wall = time.time()
        self._job_lock = Lock()
        if os.name == "posix" and group:
            try:
                self.pgid = os.getpgid(self.pid)
            except ProcessLookupError:
                self.pgid = None
            if self.pgid is not None and self.pgid != os.getpgrp():
                self.scope = "private_process_group"
                rows = _posix_process_rows()
                row = rows.get(self.pid) if rows else None
                try:
                    self.session_id = os.getsid(self.pid)
                except (AttributeError, ProcessLookupError, PermissionError):
                    self.session_id = None
                if row and row["pgid"] == self.pgid:
                    self.leader_start = row["start_epoch"]
                    self.leader_start_text = row["start_text"]
            else:
                self.pgid = None
        elif os.name == "nt" and group:
            self._job = _windows_job(process)
            if self._job:
                self.scope = "windows_job_object"
            else:
                # A missing job object means fixture descendants are not bound to an
                # owned kernel handle. Never report the leader alone as confirmed.
                self.scope = "windows_unverified"
        self.disposition = None

    def _group_members(self, rows=None, *, timeout=5.0):
        if self.scope != "private_process_group":
            return None
        rows = _posix_process_rows(timeout=timeout) if rows is None else rows
        if rows is None:
            return None
        return [pid for pid, row in rows.items() if row["pgid"] == self.pgid]

    def _verified_members(self, *, timeout=5.0):
        """Return member PIDs only when the whole group still proves our session/start."""
        if (self.scope != "private_process_group" or self.session_id is None
                or self.leader_start_text is None):
            return None
        rows = _posix_process_rows(timeout=timeout)
        if rows is None:
            return None
        members = []
        for pid, row in rows.items():
            if row["pgid"] != self.pgid:
                continue
            try:
                member_session = os.getsid(pid)
            except ProcessLookupError:
                # The member exited after ps took its snapshot. It is not a
                # signal target and does not invalidate the other members.
                continue
            except (AttributeError, OSError):
                return None
            if member_session != self.session_id:
                return None
            if row["start_epoch"] is None or row["start_epoch"] < self.created_wall - 5.0:
                return None
            # The retained leader PID is the only member with an exact recorded
            # start identity. A reused PID/session must never receive a signal.
            if pid == self.pid and row["start_text"] != self.leader_start_text:
                return None
            members.append(pid)
        if self.pid not in members and self.poll() is None:
            return None
        return members

    def __getattr__(self, name):
        return getattr(self._process, name)

    def verify_owned(self):
        """True only while the leader and every group member prove our start/session."""
        if self.poll() is not None:
            return False
        if self.scope == "private_process_group":
            return self.pid in (self._verified_members() or ())
        return True

    def group_alive(self):
        if self.scope == "private_process_group":
            members = self._group_members()
            if members is None:
                return self.poll() is None
            return bool(members)
        return self.poll() is None

    def _signal_pids(self, pids, kind):
        number = signal.SIGTERM if kind == "term" else signal.SIGKILL
        for pid in pids:
            try:
                os.kill(pid, number)
            except ProcessLookupError:
                continue

    def _signal(self, kind):
        if self.scope == "private_process_group":
            members = self._verified_members()
            if members is None:
                raise PermissionError("Private process group ownership cannot be verified.")
            if not members:
                raise ProcessLookupError("Private process group no longer exists.")
            self._signal_pids(members, kind)
        elif self.scope == "windows_job_object":
            disposition = self.terminate()
            if disposition["cleanup"] != "confirmed":
                raise RuntimeError(disposition["reason"])
        elif kind == "term":
            self._process.terminate()
        else:
            self._process.kill()

    def terminate(self, grace_seconds=2.0):
        """Stop the owned child and any verified fixture descendants.

        A bare PGID after leader exit is not ownership proof. POSIX group shutdown is
        allowed only while every member still carries our recorded session ID and a
        start time no earlier than this launch. Otherwise no signal is sent and the
        disposition is an explicit unconfirmed cleanup failure.
        """
        if self.scope == "windows_job_object":
            # The watchdog and context exit can both request cleanup. The job
            # handle must remain valid until the first cleanup has finished.
            with self._job_lock:
                return self._terminate(grace_seconds)
        return self._terminate(grace_seconds)

    def _terminate(self, grace_seconds):
        if self.disposition is not None:
            return self.disposition
        started = time.monotonic()
        term_sent = kill_sent = False
        reason = None
        ownership = "confirmed"
        if self.scope == "private_process_group":
            probe_timeout = max(0.001, min(grace_seconds, 2.0))
            members = self._verified_members(timeout=probe_timeout)
            if members is None:
                cleanup = "failed"
                ownership = "unconfirmed"
                reason = ("Private process group ownership cannot be proven; "
                          "refusing to signal a possible foreign group.")
            elif not members:
                cleanup = "confirmed"
            else:
                self._signal_pids(members, "term")
                term_sent = True
                if self.poll() is None:
                    try:
                        self._process.wait(timeout=grace_seconds)
                    except subprocess.TimeoutExpired:
                        pass
                remaining = self._verified_members(timeout=probe_timeout)
                if remaining is None:
                    cleanup = "failed"
                    ownership = "unconfirmed"
                    reason = ("Private process group identity changed during shutdown; "
                              "refusing further signals.")
                elif not remaining:
                    cleanup = "confirmed"
                else:
                    self._signal_pids(remaining, "kill")
                    kill_sent = True
                    deadline = time.monotonic() + 2.0
                    cleanup = "failed"
                    reason = "Owned process group survived the termination deadline."
                    while (time_left := deadline - time.monotonic()) > 0:
                        exit_code = self.poll()
                        members = self._group_members(timeout=min(probe_timeout, time_left))
                        if members is None:
                            ownership = "unconfirmed"
                            reason = "Private process group cleanup cannot be verified."
                            break
                        if not members and exit_code is not None:
                            cleanup = "confirmed"
                            reason = None
                            break
                        time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
        elif self.scope == "windows_job_object":
            kernel32, job = self._job
            cleanup = "failed"
            deadline = started + max(2.0, grace_seconds)
            with ExitStack() as handles:
                try:
                    members = handles.enter_context(_windows_job_shutdown_handles(kernel32, job, deadline))
                except (AttributeError, OSError) as error:
                    members = None
                    reason = f"Windows job cleanup cannot be verified: {error}"
                if not kernel32.TerminateJobObject(job, 1):
                    reason = "Windows refused to terminate the owned job object."
                else:
                    term_sent = True
                    if members is not None:
                        reason = "Windows job was not empty at the shutdown deadline."
                        while True:
                            try:
                                active = _windows_job_active_processes(kernel32, job)
                            except (AttributeError, OSError) as error:
                                reason = f"Windows job cleanup cannot be verified: {error}"
                                break
                            # Accounting can reach zero before Windows signals
                            # the terminated processes' handles.
                            if (active == 0 and self.poll() is not None
                                    and all(kernel32.WaitForSingleObject(member, 0) == 0 for member in members)
                                    and time.monotonic() <= deadline):
                                cleanup, reason = "confirmed", None
                                break
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                break
                            time.sleep(min(0.02, remaining))
        elif self.scope == "windows_unverified":
            if self.poll() is None:
                try:
                    self._process.terminate()
                    term_sent = True
                except ProcessLookupError:
                    pass
                try:
                    self._process.wait(timeout=grace_seconds)
                except subprocess.TimeoutExpired:
                    try:
                        self._process.kill()
                        kill_sent = True
                    except ProcessLookupError:
                        pass
            cleanup = "failed"
            ownership = "unconfirmed"
            reason = ("Windows job object was unavailable; descendant ownership and cleanup "
                      "are unconfirmed.")
        else:
            if self.poll() is None:
                try:
                    self._process.terminate()
                    term_sent = True
                except ProcessLookupError:
                    pass
                try:
                    self._process.wait(timeout=grace_seconds)
                except subprocess.TimeoutExpired:
                    try:
                        self._process.kill()
                        kill_sent = True
                    except ProcessLookupError:
                        pass
                    try:
                        self._process.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
            cleanup = "confirmed" if self.poll() is not None else "failed"
            if cleanup == "failed":
                reason = "Owned process survived the termination deadline."
        if self._job:
            kernel32, job = self._job
            kernel32.CloseHandle(job)
            self._job = None
        self.disposition = {
            "scope": self.scope or "single_process",
            "ownership": ownership,
            "term_sent": term_sent,
            "kill_sent": kill_sent,
            "exit_code": self.poll(),
            "cleanup": cleanup,
            "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
        }
        if reason:
            self.disposition["reason"] = reason
        return self.disposition

    def kill(self):
        return self.terminate(grace_seconds=0.5)

    def terminate_now(self):
        return self.terminate(grace_seconds=0.5)


@contextmanager
def run_process(command, *, owned=True, label="", grace_seconds=2.0, **options):
    if sys.platform == "darwin" and Path(command[0]).name.lower() == "reaper" and "-ApplePersistence" not in command:
        command = [*command, "-ApplePersistence", "NO"]
    if os.name == "posix" and owned:
        options.setdefault("start_new_session", True)
    suspended = os.name == "nt" and owned
    if suspended:
        options["creationflags"] = options.get("creationflags", 0) | WINDOWS_CREATE_SUSPENDED
    process = subprocess.Popen(command, **options)
    wrapper = None
    try:
        wrapper = OwnedProcess(process, label=label, group=owned)
        if suspended:
            if wrapper.scope != "windows_job_object":
                raise RuntimeError("Could not assign the suspended Windows child to a private job object.")
            _resume_windows_child(process)
            suspended = False
        yield wrapper
    finally:
        if suspended:
            # Never release user code if assignment or resume fails. If the
            # job was assigned, still give it the normal tree cleanup first.
            if wrapper is not None and wrapper.scope == "windows_job_object":
                close_streams = wrapper.terminate(grace_seconds=grace_seconds)["cleanup"] == "confirmed"
            else:
                process.kill()
                process.wait(timeout=2.0)
                close_streams = True
        elif wrapper is not None:
            close_streams = wrapper.terminate(grace_seconds=grace_seconds)["cleanup"] == "confirmed"
        else:
            close_streams = False
        # Popen.__exit__ waits without a deadline. Closing buffered pipes can
        # also block on a reader or writer while the child's exit is unconfirmed.
        if close_streams:
            for stream in (process.stdout, process.stderr, process.stdin):
                if stream is not None:
                    stream.close()


class ResourceHost:
    """A disposable REAPER process whose -cfgfile directory is the resource path."""

    def __init__(self, process, resource, profile, project, log, startup_log,
                 startup_timeout=STARTUP_WAIT_SECONDS):
        self.process = process
        self.resource = resource
        self.profile = profile
        self.project = project
        self.log = log
        self.startup_log = startup_log
        self.startup_timeout = startup_timeout

    def wait_for(self, path, timeout=None):
        path = Path(path)
        timeout = self.startup_timeout if timeout is None else timeout
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists():
                return path
            if self.process.poll() is not None:
                raise RuntimeError(f"REAPER exited with status {self.process.returncode} before {path.name}")
            time.sleep(0.02)
        raise RuntimeError(f"REAPER did not create {path.name} within {timeout} seconds")


@contextmanager
def launch_resource_host(reaper, resource, *, project=None, env_extra=None,
                         startup_timeout=60, grace_seconds=2.0):
    """Launch a disposable host with an explicit resource directory.

    REAPER defines the resource path as the directory containing ``-cfgfile``. Keeping
    ``Scripts/__startup.lua``, ``UserPlugins`` and scan caches beside that private INI gives
    one launcher-owned tree without consulting the user's primary profile.
    """
    resource = Path(resource)
    resource.mkdir(mode=0o700, exist_ok=True)
    profile = resource / "reaper.ini"
    if not profile.is_file():
        profile = prepare_profile(resource)
    project = Path(project) if project else resource / f"{resource.name}.rpp"
    if not project.is_file():
        project.write_text('<REAPER_PROJECT 0.1 "7.0" 0\n>\n', encoding="utf-8")
    startup_log = resource / "startup.log"
    log = resource / "reaper.log"
    args = [reaper, "-newinst", "-nosplash", "-ignoreerrors", "-splashlog", startup_log,
            "-cfgfile", profile, project]
    env = {**os.environ, **(env_extra or {})}
    with log.open("wb") as output, run_process(args, cwd=resource, env=env, stdout=output,
                                               stderr=subprocess.STDOUT, label="reaper-resource",
                                               grace_seconds=grace_seconds) as process:
        yield ResourceHost(process, resource, Path(profile), project, log, startup_log,
                           startup_timeout)


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def write_json_atomic(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    return path


def file_reference(root, path, description="", relative=None):
    """Return a bundle-relative evidence file reference with size and SHA-256."""
    root = Path(root).resolve()
    path = Path(path).resolve()
    path.relative_to(root)
    relative = relative or path.relative_to(root).as_posix()
    return {"path": relative, "bytes": path.stat().st_size, "sha256": sha256_file(path),
            "description": description or relative}


def write_evidence(root, relative, data, description=""):
    relative_text = Path(relative).as_posix()
    path = Path(root) / relative_text
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    elif isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        write_json_atomic(path, data)
    return {"path": relative_text, "sha256": sha256_file(path),
            "description": str(description or relative_text)}


def _capture_bytes(root, relative, data):
    """Keep immutable exact bytes and return a qualification file reference."""
    path = Path(root) / relative
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            file.write(data)
        try:
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    reference = {"path": relative, "bytes": len(data), "sha256": sha256_bytes(data)}
    qualification.verify_file(Path(root), reference, "capture")
    return reference


def _capture_providers(root, inventory, profile_directory):
    providers = []
    plugins = Path(profile_directory).resolve() / "UserPlugins" if profile_directory else None
    if plugins is not None and plugins.is_symlink():
        raise qualification.QualificationError("private UserPlugins directory is a symlink")
    for row in inventory["qualification"]["providers"]:
        files = []
        for item in row["evidence"]:
            if not item.startswith("file:"):
                continue
            observed = Path(item.removeprefix("file:"))
            if plugins is None or observed.parent.resolve() != plugins or observed.is_symlink():
                raise qualification.QualificationError(
                    f"observed provider {row['id']} needs its original private UserPlugins file")
            data = qualification.read_bytes(observed)
            name = qualification.provider_capture_filename(observed.name)
            files.append(_capture_bytes(
                root, f"captured/providers/{sha256_bytes(data)}/{name}", data))
        provider = {key: row[key] for key in ("id", "version", "availability")}
        provider["fingerprint"] = (qualification.provider_file_fingerprint(files)
                                   if files else qualification.sha256_value(row))
        if files:
            provider["files"] = files
        providers.append(provider)
    return providers


def write_profile_capture(directory, inventory_path, binary, *, fixture_paths=(), profile_directory=None):
    """Retain a profile and its exact inventory, provider and executable-build inputs."""
    root = Path(directory)
    inventory_path = Path(inventory_path)
    inventory = qualification.load_inventory(inventory_path)
    metadata = inventory["inventory"]
    target = qualification.inventory_target(inventory)
    build = qualification.executable_build_record(binary, target=target, version=metadata["bridge_version"])
    commit = os.environ.get("MCP_REAPER_SOURCE_COMMIT") or os.environ.get("GITHUB_SHA") or build["source"]["base_commit"]
    identity = qualification.profile_source_identity(build, target=target, version=metadata["bridge_version"],
                                                     commit=commit)
    inventory_bytes = qualification.read_bytes(inventory_path)
    inventory_ref = _capture_bytes(root, f"captured/inventories/{sha256_bytes(inventory_bytes)}.json",
                                   inventory_bytes)
    fixtures = []
    for entry in sorted(map(Path, fixture_paths)):
        path = entry.resolve(strict=True)
        label = path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else path.name
        fixtures.append({"path": label, "bytes": path.stat().st_size, "sha256": sha256_file(path)})
    fixture_bytes = qualification.pretty_json_bytes({"schema_version": 1, "fixtures": fixtures})
    fixture_ref = _capture_bytes(root, f"captured/fixtures/{sha256_bytes(fixture_bytes)}.json", fixture_bytes)
    build_bytes = qualification.pretty_json_bytes(build)
    build_ref = _capture_bytes(root, f"captured/builds/{sha256_bytes(build_bytes)}.json", build_bytes)
    captured = datetime.fromtimestamp(metadata["captured_unix_ms"] / 1000, timezone.utc)
    profile = qualification.make_profile(
        target=target, os_version=(platform.platform() if host_target() == target else metadata["platform"]),
        reaper_build=metadata["reaper_build"], lua_version=metadata["lua_version"],
        bridge_version=metadata["bridge_version"], commit=commit,
        profile_kind=qualification.inventory_profile_kind(inventory),
        captured_utc=captured.strftime("%Y-%m-%dT%H:%M:%SZ"),
        inventory_revision=metadata["revision"], inventory=inventory_ref, fixture_bundle=fixture_ref,
        providers=_capture_providers(root, inventory, profile_directory), build=build_ref,
        source_identity=identity,
    )
    qualification.validate_profile(profile, root)
    qualification.validate_profile_inventory(profile, qualification.load_inventory(root / inventory_ref["path"]))
    variant = {key: profile[key] for key in (
        "target", "os_version", "reaper_build", "lua_version", "bridge_version", "profile_kind", "commit",
        "captured_utc", "inventory_revision", "providers", "source_identity", "build", "profile_id",
    )}
    variant.update(inventory=inventory_ref["path"], fixture_bundle=fixture_ref["path"])
    _capture_bytes(root, f"variants/{profile['profile_id']}.json", qualification.pretty_json_bytes(variant))
    return profile


def associate_qualification_profile(mcp, binary, *, target=None, fixture_paths=(),
                                    evidence_dir=None, spool=None, profile_directory=None):
    """Associate evidence with the actual selected host via read-only discovery tools."""
    directory = evidence_dir or os.environ.get("MCP_REAPER_EVIDENCE_DIR")
    if not directory:
        return None
    if spool is None:
        args = mcp.process.args
        spool = args[args.index("--bridge-dir") + 1]
    inventory_root = (Path(spool) / "inventory").resolve()
    scope = {"target": target} if target else {}
    observed = mcp.tool("get_api_qualification_profile", scope)
    offset = 0
    while True:
        page = mcp.tool("list_api_inventory_history", {**scope, "offset": offset, "limit": 50})
        for entry in page["entries"]:
            if entry["revision"] != observed["revision"]:
                continue
            path = Path(entry["artifact_path"])
            if path.resolve().parent != inventory_root or path.is_symlink():
                raise qualification.QualificationError("host inventory path is outside the private spool")
            artifact = qualification.load_inventory(path)
            if artifact["qualification"] != observed or artifact["inventory"]["revision"] != observed["revision"]:
                raise qualification.QualificationError("host inventory artifact differs from its read-only profile")
            return write_profile_capture(directory, path, binary, fixture_paths=fixture_paths,
                                         profile_directory=profile_directory)
        next_offset = page["next_offset"]
        if next_offset is None or next_offset <= offset:
            raise qualification.QualificationError("no inventory artifact matches the selected host's revision")
        offset = next_offset


def host_target():
    machine = platform.machine().lower()
    arm = machine in ("arm64", "aarch64")
    if sys.platform == "darwin":
        return "aarch64-apple-darwin" if arm else None
    if sys.platform.startswith("linux"):
        return "aarch64-unknown-linux-gnu" if arm else ("x86_64-unknown-linux-gnu" if machine in ("x86_64", "amd64") else None)
    if os.name == "nt":
        if arm or os.environ.get("PROCESSOR_ARCHITECTURE", "").upper() == "ARM64":
            return "aarch64-pc-windows-msvc"
        return "x86_64-pc-windows-msvc"
    return None


def host_facts():
    target = host_target()
    family = "macos" if sys.platform == "darwin" else "windows" if os.name == "nt" else "linux"
    return {
        "target": target,
        "os_family": family,
        "native_arch": "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x86_64",
        "os_version": platform.platform(),
        "machine": platform.machine(),
    }


def nearest_native_target(facts=None):
    """Map this host to a named slot even when it is not itself a supported target."""
    facts = facts or host_facts()
    if facts["os_family"] == "macos":
        return "aarch64-apple-darwin"
    if facts["os_family"] == "windows":
        return "aarch64-pc-windows-msvc" if facts["native_arch"] == "arm64" else "x86_64-pc-windows-msvc"
    return "aarch64-unknown-linux-gnu" if facts["native_arch"] == "arm64" else "x86_64-unknown-linux-gnu"


def default_profile_id():
    identity = os.environ.get("MCP_REAPER_PROFILE_ID")
    if identity:
        return identity
    facts = host_facts()
    digest = sha256_bytes(json.dumps(facts, sort_keys=True).encode("utf-8"))[:16]
    return f"private-{facts['target'] or facts['os_family']}-{digest}"


def default_run_id():
    override = os.environ.get("MCP_REAPER_RUN_ID")
    if override:
        return override
    if not hasattr(default_run_id, "identifier"):
        stamp = datetime.now(timezone.utc).strftime("run-%Y%m%dT%H%M%SZ")
        default_run_id.identifier = f"{stamp}-{uuid.uuid4().hex[:12]}"
    return default_run_id.identifier


class PhaseLog:
    """Bounded monotonic phase timeline for one native launch attempt."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._start = clock()
        self.events = []

    def record(self, phase, detail):
        assert phase in NATIVE_PHASES, phase
        if len(self.events) >= 64:
            return None
        previous = self.events[-1]["elapsed_ms"] if self.events else 0
        elapsed = max(previous, 0, int(round((self._clock() - self._start) * 1000)))
        event = {"phase": phase, "elapsed_ms": elapsed,
                 "detail": str(detail)[:512] or phase}
        self.events.append(event)
        return event

    @property
    def last_phase(self):
        return self.events[-1]["phase"] if self.events else "prepare"


def write_native_run(directory, *, run_id, phases, target, host_build, state, cleanup, reason,
                     profile_id=None, budgets=None, load_report=None, log=None, started_utc=None,
                     process_scope=None, build_identity=None, attempt=None, previous_run_id=None,
                     artifacts=()):
    """Write one bounded native-run.json record; missing optional stages stay explicit."""
    assert state in ("passed", "failed", "blocked", "timed_out")
    assert cleanup in ("confirmed", "failed", "no_process_created")
    if state == "passed":
        assert cleanup == "confirmed" and phases and phases[-1]["phase"] == "cleanup"
        assert load_report is not None
    directory = Path(directory)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", run_id):
        raise ValueError(f"Invalid native evidence run ID: {run_id!r}")
    relative_record = f"{run_id}/native-run.json"
    if (directory / relative_record).exists():
        raise ValueError(f"Native attempt already has a retained record: {run_id!r}")
    if budgets is None:
        budgets_path = directory / run_id / "budgets.json"
        budgets = write_evidence(directory, budgets_path.relative_to(directory),
                                  {"startup_seconds": 90, "scenario_seconds": 30, "shutdown_seconds": 2,
                                   "warmup_count": 20, "sample_count": 200, "interval_ms": 50,
                                   "max_missed": 0, "max_errors": 0,
                                   "p95_budget_ms": 250, "max_budget_ms": 1000})
    if log is None:
        log_path = directory / run_id / "native-run.log"
        log = write_evidence(directory, log_path.relative_to(directory), reason + "\n")
    def native_file(reference):
        return qualification.artifact_reference(directory, reference, "native capture")

    events = phases[:64] or [{"phase": "prepare", "elapsed_ms": 0, "detail": reason or "prepare"}]
    record = {
        "schema_version": 1,
        "run_id": run_id,
        "target": target,
        "host_build": host_build or "unknown",
        "started_utc": started_utc or utc_now(),
        "state": state,
        "last_phase": events[-1]["phase"],
        "events": events,
        "budgets": native_file(budgets),
        "process_scope": process_scope or ("windows_job_object" if os.name == "nt" else "private_process_group"),
        "cleanup": cleanup,
        "log": native_file(log),
        "reason": reason or "native run complete",
        "profile_id": profile_id,
    }
    if load_report is not None:
        record["load_report"] = native_file(load_report)
    if build_identity is not None:
        record["build_identity"] = build_identity
    if attempt is not None:
        record["attempt"] = attempt
    if previous_run_id is not None:
        record["previous_run_id"] = previous_run_id
    references = {item["path"]: native_file(item) for item in artifacts}
    for path in sorted((directory / "isolation" / run_id).rglob("*")):
        if path.is_symlink():
            raise ValueError(f"Unexpected symlink in the isolated native evidence: {path}")
        if path.is_file():
            relative = path.relative_to(directory).as_posix()
            if relative not in references:
                references[relative] = qualification.file_reference(directory, relative)
    if references:
        record["artifacts"] = [references[path] for path in sorted(references)]
    _capture_bytes(directory, relative_record, qualification.pretty_json_bytes(record))
    return record


def write_target_matrix(directory, attempted_target, status, reason):
    """Persist the five named target slots; only the current host is attemptable here."""
    slots = []
    for target in NATIVE_TARGETS:
        if target == attempted_target:
            slots.append({"target": target, "status": status, "reason": reason})
        else:
            slots.append({"target": target, "status": "blocked",
                          "reason": "No native host for this target in the current run."})
    return write_json_atomic(Path(directory) / "targets.json", {"schema_version": 1, "targets": slots})


def prerequisite(kind, name, state, detail):
    assert kind in ("host", "audio_device", "midi_device", "plugin", "extension", "window", "focus",
                    "human", "controller", "sdk", "isolation")
    assert state in ("observed", "missing", "unknown")
    return {"kind": kind, "name": name, "state": state, "detail": detail[:512]}


def validate_observation_card(card):
    """Mirror the observation schema's dependent requirements without a JSON-Schema dependency."""
    required = ("version", "case_id", "area", "profile_id", "run_id", "route", "status",
                "prerequisites", "procedure", "cleanup", "observations", "evidence")
    for key in required:
        assert key in card, f"missing observation field {key}"
    assert card["version"] == 1
    assert card["area"] in WORKFLOW_AREAS, card["area"]
    assert card["status"] in ("untested", "blocked", "failed", "passed")
    assert card["cleanup"] in ("unrun", "verified", "failed", "unconfirmed")
    assert len(card["prerequisites"]) >= 1
    if card["status"] == "passed":
        assert card["cleanup"] == "verified" and card["observations"] and card["evidence"]
        assert "observed_unix_ms" in card
        assert all(row["state"] == "observed" for row in card["prerequisites"])
    elif card["status"] == "failed":
        assert card.get("reason") and card["observations"] and card["evidence"]
        assert "observed_unix_ms" in card
    elif card["status"] == "blocked":
        assert card.get("reason") and "observed_unix_ms" in card
        assert any(row["state"] in ("missing", "unknown") for row in card["prerequisites"])
    else:
        assert card.get("reason") and card["cleanup"] == "unrun"
        assert not card["observations"] and not card["evidence"]
        assert "observed_unix_ms" not in card
    return card


def write_observation_card(directory, card, *, folder="workflow"):
    validate_observation_card(card)
    qualification.validate_planned(card, qualification.PLANNED / "workflows" / "observation.schema.json")
    identifier = card.get("attempt_id", uuid.uuid4().hex)
    relative = f"{folder}/{card['case_id']}/{identifier}.json"
    _capture_bytes(directory, relative, qualification.pretty_json_bytes(card))
    return relative


def write_composition_run(evidence_dir, record, *, run_id, artifacts):
    if not evidence_dir:
        return None
    document = {"record": record, "artifacts": [
        qualification.artifact_reference(Path(evidence_dir), item, "composition capture")
        for item in artifacts
    ]}
    qualification.validate_planned(record, qualification.PLANNED / "runtime" / "composition-run.schema.json")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", run_id):
        raise ValueError(f"Invalid composition evidence run ID: {run_id!r}")
    relative = (f"composition/{run_id}/{record['scenario']}-"
                f"{record['managed']['mode']}-{uuid.uuid4().hex}.json")
    reference = _capture_bytes(evidence_dir, relative, qualification.pretty_json_bytes(document))
    qualification.load_composition_run(Path(evidence_dir) / relative, Path(evidence_dir))
    return reference


def workflow_readback(expected, observed, *, source, tolerance=None):
    """Independent expected/observed pair for a workflow evidence row.

    The pair lives inside an evidence file because the published observation schema owns
    the card itself. ``source`` identifies the oracle (native probe, external decoder,
    operator log) rather than reusing the MCP narrative.
    """
    if not isinstance(expected, dict) or not isinstance(observed, dict):
        raise ValueError("Workflow readbacks require independent expected/observed objects.")
    if not isinstance(source, str) or not source.strip():
        raise ValueError("Workflow readbacks require an independent oracle source.")
    matched = qualification.workflow_readback_matches(expected, observed, tolerance)
    result = {"expected": expected, "observed": observed, "source": source,
              "independent": True, "matches": matched}
    if tolerance is not None:
        result["tolerance"] = tolerance
    return result


def _has_independent_readback(rows, *, require_match, case_id):
    """Require a real expected/observed evidence pair, never narrative in two fields."""
    for payload in (rows or {}).values():
        if not (isinstance(payload, dict) and isinstance(payload.get("expected"), dict)
                and isinstance(payload.get("observed"), dict)
                and payload.get("independent") is True
                and isinstance(payload.get("source"), str) and payload["source"].strip()):
            continue
        if not require_match or qualification.workflow_readback_matches(
                payload["expected"], payload["observed"], payload.get("tolerance"), case_id=case_id):
            return True
    return False


_WORKFLOW_CLIENTS = WeakSet()


def _register_workflow_client(client):
    """Make the owned workflow client available to the legacy card emitters."""
    process = client.process
    if (os.environ.get("MCP_REAPER_EVIDENCE_DIR") and isinstance(process, OwnedProcess)
            and isinstance(process.args, (list, tuple)) and "--bridge-dir" in process.args):
        _WORKFLOW_CLIENTS.add(client)


def _current_workflow_profile(root):
    clients = [client for client in _WORKFLOW_CLIENTS if client.process.poll() is None]
    if not clients:
        return None
    if len(clients) != 1:
        raise ValueError("A workflow card with multiple live MCP clients needs an explicit profile.")
    client, = clients
    args = client.process.args
    spool = Path(args[args.index("--bridge-dir") + 1])
    entry = Path(sys.argv[0]).resolve()
    fixtures = (entry,) if entry.is_relative_to(ROOT / "scripts") and entry.is_file() else ()
    return associate_qualification_profile(client, args[0], evidence_dir=root, spool=spool,
                                           profile_directory=spool.parent, fixture_paths=fixtures)


def workflow_context(profile=None, *, evidence_dir=None):
    root = evidence_dir or os.environ.get("MCP_REAPER_EVIDENCE_DIR")
    if not root:
        return None
    profile = profile or _current_workflow_profile(root)
    return {"root": Path(root), "profile_id": profile["profile_id"] if profile else default_profile_id(),
            "inventory_revision": profile["inventory_revision"] if profile else None,
            "run_id": default_run_id()}


def emit_workflow_card(*, case_id, area, route, status, prerequisites, procedure,
                       observations=(), evidence_rows=None, reason=None, cleanup=None,
                       run_suffix="", profile=None, subcase=None, evidence_dir=None):
    """Write one workflow observation card when evidence is enabled.

    ``evidence_rows`` maps a short evidence name to JSON-able observations.
    A card is emitted only with an evidence directory configured.
    """
    context = workflow_context(profile, evidence_dir=evidence_dir)
    if context is None:
        return None
    run_id = context["run_id"] + (f"-{run_suffix}" if run_suffix else "")
    attempt_id = uuid.uuid4().hex
    evidence = []
    if status in ("passed", "failed") and not evidence_rows:
        raise ValueError(f"A {status} {case_id} card needs at least one evidence file.")
    if status in ("passed", "failed") and not _has_independent_readback(
            evidence_rows, require_match=False, case_id=case_id):
        raise ValueError(
            f"A {status} {case_id} card needs an explicit expected/observed readback "
            "with an independent oracle source; narrative text is not a readback.")
    if status == "passed" and not _has_independent_readback(evidence_rows, require_match=True, case_id=case_id):
        raise ValueError(
            f"A passed {case_id} card has an expected/observed mismatch without a reviewed "
            "tolerance contract; record the case as failed or make the independent values agree.")
    if status == "blocked" and not any(row["state"] in ("missing", "unknown")
                                       for row in prerequisites):
        raise ValueError(f"A blocked {case_id} card needs a missing/unknown prerequisite.")
    for name, payload in (evidence_rows or {}).items():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
            raise ValueError(f"Invalid workflow evidence name: {name!r}")
        relative = f"workflow/evidence/{attempt_id}/{name}.json"
        evidence.append(write_evidence(context["root"], relative, payload, f"{case_id} {name}"))
    cleanup = cleanup or ("verified" if status == "passed" else "failed" if status == "failed" else "unrun")
    card = {
        "version": 1, "case_id": case_id, "area": area, "profile_id": context["profile_id"],
        "run_id": run_id, "attempt_id": attempt_id, "route": route, "status": status, "prerequisites": prerequisites,
        "procedure": procedure[:2048], "cleanup": cleanup,
        "observations": [str(value)[:1024] for value in observations], "evidence": evidence,
    }
    if context["inventory_revision"] is not None:
        card["inventory_revision"] = context["inventory_revision"]
    if subcase is not None:
        card["subcase"] = subcase
    if status == "untested":
        card["reason"] = reason or "Not exercised in this run."
    elif status in ("blocked", "failed"):
        card["reason"] = reason or status
    if status != "untested":
        card["observed_unix_ms"] = int(time.time() * 1000)
    validate_observation_card(card)
    write_observation_card(context["root"], card)
    return card


_TOOL_OUTPUT_SCHEMAS = None


def _load_tool_output_schemas():
    global _TOOL_OUTPUT_SCHEMAS
    if _TOOL_OUTPUT_SCHEMAS is not None:
        return _TOOL_OUTPUT_SCHEMAS
    schemas = {}
    for path in sorted(ROOT.glob("schemas/*-tools.json")):
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(document, list):
            continue
        for tool in document:
            if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
                continue
            output = tool.get("outputSchema")
            if isinstance(output, dict):
                schemas[tool["name"]] = output
    _TOOL_OUTPUT_SCHEMAS = schemas
    return schemas


def _load_published_tool_names():
    names = set()
    for path in sorted(ROOT.glob("schemas/*-tools.json")):
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(document, list):
            continue
        for tool in document:
            if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                names.add(tool["name"])
    return names


def _resolve_schema_ref(ref, root):
    if not isinstance(ref, str) or not ref.startswith("#/$defs/"):
        raise ValueError(f"Unsupported tool output schema reference: {ref!r}")
    name = ref[len("#/$defs/"):].replace("~1", "/").replace("~0", "~")
    definitions = root.get("$defs")
    if not isinstance(definitions, dict) or name not in definitions:
        raise ValueError(f"Unresolved tool output schema reference: {ref!r}")
    return definitions[name]


_SUPPORTED_SCHEMA_KEYWORDS = {
    "$id", "$schema", "$ref", "$defs", "title", "description", "default", "examples",
    "deprecated", "readOnly", "writeOnly", "format",
    "type", "properties", "required", "additionalProperties", "items",
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "minLength", "maxLength", "pattern", "minItems", "maxItems", "uniqueItems",
    "minProperties", "maxProperties", "const", "enum",
    "oneOf", "anyOf", "allOf", "not", "if", "then", "else",
}


def _check_schema_keywords(schema, path="$"):
    if isinstance(schema, bool):
        return
    if not isinstance(schema, dict):
        raise AssertionError(f"{path}: schema must be an object or boolean")
    for key in schema:
        if key.startswith("x-") or key in _SUPPORTED_SCHEMA_KEYWORDS:
            continue
        raise AssertionError(f"{path}: unsupported schema assertion {key!r}")
    for key in ("properties", "$defs"):
        children = schema.get(key)
        if isinstance(children, dict):
            for name, child in children.items():
                _check_schema_keywords(child, f"{path}.{key}.{name}")
    for key in ("items", "additionalProperties", "not", "if", "then", "else"):
        child = schema.get(key)
        if isinstance(child, (dict, bool)):
            _check_schema_keywords(child, f"{path}.{key}")
    for key in ("oneOf", "anyOf", "allOf"):
        children = schema.get(key)
        if isinstance(children, list):
            for index, child in enumerate(children):
                _check_schema_keywords(child, f"{path}.{key}[{index}]")


def _json_equal(left, right):
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _json_equal(left[key], right[key]) for key in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right))
    return left == right


def _schema_type(value, expected):
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return (isinstance(value, int) and not isinstance(value, bool)) or (
            isinstance(value, float) and value.is_integer())
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    return True


def _validate_tool_schema(value, schema, root, path="$"):
    if schema is True:
        return
    if schema is False:
        raise AssertionError(f"{path}: schema is false")
    if not isinstance(schema, dict):
        raise AssertionError(f"{path}: schema must be an object or boolean")
    _check_schema_keywords(schema, path)
    if "$ref" in schema:
        _validate_tool_schema(value, _resolve_schema_ref(schema["$ref"], root), root, path)
    if "oneOf" in schema:
        matches = 0
        for branch in schema["oneOf"]:
            try:
                _validate_tool_schema(value, branch, root, path)
                matches += 1
            except AssertionError:
                pass
        if matches != 1:
            raise AssertionError(f"{path}: oneOf matched {matches} branches")
    if "anyOf" in schema:
        matched = False
        for branch in schema["anyOf"]:
            try:
                _validate_tool_schema(value, branch, root, path)
                matched = True
                break
            except AssertionError:
                pass
        if not matched:
            raise AssertionError(f"{path}: no anyOf branch matched")
    if "allOf" in schema:
        for branch in schema["allOf"]:
            _validate_tool_schema(value, branch, root, path)
    if "not" in schema:
        try:
            _validate_tool_schema(value, schema["not"], root, path)
        except AssertionError:
            pass
        else:
            raise AssertionError(f"{path}: matched a forbidden 'not' schema")
    if "if" in schema:
        try:
            _validate_tool_schema(value, schema["if"], root, path)
            condition = True
        except AssertionError:
            condition = False
        branch = schema.get("then") if condition else schema.get("else")
        if branch is not None:
            _validate_tool_schema(value, branch, root, path)
    if "const" in schema and not _json_equal(value, schema["const"]):
        raise AssertionError(f"{path}: expected const {schema['const']!r}, got {value!r}")
    if "enum" in schema and not any(_json_equal(value, option) for option in schema["enum"]):
        raise AssertionError(f"{path}: value {value!r} is not in enum")
    expected = schema.get("type")
    if expected is not None:
        kinds = expected if isinstance(expected, list) else [expected]
        if not any(_schema_type(value, kind) for kind in kinds):
            raise AssertionError(f"{path}: expected type {kinds}, got {type(value).__name__}")
    if isinstance(value, dict):
        required = schema.get("required", [])
        if isinstance(required, list):
            for key in required:
                if key not in value:
                    raise AssertionError(f"{path}: missing required property {key!r}")
        if "minProperties" in schema and len(value) < schema["minProperties"]:
            raise AssertionError(f"{path}: fewer than minProperties")
        if "maxProperties" in schema and len(value) > schema["maxProperties"]:
            raise AssertionError(f"{path}: more than maxProperties")
        properties = schema.get("properties", {})
        if isinstance(properties, dict):
            for key, child in properties.items():
                if key in value:
                    _validate_tool_schema(value[key], child, root, f"{path}.{key}")
        additional = schema.get("additionalProperties", True)
        if additional is False and isinstance(properties, dict):
            extras = sorted(set(value) - set(properties))
            if extras:
                raise AssertionError(f"{path}: unexpected properties {extras}")
        elif isinstance(additional, (dict, bool)):
            for key in set(value) - set(properties or {}):
                _validate_tool_schema(value[key], additional, root, f"{path}.{key}")
    elif isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            raise AssertionError(f"{path}: fewer than minItems")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise AssertionError(f"{path}: more than maxItems")
        if schema.get("uniqueItems") is True:
            for index, item in enumerate(value):
                for other in value[index + 1:]:
                    if _json_equal(item, other):
                        raise AssertionError(f"{path}: duplicate items are not unique")
        child = schema.get("items")
        if isinstance(child, (dict, bool)):
            for index, item in enumerate(value):
                _validate_tool_schema(item, child, root, f"{path}[{index}]")
    elif isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise AssertionError(f"{path}: shorter than minLength")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise AssertionError(f"{path}: longer than maxLength")
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            raise AssertionError(f"{path}: does not match pattern")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise AssertionError(f"{path}: below minimum")
        if "maximum" in schema and value > schema["maximum"]:
            raise AssertionError(f"{path}: above maximum")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            raise AssertionError(f"{path}: not above exclusiveMinimum")
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            raise AssertionError(f"{path}: not below exclusiveMaximum")
        if "multipleOf" in schema and schema["multipleOf"] and value % schema["multipleOf"] != 0:
            raise AssertionError(f"{path}: not a multipleOf value")


def validate_tool_payload(name, result):
    """Validate a successful tool result against the checked-in output contract."""
    schema = _load_tool_output_schemas().get(name)
    if schema is None:
        raise AssertionError(
            f"Successful tool {name} has no checked-in output schema; refusing coverage credit"
        )
    if not isinstance(result, dict) or "structuredContent" not in result:
        raise AssertionError(f"Successful tool {name} returned no structuredContent")
    _validate_tool_schema(result["structuredContent"], schema, schema, name)


class McpProtocolError(RuntimeError):
    """A successful transport response failed its declared tool output contract."""


class McpTransportError(RuntimeError):
    """A bounded send+read transport failure. The client is poisoned, never replayed."""

    def __init__(self, message, *, method=None, timed_out=False, elapsed=None, poisoned=True):
        super().__init__(message)
        self.method = method
        self.timed_out = timed_out
        self.elapsed = elapsed
        self.poisoned = poisoned


class Mcp:
    def __init__(self, process):
        self.process = process
        _register_workflow_client(self)
        self.next_id = 1
        self.lines = Queue()
        self.poisoned = False
        self.poison_reason = None
        self._write_queue = Queue(maxsize=2)
        self._writer = Thread(target=self.write_replies, daemon=True)
        self._writer.start()
        Thread(target=self.read_replies, daemon=True).start()

    def read_replies(self):
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def write_replies(self):
        while True:
            try:
                item = self._write_queue.get(timeout=0.1)
            except Empty:
                poll = getattr(self.process, "poll", None)
                if poll is not None and poll() is not None:
                    return
                continue
            if item is None:
                return
            data, done, errors = item
            try:
                self.process.stdin.write(data)
                self.process.stdin.flush()
            except Exception as error:  # Broken pipe/closed transport; surfaced by call().
                errors.append(error)
            finally:
                done.set()

    def poison(self, reason, terminate=True, terminate_grace=0.5):
        """Mark this transport unusable and release a blocked writer.

        Only the MCP child owned by this test is terminated; no name/PID lookup is used.
        """
        if self.poisoned:
            return
        self.poisoned = True
        self.poison_reason = reason
        if not terminate:
            return
        try:
            terminate_method = getattr(self.process, "terminate", None)
            if terminate_method is not None:
                try:
                    terminate_method(grace_seconds=terminate_grace)
                except TypeError:
                    terminate_method()
        except Exception:
            pass
        # Closing a TextIOWrapper can itself wait on the blocked writer lock.
        # Release the child first and close asynchronously; never block the
        # watchdog or the caller on pipe teardown.
        def close_input():
            try:
                self.process.stdin.close()
            except Exception:
                pass

        Thread(target=close_input, daemon=True).start()

    def send(self, message, deadline=None):
        if self.poisoned:
            raise McpTransportError(
                f"MCP transport is poisoned: {self.poison_reason}", poisoned=True)
        if deadline is None:
            deadline = time.monotonic() + WAIT_SECONDS
        data = json.dumps({"jsonrpc": "2.0", **message}) + "\n"
        done = Event()
        errors = []
        job = (data, done, errors)
        remaining = max(0.0, deadline - time.monotonic())
        try:
            self._write_queue.put(job, timeout=remaining)
        except Full:
            elapsed = WAIT_SECONDS - max(0.0, deadline - time.monotonic())
            self.poison("write queue did not accept the request before the deadline")
            raise McpTransportError(
                f"MCP transport send queue timed out after {elapsed:.3f}s",
                method=message.get("method"), timed_out=True, elapsed=elapsed) from None
        remaining = max(0.0, deadline - time.monotonic())
        if not done.wait(timeout=remaining):
            elapsed = WAIT_SECONDS - max(0.0, deadline - time.monotonic())
            self.poison("stdin write did not complete before the deadline")
            raise McpTransportError(
                f"MCP transport write timed out after {elapsed:.3f}s",
                method=message.get("method"), timed_out=True, elapsed=elapsed) from None
        if errors:
            self.poison(f"stdin write failed: {errors[0]}")
            raise McpTransportError(
                f"MCP transport write failed: {errors[0]}",
                method=message.get("method"), timed_out=False, poisoned=True) from errors[0]

    def call(self, method, params=None, timeout=None):
        if self.poisoned:
            raise McpTransportError(
                f"MCP transport is poisoned: {self.poison_reason}", method=method, poisoned=True)
        started = time.monotonic()
        budget = WAIT_SECONDS if timeout is None else timeout
        deadline = started + budget
        request_id = self.next_id
        self.next_id += 1
        try:
            self.send({"id": request_id, "method": method, "params": params or {}},
                      deadline=deadline)
        except McpTransportError:
            raise
        remaining = max(0.0, deadline - time.monotonic())
        try:
            line = self.lines.get(timeout=remaining)
        except Empty:
            elapsed = time.monotonic() - started
            self.poison("response read did not complete before the send+read deadline")
            raise McpTransportError(
                f"Timed out waiting for MCP method {method} after {elapsed:.3f}s "
                "(send+read deadline; transport poisoned)",
                method=method, timed_out=True, elapsed=elapsed, poisoned=True) from None
        if line is None:
            elapsed = time.monotonic() - started
            self.poison("MCP process exited while handling the request", terminate=False)
            raise McpTransportError(
                f"MCP exited while handling {method} after {elapsed:.3f}s",
                method=method, timed_out=False, elapsed=elapsed, poisoned=True)
        reply = json.loads(line)
        if reply.get("jsonrpc") != "2.0" or reply.get("id") != request_id:
            elapsed = time.monotonic() - started
            self.poison("out-of-order or unknown MCP response id")
            raise McpTransportError(
                f"Unexpected MCP response id while handling {method}: {reply.get('id')!r}",
                method=method, timed_out=False, elapsed=elapsed, poisoned=True)
        if "result" not in reply:
            elapsed = time.monotonic() - started
            self.poison("MCP response omitted result")
            raise McpTransportError(
                f"MCP response for {method} omitted result", method=method, elapsed=elapsed)
        return reply["result"]

    def tool_result(self, name, arguments, validator=None):
        """Call a tool, validate its actual output contract, then log success."""
        result = self.call("tools/call", {"name": name, "arguments": arguments})
        if not result.get("isError", False):
            try:
                if name not in _load_tool_output_schemas():
                    raise AssertionError(
                        f"No checked-in output schema for successful tool {name}"
                    )
                if validator is not None:
                    if validator(result.get("structuredContent")) is False:
                        raise AssertionError("custom tool validator rejected the payload")
                else:
                    validate_tool_payload(name, result)
            except Exception as error:
                raise McpProtocolError(
                    f"Successful tool {name} returned a payload that failed its contract: {error}"
                ) from error
            coverage = os.environ.get("MCP_REAPER_COVERAGE_FILE")
            if coverage:
                with open(coverage, "a", encoding="utf-8") as evidence:
                    evidence.write(json.dumps({"tool": name}) + "\n")
        return result

    def tool(self, name, arguments, error=False, validator=None):
        result = self.tool_result(name, arguments, validator=validator)
        assert result.get("isError", False) == error, result
        if not error:
            return result["structuredContent"]


def wait_for_file(path, reaper, *, timeout=STARTUP_WAIT_SECONDS):
    deadline = time.monotonic() + timeout
    retry_until = None
    while time.monotonic() < deadline:
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            pass
        except PermissionError:
            # A Windows rename can be visible just before the producer
            # releases its handle. CRT opens may report only EACCES.
            if retry_until is None:
                retry_until = time.monotonic() + 0.5
            if os.name != "nt" or time.monotonic() >= retry_until:
                raise
        if reaper.poll() is not None:
            raise RuntimeError(f"REAPER exited with status {reaper.returncode}")
        time.sleep(0.02)
    raise RuntimeError(f"REAPER did not write {path.name} within {timeout} seconds")


def snapshot(scratch, reaper):
    path = scratch / "snapshot"
    (scratch / "snapshot.request").touch()
    rows = wait_for_file(path, reaper).splitlines()
    path.unlink()
    return rows


def exercise(mcp, reaper, scratch, track_guid):
    initialized = mcp.call("initialize", {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "reaper-integration-test", "version": "1"},
    })
    assert initialized["serverInfo"]["name"] == "mcp-reaper", initialized
    mcp.send({"method": "notifications/initialized"})

    listed = mcp.call("tools/list")
    listed_names = [tool.get("name") for tool in listed.get("tools", [])]
    assert all(isinstance(name, str) for name in listed_names), listed
    assert len(listed_names) == len(set(listed_names)), "duplicate tools/list names"
    expected_names = _load_published_tool_names()
    assert set(listed_names) == expected_names, (
        "compiled tools/list does not match checked-in descriptors: "
        f"server-only={sorted(set(listed_names) - expected_names)} "
        f"file-only={sorted(expected_names - set(listed_names))}"
    )
    for name in ("get_project_name", "inspect_tracks", "create_midi_item", "create_midi_notes"):
        assert name in listed_names, f"tools/list omitted legacy tool {name}"

    assert mcp.tool("get_project_name", {}) == {"name": PROJECT_NAME}
    tracks = mcp.tool("inspect_tracks", {})["tracks"]
    assert tracks == [{"track_guid": track_guid, "name": TRACK_NAME, "index": 1}], tracks
    assert snapshot(scratch, reaper) == ["0"]

    item = mcp.tool("create_midi_item", {
        "track_guid": track_guid,
        "start_seconds": 2.25,
        "length_seconds": 2.0,
    })
    item_guid = item["item_guid"]
    assert item == {
        "item_guid": item_guid, "track_guid": track_guid, "start_seconds": 2.25, "length_seconds": 2.0,
    }, item
    empty_item = snapshot(scratch, reaper)
    assert len(empty_item) == 2 and empty_item[0] == "1", empty_item
    assert empty_item[1].split("\t")[-1] == "0", empty_item
    notes = [
        {"pitch": 60, "velocity": 93, "channel": 1, "start_beat": 0.25, "duration_beats": 0.5},
        {"pitch": 127, "velocity": 127, "channel": 16, "start_beat": 1.5, "duration_beats": 0.75},
    ]
    result = mcp.tool("create_midi_notes", {"item_guid": item_guid, "notes": notes})
    assert result == {"item_guid": item_guid, "inserted_count": len(notes)}, result

    rows = snapshot(scratch, reaper)
    assert len(rows) == 4 and rows[0] == "1", rows
    actual_guid, position, length, item_qn, note_count = rows[1].split("\t")
    assert actual_guid == item_guid and int(note_count) == len(notes), rows
    assert math.isclose(float(position), 2.25) and math.isclose(float(length), 2.0), rows
    assert math.isclose(float(item_qn), 4.5), rows
    for row, note in zip(rows[2:], notes, strict=True):
        pitch, velocity, channel, start_qn, end_qn = row.split("\t")
        assert [int(pitch), int(velocity), int(channel)] == [
            note["pitch"], note["velocity"], note["channel"],
        ], row
        start = float(item_qn) + note["start_beat"]
        assert math.isclose(float(start_qn), start, abs_tol=0.001), row
        assert math.isclose(float(end_qn), start + note["duration_beats"], abs_tol=0.001), row

    valid_note = {**notes[0], "pitch": 61}
    for invalid_note in ({**notes[1], "channel": 17}, {**notes[1], "start_beat": 4.0}):
        mcp.tool("create_midi_notes", {"item_guid": item_guid, "notes": [valid_note, invalid_note]}, error=True)
    mcp.tool("create_midi_notes", {
        "item_guid": "{00000000-0000-0000-0000-000000000001}", "notes": notes,
    }, error=True)
    assert snapshot(scratch, reaper) == rows, "The invalid batch changed the project's MIDI"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    executable = "mcp-reaper.exe" if os.name == "nt" else "mcp-reaper"
    target_dir = ROOT / os.environ.get("CARGO_TARGET_DIR", "target")
    parser.add_argument("--binary", type=Path, default=target_dir / "release" / executable)
    parser.add_argument("--reaper", default=os.environ.get("REAPER_EXE", "reaper"))
    args = parser.parse_args()
    if not args.binary.is_file():
        parser.exit(2, f"Build the MCP executable with `just build` first: {args.binary}\n")
    reaper_executable = shutil.which(args.reaper)
    if reaper_executable is None:
        parser.exit(2, "REAPER is required. Put it on PATH or pass --reaper PATH.\n")

    with tempfile.TemporaryDirectory(prefix="mcp-reaper-test-") as temporary:
        scratch = Path(temporary)
        bridge = scratch / "bridge"
        bridge.mkdir(mode=0o700)
        ini = prepare_profile(scratch, skip_resource_install=True)
        project = scratch / PROJECT_NAME
        project.write_text('<REAPER_PROJECT 0.1 "7.0" 0\n>\n', encoding="utf-8")
        env = {**os.environ, "MCP_REAPER_BRIDGE_DIR": str(bridge), "MCP_REAPER_PROBE_DIR": str(scratch)}
        startup_log = scratch / "startup.log"
        command = [Path(reaper_executable).absolute(), "-newinst", "-nosplash", "-ignoreerrors",
                   "-splashlog", startup_log, "-cfgfile", ini, project,
                   ROOT / "bridge/mcp_reaper_bridge.lua", ROOT / "tests/fixtures/reaper_probe.lua"]
        reaper_log = scratch / "reaper.log"
        mcp_log = scratch / "mcp.log"
        windows = []
        try:
            with reaper_log.open("wb") as daw_output, mcp_log.open("wb") as mcp_errors:
                with run_process(command, cwd=scratch, env=env, stdout=daw_output,
                                 stderr=subprocess.STDOUT) as reaper:
                    try:
                        track_guid = wait_for_file(scratch / "ready", reaper,
                                                   timeout=STARTUP_WAIT_SECONDS)
                    except Exception:
                        if reaper.scope == "windows_job_object" and reaper.poll() is None:
                            observed = _windows_windows(reaper.pid)
                            if reaper.poll() is None:
                                windows = observed
                        raise
                    with run_process([args.binary.resolve(), "--bridge-dir", bridge], cwd=scratch,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=mcp_errors, encoding="utf-8") as mcp_process:
                        exercise(Mcp(mcp_process), reaper, scratch, track_guid)
        except Exception:
            _retain_launch_failure((startup_log, reaper_log, mcp_log), windows)
            raise

    print("REAPER integration passed. Track inspection, MIDI item creation, note timing, and rejected batches verified.")


if __name__ == "__main__":
    main()
