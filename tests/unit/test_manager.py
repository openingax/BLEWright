import importlib.util
import json
import os
from pathlib import Path
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'mac/manager'))
import entry
import manager
from manager import Manager, acquire_lock, handle_control_line, validate_config

ROOT = Path(__file__).resolve().parents[2]


class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.m = Manager('.', self.temp.name, '/node', '/python')

    def tearDown(self):
        self.temp.cleanup()

    def test_version_matches_package_release(self):
        release = json.loads((ROOT / 'mac/packaging/release.json').read_text(encoding='utf-8'))
        self.assertEqual(self.m.snapshot()['serverVersion'], release['version'])

    def test_workstation_contract_matches_manager_behavior(self):
        contract = json.loads((ROOT / 'protocol/workstation-contract.json').read_text(encoding='utf-8'))
        self.assertEqual(contract['apiVersion'], 1)
        self.assertEqual(contract['usbIdentifier'], {'vid': 0x303A, 'pid': 0x1001})
        self.assertEqual(contract['controlEndpoints']['darwin'], '/var/run/blewright/control.sock')
        self.assertEqual(contract['controlEndpoints']['win32'], r'\\.\pipe\blewright-control')
        self.assertEqual(contract['actions']['readOnly'], ['status'])
        self.assertEqual(
            contract['actions']['adminRequired'],
            ['configure', 'start', 'stop', 'restart', 'flash', 'shutdown'],
        )
        modes = contract['modes']
        self.assertEqual([m['id'] for m in modes], ['esp32', 'esp32-scan', 'esp32-controlled'])
        for item in modes:
            self.m.config['mode'] = item['id']
            self.assertEqual(self.m.effective_port, item['defaultPort'])
            if item['requiresIdentity']:
                with self.assertRaises(ValueError):
                    validate_config({'serial': 'S3', 'mode': item['id']})
            else:
                validated = validate_config({'serial': 'S3', 'mode': item['id']})
                self.assertEqual(validated['mode'], item['id'])
        self.assertEqual(
            set(contract['states'].keys()),
            {'waiting', 'starting', 'ready', 'stopped', 'error', 'flashing', 'restarting'},
        )
        self.assertIn(self.m.status['state'], contract['states'])
        self.assertEqual(
            set(contract['uiLabels'].keys()),
            {'quit', 'checkUpdates', 'showWindow', 'start', 'stop', 'restart', 'flash', 'apply'},
        )

    def test_configuration_rejects_paths_and_arbitrary_backend(self):
        for serial in ('/dev/cu.a', '../x', '', 'x; rm'):
            with self.assertRaises(ValueError):
                validate_config({'serial': serial})
        with self.assertRaises(ValueError):
            validate_config({'serial': 'S3', 'mode': 'mock'})

    def test_general_default_needs_no_target_identity(self):
        c = validate_config({'serial': 'S3'})
        self.assertEqual(c['mode'], 'esp32')
        self.assertNotIn('allow', c)
        self.assertEqual(self.m.config['mode'], 'esp32')

    def test_controlled_requires_exact_identity(self):
        with self.assertRaises(ValueError):
            validate_config({'serial': 'S3', 'mode': 'esp32-controlled'})
        c = validate_config({
            'serial': 'S3',
            'mode': 'esp32-controlled',
            'allow': {'address': '11:22:33:44:55:66', 'addressType': 0, 'nonce': '01020304'},
        })
        self.assertEqual(c['allow']['nonce'], [1, 2, 3, 4])

    def test_no_auto_selection_of_c6_or_s3(self):
        with patch('manager.ports', return_value=[{'path': '/dev/a', 'serial': 'C6'}, {'path': '/dev/b', 'serial': 'S3'}]), patch.object(self.m, 'start') as start:
            self.m.tick()
            start.assert_not_called()
            self.assertEqual(self.m.status['state'], 'waiting')

    def test_usb_reenumeration_matches_serial_not_path(self):
        self.m.config['serial'] = 'S3'
        with patch('manager.ports', return_value=[{'path': '/dev/new', 'serial': 'S3'}]), patch.object(self.m, 'start') as start:
            self.m.tick()
            self.assertEqual(self.m.device_path, '/dev/new')
            start.assert_called_once()

    def test_usb_serial_matching_is_case_insensitive_and_rejects_case_conflicts(self):
        self.m.config['serial'] = '28:84:85:5c:98:8c'
        upper_device = [{'path': 'COM3', 'serial': '28:84:85:5C:98:8C', 'name': 'ESP32-S3'}]
        with patch('manager.ports', return_value=upper_device):
            self.assertTrue(self.m.snapshot()['usbConnected'])
            self.assertEqual(self.m.maintenance_port('28:84:85:5c:98:8c'), 'COM3')
            self.assertEqual(self.m.maintenance_port('28:84:85:5C:98:8C'), 'COM3')
        with patch('manager.ports', return_value=upper_device), patch.object(self.m, 'start') as start:
            self.m.tick()
            self.assertEqual(self.m.device_path, 'COM3')
            start.assert_called_once()

        duplicates = [
            {'path': 'COM3', 'serial': '28:84:85:5c:98:8c'},
            {'path': 'COM4', 'serial': '28:84:85:5C:98:8C'},
        ]
        self.m.device_path = None
        with patch('manager.ports', return_value=duplicates):
            with self.assertRaises(ValueError):
                self.m.maintenance_port('28:84:85:5c:98:8c')
            with self.assertRaises(ValueError):
                self.m.submit({'action': 'flash', 'serial': '28:84:85:5c:98:8c'})
            with patch.object(self.m, 'start') as start:
                self.m.tick()
                start.assert_not_called()
                self.assertIsNone(self.m.device_path)

        # Empty serial on an unconfigured board must never match an empty device serial.
        self.m.config['serial'] = ''
        with patch('manager.ports', return_value=[{'path': '/dev/bad', 'serial': ''}]):
            self.assertFalse(self.m.snapshot()['usbConnected'])

    def test_unplug_closes_old_sessions(self):
        self.m.config['serial'] = 'S3'
        self.m.device_path = '/dev/old'
        with patch('manager.ports', return_value=[]), patch.object(self.m, 'stop') as stop:
            self.m.tick()
            stop.assert_called_once()
            self.assertIsNone(self.m.device_path)
            self.assertEqual(self.m.status['state'], 'waiting')

    def test_duplicate_serial_does_not_select(self):
        self.m.config['serial'] = 'S3'
        with patch('manager.ports', return_value=[{'path': '/a', 'serial': 'S3'}, {'path': '/b', 'serial': 'S3'}]), patch.object(self.m, 'start') as start:
            self.m.tick()
            start.assert_not_called()

    def test_double_action_rejected_and_disconnect_prevents_flash(self):
        with self.assertRaises(ValueError):
            self.m.submit({'action': 'flash'})
        self.m.submit({'action': 'start'})
        with self.assertRaises(ValueError):
            self.m.submit({'action': 'start'})
        with self.assertRaises(ValueError):
            self.m.submit({'action': 'shutdown'})

    def test_shutdown_stops_without_restarting_or_changing_preferences(self):
        for mode in ('esp32', 'esp32-scan', 'esp32-controlled'):
            for enabled in (False, True):
                with self.subTest(mode=mode, enabled=enabled):
                    m = Manager('.', self.temp.name, '/node', '/python')
                    m.config.update(mode=mode, enabled=enabled, serial='S3')
                    m.submit({'action': 'shutdown'})
                    m.shutdown_replied.set()
                    with patch.object(m, 'stop') as stop, patch.object(m, 'tick') as tick:
                        m.run()
                        stop.assert_called()
                        tick.assert_not_called()
                    self.assertFalse(m.running)
                    self.assertTrue(m.shutdown_done.is_set())
                    self.assertEqual(m.config['enabled'], enabled)

    def test_flash_requires_explicit_connected_unique_target(self):
        self.m.config['serial'] = 'OLD'
        self.m.device_path = '/dev/old'
        for serial, found in [(None, []), ('NEW', []), ('NEW', [{'serial': 'NEW', 'path': '/a'}, {'serial': 'NEW', 'path': '/b'}])]:
            with patch('manager.ports', return_value=found), self.assertRaises(ValueError):
                self.m.submit({'action': 'flash', 'serial': serial})
            self.assertFalse(self.m.status['busy'])
        with patch('manager.ports', return_value=[{'serial': 'NEW', 'path': '/new'}]):
            self.m.submit({'action': 'flash', 'serial': 'NEW'})
            self.assertEqual(self.m.commands.get_nowait()['serial'], 'NEW')
            with self.assertRaises(ValueError):
                self.m.submit({'action': 'flash', 'serial': 'NEW'})

    def test_flash_resolves_selected_board_after_stopping_worker(self):
        self.m.root = Path(self.temp.name)
        bundle = self.m.root / 'firmware/release'
        bundle.mkdir(parents=True)
        (bundle / 'manifest.json').write_text('{"files":[]}', encoding='utf-8')
        self.m.config['serial'] = 'OLD'
        self.m.device_path = '/dev/old'
        process = Mock()
        process.poll.return_value = 0
        process.returncode = 0
        with patch('manager.ports', side_effect=[[{'serial': 'NEW', 'path': '/new'}], [{'serial': 'NEW', 'path': '/reenumerated'}]]), patch.object(self.m, 'stop'), patch('manager.subprocess.Popen', return_value=process) as spawn:
            self.m.maintenance('flash', 'NEW')
        args = spawn.call_args.args[0]
        self.assertEqual(args[args.index('--port') + 1], '/reenumerated')
        self.assertNotIn('/dev/old', args)
        self.assertEqual(self.m.config['serial'], 'OLD')

    def test_flash_unplug_during_stop_never_falls_back(self):
        self.m.device_path = '/dev/old'
        with patch('manager.ports', side_effect=[[{'serial': 'NEW', 'path': '/new'}], []]), patch.object(self.m, 'stop'), patch('manager.subprocess.Popen') as spawn:
            with self.assertRaises(ValueError):
                self.m.maintenance('flash', 'NEW')
            spawn.assert_not_called()

    def test_restart_requires_explicit_target_even_if_old_board_is_bound(self):
        self.m.config['serial'] = 'OLD'
        self.m.device_path = '/old'
        for serial, found in [(None, []), ('NEW', []), ('NEW', [{'serial': 'NEW', 'path': '/a'}, {'serial': 'NEW', 'path': '/b'}])]:
            with patch('manager.ports', return_value=found), self.assertRaises(ValueError):
                self.m.submit({'action': 'restart', 'serial': serial})
            self.assertFalse(self.m.status['busy'])
        self.m.device_path = None
        with patch('manager.ports', return_value=[{'serial': 'NEW', 'path': '/new'}]):
            self.m.submit({'action': 'restart', 'serial': 'NEW'})
        self.assertEqual(self.m.commands.get_nowait()['serial'], 'NEW')

    def test_maintenance_modes_targets_and_resume_policy(self):
        self.m.root = Path(self.temp.name)
        bundle = self.m.root / 'firmware/release'
        bundle.mkdir(parents=True)
        (bundle / 'manifest.json').write_text('{"files":[]}', encoding='utf-8')
        for action in ('flash', 'restart'):
            for mode in ('esp32', 'esp32-scan', 'esp32-controlled'):
                for bound in ('NEW', 'OLD'):
                    for enabled in (True, False):
                        with self.subTest(action=action, mode=mode, bound=bound, enabled=enabled):
                            self.m.config.update(serial=bound, mode=mode, enabled=enabled)
                            before = self.m.config.copy()
                            self.m.device_path = '/stale'
                            process = Mock()
                            process.poll.return_value = 0
                            process.returncode = 0
                            with patch('manager.ports', side_effect=[[{'serial': 'NEW', 'path': '/new'}], [{'serial': 'NEW', 'path': '/reenumerated'}]]), patch.object(self.m, 'stop'), patch('manager.subprocess.Popen', return_value=process) as spawn:
                                self.m.maintenance(action, 'NEW')
                            args = spawn.call_args.args[0]
                            self.assertEqual(args[args.index('--port') + 1], '/reenumerated')
                            self.assertEqual(args[args.index('--after') + 1], 'watchdog_reset')
                            self.assertEqual(self.m.config, before)
                            expected = '应用设置' if bound != 'NEW' else '启动服务' if not enabled else '等待 USB'
                            self.assertIn(expected, self.m.logs[-1])

    def test_maintenance_case_insensitive_bound_serial_logs_resume(self):
        self.m.root = Path(self.temp.name)
        self.m.config.update(serial='28:84:85:5c:98:8c', enabled=True)
        process = Mock()
        process.poll.return_value = 0
        process.returncode = 0
        with patch('manager.ports', side_effect=[[{'serial': '28:84:85:5C:98:8C', 'path': 'COM3'}], [{'serial': '28:84:85:5C:98:8C', 'path': 'COM3'}]]), patch.object(self.m, 'stop'), patch('manager.subprocess.Popen', return_value=process):
            self.m.maintenance('restart', '28:84:85:5C:98:8C')
        self.assertIn('等待 USB', self.m.logs[-1])

    def test_restart_unplug_during_stop_never_falls_back(self):
        self.m.device_path = '/old'
        with patch('manager.ports', side_effect=[[{'serial': 'NEW', 'path': '/new'}], []]), patch.object(self.m, 'stop'), patch('manager.subprocess.Popen') as spawn:
            with self.assertRaises(ValueError):
                self.m.maintenance('restart', 'NEW')
            spawn.assert_not_called()

    def test_stop_persists_without_restart_on_replug(self):
        self.m.config.update(serial='S3', enabled=False)
        with patch('manager.ports', return_value=[{'path': '/a', 'serial': 'S3'}]), patch.object(self.m, 'start') as start:
            self.m.tick()
            start.assert_not_called()
            self.assertEqual(self.m.status['state'], 'stopped')

    def test_no_root_environment_inheritance(self):
        with patch.dict('os.environ', {'NODE_OPTIONS': '--require /tmp/malicious', 'PYTHONPATH': '/tmp', 'PYTHONHOME': '/tmp'}):
            env = self.m.environment()
            self.assertNotIn('NODE_OPTIONS', env)
            self.assertNotIn('PYTHONPATH', env)
            self.assertNotIn('PYTHONHOME', env)
            self.assertEqual(env['BLEWRIGHT_STDIN_SHUTDOWN'], '1')

    def test_windows_environment_preserves_system_vars_and_strips_injections(self):
        win_env = {
            'SystemRoot': r'C:\Windows',
            'WINDIR': r'C:\Windows',
            'COMSPEC': r'C:\Windows\System32\cmd.exe',
            'PATHEXT': '.COM;.EXE;.BAT',
            'TEMP': r'C:\Temp',
            'TMP': r'C:\Temp',
            'USERPROFILE': r'C:\Users\tester',
            'NODE_OPTIONS': '--require /evil.js',
            'PYTHONPATH': '/evil',
            'PYTHONHOME': '/evil',
        }
        with patch('manager.os.name', 'nt'), patch.dict('os.environ', win_env, clear=True):
            env = self.m.environment()
        for key in ('SystemRoot', 'WINDIR', 'COMSPEC', 'PATHEXT', 'TEMP', 'TMP', 'USERPROFILE'):
            self.assertEqual(env[key], win_env[key])
        self.assertEqual(env['BLEWRIGHT_STDIN_SHUTDOWN'], '1')
        self.assertIn(r'C:\Windows\System32', env['PATH'])
        self.assertNotIn('NODE_OPTIONS', env)
        self.assertNotIn('PYTHONPATH', env)
        self.assertNotIn('PYTHONHOME', env)

    def test_esptool_command_resolution_precedence(self):
        runtime = Path(self.temp.name) / 'runtime'
        runtime.mkdir()
        py_bin = runtime / 'python'
        py_bin.write_text('', encoding='utf-8')
        m = Manager('.', self.temp.name, '/node', str(py_bin))

        with patch.dict('os.environ', {}, clear=False):
            os.environ.pop('BLEWRIGHT_ESPTOOL', None)
            with patch('manager.os.name', 'posix'), patch.object(sys, 'frozen', False, create=True):
                self.assertEqual(m.esptool_command(), [str(py_bin), '-m', 'esptool'])
            with patch('manager.os.name', 'posix'), patch.object(sys, 'frozen', True, create=True):
                self.assertEqual(m.esptool_command(), [str(py_bin), '--esptool'])

            posix_esptool = runtime / 'esptool'
            posix_esptool.write_text('#!/bin/sh\n', encoding='utf-8')
            posix_esptool.chmod(0o755)
            with patch('manager.os.name', 'posix'):
                self.assertEqual(m.esptool_command(), [str(posix_esptool)])

            win_esptool = runtime / 'esptool.exe'
            win_esptool.write_bytes(b'MZ')
            with patch('manager.os.name', 'nt'):
                self.assertEqual(m.esptool_command(), [str(win_esptool)])

            override = Path(self.temp.name) / 'custom-esptool'
            override.write_text('#!/bin/sh\n', encoding='utf-8')
            override.chmod(0o755)
            with patch.dict('os.environ', {'BLEWRIGHT_ESPTOOL': str(override)}):
                with patch('manager.os.name', 'posix'):
                    self.assertEqual(m.esptool_command(), [str(override)])
                with patch('manager.os.name', 'nt'):
                    self.assertEqual(m.esptool_command(), [str(override)])

    def test_entry_esptool_prefers_standalone_then_importlib(self):
        runtime = Path(self.temp.name) / 'runtime'
        runtime.mkdir()
        exe = runtime / 'BLEWrightRuntime'
        exe.write_text('', encoding='utf-8')
        standalone = runtime / ('esptool.exe' if os.name == 'nt' else 'esptool')
        standalone.write_text('#!/bin/sh\n', encoding='utf-8')
        standalone.chmod(0o755)

        with patch.object(sys, 'executable', str(exe)), patch('entry.subprocess.call', return_value=7) as call:
            with self.assertRaises(SystemExit) as ctx:
                entry.dispatch(['entry.py', '--esptool', 'chip_id'])
            self.assertEqual(ctx.exception.code, 7)
            call.assert_called_once_with([str(standalone), 'chip_id'])

        standalone.unlink()
        fake_mod = Mock()
        with patch.object(sys, 'executable', str(exe)), patch('entry.importlib.import_module', return_value=fake_mod) as imp:
            entry.dispatch(['entry.py', '--esptool', 'chip_id'])
            imp.assert_called_once_with('esptool')
            fake_mod.main.assert_called_once_with(['chip_id'])

    def test_entry_windows_system_account_rejected_for_android_helpers(self):
        with patch.object(entry, 'os', wraps=os) as mock_os:
            del mock_os.geteuid
            mock_os.name = 'nt'
            with patch.dict('os.environ', {'USERNAME': 'SYSTEM'}, clear=True):
                self.assertTrue(entry._is_privileged_user())
            with patch.dict('os.environ', {'USERNAME': 'developer'}, clear=True):
                self.assertFalse(entry._is_privileged_user())

    def test_acquire_lock_exclusive_behavior(self):
        lock_file = Path(self.temp.name) / 'sub' / 'manager.lock'
        handle = acquire_lock(lock_file)
        try:
            with self.assertRaises(OSError):
                acquire_lock(lock_file)
        finally:
            handle.close()
        reacquired = acquire_lock(lock_file)
        reacquired.close()

    def test_acquire_lock_windows_branch(self):
        lock_file = Path(self.temp.name) / 'win' / 'manager.lock'
        fake_msvcrt = types.SimpleNamespace(LK_NBLCK=1, locking=Mock())
        with patch('manager.os.name', 'nt'), patch.dict(sys.modules, {'msvcrt': fake_msvcrt}):
            handle = acquire_lock(lock_file)
            try:
                fake_msvcrt.locking.assert_called_once_with(handle.fileno(), 1, 1)
                self.assertEqual(lock_file.read_bytes(), b'\x00')
            finally:
                handle.close()

    def test_start_and_stop_cross_platform(self):
        proc = Mock()
        proc.pid = 4321
        proc.stdin = Mock()
        proc.stdout = Mock()
        proc.stdout.readline.return_value = b''
        proc.wait.side_effect = [subprocess.TimeoutExpired('node', 7), 0]
        with patch('manager.os.name', 'posix'), patch('manager.subprocess.Popen', return_value=proc) as popen, patch('manager.os.killpg', create=True) as killpg:
            self.m.start()
            self.assertEqual(popen.call_args.kwargs['stdin'], subprocess.PIPE)
            self.assertTrue(popen.call_args.kwargs['start_new_session'])
            self.m.stop()
            proc.stdin.close.assert_called_once()
            proc.send_signal.assert_called_once()
            killpg.assert_called_once()

        proc2 = Mock()
        proc2.pid = 9876
        proc2.stdin = Mock()
        proc2.stdout = Mock()
        proc2.stdout.readline.return_value = b''
        proc2.wait.side_effect = [subprocess.TimeoutExpired('node', 7), 0]
        with patch('manager.os.name', 'nt'), patch('manager.subprocess.Popen', return_value=proc2) as popen, patch('manager.subprocess.run') as run_cmd:
            self.m.start()
            self.assertEqual(popen.call_args.kwargs['stdin'], subprocess.PIPE)
            self.assertIn('creationflags', popen.call_args.kwargs)
            self.m.stop()
            proc2.stdin.close.assert_called_once()
            proc2.send_signal.assert_not_called()
            run_cmd.assert_called_once()
            self.assertEqual(run_cmd.call_args.args[0], ['taskkill', '/F', '/T', '/PID', '9876'])
            proc2.kill.assert_called_once()

    def test_maintenance_timeout_kills_process_tree_cross_platform(self):
        self.m.root = Path(self.temp.name)
        for plat in ('posix', 'nt'):
            with self.subTest(platform=plat):
                proc = Mock()
                proc.pid = 5555
                proc.poll.return_value = None
                with patch('manager.os.name', plat), \
                     patch('manager.ports', side_effect=[[{'serial': 'NEW', 'path': '/new'}], [{'serial': 'NEW', 'path': '/new'}]]), \
                     patch.object(self.m, 'stop'), \
                     patch('manager.subprocess.Popen', return_value=proc), \
                     patch('manager.time.monotonic', side_effect=[0, 121]), \
                     patch('manager.os.killpg', create=True) as killpg, \
                     patch('manager.subprocess.run') as run_cmd:
                    with self.assertRaises(RuntimeError):
                        self.m.maintenance('restart', 'NEW')
                if plat == 'posix':
                    killpg.assert_called_once()
                    run_cmd.assert_not_called()
                else:
                    run_cmd.assert_called_once()
                    self.assertEqual(run_cmd.call_args.args[0], ['taskkill', '/F', '/T', '/PID', '5555'])
                    proc.kill.assert_called_once()

    def test_config_survives_manager_restart(self):
        self.m.config = validate_config({'serial': 'S3'})
        self.m.persist()
        again = Manager('.', self.temp.name, '/node', '/python')
        self.assertEqual(again.config['serial'], 'S3')

    def test_readonly_snapshot_does_not_disclose_target_identity(self):
        self.m.config['allow'] = {'nonce': '12345678'}
        self.assertNotIn('allow', self.m.snapshot()['config'])


