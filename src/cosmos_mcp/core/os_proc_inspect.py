"""Cross-platform host process table, command-line/CWD inspection & Windows-safe log rotation (`cosmos_mcp.core.os_proc_inspect`).

Pure Python standard-library primitives (`cosmos_mcp.core` zero third-party dependency rule):
1. `iter_process_table()` / `snapshot_win32_parent_pids()` / `collect_descendant_pids_win32()`
   consolidating Win32 `CreateToolhelp32Snapshot` (`_PROCESSENTRY32W`) and POSIX `/proc` / `ps`.
2. `get_process_cmdline(pid)` using Win8+ `PROCESS_QUERY_LIMITED_INFORMATION (0x1000)` +
   `NtQueryInformationProcess(ProcessCommandLineInformation=60)` for microsecond zero-`VM_READ`
   command-line inspection (eliminating 300-800ms PowerShell `Get-CimInstance` cold-start fallbacks).
3. `get_process_cwd(pid)` isolating `PROCESS_QUERY_INFORMATION | PROCESS_VM_READ (0x0410)` 64-bit
   PEB `CurrentDirectory` inspection strictly to callers that require target CWD.
4. `get_process_exe_path(pid)` & `resolve_listening_port_pids(port)` across Win32 and POSIX.
5. `WinSafeRotatingFileHandler` swallowing Windows file-lock `OSError`s on rollover/emit and
   releasing OS stream descriptors after each write.
"""
from __future__ import annotations

import contextlib
import ctypes
from dataclasses import dataclass
from functools import lru_cache
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

TH32CS_SNAPPROCESS: int = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION: int = 0x1000
PROCESS_QUERY_INFORMATION_VM_READ: int = 0x0410
PROCESS_COMMAND_LINE_INFORMATION: int = 60


@dataclass(frozen=True)
class ProcessTableEntry:
    pid: int
    ppid: int
    exe_name: str = ""


if sys.platform == "win32":
    from ctypes import wintypes

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    class _UNICODE_STRING(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.USHORT),
            ("MaximumLength", wintypes.USHORT),
            ("Buffer", ctypes.c_void_p),
        ]

    class _PROCESS_BASIC_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("Reserved1", ctypes.c_void_p),
            ("PebBaseAddress", ctypes.c_void_p),
            ("Reserved2", ctypes.c_void_p * 2),
            ("UniqueProcessId", ctypes.c_void_p),
            ("Reserved3", ctypes.c_void_p),
        ]

    class _MIB_TCPROW_OWNER_PID(ctypes.Structure):
        _fields_ = [
            ("dwState", wintypes.DWORD),
            ("dwLocalAddr", wintypes.DWORD),
            ("dwLocalPort", wintypes.DWORD),
            ("dwRemoteAddr", wintypes.DWORD),
            ("dwRemotePort", wintypes.DWORD),
            ("dwOwningPid", wintypes.DWORD),
        ]

    @lru_cache(maxsize=1)
    def _win32_proc_apis() -> Tuple[Any, Any]:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32FirstW.restype = wintypes.BOOL
        k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32NextW.restype = wintypes.BOOL
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.IsWow64Process.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
        k32.IsWow64Process.restype = wintypes.BOOL
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k32.ReadProcessMemory.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        k32.ReadProcessMemory.restype = wintypes.BOOL
        ntdll.NtQueryInformationProcess.argtypes = [
            wintypes.HANDLE,
            wintypes.ULONG,
            ctypes.c_void_p,
            wintypes.ULONG,
            ctypes.POINTER(wintypes.ULONG),
        ]
        ntdll.NtQueryInformationProcess.restype = ctypes.c_long
        return k32, ntdll
else:
    _PROCESSENTRY32W = None  # type: ignore[assignment,misc]


