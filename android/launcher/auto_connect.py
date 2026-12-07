"""Per-user emulator supervisor. Reuses run.py; never runs as a root BLE service."""
import argparse
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER_DIR = str(Path(__file__).resolve().parent)
EXPLORER_DIR = str(ROOT / 'android/explorer')
for path in (EXPLORER_DIR, LAUNCHER_DIR):
    if path not in sys.path:
        sys.path.insert(0, path)

from platform_support import (
    SUPPORTED_ABIS,
    adb_executable,
    ensure_non_service_user,
    parent_alive,
    resolve_frida_server,
    terminate_process_tree,
    try_lock_file,
    user_state_dir,
)
from run_workstation import status, endpoint

PACKAGE = 'space.nomoloop.blewright.explorer'
STATE = user_state_dir()


def adb_path():
    return adb_executable(ROOT)


class Android:
    def __init__(self):
        self.adb = adb_path()

    def call(self, *args, timeout=15, check=True):
        p = subprocess.run([self.adb, *args], capture_output=True, text=True, timeout=timeout)
        if check and p.returncode:
            raise RuntimeError((p.stderr or p.stdout).strip()[-400:])
        return p.stdout.strip()

    def devices(self):
        # USB phones are excluded before even querying a device property.
        return [line.split()[0] for line in self.call('devices').splitlines()
                if re.fullmatch(r'emulator-\d+\s+device', line.strip())]

    def boot(self, serial):
        return self.call('-s', serial, 'shell', 'cat', '/proc/sys/kernel/random/boot_id')

    def pid(self, serial):
        value = self.call('-s', serial, 'shell', 'pidof', PACKAGE, check=False)
        return value.split()[0] if value else None

    def prepare(self, serial):
        def shell(*args): return self.call('-s', serial, 'shell', *args)
        if shell('getprop', 'ro.kernel.qemu') != '1':
            raise RuntimeError('仅支持安卓模拟器，不操作真机')
        if shell('getprop', 'sys.boot_completed') != '1':
            raise RuntimeError('等待模拟器启动完成')
        sdk = shell('getprop', 'ro.build.version.sdk')
        abi = shell('getprop', 'ro.product.cpu.abi')
        if sdk != '35' or abi not in SUPPORTED_ABIS:
            raise RuntimeError('请使用 Android 15 / API 35 的 ARM64 或 x86_64 模拟器')
        if shell('getprop', 'ro.debuggable') != '1':
            raise RuntimeError('当前镜像不支持调试；请使用可调试的 AOSP / Google APIs 镜像')
        import frida
        remote = '/data/local/tmp/blewright-frida-server'
        # Frida can enumerate a jailed Android without its server; that is not
        # evidence that process injection is available after an emulator reboot.
        running = self.call('-s', serial, 'shell', 'pidof', 'blewright-frida-server', check=False)
        if not running:
            self.call('-s', serial, 'root')
            self.call('-s', serial, 'wait-for-device', timeout=20)
            if shell('id', '-u') != '0':
                raise RuntimeError('模拟器未允许调试服务启动')
            source = resolve_frida_server(ROOT, abi, STATE)
            self.call('-s', serial, 'push', str(source), remote, timeout=30)
            shell('chmod', '755', remote)
            if shell(remote, '--version') != frida.__version__:
                raise RuntimeError('模拟器调试组件版本不匹配')
            shell(f'{remote} </dev/null >/data/local/tmp/blewright-frida.log 2>&1 &')
        elif shell(remote, '--version') != frida.__version__:
            raise RuntimeError('模拟器已有其它版本的调试组件，请重启模拟器后重试')
        deadline = time.monotonic() + 10
        while True:
            try:
                if not self.call('-s', serial, 'shell', 'pidof', 'blewright-frida-server', check=False):
                    raise RuntimeError('模拟器调试服务未运行')
                device = frida.get_device(serial, timeout=2)
                device.enumerate_processes(); break
            except Exception:
                if time.monotonic() >= deadline: raise RuntimeError('模拟器调试服务未就绪')
                time.sleep(.3)
        installed = self.call('-s', serial, 'shell', 'pm', 'path', PACKAGE, check=False)
        if not installed.startswith('package:'):
            apk = ROOT / 'dist/android/explorer/blewright-explorer.apk'
            self.call('-s', serial, 'install', str(apk), timeout=60)


class Launch:
    def __init__(self, serial, port, backend):
        self.ready = False
        self.detached = False
        self.detach_reason = None
        self.rpc_lost = False
        self.pid = None
        self.error = None
        prefix = [sys.executable, '--android-run'] if getattr(sys, 'frozen', False) else [sys.executable, str(ROOT / 'android/launcher/run.py')]
        env = {
            **os.environ,
            'PATH': str(Path(adb_path()).parent) + os.pathsep + os.environ.get('PATH', os.defpath),
            'PYTHONIOENCODING': 'utf-8',
        }
        self.process = subprocess.Popen(prefix + ['--serial', serial, '--package', PACKAGE,
            '--rpc-port', str(port), '--require-backend', backend], env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding='utf-8', errors='replace', start_new_session=True)
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.process.stdout:
            try: msg = json.loads(line)
            except ValueError:
                if line.startswith('BLEWright failed:'): self.error = line.strip()[:300]
                continue
            if msg.get('event') == 'appLaunched': self.pid = str(msg['pid'])
            if msg.get('event') == 'sessionDetached':
                self.detached = True
                self.detach_reason = msg.get('reason')
            if msg.get('event') == 'rpcDisconnected': self.rpc_lost = True
            if msg.get('payload', {}).get('event') == 'ready': self.ready = True

    def alive(self): return self.process.poll() is None

    def stop(self):
        if self.alive():
            terminate_process_tree(self.process, timeout=6)
        if self.process.stdout:
            self.process.stdout.close()