class ControlBoundaryTests(unittest.TestCase):
    @unittest.skipUnless(
        hasattr(socket, 'AF_UNIX') and hasattr(socketserver, 'ThreadingUnixStreamServer'),
        'POSIX Unix socket test',
    )
    def test_unprivileged_peer_can_observe_but_cannot_mutate(self):
        from manager import Handler, Server

        with tempfile.TemporaryDirectory() as directory, patch('manager.admin_peer', return_value=False), patch('manager.ports', return_value=[]):
            m = Manager('.', directory, '/node', '/python')
            path = str(Path(directory) / 'control.sock')
            server = Server(path, Handler)
            server.manager = m
            thread = threading.Thread(target=server.serve_forever)
            thread.start()

            def req(q):
                with socket.socket(socket.AF_UNIX) as client:
                    client.connect(path)
                    client.sendall((json.dumps(q) + '\n').encode())
                    return json.loads(client.makefile('rb').readline())

            try:
                self.assertTrue(req({'apiVersion': 1, 'action': 'status'})['ok'])
                self.assertFalse(req({'apiVersion': 1, 'action': 'start'})['ok'])
                self.assertTrue(m.commands.empty())
                self.assertFalse(req({'apiVersion': 2, 'action': 'status'})['ok'])
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def test_handle_control_line_auth_and_protocol(self):
        with tempfile.TemporaryDirectory() as directory, patch('manager.ports', return_value=[]):
            m = Manager('.', directory, '/node', '/python')
            resp, action = handle_control_line(m, b'{"apiVersion":1,"action":"status"}\n', is_admin=False)
            self.assertTrue(resp['ok'])
            self.assertEqual(action, 'status')
            self.assertEqual(resp['result']['apiVersion'], 1)

            for mut in ('start', 'stop', 'restart', 'flash', 'shutdown', 'configure'):
                raw = (json.dumps({'apiVersion': 1, 'action': mut}) + '\n').encode()
                resp, action = handle_control_line(m, raw, is_admin=False)
                self.assertFalse(resp['ok'])
                self.assertEqual(action, mut)
                self.assertIn('管理员', resp['error'])
            self.assertTrue(m.commands.empty())

            resp, action = handle_control_line(m, b'{"apiVersion":1,"action":"start"}\n', is_admin=True)
            self.assertTrue(resp['ok'])
            self.assertEqual(action, 'start')
            self.assertEqual(resp['result'], {'accepted': True})
            self.assertEqual(m.commands.get_nowait()['action'], 'start')
            m.status['busy'] = False

            def finish_shutdown():
                cmd = m.commands.get(timeout=2)
                self.assertEqual(cmd['action'], 'shutdown')
                m.shutdown_done.set()

            t = threading.Thread(target=finish_shutdown)
            t.start()
            resp, action = handle_control_line(m, b'{"apiVersion":1,"action":"shutdown"}\n', is_admin=True)
            t.join()
            self.assertTrue(resp['ok'])
            self.assertEqual(action, 'shutdown')
            self.assertEqual(resp['result'], {'stopped': True})

            for bad in (b'{"apiVersion":2,"action":"status"}\n', b'{"apiVersion":1}', b'{not-json\n', b'x' * 16385 + b'\n'):
                resp, _ = handle_control_line(m, bad, is_admin=True)
                self.assertFalse(resp['ok'])

    def test_existing_client_ports_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            m = Manager('.', directory, '/node', '/python')
            self.assertEqual(m.effective_port, 8876)
            m.config['mode'] = 'esp32-scan'
            self.assertEqual(m.effective_port, 8766)
            m.config['mode'] = 'esp32-controlled'
            self.assertEqual(m.effective_port, 8876)
            m.rpc_port = 18765
            self.assertEqual(m.effective_port, 18765)


if __name__ == '__main__':
    unittest.main()