def iter_process_table() -> Iterator[ProcessTableEntry]:
    """Yield `(pid, ppid, exe_name)` across running processes without spawning shells on Windows/Linux."""
    if sys.platform == "win32":
        try:
            k32, _ = _win32_proc_apis()
            snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
            invalid_handle = ctypes.c_void_p(-1).value
            if not snap or int(snap) == invalid_handle:
                return
            try:
                pe = _PROCESSENTRY32W()
                pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
                ok = bool(k32.Process32FirstW(snap, ctypes.byref(pe)))
                while ok:
                    yield ProcessTableEntry(
                        pid=int(pe.th32ProcessID),
                        ppid=int(pe.th32ParentProcessID),
                        exe_name=str(pe.szExeFile or ""),
                    )
                    ok = bool(k32.Process32NextW(snap, ctypes.byref(pe)))
            finally:
                k32.CloseHandle(snap)
        except Exception:
            return
        return

    proc_root = Path("/proc")
    if proc_root.is_dir():
        with contextlib.suppress(OSError):
            for entry in os.scandir(proc_root):
                if not entry.name.isdigit():
                    continue
                pid_val = int(entry.name)
                with contextlib.suppress(OSError, ValueError):
                    raw = (Path(entry.path) / "stat").read_text(encoding="utf-8", errors="replace")
                    lparen, rparen = raw.find("("), raw.rfind(")")
                    if lparen >= 0 and rparen > lparen:
                        rest = raw[rparen + 2 :].split()
                        if len(rest) >= 2:
                            yield ProcessTableEntry(pid=pid_val, ppid=int(rest[1]), exe_name=raw[lparen + 1 : rparen])
        return

    with contextlib.suppress(Exception):
        r_ps = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,comm="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2.0,
            creationflags=0x08000000 if sys.platform == "win32" else 0,
        )
        if r_ps.returncode == 0:
            for ln in (r_ps.stdout or "").splitlines():
                parts = ln.strip().split(None, 2)
                if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                    yield ProcessTableEntry(
                        pid=int(parts[0]),
                        ppid=int(parts[1]),
                        exe_name=Path(parts[2]).name if len(parts) > 2 else "",
                    )


def snapshot_win32_parent_pids() -> Dict[int, int]:
    """Return `{pid: parent_pid}` across Win32 processes via `CreateToolhelp32Snapshot`."""
    return {entry.pid: entry.ppid for entry in iter_process_table()} if sys.platform == "win32" else {}


def collect_descendant_pids_win32(
    root_pid: int,
    root_create_token: Optional[str] = None,
    *,
    create_token_fn: Optional[Callable[[int], Optional[str]]] = None,
) -> List[int]:
    """Snapshot Win32 process table and return verified child/grandchild PIDs of `root_pid`."""
    if sys.platform != "win32" or root_pid <= 0:
        return []
    try:
        children_map: Dict[int, List[int]] = {}
        for entry in iter_process_table():
            if entry.pid > 4 and entry.pid != entry.ppid:
                children_map.setdefault(entry.ppid, []).append(entry.pid)
        if not children_map:
            return []

        root_ticks = int(root_create_token) if (root_create_token and str(root_create_token).isdigit()) else 0
        descendants: List[int] = []
        seen: Set[int] = {int(root_pid), 0, 4, os.getpid()}
        queue: List[int] = [int(root_pid)]
        while queue:
            cur = queue.pop(0)
            for child in children_map.get(cur, ()):
                if child in seen:
                    continue
                seen.add(child)
                if root_ticks > 0 and create_token_fn is not None:
                    ctok = create_token_fn(child)
                    if ctok and ctok.isdigit() and (int(ctok) + 500_000) < root_ticks:
                        continue
                descendants.append(child)
                queue.append(child)
        return descendants
    except Exception:
        return []


