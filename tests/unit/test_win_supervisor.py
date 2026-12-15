from concurrent.futures import ThreadPoolExecutor
import ctypes
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'mac/manager'))
import entry
import manager
import win_supervisor as ws

ROOT = Path(__file__).resolve().parents[2]


def _deref(param):
    return param._obj if hasattr(param, '_obj') else param


class _MockDll:
    """Minimal mock DLL object recording argtypes/restype and delegating calls."""

    def __init__(self, handlers=None):
        self._handlers = handlers or {}
        self.calls = []

    def __getattr__(self, name):
        fn = Mock(side_effect=self._make_side_effect(name))
        setattr(self, name, fn)
        return fn

    def _make_side_effect(self, name):
        def _dispatch(*args):
            self.calls.append((name, args))
            handler = self._handlers.get(name)
            if handler is not None:
                return handler(*args)
            return 1
        return _dispatch


class WinSupervisorStructAndPrototypeTests(unittest.TestCase):
    def test_64bit_structure_sizes_and_offsets(self):
        self.assertEqual(ctypes.sizeof(ctypes.c_void_p), 8, 'Tests require a 64-bit Python runtime')
        self.assertEqual(ctypes.sizeof(ws.JOBOBJECT_BASIC_LIMIT_INFORMATION), 64)
        self.assertEqual(ctypes.sizeof(ws.IO_COUNTERS), 48)
        self.assertEqual(ctypes.sizeof(ws.JOBOBJECT_EXTENDED_LIMIT_INFORMATION), 144)

        self.assertEqual(ws.JOBOBJECT_BASIC_LIMIT_INFORMATION.LimitFlags.offset, 16)
        self.assertEqual(ws.JOBOBJECT_BASIC_LIMIT_INFORMATION.MinimumWorkingSetSize.offset, 24)
        self.assertEqual(ws.JOBOBJECT_BASIC_LIMIT_INFORMATION.ActiveProcessLimit.offset, 40)
        self.assertEqual(ws.JOBOBJECT_BASIC_LIMIT_INFORMATION.Affinity.offset, 48)
        self.assertEqual(ws.JOBOBJECT_EXTENDED_LIMIT_INFORMATION.IoInfo.offset, 64)
        self.assertEqual(ws.JOBOBJECT_EXTENDED_LIMIT_INFORMATION.ProcessMemoryLimit.offset, 112)
        self.assertEqual(ws.JOBOBJECT_EXTENDED_LIMIT_INFORMATION.PeakJobMemoryUsed.offset, 136)

        self.assertEqual(ctypes.sizeof(ws.SECURITY_ATTRIBUTES), 24)
        self.assertEqual(ws.SECURITY_ATTRIBUTES.lpSecurityDescriptor.offset, 8)
        self.assertEqual(ws.SECURITY_ATTRIBUTES.bInheritHandle.offset, 16)
        self.assertEqual(ctypes.sizeof(ws.SERVICE_STATUS), 28)
        self.assertEqual(ctypes.sizeof(ws.SERVICE_TABLE_ENTRYW), 16)
        self.assertEqual(ctypes.sizeof(ws.SID_AND_ATTRIBUTES), 16)
        self.assertEqual(ws.TOKEN_GROUPS.Groups.offset, 8)

    def test_all_win32_apis_declare_explicit_argtypes_and_restype(self):
        kernel32 = _MockDll()
        advapi32 = _MockDll()
        ws._configure_win32(kernel32, advapi32)

        k32_funcs = (
            'GetLastError', 'CloseHandle', 'LocalFree', 'GetCurrentProcess', 'GetCurrentThread',
            'CreateJobObjectW', 'SetInformationJobObject', 'AssignProcessToJobObject',
            'CreateNamedPipeW', 'ConnectNamedPipe', 'DisconnectNamedPipe', 'FlushFileBuffers',
            'ReadFile', 'WriteFile', 'CreateFileW', 'WaitNamedPipeW',
        )
        adv_funcs = (
            'ConvertStringSecurityDescriptorToSecurityDescriptorW',
            'ImpersonateNamedPipeClient', 'RevertToSelf', 'OpenThreadToken',
            'ConvertStringSidToSidW', 'CheckTokenMembership', 'GetTokenInformation',
            'DuplicateToken', 'EqualSid', 'RegisterServiceCtrlHandlerExW',
            'SetServiceStatus', 'StartServiceCtrlDispatcherW',
        )
        for name in k32_funcs:
            fn = getattr(kernel32, name)
            self.assertIsNotNone(fn.argtypes, f'kernel32.{name} missing argtypes')
            self.assertIsNotNone(fn.restype, f'kernel32.{name} missing restype')
        for name in adv_funcs:
            fn = getattr(advapi32, name)
            self.assertIsNotNone(fn.argtypes, f'advapi32.{name} missing argtypes')
            self.assertIsNotNone(fn.restype, f'advapi32.{name} missing restype')

        handle_funcs = (
            (kernel32, 'GetCurrentProcess'),
            (kernel32, 'GetCurrentThread'),
            (kernel32, 'CreateJobObjectW'),
            (kernel32, 'CreateNamedPipeW'),
            (kernel32, 'CreateFileW'),
            (kernel32, 'LocalFree'),
            (advapi32, 'RegisterServiceCtrlHandlerExW'),
        )
        for lib, name in handle_funcs:
            restype = getattr(lib, name).restype
            self.assertEqual(ctypes.sizeof(restype), ctypes.sizeof(ctypes.c_void_p), name)
            self.assertIsNot(restype, ctypes.c_int, name)


