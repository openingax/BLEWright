"""System supervisor. One serial owner; management uses a local control channel, never TCP."""
import collections
import ctypes
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from serial.tools import list_ports

try:
    import grp
    import pwd
except ImportError:
    grp = None
    pwd = None

ROOT = (Path(sys.executable).resolve().parents[1] / 'resources'
        if getattr(sys, 'frozen', False) else Path(__file__).resolve().parents[2])
VERSION = json.loads((ROOT / 'mac/packaging/release.json').read_text(encoding='utf-8'))['version']
CONTRACT = json.loads((ROOT / 'protocol/workstation-contract.json').read_text(encoding='utf-8'))
API_VERSION = CONTRACT['apiVersion']
USB_VID = CONTRACT['usbIdentifier']['vid']
USB_PID = CONTRACT['usbIdentifier']['pid']
MODES = {m['id']: m for m in CONTRACT['modes']}
READONLY_ACTIONS = tuple(CONTRACT['actions']['readOnly'])
ADMIN_ACTIONS = tuple(CONTRACT['actions']['adminRequired'])

def ports():
    return [dict(path=p.device, serial=p.serial_number or '', name=p.description)
            for p in list_ports.comports() if p.vid == USB_VID and p.pid == USB_PID]

def serial_key(serial):
    return serial.upper() if isinstance(serial, str) else ''

def serial_matches(left, right):
    a, b = serial_key(left), serial_key(right)
    return bool(a and b and a == b)

def matching_ports(found, serial):
    key = serial_key(serial)
    if not key:
        return []
    return [p for p in found if serial_key(p.get('serial')) == key]

def _is_executable_file(path):
    if not path or not os.path.isfile(path):
        return False
    return True if os.name == 'nt' else os.access(path, os.X_OK)

def _subprocess_session_kwargs():
    if os.name == 'nt':
        return {'creationflags': getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)}
    return {'start_new_session': True}

def acquire_lock(path):
    target = os.fspath(path)
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    handle = open(target, 'a+b', buffering=0)
    try:
        if os.name == 'nt':
            import msvcrt
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b'\x00')
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        handle.close()
        raise
    return handle

def admin_peer(sock):
    if os.name == 'nt' or grp is None or pwd is None:
        return False
    uid, gid = ctypes.c_uint(), ctypes.c_uint()
    if ctypes.CDLL(None).getpeereid(sock.fileno(), ctypes.byref(uid), ctypes.byref(gid)) != 0:
        return False
    if uid.value == 0: return True
    user = pwd.getpwuid(uid.value)
    return grp.getgrnam('admin').gr_gid in os.getgrouplist(user.pw_name, user.pw_gid)

def validate_config(q):
    serial = q.get('serial', '')
    if not isinstance(serial, str) or not re.fullmatch(r'[A-Za-z0-9:_-]{1,128}', serial):
        raise ValueError('请选择带 USB 序列号的开发板')
    mode = q.get('mode', 'esp32')
    if mode not in MODES: raise ValueError('不支持的后端')
    result = dict(serial=serial, mode=mode, enabled=True)
    if MODES[mode]['requiresIdentity']:
        a = q.get('allow', {})
        if not isinstance(a, dict) or not re.fullmatch(r'(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}', str(a.get('address', ''))):
            raise ValueError('需要受控测试设备的 USB 身份文件')
        nonce = a.get('nonce')
        if isinstance(nonce, str) and re.fullmatch(r'[0-9a-fA-F]{8}', nonce): nonce = list(bytes.fromhex(nonce))
        if type(a.get('addressType')) is not int or a['addressType'] not in (0, 1) or not isinstance(nonce, list) or len(nonce) != 4 or any(type(v) is not int or not 0 <= v <= 255 for v in nonce):
            raise ValueError('受控测试设备身份无效')
        result['allow'] = dict(address=a['address'], addressType=a['addressType'], nonce=nonce)
    return result