def get_process_exe_path(pid: int) -> str:
    """Return full executable path (or comm name fallback on POSIX) for `pid`."""
    p_int = int(pid or 0)
    if p_int <= 0:
        return ""
    if sys.platform == "win32":
        try:
            k32, _ = _win32_proc_apis()
            hproc = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, p_int)
            if not hproc:
                return ""
            try:
                pbuf = ctypes.create_unicode_buffer(2048)
                sz = wintypes.DWORD(2048)
                return str(pbuf.value or "") if k32.QueryFullProcessImageNameW(hproc, 0, pbuf, ctypes.byref(sz)) else ""
            finally:
                k32.CloseHandle(hproc)
        except Exception:
            return ""

    exe_link = Path(f"/proc/{p_int}/exe")
    with contextlib.suppress(OSError):
        if exe_link.is_symlink():
            return os.readlink(str(exe_link))
    comm_p = Path(f"/proc/{p_int}/comm")
    if comm_p.is_file():
        with contextlib.suppress(OSError):
            return comm_p.read_text(encoding="utf-8", errors="replace").strip()
    with contextlib.suppress(Exception):
        r = subprocess.run(
            ["ps", "-p", str(p_int), "-o", "comm="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2.0,
            creationflags=0x08000000 if sys.platform == "win32" else 0,
        )
        if r.returncode == 0:
            return (r.stdout or "").strip()
    return ""


def _read_peb_cwd_and_cmdline_win32(
    pid: int,
    *,
    want_cwd: bool = True,
    want_cmdline: bool = False,
) -> Tuple[str, str]:
    """Read target 64-bit process PEB `CurrentDirectory` (0x38) and/or `CommandLine` (0x70) via `0x0410`."""
    if sys.platform != "win32" or int(pid or 0) <= 4 or ctypes.sizeof(ctypes.c_void_p) != 8:
        return "", ""
    try:
        k32, ntdll = _win32_proc_apis()
        hproc = k32.OpenProcess(PROCESS_QUERY_INFORMATION_VM_READ, False, int(pid))
        if not hproc:
            return "", ""
        try:
            wow64 = wintypes.BOOL(0)
            if k32.IsWow64Process(hproc, ctypes.byref(wow64)) and wow64.value:
                return "", ""
            pbi = _PROCESS_BASIC_INFORMATION()
            rlen = wintypes.ULONG(0)
            if ntdll.NtQueryInformationProcess(hproc, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), ctypes.byref(rlen)) != 0 or not pbi.PebBaseAddress:
                return "", ""
            params_ptr = ctypes.c_void_p(0)
            nread = ctypes.c_size_t(0)
            if not k32.ReadProcessMemory(hproc, ctypes.c_void_p(int(pbi.PebBaseAddress) + 0x20), ctypes.byref(params_ptr), ctypes.sizeof(params_ptr), ctypes.byref(nread)) or not params_ptr.value:
                return "", ""

            flags = wintypes.ULONG(0)
            k32.ReadProcessMemory(hproc, ctypes.c_void_p(int(params_ptr.value) + 0x08), ctypes.byref(flags), ctypes.sizeof(flags), ctypes.byref(nread))

            def _read_ustr(offset: int) -> str:
                us = _UNICODE_STRING()
                if not k32.ReadProcessMemory(hproc, ctypes.c_void_p(int(params_ptr.value) + offset), ctypes.byref(us), ctypes.sizeof(us), ctypes.byref(nread)):
                    return ""
                if not us.Length or not us.Buffer or us.Length > 65534:
                    return ""
                buf_addr = int(us.Buffer) if (int(flags.value) & 0x01) else (int(params_ptr.value) + int(us.Buffer))
                raw_buf = ctypes.create_string_buffer(int(us.Length))
                if not k32.ReadProcessMemory(hproc, ctypes.c_void_p(buf_addr), raw_buf, int(us.Length), ctypes.byref(nread)):
                    return ""
                return raw_buf.raw.decode("utf-16-le", errors="replace").strip("\x00").strip()

            return (_read_ustr(0x38) if want_cwd else ""), (_read_ustr(0x70) if want_cmdline else "")
        finally:
            k32.CloseHandle(hproc)
    except Exception:
        return "", ""


