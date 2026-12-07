import ctypes
import lzma
import os
import shutil
import sys
import tempfile
from pathlib import Path
import types
import unittest
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'android/launcher'))
import auto_connect
from auto_connect import Supervisor
import platform_support

SERVICE = (8876, 'esp32')
class AutoTests(unittest.TestCase):
    def setUp(self):
        self.android = Mock()
        self.android.devices.return_value = ['emulator-5554']
        self.android.boot.return_value = 'boot1'
        self.android.pid.return_value = None
        self.clock = 0
        self.children = []
        def launch(*args):
            p = Mock(); p.alive.return_value = True
            p.ready = False; p.detach_reason = 'process-terminated'; p.detached = p.rpc_lost = False; p.error = None
            self.children.append(p); return p
        self.factory = Mock(side_effect=launch)
        self.s = Supervisor(self.android, self.factory, lambda: self.clock)
    def test_wait_without_hardware_never_starts_or_prepares(self):
        self.s.tick(None)
        self.android.prepare.assert_not_called(); self.factory.assert_not_called()
    def test_start_once_and_report_ready(self):
        self.s.tick(SERVICE); self.children[0].ready = True
        self.assertEqual(self.s.tick(SERVICE)['emulator-5554'], '蓝牙已接通')
        self.factory.assert_called_once_with('emulator-5554', *SERVICE)
        self.android.prepare.assert_called_once()
    def test_reopen_app_after_exit(self):
        self.s.tick(SERVICE)
        p = self.children[0]; p.alive.return_value = False; p.detached = True; p.ready = True
        self.s.tick(SERVICE); self.clock = 3; self.s.tick(SERVICE)
        self.assertEqual(len(self.children), 1)
        self.android.pid.return_value = '200'
        self.s.tick(SERVICE); self.assertEqual(len(self.children), 2)
    def test_disconnect_then_recover_without_replaying_commands(self):
        self.s.tick(SERVICE); self.s.tick(None)
        self.children[0].stop.assert_called_once()
        self.s.tick(SERVICE); self.assertEqual(len(self.children), 2)
    def test_rpc_loss_cleanup_detach_still_resumes(self):
        self.s.tick(SERVICE)
        p = self.children[0]; p.alive.return_value = False; p.detached = p.rpc_lost = True; p.ready = True
        self.s.tick(SERVICE); self.clock = 6; self.s.tick(SERVICE)
        self.assertEqual(len(self.children), 2)
    def test_debug_server_loss_reprepares_and_resumes(self):
        self.s.tick(SERVICE)
        p = self.children[0]; p.alive.return_value = False; p.detached = True
        p.ready = True; p.detach_reason = 'connection-terminated'
        self.s.tick(SERVICE); self.clock = 6; self.s.tick(SERVICE)
        self.assertEqual(self.android.prepare.call_count, 2)
        self.assertEqual(len(self.children), 2)
    def fail_setup(self, leftover=None):
        self.s.tick(SERVICE)
        child = self.children[0]
        child.alive.return_value = False
        child.error = 'BLEWright failed: unexpectedly timed out while waiting for app to launch'
        self.android.pid.return_value = leftover
        self.s.tick(SERVICE)

    def test_launch_timeout_never_retries_on_timer_or_service_flap(self):
        self.fail_setup()
        for service in (SERVICE, None, SERVICE, (8877, 'esp32-controlled'), SERVICE):
            self.clock += 60
            message = self.s.tick(service)['emulator-5554']
            self.assertIn('已停止自动重试', message)
            self.assertIn('timed out', message)
        self.assertEqual(len(self.children), 1)

    def test_failed_leftover_process_does_not_count_as_user_reopen(self):
        self.fail_setup('200')
        self.clock = 60
        self.s.tick(SERVICE)
        self.assertEqual(len(self.children), 1)
        self.android.pid.return_value = '201'
        self.s.tick(SERVICE)
        self.assertEqual(len(self.children), 2)
        self.assertEqual(self.android.prepare.call_count, 2)

    def test_manual_reopen_can_recover_but_second_failure_latches_again(self):
        self.fail_setup()
        self.android.pid.return_value = '201'
        self.s.tick(SERVICE)
        self.assertEqual(len(self.children), 2)
        self.children[1].alive.return_value = False
        self.s.tick(SERVICE)
        self.clock = 600
        self.s.tick(SERVICE)
        self.assertEqual(len(self.children), 2)

    def test_new_boot_allows_recovery_after_setup_failure(self):
        self.fail_setup()
        self.android.boot.return_value = 'boot2'
        self.s.tick(SERVICE)
        self.assertEqual(len(self.children), 2)

    def test_repeated_rpc_loss_stops_even_when_each_launch_reports_ready(self):
        self.s.tick(SERVICE)
        for index in range(2):
            p = self.children[index]
            p.ready = True; p.rpc_lost = True; p.alive.return_value = False
            self.s.tick(SERVICE)
            self.clock += 6
            self.s.tick(SERVICE)
        self.assertTrue(self.s.slots['emulator-5554'].failed)
        self.clock += 120
        self.s.tick(SERVICE)
        self.assertEqual(len(self.children), 2)

    def test_stable_recovery_restores_future_reconnect_budget(self):
        self.s.tick(SERVICE)
        p = self.children[0]
        p.ready = True; p.rpc_lost = True; p.alive.return_value = False
        self.s.tick(SERVICE); self.clock = 6; self.s.tick(SERVICE)
        p = self.children[1]; p.ready = True
        self.s.tick(SERVICE); self.clock += 61; self.s.tick(SERVICE)
        p.rpc_lost = True; p.alive.return_value = False
        self.s.tick(SERVICE); self.clock += 6; self.s.tick(SERVICE)
        self.assertEqual(len(self.children), 3)

    def test_reboot_reinitializes_even_with_same_emulator_serial(self):
        self.s.tick(SERVICE); self.android.boot.return_value = 'boot2'; self.s.tick(SERVICE)
        self.children[0].stop.assert_called_once()
        self.assertEqual(self.android.prepare.call_count, 2)
    def test_offline_cleans_up_and_replug_starts(self):
        self.s.tick(SERVICE); self.android.devices.return_value = []; self.s.tick(SERVICE)
        self.children[0].stop.assert_called_once()
        self.assertFalse(self.s.slots)
        self.android.devices.return_value = ['emulator-5554']; self.s.tick(SERVICE)
        self.assertEqual(len(self.children), 2)
    def test_configuration_change_reconnects(self):
        self.s.tick(SERVICE); self.s.tick((8877, 'esp32-controlled'))
        self.children[0].stop.assert_called_once()
        self.factory.assert_called_with('emulator-5554', 8877, 'esp32-controlled')
    def test_prepare_error_is_rate_limited(self):
        self.android.prepare.side_effect = RuntimeError('unsupported')
        self.assertIn('unsupported', self.s.tick(SERVICE)['emulator-5554'])
        self.s.tick(SERVICE); self.android.prepare.assert_called_once()
        self.factory.assert_not_called()
    def test_multiple_emulators_are_independent(self):
        self.android.devices.return_value = ['emulator-5554', 'emulator-5556']
        self.s.tick(SERVICE); self.assertEqual(len(self.children), 2)
        self.s.close()
        for p in self.children: p.stop.assert_called_once()