class Manager:
    def __init__(self, root, state, node, python, rpc_port=None):
        self.root, self.state, self.node, self.python = Path(root), Path(state), node, python
        self.rpc_port = rpc_port
        self.state.mkdir(parents=True, exist_ok=True, mode=0o755)
        self.lock = threading.RLock()
        self.commands = queue.Queue(maxsize=1)
        self.logs = collections.deque(maxlen=160)
        self.child = None
        self.child_group = None
        self.retry_at = 0
        self.device_path = None
        self.config = {'enabled': True, 'mode': 'esp32', 'serial': ''}
        config = self.state / 'config.json'
        if config.exists(): self.config = json.loads(config.read_text(encoding='utf-8'))
        self.status = dict(apiVersion=API_VERSION, serverVersion=VERSION, protocolVersion=1, state='waiting',
                           firmware=None, busy=False, devices=[], error=None, lastSeen=None)
        self.running = True
        self.shutdown_done = threading.Event()
        self.shutdown_replied = threading.Event()
        self.shutdown_error = None

    def log(self, message):
        with self.lock: self.logs.append(time.strftime('%H:%M:%S ') + str(message)[:600])

    def snapshot(self):
        found = ports()
        with self.lock:
            self.status['devices'] = found
            self.status['usbConnected'] = bool(matching_ports(found, self.config.get('serial')))
            if self.status['usbConnected']: self.status['lastSeen'] = time.time()
            return {**self.status, 'config': {k:v for k,v in self.config.items() if k != 'allow'},
                    'rpcAddress': f'127.0.0.1:{self.effective_port}', 'logs': list(self.logs)}

    def persist(self):
        p = self.state / 'config.json.tmp'
        p.write_text(json.dumps(self.config), encoding='utf-8'); p.chmod(0o600)
        p.replace(self.state / 'config.json')

    def maintenance_port(self, serial):
        if not isinstance(serial, str) or not re.fullmatch(r'[A-Za-z0-9:_-]{1,128}', serial):
            raise ValueError('请选择要操作的开发板')
        matching = matching_ports(ports(), serial)
        if len(matching) != 1:
            raise ValueError('所选开发板未连接或 USB 身份不唯一，请重新选择')
        return matching[0]['path']

    def submit(self, q):
        action = q.get('action')
        if action not in ADMIN_ACTIONS: raise ValueError('未知操作')
        if action == 'configure': q = {**q, 'config': validate_config(q)}
        with self.lock:
            if self.status['busy']: raise ValueError('已有操作进行中，请稍后再试')
            if action == 'shutdown':
                self.shutdown_done.clear(); self.shutdown_replied.clear(); self.shutdown_error = None
            if action in ('flash', 'restart'): self.maintenance_port(q.get('serial'))
            self.status.update(busy=True, error=None)
            self.commands.put_nowait(q)
        return {'accepted': True}

    @staticmethod
    def _kill_process_tree(process, group=None):
        if os.name == 'nt':
            try:
                subprocess.run(
                    ['taskkill', '/F', '/T', '/PID', str(process.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                )
            except Exception:
                pass
            try:
                process.kill()
            except OSError:
                pass
        else:
            pgid = group if group is not None else process.pid
            if pgid:
                try:
                    os.killpg(pgid, getattr(signal, 'SIGKILL', 9))
                except (ProcessLookupError, OSError):
                    pass

    def stop(self):
        child, group = self.child, self.child_group
        self.child = self.child_group = None
        if child is not None:
            if getattr(child, 'stdin', None) is not None:
                try:
                    child.stdin.close()
                except (OSError, ValueError):
                    pass
            if os.name != 'nt':
                # Node and its Python worker share this private process group.
                try:
                    child.send_signal(signal.SIGTERM)
                except (ProcessLookupError, OSError):
                    pass
            try:
                child.wait(timeout=7)
            except subprocess.TimeoutExpired:
                self._kill_process_tree(child, group)
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
        with self.lock: self.status.update(state='stopped', firmware=None)

    @property
    def effective_port(self):
        return self.rpc_port or MODES[self.config['mode']]['defaultPort']

    def environment(self):
        env = {
            'HOME': str(self.state),
            'PYTHONUNBUFFERED': '1',
            'BLEWRIGHT_PYTHON': self.python,
            'BLEWRIGHT_BACKEND': self.config['mode'],
            'BLEWRIGHT_SERIAL': self.device_path or '',
            'BLEWRIGHT_PORT': str(self.effective_port),
            'BLEWRIGHT_STDIN_SHUTDOWN': '1',
        }
        if os.name == 'nt':
            upper_env = {k.upper(): v for k, v in os.environ.items() if v}
            for key in ('SystemRoot', 'WINDIR', 'COMSPEC', 'PATHEXT', 'TEMP', 'TMP', 'USERPROFILE'):
                val = os.environ.get(key) or upper_env.get(key.upper())
                if val:
                    env[key] = val
            sys_root = env.get('SystemRoot') or env.get('WINDIR') or r'C:\Windows'
            env['PATH'] = f'{sys_root}\\System32;{sys_root};{sys_root}\\System32\\Wbem'
        else:
            env['PATH'] = '/usr/bin:/bin:/usr/sbin:/sbin'
        return env

    def esptool_command(self):
        override = os.environ.get('BLEWRIGHT_ESPTOOL')
        if _is_executable_file(override):
            return [override]
        if self.python:
            exe_name = 'esptool.exe' if os.name == 'nt' else 'esptool'
            runtime_dir = os.path.dirname(self.python)
            for candidate in (
                os.path.join(runtime_dir, exe_name),
                os.path.join(runtime_dir, 'esptool-cli', exe_name),
            ):
                if _is_executable_file(candidate):
                    return [candidate]
        if getattr(sys, 'frozen', False):
            return [self.python, '--esptool']
        return [self.python, '-m', 'esptool']

    def start(self):
        env = self.environment()
        if MODES[self.config['mode']]['requiresIdentity']:
            allow = self.state / 'allow.json'; allow.write_text(json.dumps(self.config['allow']), encoding='utf-8'); allow.chmod(0o600)
            env['BLEWRIGHT_ALLOW_FILE'] = str(allow)
        shared_scan_port = MODES[self.config['mode']].get('sharedScanPort')
        if shared_scan_port is not None and self.rpc_port is None:
            env['BLEWRIGHT_SCAN_PORT'] = str(shared_scan_port)
        child = subprocess.Popen(
            [self.node, str(self.root / 'mac/service/main.js')],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **_subprocess_session_kwargs(),
        )
        self.child, self.child_group = child, child.pid
        with self.lock: self.status.update(state='starting', firmware=None)
        threading.Thread(target=self.read_log, args=(child,), daemon=True).start()

    def read_log(self, child):
        try:
            for line in iter(child.stdout.readline, b''):
                try: event = json.loads(line)
                except (ValueError, UnicodeDecodeError): continue
                kind = event.get('event')
                with self.lock:
                    if child is not self.child: continue
                    if kind == 'boardReady': self.status['firmware'] = event.get('firmware')
                    if kind == 'listening': self.status.update(state='ready', error=None)
                    if kind in ('startupError', 'serverError', 'backendUnavailable'):
                        self.status.update(state='error', error=event.get('message', event.get('reason')))
                    # Never retain advertisement values, target identities, reads or writes.
                    if kind in ('boardReady','listening','startupError','serverError','backendUnavailable','sessionClosed'):
                        self.log(kind + ': ' + str(event.get('message', event.get('reason', ''))))
        finally:
            try:
                child.stdout.close()
            except Exception:
                pass

    def maintenance(self, action, serial=None):
        self.maintenance_port(serial)
        self.stop()
        # Resolve again after releasing the worker: USB may have re-enumerated.
        port = self.maintenance_port(serial)
        with self.lock: self.status['state'] = 'flashing' if action == 'flash' else 'restarting'
        prefix = self.esptool_command()
        # USB Serial/JTAG core reset retains the BOOT strap latched by manual
        # download entry. S3 watchdog reset re-samples it and boots the firmware.
        args = prefix + ['--chip', 'esp32s3', '--port', port, '--after', 'watchdog_reset']
        if action == 'flash':
            bundle = self.root/'firmware/release'
            manifest = json.loads((bundle/'manifest.json').read_text(encoding='utf-8'))
            args += ['write_flash', '--flash_mode', 'dio', '--flash_freq', '80m', '--flash_size', 'keep']
            for entry in manifest['files']:
                path = bundle / entry['file']
                if path.parent != bundle or hashlib.sha256(path.read_bytes()).hexdigest() != entry['sha256']:
                    raise ValueError('内置固件校验失败')
                args += [entry['offset'], str(path)]
        else: args += ['read_mac']
        self.log('开始刷写内置 S3 固件' if action == 'flash' else '开始重启 S3')
        # stdout is a bounded on-disk temporary log, not the USB stream owned by the RPC worker.
        output = self.state/'maintenance.log'
        with output.open('wb') as f:
            process = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=f,
                stderr=subprocess.STDOUT,
                env=self.environment(),
                **_subprocess_session_kwargs(),
            )
            deadline = time.monotonic() + 120
            with output.open('r', encoding='utf-8', errors='replace') as reader:
                while process.poll() is None:
                    for line in reader.readlines(): self.log(line.strip())
                    if time.monotonic() > deadline:
                        self._kill_process_tree(process, process.pid)
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            pass
                        raise RuntimeError('操作超时；请重新连接设备后重试')
                    time.sleep(.2)
                for line in reader.readlines(): self.log(line.strip())
            code = process.returncode
        if code: raise RuntimeError('设备操作失败；查看日志。必要时按住 BOOT 接入 USB 后重试。')
        if not serial_matches(serial, self.config.get('serial')):
            self.log('操作完成；目标板未绑定到服务，请选择该板并点击“应用设置”')
        elif not self.config.get('enabled'):
            self.log('操作完成；服务当前已停止，点击“启动服务”后进行固件握手')
        else:
            self.log('操作完成，等待 USB 重新枚举及固件握手')
        self.retry_at = time.monotonic() + 3

    def tick(self):
        found = ports()
        matching = matching_ports(found, self.config.get('serial'))
        selected = matching[0]['path'] if len(matching) == 1 else None
        if selected != self.device_path:
            self.stop(); self.device_path = selected; self.retry_at = 0
            self.log('所选 USB 设备已接入' if selected else '所选 USB 设备已断开，旧会话已关闭')
        with self.lock:
            self.status['devices'] = found
            if selected: self.status['lastSeen'] = time.time()
        if self.child and self.child.poll() is not None:
            self.stop(); self.retry_at = time.monotonic() + 5
        if not self.config.get('enabled'):
            if self.child: self.stop()
            with self.lock: self.status['state'] = 'stopped'
        elif not selected:
            with self.lock: self.status.update(state='waiting', firmware=None)
        elif not self.child and time.monotonic() >= self.retry_at:
            self.start()

    def run(self):
        while self.running:
            try:
                try: q = self.commands.get(timeout=1)
                except queue.Empty: q = None
                if q:
                    try:
                        a = q['action']
                        if a == 'configure':
                            self.stop(); self.config = q['config']; self.persist(); self.retry_at = 0
                        elif a in ('start','stop'):
                            self.config['enabled'] = a == 'start'; self.persist()
                            if a == 'stop': self.stop()
                            else: self.retry_at = 0
                        elif a == 'shutdown':
                            self.stop()
                            self.shutdown_done.set()
                            self.shutdown_replied.wait(3)
                            self.running = False
                        else: self.maintenance(a, q.get('serial'))
                    except Exception as e:
                        # A failed flash must not repeatedly claim readiness or auto-flash.
                        self.config['enabled'] = False; self.persist()
                        with self.lock: self.status.update(state='error', error=str(e))
                        self.log(e)
                        if a == 'shutdown':
                            self.shutdown_error = str(e)
                            self.shutdown_done.set()
                    finally:
                        with self.lock:
                            if self.running: self.status['busy'] = False
                if self.running: self.tick()
            except Exception as e:
                self.log(e)
                with self.lock: self.status.update(state='error', error=str(e))
                time.sleep(1)
        self.stop()

def handle_control_line(manager, raw_line: bytes, is_admin: bool) -> tuple[dict, str | None]:
    action = None
    try:
        if len(raw_line) > 16384 or not raw_line.endswith(b'\n'):
            raise ValueError('请求过大')
        q = json.loads(raw_line)
        if not isinstance(q, dict):
            raise ValueError('无效请求')
        if q.get('apiVersion') != API_VERSION:
            raise ValueError('管理 API 版本不兼容')
        raw_action = q.get('action')
        action = raw_action if isinstance(raw_action, str) else None
        if action in READONLY_ACTIONS:
            result = manager.snapshot()
        else:
            allowed = is_admin() if callable(is_admin) else bool(is_admin)
            if not allowed:
                raise PermissionError('此操作需要管理员用户；普通用户可查看状态')
            result = manager.submit(q)
            if action == 'shutdown':
                if not manager.shutdown_done.wait(20):
                    raise TimeoutError('后台服务尚未停止，请稍后重试')
                if manager.shutdown_error:
                    raise RuntimeError(manager.shutdown_error)
                result = {'stopped': True}
        return dict(ok=True, result=result), action
    except Exception as e:
        return dict(ok=False, error=str(e)), action

if hasattr(socketserver, 'ThreadingUnixStreamServer'):
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(3)
            action = None
            try:
                line = self.rfile.readline(16385)
                response, action = handle_control_line(
                    self.server.manager, line, lambda: admin_peer(self.connection)
                )
            except Exception as e:
                response = dict(ok=False, error=str(e))
            self.wfile.write(json.dumps(response, ensure_ascii=False).encode('utf-8') + b'\n')
            self.wfile.flush()
            if response.get('ok') and action == 'shutdown':
                self.server.manager.shutdown_replied.set()

    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True
        request_queue_size = 16

def launchd_socket():
    library = ctypes.CDLL(None)
    fds = ctypes.POINTER(ctypes.c_int)()
    count = ctypes.c_size_t()
    activate = library.launch_activate_socket
    activate.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.POINTER(ctypes.c_int)), ctypes.POINTER(ctypes.c_size_t)]
    activate.restype = ctypes.c_int
    error = activate(b'Control', ctypes.byref(fds), ctypes.byref(count))
    if error: raise OSError(error, os.strerror(error))
    try:
        if count.value != 1:
            for index in range(count.value): os.close(fds[index])
            raise RuntimeError('Expected one launchd management socket')
        return socket.socket(fileno=fds[0])
    finally:
        library.free.argtypes = [ctypes.c_void_p]
        library.free(fds)