class JobObjectTests(unittest.TestCase):
    def test_bind_kill_on_close_job_sets_limit_and_assigns_current_process(self):
        captured = {}
        fake_job = 0x100000042
        fake_proc = 0x100000099

        def set_info(h_job, info_class, info_ptr, info_len):
            info = _deref(info_ptr)
            captured['h_job'] = h_job
            captured['info_class'] = info_class
            captured['limit_flags'] = info.BasicLimitInformation.LimitFlags
            captured['info_len'] = info_len
            return 1

        kernel32 = _MockDll({
            'CreateJobObjectW': lambda sa, name: fake_job,
            'SetInformationJobObject': set_info,
            'GetCurrentProcess': lambda: fake_proc,
            'AssignProcessToJobObject': lambda h_job, h_proc: (captured.update(assigned=(h_job, h_proc)) or 1),
        })
        advapi32 = _MockDll()
        with patch.object(ws, '_get_win32', return_value=(kernel32, advapi32)):
            handle = ws.bind_kill_on_close_job()

        self.assertEqual(handle, fake_job)
        self.assertEqual(captured['h_job'], fake_job)
        self.assertEqual(captured['info_class'], ws.JobObjectExtendedLimitInformation)
        self.assertEqual(captured['limit_flags'], ws.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
        self.assertEqual(captured['limit_flags'] & 0x00000800, 0)  # Never set BREAKAWAY_OK
        self.assertEqual(captured['info_len'], 144)
        self.assertEqual(captured['assigned'], (fake_job, fake_proc))
        kernel32.CloseHandle.assert_not_called()

    def test_bind_kill_on_close_job_cleans_handle_on_failure(self):
        kernel32 = _MockDll({
            'CreateJobObjectW': lambda sa, name: 0x5555,
            'SetInformationJobObject': lambda *args: 0,
            'GetLastError': lambda: 5,
        })
        with patch.object(ws, '_get_win32', return_value=(kernel32, _MockDll())):
            with self.assertRaises(OSError):
                ws.bind_kill_on_close_job()
        kernel32.CloseHandle.assert_called_once_with(0x5555)

        kernel32_assign_fail = _MockDll({
            'CreateJobObjectW': lambda sa, name: 0x6666,
            'SetInformationJobObject': lambda *args: 1,
            'GetCurrentProcess': lambda: 0x1111,
            'AssignProcessToJobObject': lambda *args: 0,
            'GetLastError': lambda: 5,
        })
        with patch.object(ws, '_get_win32', return_value=(kernel32_assign_fail, _MockDll())):
            with self.assertRaises(OSError):
                ws.bind_kill_on_close_job()
        kernel32_assign_fail.CloseHandle.assert_called_once_with(0x6666)


class PipeClientAdminTests(unittest.TestCase):
    def _build_token_mocks(
        self,
        *,
        impersonate_ok=True,
        token_handle=0xAA01,
        system_member=False,
        admin_member=False,
        elevation_type=ws.TokenElevationTypeDefault,
        linked_token=None,
        linked_admin_member=False,
        dup_level_ok=None,
        dup_admin_member=False,
        group_entries=None,
    ):
        sid_system = 0x5001
        sid_admin = 0x5002
        dup_handle = 0xBB02
        freed_sids = []
        closed_handles = []
        reverted = []

        def convert_sid(sid_str, out_ptr):
            obj = _deref(out_ptr)
            if sid_str == ws.SID_LOCAL_SYSTEM:
                obj.value = sid_system
                return 1
            if sid_str == ws.SID_BUILTIN_ADMINS:
                obj.value = sid_admin
                return 1
            return 0

        def open_thread_token(thread, access, open_as_self, out_ptr):
            _deref(out_ptr).value = token_handle
            return 1

        def check_membership(tok, sid_ptr, out_bool):
            b = _deref(out_bool)
            if tok == token_handle and sid_ptr == sid_system:
                b.value = int(system_member)
                return 1
            if tok == token_handle and sid_ptr == sid_admin:
                b.value = int(admin_member)
                return 1
            if linked_token and tok == linked_token and sid_ptr == sid_admin:
                if linked_admin_member is None:
                    return 0
                b.value = int(linked_admin_member)
                return 1
            if tok == dup_handle and sid_ptr == sid_admin:
                b.value = int(dup_admin_member)
                return 1
            b.value = 0
            return 1

        def get_token_info(tok, info_class, buf, buf_len, out_len):
            ret_len = _deref(out_len)
            if info_class == ws.TokenElevationType:
                _deref(buf).value = elevation_type
                ret_len.value = ctypes.sizeof(ws.DWORD)
                return 1
            if info_class == ws.TokenLinkedToken:
                if not linked_token:
                    return 0
                _deref(buf).value = linked_token
                ret_len.value = ctypes.sizeof(ws.HANDLE)
                return 1
            if info_class == ws.TokenGroups and group_entries is not None:
                needed = ws.TOKEN_GROUPS.Groups.offset + len(group_entries) * ctypes.sizeof(ws.SID_AND_ATTRIBUTES)
                ret_len.value = needed
                if buf is None or buf_len < needed:
                    return 0
                ctypes.cast(buf, ctypes.POINTER(ws.DWORD)).contents.value = len(group_entries)
                for idx, (sid_val, attrs) in enumerate(group_entries):
                    entry = ws.SID_AND_ATTRIBUTES.from_buffer(
                        buf, ws.TOKEN_GROUPS.Groups.offset + idx * ctypes.sizeof(ws.SID_AND_ATTRIBUTES)
                    )
                    entry.Sid = sid_val
                    entry.Attributes = attrs
                return 1
            return 0

        def duplicate_token(tok, level, out_ptr):
            if dup_level_ok is not None and level == dup_level_ok:
                _deref(out_ptr).value = dup_handle
                return 1
            return 0

        kernel32 = _MockDll({
            'GetCurrentThread': lambda: 0x7777,
            'CloseHandle': lambda h: closed_handles.append(h) or 1,
            'LocalFree': lambda ptr: freed_sids.append(ptr) or 0,
        })
        advapi32 = _MockDll({
            'ImpersonateNamedPipeClient': lambda h: 1 if impersonate_ok else 0,
            'RevertToSelf': lambda: reverted.append(True) or 1,
            'OpenThreadToken': open_thread_token,
            'ConvertStringSidToSidW': convert_sid,
            'CheckTokenMembership': check_membership,
            'GetTokenInformation': get_token_info,
            'DuplicateToken': duplicate_token,
            'EqualSid': lambda a, b: 1 if a == b else 0,
        })
        return kernel32, advapi32, sid_system, sid_admin, dup_handle, freed_sids, closed_handles, reverted

    def test_elevated_admin_and_local_system_allowed(self):
        for kwargs in ({'admin_member': True}, {'system_member': True}):
            with self.subTest(**kwargs):
                k32, adv32, s_sys, s_adm, _, freed, closed, reverted = self._build_token_mocks(**kwargs)
                with patch.object(ws, '_get_win32', return_value=(k32, adv32)):
                    self.assertTrue(ws.is_pipe_client_admin(0x1234))
                self.assertEqual(reverted, [True])
                self.assertEqual(set(freed), {s_sys, s_adm})
                self.assertEqual(closed, [0xAA01])

    def test_uac_split_token_admin_paths(self):
        # 1) Linked token directly accepted by CheckTokenMembership
        k32, adv32, _, _, _, _, closed, reverted = self._build_token_mocks(
            elevation_type=ws.TokenElevationTypeLimited,
            linked_token=0xCC01,
            linked_admin_member=True,
        )
        with patch.object(ws, '_get_win32', return_value=(k32, adv32)):
            self.assertTrue(ws.is_pipe_client_admin(0x1234))
        self.assertEqual(reverted, [True])
        self.assertEqual(set(closed), {0xAA01, 0xCC01})

        # 2) Linked token is primary -> CheckTokenMembership fails -> DuplicateToken succeeds
        k32, adv32, _, _, dup_h, _, closed, reverted = self._build_token_mocks(
            elevation_type=ws.TokenElevationTypeLimited,
            linked_token=0xCC02,
            linked_admin_member=None,
            dup_level_ok=ws.SecurityImpersonation,
            dup_admin_member=True,
        )
        with patch.object(ws, '_get_win32', return_value=(k32, adv32)):
            self.assertTrue(ws.is_pipe_client_admin(0x1234))
        self.assertEqual(reverted, [True])
        self.assertEqual(set(closed), {0xAA01, 0xCC02, dup_h})

        # 3) DuplicateToken unavailable -> TokenGroups fallback finds enabled S-1-5-32-544
        k32, adv32, _, s_adm, _, _, closed, reverted = self._build_token_mocks(
            elevation_type=ws.TokenElevationTypeLimited,
            linked_token=0xCC03,
            linked_admin_member=None,
            dup_level_ok=None,
            group_entries=[(0x9999, ws.SE_GROUP_ENABLED), (0x5002, ws.SE_GROUP_ENABLED)],
        )
        with patch.object(ws, '_get_win32', return_value=(k32, adv32)):
            self.assertTrue(ws.is_pipe_client_admin(0x1234))
        self.assertEqual(reverted, [True])
        self.assertEqual(set(closed), {0xAA01, 0xCC03})

        # 4) Deny-only S-1-5-32-544 must be rejected
        k32, adv32, _, s_adm, _, _, _, _ = self._build_token_mocks(
            elevation_type=ws.TokenElevationTypeLimited,
            linked_token=0xCC04,
            linked_admin_member=None,
            dup_level_ok=None,
            group_entries=[(0x5002, ws.SE_GROUP_USE_FOR_DENY_ONLY)],
        )
        with patch.object(ws, '_get_win32', return_value=(k32, adv32)):
            self.assertFalse(ws.is_pipe_client_admin(0x1234))

    def test_standard_user_rejected(self):
        k32, adv32, s_sys, s_adm, _, freed, closed, reverted = self._build_token_mocks(
            system_member=False,
            admin_member=False,
            elevation_type=ws.TokenElevationTypeDefault,
        )
        with patch.object(ws, '_get_win32', return_value=(k32, adv32)):
            self.assertFalse(ws.is_pipe_client_admin(0x1234))
        self.assertEqual(reverted, [True])
        self.assertEqual(set(freed), {s_sys, s_adm})
        self.assertEqual(closed, [0xAA01])

    def test_impersonation_failure_returns_false_without_revert(self):
        k32, adv32, _, _, _, _, _, reverted = self._build_token_mocks(impersonate_ok=False)
        with patch.object(ws, '_get_win32', return_value=(k32, adv32)):
            self.assertFalse(ws.is_pipe_client_admin(0x1234))
        self.assertEqual(reverted, [])
        adv32.RevertToSelf.assert_not_called()
        self.assertFalse(ws.is_pipe_client_admin(0))
        self.assertFalse(ws.is_pipe_client_admin(ws.INVALID_HANDLE_VALUE))


class NamedPipeControlServerMockTests(unittest.TestCase):
    def test_pipe_sddl_security_attributes_and_accept_edge_cases(self):
        created_pipes = []
        closed_pipes = []
        freed_sd = []
        captured_sddl = {}
        accept_steps = iter([
            (0, ws.ERROR_NO_DATA),
            (0, ws.ERROR_PIPE_CONNECTED),
        ])
        last_err = [0]

        def convert_sddl(sddl, rev, out_sd, out_size):
            captured_sddl['sddl'] = sddl
            captured_sddl['rev'] = rev
            _deref(out_sd).value = 0xABCD
            return 1

        def create_pipe(name, open_mode, pipe_mode, max_inst, out_sz, in_sz, timeout_ms, sa_ptr):
            sa = _deref(sa_ptr)
            captured_sddl['sa_len'] = sa.nLength
            captured_sddl['sa_sd'] = sa.lpSecurityDescriptor
            captured_sddl['open_mode'] = open_mode
            captured_sddl['pipe_mode'] = pipe_mode
            captured_sddl['max_inst'] = max_inst
            captured_sddl['out_sz'] = out_sz
            captured_sddl['in_sz'] = in_sz
            captured_sddl['timeout_ms'] = timeout_ms
            h = 0x100 + len(created_pipes) + 1
            created_pipes.append(h)
            return h

        def connect_pipe(h, overlapped):
            ok, err = next(accept_steps)
            last_err[0] = err
            return ok

        handled_events = threading.Event()
        handled_handles = []

        kernel32 = _MockDll({
            'CreateNamedPipeW': create_pipe,
            'ConnectNamedPipe': connect_pipe,
            'GetLastError': lambda: last_err[0],
            'LocalFree': lambda p: freed_sd.append(p) or 0,
            'CloseHandle': lambda h: closed_pipes.append(h) or 1,
            'DisconnectNamedPipe': lambda h: 1,
        })
        advapi32 = _MockDll({
            'ConvertStringSecurityDescriptorToSecurityDescriptorW': convert_sddl,
        })

        with tempfile.TemporaryDirectory() as directory, patch.object(ws, '_get_win32', return_value=(kernel32, advapi32)):
            mgr = manager.Manager('.', directory, '/node', '/python')
            server = ws.NamedPipeControlServer(mgr, pipe_name=r'\\.\pipe\test-ctrl')

            def fake_handle(h_pipe):
                handled_handles.append(h_pipe)
                server._stop_event.set()
                handled_events.set()

            with patch.object(server, '_handle_client', side_effect=fake_handle):
                server.serve_forever()
            self.assertTrue(handled_events.wait(2))

        self.assertEqual(captured_sddl['sddl'], 'D:(A;;GA;;;SY)(A;;GA;;;BA)(A;;GRGW;;;IU)(A;;GRGW;;;AU)')
        self.assertEqual(captured_sddl['sa_len'], 24)
        self.assertEqual(captured_sddl['sa_sd'], 0xABCD)
        self.assertEqual(captured_sddl['open_mode'], ws.PIPE_ACCESS_DUPLEX)
        self.assertEqual(
            captured_sddl['pipe_mode'],
            ws.PIPE_TYPE_BYTE | ws.PIPE_READMODE_BYTE | ws.PIPE_WAIT | ws.PIPE_REJECT_REMOTE_CLIENTS,
        )
        self.assertEqual(captured_sddl['max_inst'], 16)
        self.assertEqual(captured_sddl['out_sz'], 65536)
        self.assertEqual(captured_sddl['in_sz'], 16384)
        self.assertEqual(captured_sddl['timeout_ms'], 3000)
        self.assertEqual(freed_sd, [0xABCD, 0xABCD])
        self.assertEqual(closed_pipes, [created_pipes[0]])
        self.assertEqual(handled_handles, [created_pipes[1]])

    def test_handle_client_shutdown_order_flushes_and_disconnects_before_setting_replied(self):
        events = []
        req_bytes = b'{"apiVersion":1,"action":"shutdown"}\n'
        read_pos = [0]
        written_bytes = bytearray()

        def read_file(h, buf, count, out_read, overlapped):
            if read_pos[0] >= len(req_bytes):
                _deref(out_read).value = 0
                return 1
            ch = req_bytes[read_pos[0]:read_pos[0] + 1]
            read_pos[0] += 1
            ctypes.memmove(buf, ch, 1)
            _deref(out_read).value = 1
            return 1

        def write_file(h, chunk, length, out_written, overlapped):
            events.append(('WriteFile', bytes(chunk)))
            written_bytes.extend(chunk)
            _deref(out_written).value = length
            return 1

        def flush(h):
            events.append(('FlushFileBuffers', h))
            return 1

        def disconnect(h):
            events.append(('DisconnectNamedPipe', h))
            return 1

        def close_handle(h):
            events.append(('CloseHandle', h))
            return 1

        kernel32 = _MockDll({
            'ReadFile': read_file,
            'WriteFile': write_file,
            'FlushFileBuffers': flush,
            'DisconnectNamedPipe': disconnect,
            'CloseHandle': close_handle,
        })
        advapi32 = _MockDll()

        with tempfile.TemporaryDirectory() as directory, \
             patch.object(ws, '_get_win32', return_value=(kernel32, advapi32)), \
             patch.object(ws, 'is_pipe_client_admin', return_value=True):
            mgr = manager.Manager('.', directory, '/node', '/python')
            orig_set = mgr.shutdown_replied.set

            def tracked_set():
                events.append(('shutdown_replied.set', None))
                orig_set()

            mgr.shutdown_replied.set = tracked_set
            server = ws.NamedPipeControlServer(mgr, pipe_name=r'\\.\pipe\test-ctrl', bind_and_activate=False)

            def finish_shutdown():
                cmd = mgr.commands.get(timeout=2)
                self.assertEqual(cmd['action'], 'shutdown')
                mgr.shutdown_done.set()

            t = threading.Thread(target=finish_shutdown)
            t.start()
            server._handle_client(0x9001)
            t.join()

        resp = json.loads(written_bytes.decode('utf-8'))
        self.assertEqual(resp, {'ok': True, 'result': {'stopped': True}})
        names = [e[0] for e in events]
        self.assertEqual(
            names,
            ['WriteFile', 'FlushFileBuffers', 'DisconnectNamedPipe', 'shutdown_replied.set', 'CloseHandle'],
        )

    def test_shutdown_wakes_blocked_accept_loop(self):
        wake_opened = threading.Event()
        wake_closed = []

        def connect_pipe(h, overlapped):
            wake_opened.wait(2)
            return 0

        def create_file(name, access, share, sa, disp, flags, tmpl):
            wake_opened.set()
            return 0xCAFE

        kernel32 = _MockDll({
            'CreateNamedPipeW': lambda *args: 0xBEEF,
            'ConnectNamedPipe': connect_pipe,
            'GetLastError': lambda: ws.ERROR_NO_DATA,
            'LocalFree': lambda p: 0,
            'CreateFileW': create_file,
            'CloseHandle': lambda h: wake_closed.append(h) or 1,
            'DisconnectNamedPipe': lambda h: 1,
        })
        advapi32 = _MockDll({
            'ConvertStringSecurityDescriptorToSecurityDescriptorW': lambda sddl, rev, out_sd, out_sz: (setattr(_deref(out_sd), 'value', 0x123) or 1),
        })

        with tempfile.TemporaryDirectory() as directory, patch.object(ws, '_get_win32', return_value=(kernel32, advapi32)):
            mgr = manager.Manager('.', directory, '/node', '/python')
            server = ws.NamedPipeControlServer(mgr, pipe_name=r'\\.\pipe\test-wake')
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            self.assertTrue(server._serving_started.wait(2))
            server.shutdown()
            t.join(timeout=2)
            self.assertFalse(t.is_alive())
            self.assertIn(0xCAFE, wake_closed)

    def test_handle_client_enforces_readonly_vs_admin_actions(self):
        def run_one(raw_req, is_admin):
            pos = [0]
            written = bytearray()

            def read_file(h, buf, count, out_read, overlapped):
                if pos[0] >= len(raw_req):
                    _deref(out_read).value = 0
                    return 1
                ctypes.memmove(buf, raw_req[pos[0]:pos[0] + 1], 1)
                pos[0] += 1
                _deref(out_read).value = 1
                return 1

            def write_file(h, chunk, length, out_written, overlapped):
                written.extend(chunk)
                _deref(out_written).value = length
                return 1

            k32 = _MockDll({
                'ReadFile': read_file,
                'WriteFile': write_file,
                'FlushFileBuffers': lambda h: 1,
                'DisconnectNamedPipe': lambda h: 1,
                'CloseHandle': lambda h: 1,
            })
            with tempfile.TemporaryDirectory() as directory, \
                 patch.object(ws, '_get_win32', return_value=(k32, _MockDll())), \
                 patch.object(ws, 'is_pipe_client_admin', return_value=is_admin) as admin_check, \
                 patch('manager.ports', return_value=[]):
                mgr = manager.Manager(str(ROOT), directory, '/node', '/python')
                server = ws.NamedPipeControlServer(mgr, pipe_name=r'\\.\pipe\test-auth', bind_and_activate=False)
                server._handle_client(0x1111)
                return json.loads(written.decode('utf-8')), admin_check.call_count

        resp_status, calls_status = run_one(b'{"apiVersion":1,"action":"status"}\n', is_admin=False)
        self.assertTrue(resp_status['ok'])
        self.assertEqual(calls_status, 0)

        resp_start, calls_start = run_one(b'{"apiVersion":1,"action":"start"}\n', is_admin=False)
        self.assertFalse(resp_start['ok'])
        self.assertIn('管理员', resp_start['error'])
        self.assertEqual(calls_start, 1)


class EntryAndServiceTests(unittest.TestCase):
    def test_frozen_default_paths_contract(self):
        fake_exe = os.path.join('C:\\Program Files\\BLEWright\\runtime', 'BLEWrightRuntime.exe') if os.name == 'nt' else '/opt/BLEWright/runtime/BLEWrightRuntime.exe'
        with patch.object(sys, 'frozen', True, create=True), \
             patch.object(sys, 'executable', fake_exe), \
             patch.dict('os.environ', {'PROGRAMDATA': '/tmp/ProgramData'}, clear=False):
            defaults = ws.default_paths()
        expected_root = str(Path(fake_exe).resolve().parents[1] / 'resources')
        expected_node = str(Path(fake_exe).resolve().parent / 'node.exe')
        self.assertEqual(defaults['root'], expected_root)
        self.assertEqual(defaults['state'], str(Path('/tmp/ProgramData') / 'BLEWright'))
        self.assertEqual(defaults['pipe'], r'\\.\pipe\blewright-control')
        self.assertEqual(defaults['node'], expected_node)
        self.assertEqual(defaults['python'], fake_exe)

    def test_entry_windows_service_dispatch_and_manager_nt_forwarding(self):
        called = {}

        def fake_run_service():
            called['argv'] = list(sys.argv)

        saved_argv = list(sys.argv)
        try:
            with patch.object(ws, 'run_windows_service', side_effect=fake_run_service):
                entry.dispatch(['BLEWrightRuntime.exe', '--windows-service', '--state', '/tmp/state', '--port', '9988'])
            self.assertEqual(called['argv'], ['BLEWrightRuntime.exe', '--state', '/tmp/state', '--port', '9988'])
        finally:
            sys.argv = saved_argv

        with patch('manager.os.name', 'nt'), patch.object(ws, 'main', return_value='win-ok') as win_main:
            self.assertEqual(manager.main(), 'win-ok')
            win_main.assert_called_once_with()

    def test_run_windows_service_scm_lifecycle_and_stop(self):
        reported_states = []
        fake_status_handle = 0x70001
        captured_handler = {}
        active_refs_during_run = []

        def start_dispatcher(table_ptr):
            service_main = table_ptr[0].lpServiceProc
            argv_arr = (ws.LPWSTR * 1)(ws.SERVICE_NAME)
            service_main(1, argv_arr)
            return 1

        def register_handler(name, handler_cb, ctx):
            captured_handler['name'] = name
            captured_handler['cb'] = handler_cb
            return fake_status_handle

        def set_status(handle, status_ptr):
            st = _deref(status_ptr)
            reported_states.append((handle, st.dwCurrentState, st.dwControlsAccepted, st.dwWin32ExitCode))
            return 1

        advapi32 = _MockDll({
            'StartServiceCtrlDispatcherW': start_dispatcher,
            'RegisterServiceCtrlHandlerExW': register_handler,
            'SetServiceStatus': set_status,
        })
        kernel32 = _MockDll({'CloseHandle': lambda h: 1})

        with tempfile.TemporaryDirectory() as directory:
            lock_mock = Mock()
            pipe_server_mock = Mock()
            pipe_server_mock.serve_forever = Mock()

            def fake_manager_run(mgr_self):
                active_refs_during_run.extend(ws._ACTIVE_CALLBACK_REFS)
                self.assertEqual(captured_handler['cb'](ws.SERVICE_CONTROL_INTERROGATE, 0, None, None), ws.NO_ERROR)
                self.assertEqual(captured_handler['cb'](999, 0, None, None), ws.ERROR_CALL_NOT_IMPLEMENTED)
                self.assertEqual(captured_handler['cb'](ws.SERVICE_CONTROL_STOP, 0, None, None), ws.NO_ERROR)
                self.assertFalse(mgr_self.running)

            with patch.object(ws, '_get_win32', return_value=(kernel32, advapi32)), \
                 patch.object(ws, 'bind_kill_on_close_job', return_value=0x8888), \
                 patch.object(ws, 'NamedPipeControlServer', return_value=pipe_server_mock), \
                 patch.object(manager, 'acquire_lock', return_value=lock_mock) as acq, \
                 patch.object(manager.Manager, 'run', fake_manager_run):
                ws.run_windows_service(['--root', str(ROOT), '--state', directory, '--node', '/node', '--python', '/py'])

        self.assertEqual(captured_handler['name'], 'BLEWrightService')
        self.assertTrue(any(isinstance(ref, ws.HANDLER_EX) for ref in active_refs_during_run))
        self.assertEqual(ws._ACTIVE_CALLBACK_REFS, [])
        acq.assert_called_once_with(Path(directory) / 'manager.lock')
        lock_mock.close.assert_called_once()
        pipe_server_mock.shutdown.assert_called_once()
        pipe_server_mock.server_close.assert_called_once()
        states = [s[1] for s in reported_states]
        self.assertEqual(states[0], ws.SERVICE_START_PENDING)
        self.assertIn(ws.SERVICE_RUNNING, states)
        self.assertIn(ws.SERVICE_STOP_PENDING, states)
        self.assertEqual(states[-1], ws.SERVICE_STOPPED)
        self.assertEqual(reported_states[-1][3], 0)

    def test_run_windows_service_startup_failure_logs_error_and_reports_nonzero_exit(self):
        reported_states = []

        def start_dispatcher(table_ptr):
            table_ptr[0].lpServiceProc(1, (ws.LPWSTR * 1)(ws.SERVICE_NAME))
            return 1

        advapi32 = _MockDll({
            'StartServiceCtrlDispatcherW': start_dispatcher,
            'RegisterServiceCtrlHandlerExW': lambda name, cb, ctx: 0x70002,
            'SetServiceStatus': lambda h, st: reported_states.append((_deref(st).dwCurrentState, _deref(st).dwWin32ExitCode)) or 1,
        })
        kernel32 = _MockDll({'CloseHandle': lambda h: 1})

        with tempfile.TemporaryDirectory() as directory:
            with patch.object(ws, '_get_win32', return_value=(kernel32, advapi32)), \
                 patch.object(manager, 'acquire_lock', side_effect=PermissionError('lock busy')):
                ws.run_windows_service(['--root', str(ROOT), '--state', directory])
            err_log = Path(directory) / 'service-error.log'
            self.assertTrue(err_log.is_file())
            self.assertIn('lock busy', err_log.read_text(encoding='utf-8'))

        self.assertEqual(reported_states[-1][0], ws.SERVICE_STOPPED)
        self.assertNotEqual(reported_states[-1][1], 0)

    def test_console_main_and_windows_service_flag(self):
        with patch.object(ws, 'run_windows_service', return_value='svc') as run_svc:
            self.assertEqual(ws.main(['--windows-service', '--port', '8899']), 'svc')
            run_svc.assert_called_once_with(['--windows-service', '--port', '8899'])

        with tempfile.TemporaryDirectory() as directory:
            lock_mock = Mock()
            pipe_server_mock = Mock()
            pipe_server_mock.serve_forever = Mock()
            k32 = _MockDll({'CloseHandle': lambda h: 1})
            with patch.object(ws, '_get_win32', return_value=(k32, _MockDll())), \
                 patch.object(ws, 'bind_kill_on_close_job', return_value=0x4444) as job_fn, \
                 patch.object(ws, 'NamedPipeControlServer', return_value=pipe_server_mock) as srv_cls, \
                 patch.object(manager, 'acquire_lock', return_value=lock_mock) as acq, \
                 patch.object(manager.Manager, 'run', lambda mgr_self: setattr(mgr_self, 'running', False)):
                ws.main([
                    '--console',
                    '--root', str(ROOT),
                    '--state', directory,
                    '--pipe', r'\\.\pipe\test-console',
                    '--node', '/node',
                    '--python', '/py',
                    '--port', '19999',
                ])
            acq.assert_called_once_with(Path(directory) / 'manager.lock')
            job_fn.assert_called_once_with()
            srv_cls.assert_called_once()
            self.assertEqual(srv_cls.call_args.kwargs['pipe_name'], r'\\.\pipe\test-console')
            pipe_server_mock.shutdown.assert_called_once()
            pipe_server_mock.server_close.assert_called_once()
            lock_mock.close.assert_called_once()
            k32.CloseHandle.assert_called_with(0x4444)


@unittest.skipUnless(os.name == 'nt', 'Windows live Named Pipe and Job Object integration test')
class WindowsLiveIntegrationTests(unittest.TestCase):
    @staticmethod
    def _pipe_request(pipe_name, payload):
        for _ in range(20):
            try:
                pipe = open(pipe_name, 'r+b', buffering=0)
                break
            except OSError as exc:
                if getattr(exc, 'winerror', None) == ws.ERROR_PIPE_BUSY:
                    ctypes.windll.kernel32.WaitNamedPipeW(pipe_name, 2000)
                    continue
                if getattr(exc, 'winerror', None) == ws.ERROR_FILE_NOT_FOUND:
                    time.sleep(0.05)
                    continue
                raise
        else:
            raise TimeoutError(f'Timed out connecting to {pipe_name}')

        with pipe:
            pipe.write((json.dumps(payload) + '\n').encode('utf-8'))
            pipe.flush()
            buf = bytearray()
            while len(buf) < 200000:
                ch = pipe.read(1)
                if not ch or ch == b'\n':
                    break
                buf.extend(ch)
            return json.loads(buf.decode('utf-8'))

    def test_real_job_object_and_named_pipe_end_to_end(self):
        h_job = ws.bind_kill_on_close_job()
        try:
            self.assertTrue(h_job and h_job != ws.INVALID_HANDLE_VALUE)
        finally:
            ws.close_handle(h_job)

        pipe_name = f'\\\\.\\pipe\\blewright-test-{uuid.uuid4().hex}'
        with tempfile.TemporaryDirectory() as directory, patch('manager.ports', return_value=[]):
            mgr = manager.Manager(str(ROOT), directory, 'node.exe', sys.executable)
            server = ws.NamedPipeControlServer(mgr, pipe_name=pipe_name)
            pipe_thread = threading.Thread(target=server.serve_forever, daemon=True)
            mgr_thread = threading.Thread(target=mgr.run, daemon=True)
            pipe_thread.start()
            mgr_thread.start()

            try:
                # Concurrent read-only status calls over real Named Pipe
                with ThreadPoolExecutor(max_workers=6) as pool:
                    futures = [
                        pool.submit(self._pipe_request, pipe_name, {'apiVersion': 1, 'action': 'status'})
                        for _ in range(6)
                    ]
                    results = [f.result(timeout=5) for f in futures]
                for resp in results:
                    self.assertTrue(resp['ok'])
                    self.assertEqual(resp['result']['apiVersion'], 1)

                # Probe real client admin status (elevated or UAC split token)
                probe = self._pipe_request(
                    pipe_name,
                    {'apiVersion': 1, 'action': 'configure', 'serial': 'S3-WIN-TEST', 'mode': 'esp32'},
                )
                if probe['ok']:
                    # Runner has admin / split-admin identity: test real unmocked shutdown
                    deadline = time.monotonic() + 3
                    while mgr.status['busy'] and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertEqual(mgr.config['serial'], 'S3-WIN-TEST')
                    shut = self._pipe_request(pipe_name, {'apiVersion': 1, 'action': 'shutdown'})
                    self.assertTrue(shut['ok'])
                    self.assertEqual(shut['result'], {'stopped': True})
                else:
                    # Standard non-admin local user: real auth rejected configure; verify shutdown with admin override
                    self.assertIn('管理员', probe['error'])
                    with patch.object(ws, 'is_pipe_client_admin', return_value=True):
                        cfg = self._pipe_request(
                            pipe_name,
                            {'apiVersion': 1, 'action': 'configure', 'serial': 'S3-WIN-TEST', 'mode': 'esp32'},
                        )
                        self.assertTrue(cfg['ok'])
                        deadline = time.monotonic() + 3
                        while mgr.status['busy'] and time.monotonic() < deadline:
                            time.sleep(0.05)
                        shut = self._pipe_request(pipe_name, {'apiVersion': 1, 'action': 'shutdown'})
                        self.assertTrue(shut['ok'])
                        self.assertEqual(shut['result'], {'stopped': True})

                mgr_thread.join(timeout=5)
                self.assertFalse(mgr_thread.is_alive())
            finally:
                server.shutdown()
                pipe_thread.join(timeout=3)
                server.server_close()
                mgr.stop()


if __name__ == '__main__':
    unittest.main()