class PollTests(unittest.TestCase):
    def test_status_timeout_does_not_stop_or_relaunch_existing_session(self):
        from auto_connect import poll_workstation
        supervisor = Mock()
        with patch('auto_connect.status', side_effect=TimeoutError('timed out')):
            self.assertIn('保留现有会话', poll_workstation(supervisor))
        supervisor.tick.assert_not_called()

    def test_confirmed_unavailable_service_still_closes_session(self):
        from auto_connect import poll_workstation
        supervisor = Mock(); supervisor.tick.return_value = {}
        with patch('auto_connect.status', return_value={}), patch('auto_connect.endpoint', side_effect=ValueError('stopped')):
            poll_workstation(supervisor)
        supervisor.tick.assert_called_once_with(None)

class DiscoveryTests(unittest.TestCase):
    def test_only_online_emulator_serials_are_considered(self):
        from auto_connect import Android
        a = Android(); a.call = Mock(return_value='List of devices attached\n7c2d90b5\tdevice\nemulator-5554\tdevice\nemulator-5556\toffline\n')
        self.assertEqual(a.devices(), ['emulator-5554'])

def make_elf(machine):
    return b'\x7fELF' + b'\x00' * 14 + machine.to_bytes(2, 'little')


class PreparationTests(unittest.TestCase):
    def test_unsupported_targets_never_start_debug_service(self):
        from auto_connect import Android
        baseline = {'ro.kernel.qemu':'1', 'sys.boot_completed':'1', 'ro.build.version.sdk':'35', 'ro.product.cpu.abi':'arm64-v8a', 'ro.debuggable':'1'}
        for change in ({'ro.kernel.qemu':'0'}, {'ro.build.version.sdk':'34'}, {'ro.product.cpu.abi':'x86'}, {'ro.product.cpu.abi':'armeabi-v7a'}, {'ro.debuggable':'0'}):
            with self.subTest(change=change):
                values = {**baseline, **change}
                a = Android(); a.call = Mock(side_effect=lambda *args, **kwargs: values.get(args[-1], ''))
                with self.assertRaises(RuntimeError) as ctx: a.prepare('emulator-5554')
                if 'ro.product.cpu.abi' in change or 'ro.build.version.sdk' in change:
                    self.assertIn('ARM64 或 x86_64', str(ctx.exception))
                self.assertTrue(all('root' not in call.args and 'push' not in call.args for call in a.call.call_args_list))

    def test_jailed_enumeration_is_not_mistaken_for_running_debug_server(self):
        from auto_connect import Android
        import frida
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'repo'
            state = Path(tmp) / 'state'
            (root / 'dist').mkdir(parents=True)
            (root / 'dist/frida-server-arm64').write_bytes(make_elf(183))
            a = Android(); started = False
            def call(*args, **kwargs):
                nonlocal started
                tail = args[2:]
                if tail == ('shell', 'getprop', 'ro.kernel.qemu'): return '1'
                if tail == ('shell', 'getprop', 'sys.boot_completed'): return '1'
                if tail == ('shell', 'getprop', 'ro.build.version.sdk'): return '35'
                if tail == ('shell', 'getprop', 'ro.product.cpu.abi'): return 'arm64-v8a'
                if tail == ('shell', 'getprop', 'ro.debuggable'): return '1'
                if tail == ('shell', 'pidof', 'blewright-frida-server'): return '100' if started else ''
                if tail == ('shell', 'id', '-u'): return '0'
                if tail == ('shell', '/data/local/tmp/blewright-frida-server', '--version'): return frida.__version__
                if tail == ('shell', 'pm', 'path', 'space.nomoloop.blewright.explorer'): return 'package:/app.apk'
                if len(tail) == 2 and tail[0] == 'shell' and '</dev/null' in tail[1]: started = True
                return ''
            a.call = Mock(side_effect=call)
            with patch.object(auto_connect, 'ROOT', root), \
                 patch.object(auto_connect, 'STATE', state), \
                 patch('frida.get_device') as get:
                # This call would succeed even without a server on jailed Android.
                get.return_value.enumerate_processes.return_value = []
                a.prepare('emulator-5554')
            self.assertTrue(started)
            a.call.assert_any_call('-s', 'emulator-5554', 'root')
            get.assert_called_once()

    def test_prepare_supports_arm64_and_x86_64_and_pushes_matching_frida_server(self):
        from auto_connect import Android
        import frida
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'repo'
            state = Path(tmp) / 'state'
            (root / 'dist').mkdir(parents=True)
            arm64_server = root / 'dist/frida-server-arm64'
            x64_server = root / 'dist/frida-server-x86_64'
            arm64_server.write_bytes(make_elf(183))
            x64_server.write_bytes(make_elf(62))
            for abi, expected_server in (('arm64-v8a', arm64_server), ('x86_64', x64_server)):
                with self.subTest(abi=abi):
                    a = Android(); started = False
                    def call(*args, **kwargs):
                        nonlocal started
                        tail = args[2:]
                        if tail == ('shell', 'getprop', 'ro.kernel.qemu'): return '1'
                        if tail == ('shell', 'getprop', 'sys.boot_completed'): return '1'
                        if tail == ('shell', 'getprop', 'ro.build.version.sdk'): return '35'
                        if tail == ('shell', 'getprop', 'ro.product.cpu.abi'): return abi
                        if tail == ('shell', 'getprop', 'ro.debuggable'): return '1'
                        if tail == ('shell', 'pidof', 'blewright-frida-server'): return '100' if started else ''
                        if tail == ('shell', 'id', '-u'): return '0'
                        if tail == ('shell', '/data/local/tmp/blewright-frida-server', '--version'): return frida.__version__
                        if tail == ('shell', 'pm', 'path', 'space.nomoloop.blewright.explorer'): return 'package:/app.apk'
                        if len(tail) == 2 and tail[0] == 'shell' and '</dev/null' in tail[1]: started = True
                        return ''
                    a.call = Mock(side_effect=call)
                    with patch.object(auto_connect, 'ROOT', root), \
                         patch.object(auto_connect, 'STATE', state), \
                         patch('frida.get_device') as get:
                        get.return_value.enumerate_processes.return_value = []
                        a.prepare('emulator-5554')
                    a.call.assert_any_call('-s', 'emulator-5554', 'push', str(expected_server), '/data/local/tmp/blewright-frida-server', timeout=30)


