"""Windows service host, UAC-aware Named Pipe control server, and Job Object supervisor."""
import argparse
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import queue
import shutil
import signal
import sys
import threading
import time
import traceback

try:
    import manager
except ImportError:  # pragma: no cover
    from . import manager

SERVICE_NAME = 'BLEWrightService'
CONTROL_PIPE_SDDL = 'D:(A;;GA;;;SY)(A;;GA;;;BA)(A;;GRGW;;;IU)(A;;GRGW;;;AU)'

# Win32 types with fixed LLP64 widths on POSIX test hosts and native wintypes on Windows.
if os.name == 'nt':
    DWORD = wintypes.DWORD
    BOOL = wintypes.BOOL
else:
    DWORD = ctypes.c_uint32
    BOOL = ctypes.c_int32

HANDLE = wintypes.HANDLE
LPVOID = wintypes.LPVOID
LPCVOID = wintypes.LPCVOID
LPCWSTR = wintypes.LPCWSTR
LPWSTR = wintypes.LPWSTR
LARGE_INTEGER = ctypes.c_int64
ULONGLONG = ctypes.c_uint64
SIZE_T = ctypes.c_size_t
ULONG_PTR = ctypes.c_size_t
WINFUNCTYPE = getattr(ctypes, 'WINFUNCTYPE', ctypes.CFUNCTYPE)

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

# Job Object constants
JobObjectExtendedLimitInformation = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

# Named Pipe and file constants
PIPE_ACCESS_DUPLEX = 0x00000003
PIPE_TYPE_BYTE = 0x00000000
PIPE_READMODE_BYTE = 0x00000000
PIPE_WAIT = 0x00000000
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
PIPE_MAX_INSTANCES = 16
PIPE_OUT_BUFFER_SIZE = 65536
PIPE_IN_BUFFER_SIZE = 16384
PIPE_DEFAULT_TIMEOUT_MS = 3000
MAX_CONTROL_LINE_BYTES = 16385

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
SDDL_REVISION_1 = 1

ERROR_FILE_NOT_FOUND = 2
ERROR_BROKEN_PIPE = 109
ERROR_CALL_NOT_IMPLEMENTED = 120
ERROR_PIPE_BUSY = 231
ERROR_NO_DATA = 232
ERROR_PIPE_NOT_CONNECTED = 233
ERROR_MORE_DATA = 234
ERROR_PIPE_CONNECTED = 535
NO_ERROR = 0

# Token & SID constants
SID_LOCAL_SYSTEM = 'S-1-5-18'
SID_BUILTIN_ADMINS = 'S-1-5-32-544'
TOKEN_DUPLICATE = 0x0002
TOKEN_QUERY = 0x0008
TokenGroups = 2
TokenElevationType = 18
TokenLinkedToken = 19
TokenElevationTypeDefault = 1
TokenElevationTypeFull = 2
TokenElevationTypeLimited = 3
SecurityIdentification = 1
SecurityImpersonation = 2
SE_GROUP_ENABLED = 0x00000004
SE_GROUP_USE_FOR_DENY_ONLY = 0x00000010

# SCM constants
SERVICE_WIN32_OWN_PROCESS = 0x00000010
SERVICE_STOPPED = 0x00000001
SERVICE_START_PENDING = 0x00000002
SERVICE_STOP_PENDING = 0x00000003
SERVICE_RUNNING = 0x00000004
SERVICE_ACCEPT_STOP = 0x00000001
SERVICE_ACCEPT_SHUTDOWN = 0x00000004
SERVICE_CONTROL_STOP = 0x00000001
SERVICE_CONTROL_INTERROGATE = 0x00000004
SERVICE_CONTROL_SHUTDOWN = 0x00000005


class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ('nLength', DWORD),
        ('lpSecurityDescriptor', LPVOID),
        ('bInheritHandle', BOOL),
    ]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ('PerProcessUserTimeLimit', LARGE_INTEGER),
        ('PerJobUserTimeLimit', LARGE_INTEGER),
        ('LimitFlags', DWORD),
        ('MinimumWorkingSetSize', SIZE_T),
        ('MaximumWorkingSetSize', SIZE_T),
        ('ActiveProcessLimit', DWORD),
        ('Affinity', ULONG_PTR),
        ('PriorityClass', DWORD),
        ('SchedulingClass', DWORD),
    ]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ('ReadOperationCount', ULONGLONG),
        ('WriteOperationCount', ULONGLONG),
        ('OtherOperationCount', ULONGLONG),
        ('ReadTransferCount', ULONGLONG),
        ('WriteTransferCount', ULONGLONG),
        ('OtherTransferCount', ULONGLONG),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ('BasicLimitInformation', JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ('IoInfo', IO_COUNTERS),
        ('ProcessMemoryLimit', SIZE_T),
        ('JobMemoryLimit', SIZE_T),
        ('PeakProcessMemoryUsed', SIZE_T),
        ('PeakJobMemoryUsed', SIZE_T),
    ]


class SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ('Sid', LPVOID),
        ('Attributes', DWORD),
    ]


class TOKEN_GROUPS(ctypes.Structure):
    _fields_ = [
        ('GroupCount', DWORD),
        ('Groups', SID_AND_ATTRIBUTES * 1),
    ]


class SERVICE_STATUS(ctypes.Structure):
    _fields_ = [
        ('dwServiceType', DWORD),
        ('dwCurrentState', DWORD),
        ('dwControlsAccepted', DWORD),
        ('dwWin32ExitCode', DWORD),
        ('dwServiceSpecificExitCode', DWORD),
        ('dwCheckPoint', DWORD),
        ('dwWaitHint', DWORD),
    ]


SERVICE_MAIN_FUNCTIONW = WINFUNCTYPE(None, DWORD, ctypes.POINTER(LPWSTR))
HANDLER_EX = WINFUNCTYPE(DWORD, DWORD, DWORD, LPVOID, LPVOID)


class SERVICE_TABLE_ENTRYW(ctypes.Structure):
    _fields_ = [
        ('lpServiceName', LPCWSTR),
        ('lpServiceProc', SERVICE_MAIN_FUNCTIONW),
    ]


_WIN32_LIBS = None
_WIN32_LOCK = threading.Lock()
_ACTIVE_CALLBACK_REFS = []


def _configure_win32(kernel32, advapi32):
    """Explicitly declare full 64-bit argtypes and restypes for every Win32 API used."""
    kernel32.GetLastError.argtypes = []
    kernel32.GetLastError.restype = DWORD

    kernel32.CloseHandle.argtypes = [HANDLE]
    kernel32.CloseHandle.restype = BOOL

    kernel32.LocalFree.argtypes = [LPVOID]
    kernel32.LocalFree.restype = LPVOID

    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = HANDLE

    kernel32.GetCurrentThread.argtypes = []
    kernel32.GetCurrentThread.restype = HANDLE

    kernel32.CreateJobObjectW.argtypes = [LPVOID, LPCWSTR]
    kernel32.CreateJobObjectW.restype = HANDLE

    kernel32.SetInformationJobObject.argtypes = [HANDLE, ctypes.c_int, LPVOID, DWORD]
    kernel32.SetInformationJobObject.restype = BOOL

    kernel32.AssignProcessToJobObject.argtypes = [HANDLE, HANDLE]
    kernel32.AssignProcessToJobObject.restype = BOOL

    kernel32.CreateNamedPipeW.argtypes = [
        LPCWSTR,
        DWORD,
        DWORD,
        DWORD,
        DWORD,
        DWORD,
        DWORD,
        ctypes.POINTER(SECURITY_ATTRIBUTES),
    ]
    kernel32.CreateNamedPipeW.restype = HANDLE

    kernel32.ConnectNamedPipe.argtypes = [HANDLE, LPVOID]
    kernel32.ConnectNamedPipe.restype = BOOL

    kernel32.DisconnectNamedPipe.argtypes = [HANDLE]
    kernel32.DisconnectNamedPipe.restype = BOOL

    kernel32.FlushFileBuffers.argtypes = [HANDLE]
    kernel32.FlushFileBuffers.restype = BOOL

    kernel32.ReadFile.argtypes = [HANDLE, LPVOID, DWORD, ctypes.POINTER(DWORD), LPVOID]
    kernel32.ReadFile.restype = BOOL

    kernel32.WriteFile.argtypes = [HANDLE, LPCVOID, DWORD, ctypes.POINTER(DWORD), LPVOID]
    kernel32.WriteFile.restype = BOOL

    kernel32.CreateFileW.argtypes = [LPCWSTR, DWORD, DWORD, LPVOID, DWORD, DWORD, HANDLE]
    kernel32.CreateFileW.restype = HANDLE

    kernel32.WaitNamedPipeW.argtypes = [LPCWSTR, DWORD]
    kernel32.WaitNamedPipeW.restype = BOOL

    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        LPCWSTR,
        DWORD,
        ctypes.POINTER(LPVOID),
        ctypes.POINTER(DWORD),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = BOOL

    advapi32.ImpersonateNamedPipeClient.argtypes = [HANDLE]
    advapi32.ImpersonateNamedPipeClient.restype = BOOL

    advapi32.RevertToSelf.argtypes = []
    advapi32.RevertToSelf.restype = BOOL

    advapi32.OpenThreadToken.argtypes = [HANDLE, DWORD, BOOL, ctypes.POINTER(HANDLE)]
    advapi32.OpenThreadToken.restype = BOOL

    advapi32.ConvertStringSidToSidW.argtypes = [LPCWSTR, ctypes.POINTER(LPVOID)]
    advapi32.ConvertStringSidToSidW.restype = BOOL

    advapi32.CheckTokenMembership.argtypes = [HANDLE, LPVOID, ctypes.POINTER(BOOL)]
    advapi32.CheckTokenMembership.restype = BOOL

    advapi32.GetTokenInformation.argtypes = [
        HANDLE,
        ctypes.c_int,
        LPVOID,
        DWORD,
        ctypes.POINTER(DWORD),
    ]
    advapi32.GetTokenInformation.restype = BOOL

    advapi32.DuplicateToken.argtypes = [HANDLE, ctypes.c_int, ctypes.POINTER(HANDLE)]
    advapi32.DuplicateToken.restype = BOOL

    advapi32.EqualSid.argtypes = [LPVOID, LPVOID]
    advapi32.EqualSid.restype = BOOL

    advapi32.RegisterServiceCtrlHandlerExW.argtypes = [LPCWSTR, HANDLER_EX, LPVOID]
    advapi32.RegisterServiceCtrlHandlerExW.restype = HANDLE

    advapi32.SetServiceStatus.argtypes = [HANDLE, ctypes.POINTER(SERVICE_STATUS)]
    advapi32.SetServiceStatus.restype = BOOL

    advapi32.StartServiceCtrlDispatcherW.argtypes = [ctypes.POINTER(SERVICE_TABLE_ENTRYW)]
    advapi32.StartServiceCtrlDispatcherW.restype = BOOL