class Slot:
    def __init__(self, boot):
        self.boot = boot
        self.prepared = False
        self.launch = None
        self.resume = True
        self.retry = 0
        self.message = '正在准备模拟器'
        self.endpoint = None
        self.failed = False
        self.failed_pid = None
        self.recovery_used = False
        self.connected_since = None


class Supervisor:
    def __init__(self, android=None, factory=Launch, now=time.monotonic):
        self.android = android or Android()
        self.factory, self.now = factory, now
        self.slots = {}

    def tick(self, service):
        devices = self.android.devices()
        for serial in list(self.slots):
            if serial not in devices:
                slot = self.slots.pop(serial)
                if slot.launch: slot.launch.stop()
        for serial in devices:
            try:
                boot = self.android.boot(serial)
                slot = self.slots.get(serial)
                if slot and slot.boot != boot:
                    if slot.launch: slot.launch.stop()
                    slot = None
                if slot is None: slot = self.slots[serial] = Slot(boot)
                if slot.launch and (not service or service != slot.endpoint):
                    slot.launch.stop(); slot.launch = None; slot.resume = True
                # A setup failure is latched: timers and backend flapping must not
                # launch the app again. Only a new user-opened process or emulator
                # boot can authorize another attempt. Remember leftover failed PIDs.
                if slot.failed:
                    current_pid = self.android.pid(serial)
                    if not current_pid or current_pid == slot.failed_pid:
                        continue
                    slot.failed = False
                    slot.resume = True
                    slot.prepared = False
                    slot.recovery_used = False
                if not service:
                    slot.message = '等待蓝牙工作站就绪'; continue
                if slot.launch:
                    if slot.launch.alive():
                        if slot.launch.ready:
                            if slot.connected_since is None: slot.connected_since = self.now()
                            if self.now() - slot.connected_since >= 60: slot.recovery_used = False
                        slot.message = '蓝牙已接通' if slot.launch.ready else '正在连接蓝牙'
                        continue
                    # App exit waits for an explicit user reopen. RPC loss resumes
                    # a fresh app after service recovery, without replaying any BLE call.
                    setup_failed = not slot.launch.ready
                    slot.resume = not setup_failed and (slot.launch.rpc_lost or not slot.launch.detached
                                   or slot.launch.detach_reason != 'process-terminated')
                    repeated_loss = slot.resume and slot.recovery_used
                    if slot.resume:
                        slot.prepared = False
                        slot.recovery_used = True
                    slot.message = slot.launch.error or '等待重新打开 BLEExplorer'
                    slot.launch.stop(); slot.launch = None
                    if setup_failed or repeated_loss:
                        slot.resume = False
                        slot.failed = True
                        slot.failed_pid = self.android.pid(serial)
                        reason = slot.message if setup_failed else '连接短时间内连续中断，请检查工作站和电脑负载。'
                        slot.message = '自动连接失败，已停止自动重试；请关闭并重新打开 BLEExplorer，若仍失败请冷启动模拟器。' + reason
                        continue
                    slot.retry = self.now() + (2 if not slot.resume else 5)
                if self.now() < slot.retry: continue
                if not slot.prepared:
                    self.android.prepare(serial); slot.prepared = True
                if slot.resume or self.android.pid(serial):
                    if not slot.resume: slot.recovery_used = False
                    slot.endpoint = service
                    slot.connected_since = None
                    slot.launch = self.factory(serial, *service)
                    slot.resume = False
                    slot.message = '正在连接蓝牙'
            except Exception as error:
                slot = self.slots.setdefault(serial, Slot(''))
                slot.message = str(error)[:300]
                slot.retry = self.now() + 10
        return {serial: slot.message for serial, slot in self.slots.items()}

    def close(self):
        for slot in self.slots.values():
            if slot.launch: slot.launch.stop()


def poll_workstation(supervisor):
    # Failure to read management state is not proof that BLE is disconnected.
    # Keep existing sessions untouched until a real snapshot confirms a change.
    try:
        snapshot = status()
    except Exception as error:
        return '暂时无法读取工作站状态，保留现有会话：' + str(error)[:200]
    try: service = endpoint(snapshot)
    except Exception: service = None
    devices = supervisor.tick(service)
    return '；'.join(f'{serial}：{value}' for serial, value in devices.items()) or '等待安卓模拟器启动'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--parent-pid', type=int)
    args = parser.parse_args()
    ensure_non_service_user()
    STATE.mkdir(parents=True, exist_ok=True)
    lock = try_lock_file(STATE / 'auto.lock')
    if lock is None:
        return
    supervisor = Supervisor()
    running = threading.Event(); running.set()
    for sig_name in ('SIGTERM', 'SIGINT'):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            signal.signal(sig, lambda *_: running.clear())
    output = STATE / 'status.json'
    try:
        while running.is_set() and (args.parent_pid is None or parent_alive(args.parent_pid)):
            try: message = poll_workstation(supervisor)
            except Exception as error: message = '安卓自动连接：' + str(error)[:200]
            temporary = output.with_suffix('.tmp')
            temporary.write_text(json.dumps({'updated': time.time(), 'message': message}, ensure_ascii=False), encoding='utf-8')
            temporary.replace(output)
            for _ in range(10):
                if not running.is_set(): break
                time.sleep(.2)
    finally:
        supervisor.close()
        output.unlink(missing_ok=True)
        lock.close()


if __name__ == '__main__': main()