class PlatformSupportTests(unittest.TestCase):
    def test_verify_elf_abi_valid_mismatch_and_invalid(self):
        arm64_elf = make_elf(183)
        x64_elf = make_elf(62)
        self.assertTrue(platform_support.verify_elf_abi(arm64_elf, 'arm64-v8a'))
        self.assertFalse(platform_support.verify_elf_abi(arm64_elf, 'x86_64'))
        self.assertTrue(platform_support.verify_elf_abi(x64_elf, 'x86_64'))
        self.assertFalse(platform_support.verify_elf_abi(x64_elf, 'arm64-v8a'))
        self.assertFalse(platform_support.verify_elf_abi(b'not-elf' * 4, 'arm64-v8a'))
        self.assertFalse(platform_support.verify_elf_abi(arm64_elf[:19], 'arm64-v8a'))
        self.assertFalse(platform_support.verify_elf_abi(arm64_elf, 'x86'))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'bin'
            path.write_bytes(x64_elf)
            self.assertTrue(platform_support.verify_elf_abi(path, 'x86_64'))
            self.assertFalse(platform_support.verify_elf_abi(path, 'arm64-v8a'))
            self.assertFalse(platform_support.verify_elf_abi(Path(tmp) / 'missing', 'x86_64'))

    def test_resolve_frida_server_skips_mismatched_and_decompresses_xz(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            cache = Path(tmp) / 'cache'
            (repo / 'android/tools').mkdir(parents=True)
            (repo / 'dist').mkdir(parents=True)
            # Wrong-arch binary at higher-priority path must be skipped.
            (repo / 'android/tools/frida-server-x86_64').write_bytes(make_elf(183))
            (repo / 'dist/frida-server').write_bytes(make_elf(183))
            payload = make_elf(62) + b'x86_64-payload'
            (repo / 'dist/frida-server-x86_64.xz').write_bytes(lzma.compress(payload))

            resolved_x64 = platform_support.resolve_frida_server(repo, 'x86_64', temp_dir=cache)
            self.assertEqual(resolved_x64.parent, cache)
            self.assertEqual(resolved_x64.read_bytes(), payload)

            resolved_arm = platform_support.resolve_frida_server(repo, 'arm64-v8a', temp_dir=cache)
            self.assertEqual(resolved_arm, repo / 'dist/frida-server')

            # Remove x86_64 candidate and put mismatched .xz instead -> must fail clearly.
            (repo / 'dist/frida-server-x86_64.xz').unlink()
            (repo / 'dist/frida-server.xz').write_bytes(lzma.compress(make_elf(183)))
            with self.assertRaisesRegex(RuntimeError, 'x86_64.*frida-server'):
                platform_support.resolve_frida_server(repo, 'x86_64', temp_dir=cache)

    def test_sdk_adb_java_and_tool_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sdk = root / 'sdk'
            bt = sdk / 'build-tools/36.0.0'
            pt = sdk / 'platform-tools'
            jdk = root / 'jdk'
            (jdk / 'bin').mkdir(parents=True)
            bt.mkdir(parents=True)
            pt.mkdir(parents=True)
            (bt / 'd8').write_text('')
            (bt / 'd8.bat').write_text('')
            (bt / 'aapt2.exe').write_text('')
            (bt / 'aapt2').write_text('')
            (jdk / 'bin/javac').write_text('')
            (jdk / 'bin/javac.exe').write_text('')
            (pt / 'adb').write_text('')
            (pt / 'adb.exe').write_text('')

            with patch.dict(os.environ, {'ANDROID_SDK_ROOT': str(sdk), 'ANDROID_HOME': str(root / 'other')}, clear=False):
                self.assertEqual(platform_support.sdk_root(), sdk)
            with patch.dict(os.environ, {'ANDROID_SDK_ROOT': '', 'ANDROID_HOME': str(sdk)}, clear=False):
                self.assertEqual(platform_support.sdk_root(), sdk)
            with patch.dict(os.environ, {'ANDROID_SDK_ROOT': '', 'ANDROID_HOME': '', 'LOCALAPPDATA': str(root / 'local')}, clear=False), \
                 patch.object(platform_support, 'is_windows', return_value=True):
                self.assertEqual(platform_support.sdk_root(), root / 'local/Android/Sdk')
            with patch.dict(os.environ, {'ANDROID_SDK_ROOT': str(sdk), 'ANDROID_HOME': ''}, clear=False), \
                 patch.object(platform_support, 'is_windows', return_value=True):
                self.assertEqual(platform_support.adb_executable(root), str(pt / 'adb.exe'))
                self.assertEqual(platform_support.build_tool(sdk, '36.0.0', 'd8').name, 'd8.bat')
                self.assertEqual(platform_support.build_tool(sdk, '36.0.0', 'aapt2').name, 'aapt2.exe')
                self.assertEqual(platform_support.jdk_tool('javac', jdk).name, 'javac.exe')
                # Bundled adb.exe overrides SDK platform-tools.
                (root / 'android/tools').mkdir(parents=True)
                bundled_win = root / 'android/tools/adb.exe'
                bundled_win.write_text('')
                self.assertEqual(platform_support.adb_executable(root), str(bundled_win))
                bundled_win.unlink()

            with patch.dict(os.environ, {'ANDROID_SDK_ROOT': str(sdk), 'ANDROID_HOME': ''}, clear=False), \
                 patch.object(platform_support, 'is_windows', return_value=False):
                self.assertEqual(platform_support.adb_executable(root), str(pt / 'adb'))
                self.assertEqual(platform_support.build_tool(sdk, '36.0.0', 'd8').name, 'd8')
                self.assertEqual(platform_support.jdk_tool('javac', jdk).name, 'javac')
                bundled_posix = root / 'android/tools/adb'
                bundled_posix.write_text('')
                self.assertEqual(platform_support.adb_executable(root), str(bundled_posix))
                bundled_posix.unlink()

            with patch.dict(os.environ, {'ANDROID_SDK_ROOT': str(root / 'missing-sdk'), 'ANDROID_HOME': ''}, clear=False), \
                 patch.object(platform_support, 'is_windows', return_value=False), \
                 patch.object(platform_support.shutil, 'which', return_value='/usr/local/bin/adb'):
                self.assertEqual(platform_support.adb_executable(root), '/usr/local/bin/adb')

            with patch.dict(os.environ, {'JAVA_HOME': '', 'PATH': ''}, clear=False), \
                 patch.object(platform_support, 'is_windows', return_value=False), \
                 patch.object(platform_support.sys, 'platform', 'linux'), \
                 patch.object(platform_support.shutil, 'which', return_value=str(jdk / 'bin/javac')):
                self.assertEqual(platform_support.java_home(), jdk)

    def test_state_endpoint_user_lock_and_parent_alive(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {'LOCALAPPDATA': tmp}, clear=False), \
                 patch.object(platform_support, 'is_windows', return_value=True):
                self.assertEqual(platform_support.user_state_dir(), Path(tmp) / 'BLEWright/android')
                self.assertEqual(platform_support.default_control_endpoint(), r'\\.\pipe\blewright-control')
            with patch.object(platform_support, 'is_windows', return_value=False), \
                 patch.object(platform_support.sys, 'platform', 'darwin'):
                self.assertEqual(platform_support.user_state_dir(), Path.home() / 'Library/Application Support/BLEWright/android')
                self.assertEqual(platform_support.default_control_endpoint(), '/var/run/blewright/control.sock')

            with patch.object(platform_support, 'is_windows', return_value=True), \
                 patch.dict(os.environ, {'USERNAME': 'SYSTEM'}, clear=False):
                with self.assertRaises(SystemExit):
                    platform_support.ensure_non_service_user()

            with patch.object(platform_support, 'is_windows', return_value=False), \
                 patch.object(platform_support.os, 'geteuid', return_value=0, create=True):
                with self.assertRaises(SystemExit):
                    platform_support.ensure_non_service_user()

            lock_path = Path(tmp) / 'auto.lock'
            first = platform_support.try_lock_file(lock_path)
            self.assertIsNotNone(first)
            try:
                self.assertIsNone(platform_support.try_lock_file(lock_path))
            finally:
                first.close()
            reacquired = platform_support.try_lock_file(lock_path)
            self.assertIsNotNone(reacquired)
            reacquired.close()

            kernel32 = Mock()
            kernel32.OpenProcess.return_value = 99
            kernel32.WaitForSingleObject.return_value = 0x00000102
            fake_windll = types.SimpleNamespace(kernel32=kernel32)
            with patch.object(platform_support, 'is_windows', return_value=True), \
                 patch.object(ctypes, 'windll', fake_windll, create=True):
                self.assertTrue(platform_support.parent_alive(1234))
                kernel32.CloseHandle.assert_called_once_with(99)
                kernel32.WaitForSingleObject.return_value = 0
                self.assertFalse(platform_support.parent_alive(1234))

if __name__ == '__main__': unittest.main()