def _get_win32():
    global _WIN32_LIBS
    with _WIN32_LOCK:
        if _WIN32_LIBS is not None:
            return _WIN32_LIBS
        if not hasattr(ctypes, 'WinDLL'):
            raise RuntimeError('Win32 API is only available on Windows')
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
        _configure_win32(kernel32, advapi32)
        _WIN32_LIBS = (kernel32, advapi32)
        return _WIN32_LIBS


def _clear_last_error():
    setter = getattr(ctypes, 'set_last_error', None)
    if setter is not None:
        setter(0)


def _last_error(kernel32=None):
    getter = getattr(ctypes, 'get_last_error', None)
    if getter is not None:
        err = getter()
        if err:
            return err
    if kernel32 is not None and hasattr(kernel32, 'GetLastError'):
        return int(kernel32.GetLastError())
    return 0


def _win_error(code, message=None):
    win_err = getattr(ctypes, 'WinError', None)
    if win_err is not None:
        return win_err(code)
    return OSError(None, message or f'Win32 error {code}', None, code)


def close_handle(handle):
    """Safely close a Win32 handle if valid."""
    if not handle or handle == INVALID_HANDLE_VALUE:
        return
    kernel32, _ = _get_win32()
    kernel32.CloseHandle(handle)


def bind_kill_on_close_job():
    """Bind the current process to an anonymous Job Object with KILL_ON_JOB_CLOSE."""
    kernel32, _ = _get_win32()
    _clear_last_error()
    h_job = kernel32.CreateJobObjectW(None, None)
    if not h_job or h_job == INVALID_HANDLE_VALUE:
        raise _win_error(_last_error(kernel32), 'CreateJobObjectW failed')
    try:
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        _clear_last_error()
        if not kernel32.SetInformationJobObject(
            h_job,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            raise _win_error(_last_error(kernel32), 'SetInformationJobObject failed')

        h_process = kernel32.GetCurrentProcess()
        _clear_last_error()
        if not kernel32.AssignProcessToJobObject(h_job, h_process):
            raise _win_error(_last_error(kernel32), 'AssignProcessToJobObject failed')
        return h_job
    except Exception:
        kernel32.CloseHandle(h_job)
        raise


def _check_sid_membership(advapi32, h_token, sid_ptr):
    member = BOOL(0)
    if advapi32.CheckTokenMembership(h_token, sid_ptr, ctypes.byref(member)) and member.value:
        return True
    return False


def _token_elevation_type(advapi32, h_token):
    elevation_type = DWORD(0)
    ret_len = DWORD(0)
    if not advapi32.GetTokenInformation(
        h_token,
        TokenElevationType,
        ctypes.byref(elevation_type),
        ctypes.sizeof(elevation_type),
        ctypes.byref(ret_len),
    ):
        return None
    return elevation_type.value


def _token_has_enabled_sid_in_groups(advapi32, h_token, target_sid):
    needed = DWORD(0)
    advapi32.GetTokenInformation(h_token, TokenGroups, None, 0, ctypes.byref(needed))
    if needed.value < TOKEN_GROUPS.Groups.offset:
        return False
    buf = ctypes.create_string_buffer(needed.value)
    ret_len = DWORD(0)
    if not advapi32.GetTokenInformation(
        h_token,
        TokenGroups,
        buf,
        needed.value,
        ctypes.byref(ret_len),
    ):
        return False
    effective_len = ret_len.value if ret_len.value > 0 else len(buf)
    if effective_len < ctypes.sizeof(DWORD):
        return False
    group_count = ctypes.cast(buf, ctypes.POINTER(DWORD)).contents.value
    offset_groups = TOKEN_GROUPS.Groups.offset
    item_size = ctypes.sizeof(SID_AND_ATTRIBUTES)
    max_items = max(0, (effective_len - offset_groups) // item_size)
    for idx in range(min(group_count, max_items)):
        entry = SID_AND_ATTRIBUTES.from_buffer(buf, offset_groups + idx * item_size)
        if entry.Sid and advapi32.EqualSid(entry.Sid, target_sid):
            if (entry.Attributes & SE_GROUP_ENABLED) and not (entry.Attributes & SE_GROUP_USE_FOR_DENY_ONLY):
                return True
    return False


def is_pipe_client_admin(h_pipe):
    """Verify whether the connected Named Pipe client belongs to LocalSystem or Administrators (UAC-aware)."""
    if not h_pipe or h_pipe == INVALID_HANDLE_VALUE:
        return False
    kernel32, advapi32 = _get_win32()
    if not advapi32.ImpersonateNamedPipeClient(h_pipe):
        return False
    try:
        h_token = HANDLE()
        if not advapi32.OpenThreadToken(
            kernel32.GetCurrentThread(),
            TOKEN_QUERY | TOKEN_DUPLICATE,
            True,
            ctypes.byref(h_token),
        ):
            return False
        token_val = h_token.value
        if not token_val:
            return False
        try:
            system_sid = LPVOID()
            if not advapi32.ConvertStringSidToSidW(SID_LOCAL_SYSTEM, ctypes.byref(system_sid)):
                return False
            try:
                admin_sid = LPVOID()
                if not advapi32.ConvertStringSidToSidW(SID_BUILTIN_ADMINS, ctypes.byref(admin_sid)):
                    return False
                try:
                    if _check_sid_membership(advapi32, token_val, system_sid.value):
                        return True
                    if _check_sid_membership(advapi32, token_val, admin_sid.value):
                        return True

                    if _token_elevation_type(advapi32, token_val) != TokenElevationTypeLimited:
                        return False

                    h_linked = HANDLE()
                    ret_len = DWORD(0)
                    if not advapi32.GetTokenInformation(
                        token_val,
                        TokenLinkedToken,
                        ctypes.byref(h_linked),
                        ctypes.sizeof(HANDLE),
                        ctypes.byref(ret_len),
                    ):
                        return False
                    linked_val = h_linked.value
                    if not linked_val:
                        return False
                    try:
                        if _check_sid_membership(advapi32, linked_val, admin_sid.value):
                            return True
                        for imp_level in (SecurityImpersonation, SecurityIdentification):
                            h_dup = HANDLE()
                            if advapi32.DuplicateToken(linked_val, imp_level, ctypes.byref(h_dup)):
                                dup_val = h_dup.value
                                if dup_val:
                                    try:
                                        if _check_sid_membership(advapi32, dup_val, admin_sid.value):
                                            return True
                                    finally:
                                        kernel32.CloseHandle(dup_val)
                        return _token_has_enabled_sid_in_groups(advapi32, linked_val, admin_sid.value)
                    finally:
                        kernel32.CloseHandle(linked_val)
                finally:
                    if admin_sid.value:
                        kernel32.LocalFree(admin_sid.value)
            finally:
                if system_sid.value:
                    kernel32.LocalFree(system_sid.value)
        finally:
            kernel32.CloseHandle(token_val)
    finally:
        advapi32.RevertToSelf()


class NamedPipeControlServer:
    """Multi-instance local Win32 Named Pipe server for BLEWright control commands."""

    def __init__(self, mgr, pipe_name=None, bind_and_activate=True):
        self.manager = mgr
        self.pipe_name = pipe_name or manager.CONTRACT['controlEndpoints']['win32']
        self._stop_event = threading.Event()
        self._serving_started = threading.Event()
        self._stopped_event = threading.Event()
        self._pipe_lock = threading.Lock()
        self._initial_pipe = None
        if bind_and_activate:
            self._initial_pipe = self._create_pipe_instance()

    def _create_pipe_instance(self):
        kernel32, advapi32 = _get_win32()
        sd = LPVOID()
        _clear_last_error()
        if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            CONTROL_PIPE_SDDL,
            SDDL_REVISION_1,
            ctypes.byref(sd),
            None,
        ):
            raise _win_error(_last_error(kernel32), 'ConvertStringSecurityDescriptorToSecurityDescriptorW failed')
        try:
            sa = SECURITY_ATTRIBUTES()
            sa.nLength = ctypes.sizeof(SECURITY_ATTRIBUTES)
            sa.lpSecurityDescriptor = sd.value
            sa.bInheritHandle = False
            pipe_mode = PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS
            _clear_last_error()
            h_pipe = kernel32.CreateNamedPipeW(
                self.pipe_name,
                PIPE_ACCESS_DUPLEX,
                pipe_mode,
                PIPE_MAX_INSTANCES,
                PIPE_OUT_BUFFER_SIZE,
                PIPE_IN_BUFFER_SIZE,
                PIPE_DEFAULT_TIMEOUT_MS,
                ctypes.byref(sa),
            )
            if not h_pipe or h_pipe == INVALID_HANDLE_VALUE:
                raise _win_error(_last_error(kernel32), f'CreateNamedPipeW failed for {self.pipe_name}')
            return h_pipe
        finally:
            if sd.value:
                kernel32.LocalFree(sd.value)

    def _take_initial_pipe(self):
        with self._pipe_lock:
            h_pipe = self._initial_pipe
            self._initial_pipe = None
            return h_pipe

    def _close_initial_pipe(self):
        h_pipe = self._take_initial_pipe()
        self._close_handle_quiet(h_pipe)

    @staticmethod
    def _close_handle_quiet(h_pipe):
        if not h_pipe or h_pipe == INVALID_HANDLE_VALUE:
            return
        try:
            kernel32, _ = _get_win32()
            kernel32.CloseHandle(h_pipe)
        except Exception:
            pass

    @staticmethod
    def _disconnect_and_close_quiet(h_pipe):
        if not h_pipe or h_pipe == INVALID_HANDLE_VALUE:
            return
        try:
            kernel32, _ = _get_win32()
            try:
                kernel32.DisconnectNamedPipe(h_pipe)
            finally:
                kernel32.CloseHandle(h_pipe)
        except Exception:
            pass

    def _read_line(self, h_pipe, max_bytes=MAX_CONTROL_LINE_BYTES):
        kernel32, _ = _get_win32()
        buf = bytearray()
        one_byte = ctypes.create_string_buffer(1)
        n_read = DWORD(0)
        while len(buf) < max_bytes:
            _clear_last_error()
            ok = kernel32.ReadFile(h_pipe, one_byte, 1, ctypes.byref(n_read), None)
            if not ok:
                err = _last_error(kernel32)
                if err in (ERROR_BROKEN_PIPE, ERROR_PIPE_NOT_CONNECTED):
                    break
                if err == ERROR_MORE_DATA and n_read.value > 0:
                    pass
                else:
                    raise _win_error(err, 'ReadFile failed on control pipe')
            elif n_read.value == 0:
                break
            buf.extend(one_byte.raw[:n_read.value])
            if buf.endswith(b'\n'):
                break
        return bytes(buf)

    def _write_all(self, h_pipe, payload):
        kernel32, _ = _get_win32()
        view = memoryview(payload)
        offset = 0
        while offset < len(payload):
            chunk = bytes(view[offset:])
            written = DWORD(0)
            _clear_last_error()
            if not kernel32.WriteFile(h_pipe, chunk, len(chunk), ctypes.byref(written), None):
                raise _win_error(_last_error(kernel32), 'WriteFile failed on control pipe')
            if written.value == 0:
                raise OSError('WriteFile wrote 0 bytes to control pipe')
            offset += written.value

    def _handle_client(self, h_pipe):
        kernel32, _ = _get_win32()
        action = None
        response = {'ok': False, 'error': '内部错误'}
        try:
            raw_line = self._read_line(h_pipe)
            response, action = manager.handle_control_line(
                self.manager, raw_line, lambda: is_pipe_client_admin(h_pipe)
            )
        except Exception as exc:
            response = {'ok': False, 'error': str(exc)}
        finally:
            try:
                payload = json.dumps(response, ensure_ascii=False).encode('utf-8') + b'\n'
                self._write_all(h_pipe, payload)
                kernel32.FlushFileBuffers(h_pipe)
            except Exception:
                pass
            try:
                kernel32.DisconnectNamedPipe(h_pipe)
            except Exception:
                pass
            if response.get('ok') and action == 'shutdown':
                self.manager.shutdown_replied.set()
            try:
                kernel32.CloseHandle(h_pipe)
            except Exception:
                pass

    def serve_forever(self):
        kernel32, _ = _get_win32()
        self._stopped_event.clear()
        self._serving_started.set()
        try:
            while not self._stop_event.is_set():
                h_pipe = self._take_initial_pipe()
                if h_pipe is None:
                    h_pipe = self._create_pipe_instance()
                if self._stop_event.is_set():
                    self._close_handle_quiet(h_pipe)
                    break

                _clear_last_error()
                connected = bool(kernel32.ConnectNamedPipe(h_pipe, None))
                if not connected:
                    err = _last_error(kernel32)
                    if err == ERROR_PIPE_CONNECTED:
                        connected = True
                    elif err == ERROR_NO_DATA:
                        self._close_handle_quiet(h_pipe)
                        continue
                    else:
                        self._close_handle_quiet(h_pipe)
                        if self._stop_event.is_set():
                            break
                        time.sleep(0.05)
                        continue

                if self._stop_event.is_set():
                    self._disconnect_and_close_quiet(h_pipe)
                    break

                threading.Thread(target=self._handle_client, args=(h_pipe,), daemon=True).start()
        finally:
            self._close_initial_pipe()
            self._stopped_event.set()

    def _wake_accept_loop(self):
        kernel32, _ = _get_win32()
        for attempt in range(2):
            _clear_last_error()
            handle = kernel32.CreateFileW(
                self.pipe_name,
                GENERIC_READ | GENERIC_WRITE,
                0,
                None,
                OPEN_EXISTING,
                0,
                None,
            )
            if handle and handle != INVALID_HANDLE_VALUE:
                kernel32.CloseHandle(handle)
                return True
            err = _last_error(kernel32)
            if err == ERROR_PIPE_BUSY and attempt == 0:
                kernel32.WaitNamedPipeW(self.pipe_name, 500)
                continue
            if err == ERROR_FILE_NOT_FOUND:
                return False
            return False
        return False

    def shutdown(self):
        self._stop_event.set()
        if not self._serving_started.is_set() or self._stopped_event.is_set():
            return
        deadline = time.monotonic() + 2.0
        while not self._stopped_event.is_set() and time.monotonic() < deadline:
            self._wake_accept_loop()
            if self._stopped_event.wait(0.05):
                break

    def server_close(self):
        self._stop_event.set()
        self._close_initial_pipe()


def default_paths():
    """Return Windows default supervisor paths matching the frozen/dev layout."""
    frozen = getattr(sys, 'frozen', False)
    if frozen:
        exe = Path(sys.executable).resolve()
        root = exe.parents[1] / 'resources'
        node = exe.parent / 'node.exe'
    else:
        root = manager.ROOT
        node = Path(shutil.which('node') or 'node.exe')
    program_data = Path(os.environ.get('PROGRAMDATA') or r'C:\ProgramData')
    state = program_data / 'BLEWright'
    return {
        'root': str(root),
        'state': str(state),
        'pipe': manager.CONTRACT['controlEndpoints']['win32'],
        'node': str(node),
        'python': sys.executable,
    }


def build_arg_parser():
    defaults = default_paths()
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', default=defaults['root'])
    parser.add_argument('--state', default=defaults['state'])
    parser.add_argument('--pipe', default=defaults['pipe'])
    parser.add_argument('--node', default=defaults['node'])
    parser.add_argument('--python', default=defaults['python'])
    parser.add_argument('--port', type=int, default=None)
    parser.add_argument('--console', action='store_true')
    parser.add_argument('--windows-service', action='store_true')
    return parser


def _wake_manager_stop(mgr):
    if mgr is None:
        return
    mgr.running = False
    try:
        mgr.commands.put_nowait(None)
    except queue.Full:
        pass


def _log_service_error(state_dir):
    try:
        target_dir = Path(state_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        log_path = target_dir / 'service-error.log'
        stamp = time.strftime('%Y-%m-%d %H:%M:%S')
        with log_path.open('a', encoding='utf-8') as f:
            f.write(f'[{stamp}]\n{traceback.format_exc()}\n')
    except Exception:
        pass


def _extract_scm_args(dw_argc, lpsz_argv):
    extra = []
    if not lpsz_argv or dw_argc <= 1:
        return extra
    for idx in range(1, dw_argc):
        arg = lpsz_argv[idx]
        if arg and arg != '--windows-service':
            extra.append(arg)
    return extra


def run_windows_service(argv=None):
    """Entry point when launched by the Windows Service Control Manager (SCM)."""
    kernel32, advapi32 = _get_win32()
    base_args = [a for a in (sys.argv[1:] if argv is None else argv) if a != '--windows-service']
    try:
        known_args, _ = build_arg_parser().parse_known_args(base_args)
        fallback_state = known_args.state
    except SystemExit:
        fallback_state = default_paths()['state']

    def _service_main(dw_argc, lpsz_argv):
        state_lock = threading.Lock()
        status_handle = None
        mgr = None
        pipe_server = None
        pipe_thread = None
        lock_handle = None
        job_handle = None
        exit_code = 0
        state_dir = Path(fallback_state)
        last_status = SERVICE_STATUS(
            dwServiceType=SERVICE_WIN32_OWN_PROCESS,
            dwCurrentState=SERVICE_START_PENDING,
            dwControlsAccepted=0,
            dwWin32ExitCode=0,
            dwServiceSpecificExitCode=0,
            dwCheckPoint=1,
            dwWaitHint=5000,
        )

        def report_status(current_state, controls_accepted=0, win32_exit_code=0, wait_hint=0, check_point=0):
            with state_lock:
                if not status_handle:
                    return
                last_status.dwServiceType = SERVICE_WIN32_OWN_PROCESS
                last_status.dwCurrentState = current_state
                last_status.dwControlsAccepted = controls_accepted
                last_status.dwWin32ExitCode = win32_exit_code
                last_status.dwServiceSpecificExitCode = 0
                last_status.dwCheckPoint = check_point
                last_status.dwWaitHint = wait_hint
                advapi32.SetServiceStatus(status_handle, ctypes.byref(last_status))

        def _handler_ex(dw_control, dw_event_type, lp_event_data, lp_context):
            if dw_control == SERVICE_CONTROL_INTERROGATE:
                with state_lock:
                    if status_handle:
                        advapi32.SetServiceStatus(status_handle, ctypes.byref(last_status))
                return NO_ERROR
            if dw_control in (SERVICE_CONTROL_STOP, SERVICE_CONTROL_SHUTDOWN):
                report_status(SERVICE_STOP_PENDING, controls_accepted=0, wait_hint=15000, check_point=1)
                with state_lock:
                    current_mgr = mgr
                _wake_manager_stop(current_mgr)
                return NO_ERROR
            return ERROR_CALL_NOT_IMPLEMENTED

        handler_cb = HANDLER_EX(_handler_ex)
        _ACTIVE_CALLBACK_REFS.append(handler_cb)
        try:
            status_handle = advapi32.RegisterServiceCtrlHandlerExW(SERVICE_NAME, handler_cb, None)
            if not status_handle:
                raise _win_error(_last_error(kernel32), 'RegisterServiceCtrlHandlerExW failed')

            report_status(SERVICE_START_PENDING, controls_accepted=0, wait_hint=5000, check_point=1)

            scm_args = _extract_scm_args(dw_argc, lpsz_argv)
            args = build_arg_parser().parse_args([*base_args, *scm_args])
            state_dir = Path(args.state)
            state_dir.mkdir(parents=True, exist_ok=True)

            lock_handle = manager.acquire_lock(state_dir / 'manager.lock')
            job_handle = bind_kill_on_close_job()

            created_mgr = manager.Manager(args.root, args.state, args.node, args.python, args.port)
            with state_lock:
                mgr = created_mgr

            pipe_server = NamedPipeControlServer(created_mgr, pipe_name=args.pipe)
            pipe_thread = threading.Thread(target=pipe_server.serve_forever, daemon=True)
            pipe_thread.start()

            report_status(
                SERVICE_RUNNING,
                controls_accepted=SERVICE_ACCEPT_STOP | SERVICE_ACCEPT_SHUTDOWN,
                wait_hint=0,
                check_point=0,
            )
            created_mgr.run()
        except Exception as exc:
            exit_code = getattr(exc, 'winerror', None) or 1
            _log_service_error(state_dir)
        finally:
            if pipe_server is not None:
                pipe_server.shutdown()
            if pipe_thread is not None:
                pipe_thread.join(timeout=3)
            if pipe_server is not None:
                pipe_server.server_close()
            if mgr is not None:
                try:
                    mgr.stop()
                except Exception:
                    pass
            if lock_handle is not None:
                try:
                    lock_handle.close()
                except Exception:
                    pass
            if job_handle is not None:
                close_handle(job_handle)
            report_status(SERVICE_STOPPED, controls_accepted=0, win32_exit_code=exit_code, wait_hint=0, check_point=0)
            try:
                _ACTIVE_CALLBACK_REFS.remove(handler_cb)
            except ValueError:
                pass

    service_main_cb = SERVICE_MAIN_FUNCTIONW(_service_main)
    table = (SERVICE_TABLE_ENTRYW * 2)(
        SERVICE_TABLE_ENTRYW(SERVICE_NAME, service_main_cb),
        SERVICE_TABLE_ENTRYW(None, SERVICE_MAIN_FUNCTIONW()),
    )
    _ACTIVE_CALLBACK_REFS.extend((service_main_cb, table))
    try:
        _clear_last_error()
        if not advapi32.StartServiceCtrlDispatcherW(table):
            raise _win_error(_last_error(kernel32), 'StartServiceCtrlDispatcherW failed')
    finally:
        for ref in (service_main_cb, table):
            try:
                _ACTIVE_CALLBACK_REFS.remove(ref)
            except ValueError:
                pass


def main(argv=None):
    """Run the Windows supervisor in foreground console mode (or forward --windows-service)."""
    raw_args = sys.argv[1:] if argv is None else list(argv)
    args = build_arg_parser().parse_args(raw_args)
    if args.windows_service:
        return run_windows_service(raw_args)

    state_dir = Path(args.state)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_handle = manager.acquire_lock(state_dir / 'manager.lock')
    job_handle = None
    mgr = None
    pipe_server = None
    pipe_thread = None
    try:
        job_handle = bind_kill_on_close_job()
        mgr = manager.Manager(args.root, args.state, args.node, args.python, args.port)
        pipe_server = NamedPipeControlServer(mgr, pipe_name=args.pipe)
        pipe_thread = threading.Thread(target=pipe_server.serve_forever, daemon=True)
        pipe_thread.start()

        if threading.current_thread() is threading.main_thread():
            for sig_name in ('SIGTERM', 'SIGINT', 'SIGBREAK'):
                sig = getattr(signal, sig_name, None)
                if sig is not None:
                    signal.signal(sig, lambda *_, target=mgr: _wake_manager_stop(target))

        mgr.run()
    finally:
        if pipe_server is not None:
            pipe_server.shutdown()
        if pipe_thread is not None:
            pipe_thread.join(timeout=3)
        if pipe_server is not None:
            pipe_server.server_close()
        if mgr is not None:
            mgr.stop()
        lock_handle.close()
        if job_handle is not None:
            close_handle(job_handle)


if __name__ == '__main__':
    main()