def main():
    if os.name == 'nt':
        from win_supervisor import main as win_main
        return win_main()
    if not hasattr(socketserver, 'ThreadingUnixStreamServer'):
        raise RuntimeError('POSIX Unix socket supervisor requires a POSIX host')
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument('--root', default=str(ROOT)); p.add_argument('--state', default='/Library/Application Support/BLEWright')
    p.add_argument('--socket', default=CONTRACT['controlEndpoints']['darwin'])
    p.add_argument('--node', default='/Library/Application Support/BLEWright/runtime/node')
    p.add_argument('--python', default=sys.executable); p.add_argument('--port', type=int)
    p.add_argument('--launchd', action='store_true')
    a = p.parse_args()
    path = Path(a.socket); path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    # Lock the supervisor before removing a stale socket; two daemons cannot own a board.
    lock = acquire_lock(path.parent/'manager.lock')
    if not a.launchd: path.unlink(missing_ok=True)
    manager = Manager(a.root, a.state, a.node, a.python, a.port)
    server = Server(str(path), Handler, bind_and_activate=not a.launchd)
    if a.launchd:
        server.socket.close()
        server.socket = launchd_socket()
        server.socket.setblocking(True)
    else: path.chmod(0o666)
    server.manager = manager
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for sig in (signal.SIGTERM, signal.SIGINT): signal.signal(sig, lambda *_: setattr(manager, 'running', False))
    try: manager.run()
    finally:
        server.shutdown(); server.server_close()
        if not a.launchd: path.unlink(missing_ok=True)
        lock.close()

if __name__ == '__main__': main()