def get_process_cmdline(pid: int) -> str:
    """Read command line of `pid` in microseconds without `PROCESS_VM_READ` or PowerShell cold-starts."""
    p_int = int(pid or 0)
    if p_int <= 0:
        return ""
    if sys.platform == "win32":
        if p_int <= 4:
            return ""
        try:
            k32, ntdll = _win32_proc_apis()
            h_proc = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, p_int)
            if h_proc:
                try:
                    ret_len = wintypes.ULONG(0)
                    ntdll.NtQueryInformationProcess(h_proc, PROCESS_COMMAND_LINE_INFORMATION, None, 0, ctypes.byref(ret_len))
                    alloc_sz = max(int(ret_len.value) + 64, 4096)
                    buf = ctypes.create_string_buffer(alloc_sz)
                    if int(ntdll.NtQueryInformationProcess(h_proc, PROCESS_COMMAND_LINE_INFORMATION, buf, alloc_sz, ctypes.byref(ret_len))) == 0:
                        ustr = _UNICODE_STRING.from_buffer_copy(buf)
                        if ustr.Buffer and ustr.Length > 0:
                            buf_base = ctypes.addressof(buf)
                            ptr_val = int(ustr.Buffer)
                            if buf_base <= ptr_val and (ptr_val + int(ustr.Length)) <= (buf_base + alloc_sz):
                                return ctypes.wstring_at(ptr_val, int(ustr.Length) // ctypes.sizeof(ctypes.c_wchar)).strip("\x00").strip()
                        return ""
                finally:
                    k32.CloseHandle(h_proc)
        except Exception:
            pass
        _, peb_cmd = _read_peb_cwd_and_cmdline_win32(p_int, want_cwd=False, want_cmdline=True)
        return peb_cmd

    cmdline_p = Path(f"/proc/{p_int}/cmdline")
    if cmdline_p.is_file():
        with contextlib.suppress(OSError):
            raw_b = cmdline_p.read_bytes()
            if raw_b:
                return raw_b.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
    with contextlib.suppress(Exception):
        r_px = subprocess.run(
            ["ps", "-p", str(p_int), "-o", "args="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2.0,
            creationflags=0x08000000 if sys.platform == "win32" else 0,
        )
        if r_px.returncode == 0:
            return (r_px.stdout or "").strip()
    return ""


def get_process_cwd(pid: int) -> str:
    """Read current working directory of `pid` (using on-demand `0x0410` PEB read on Windows)."""
    p_int = int(pid or 0)
    if p_int <= 0:
        return ""
    if sys.platform == "win32":
        peb_cwd, _ = _read_peb_cwd_and_cmdline_win32(p_int, want_cwd=True, want_cmdline=False)
        return peb_cwd

    cwd_link = Path(f"/proc/{p_int}/cwd")
    with contextlib.suppress(OSError):
        if cwd_link.is_symlink():
            return os.readlink(str(cwd_link))
    if shutil.which("lsof"):
        with contextlib.suppress(Exception):
            r_ls = subprocess.run(
                ["lsof", "-a", "-p", str(p_int), "-d", "cwd", "-Fn"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=1.5,
                creationflags=0x08000000 if sys.platform == "win32" else 0,
            )
            if r_ls.returncode == 0:
                for ln in (r_ls.stdout or "").splitlines():
                    if ln.startswith("n") and len(ln) > 1:
                        return ln[1:].strip()
    return ""


def _parse_ss_listening_pids(ss_stdout: str, port: int) -> List[int]:
    out: List[int] = []
    target_port = str(int(port))
    for raw_ln in (ss_stdout or "").splitlines():
        ln = raw_ln.strip()
        if not ln or ln.lower().startswith("state "):
            continue
        parts = ln.split()
        if len(parts) < 5 or parts[3].rsplit(":", 1)[-1].strip() != target_port:
            continue
        proc_tail = " ".join(parts[5:]) if len(parts) > 5 else ln
        for m in re.finditer(r"pid=(\d+)", proc_tail):
            pid_val = int(m.group(1))
            if pid_val > 0 and pid_val not in out:
                out.append(pid_val)
    return out


def resolve_listening_port_pids(port: int) -> List[int]:
    """Return owning PIDs listening on TCP `port` across Win32 (`GetExtendedTcpTable`) and POSIX."""
    if int(port or 0) <= 0:
        return []
    want_port = int(port)
    pids: List[int] = []
    if sys.platform == "win32":
        try:
            iphlpapi = ctypes.WinDLL("iphlpapi", use_last_error=True)
            size = wintypes.DWORD(0)
            iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, 2, 3, 0)
            if size.value > 0:
                buf = ctypes.create_string_buffer(size.value)
                if iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, 2, 3, 0) == 0:
                    num = int(ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD))[0])
                    rows = (_MIB_TCPROW_OWNER_PID * num).from_buffer_copy(buf, ctypes.sizeof(wintypes.DWORD))
                    for row in rows:
                        lport = socket.ntohs(int(row.dwLocalPort) & 0xFFFF)
                        opid = int(row.dwOwningPid)
                        if lport == want_port and opid > 0 and opid not in pids:
                            pids.append(opid)
        except Exception:
            pass
        return pids

    cflags = 0x08000000 if sys.platform == "win32" else 0
    if shutil.which("lsof"):
        with contextlib.suppress(Exception):
            r = subprocess.run(
                ["lsof", "-ti", f"TCP:{want_port}", "-sTCP:LISTEN"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=2.0,
                creationflags=cflags,
            )
            for tok in (r.stdout or "").split():
                if tok.isdigit() and int(tok) > 0 and int(tok) not in pids:
                    pids.append(int(tok))
    if not pids and shutil.which("ss"):
        for ss_cmd in (["ss", "-H", "-lptn", f"sport = :{want_port}"], ["ss", "-H", "-lptn"]):
            with contextlib.suppress(Exception):
                r_ss = subprocess.run(ss_cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=2.0, creationflags=cflags)
                if r_ss.returncode == 0 and r_ss.stdout:
                    for pid_ss in _parse_ss_listening_pids(r_ss.stdout, want_port):
                        if pid_ss not in pids:
                            pids.append(pid_ss)
                    if pids:
                        break
    return pids


class WinSafeRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler swallowing Windows file-lock `OSError`s and closing OS file descriptors per write."""

    def doRollover(self) -> None:
        with contextlib.suppress(OSError):
            super().doRollover()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            with contextlib.suppress(OSError):
                super().emit(record)
        finally:
            if self.stream is not None:
                with contextlib.suppress(Exception):
                    self.stream.flush()
                    self.stream.close()
                self.stream = None


__all__ = [
    "PROCESS_COMMAND_LINE_INFORMATION",
    "PROCESS_QUERY_INFORMATION_VM_READ",
    "PROCESS_QUERY_LIMITED_INFORMATION",
    "ProcessTableEntry",
    "TH32CS_SNAPPROCESS",
    "WinSafeRotatingFileHandler",
    "_PROCESSENTRY32W",
    "collect_descendant_pids_win32",
    "get_process_cmdline",
    "get_process_cwd",
    "get_process_exe_path",
    "iter_process_table",
    "resolve_listening_port_pids",
    "snapshot_win32_parent_pids",
]
