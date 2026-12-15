"""Frozen dispatch accepts only bundled workers; never execute a caller-supplied script."""
import importlib
import json
import os
import pathlib
import runpy
import socket
import subprocess
import sys


def _is_privileged_user():
    if hasattr(os, 'geteuid'):
        return os.geteuid() == 0
    if os.name == 'nt':
        try:
            import ctypes
            import ctypes.wintypes
            advapi32 = ctypes.windll.advapi32
            kernel32 = ctypes.windll.kernel32
            advapi32.ConvertStringSidToSidW.argtypes = [ctypes.wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
            advapi32.ConvertStringSidToSidW.restype = ctypes.wintypes.BOOL
            advapi32.CheckTokenMembership.argtypes = [ctypes.wintypes.HANDLE, ctypes.c_void_p, ctypes.POINTER(ctypes.wintypes.BOOL)]
            advapi32.CheckTokenMembership.restype = ctypes.wintypes.BOOL
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree.restype = ctypes.c_void_p
            sid = ctypes.c_void_p()
            if advapi32.ConvertStringSidToSidW('S-1-5-18', ctypes.byref(sid)):
                try:
                    member = ctypes.wintypes.BOOL()
                    if advapi32.CheckTokenMembership(None, sid, ctypes.byref(member)) and member.value:
                        return True
                finally:
                    kernel32.LocalFree(sid)
        except Exception:
            pass
        try:
            import getpass
            if getpass.getuser().strip().upper() in ('SYSTEM', 'NT AUTHORITY\\SYSTEM'):
                return True
        except Exception:
            pass
    return False


def _check_idle():
    if os.name == 'nt':
        pipe_path = r'\\.\pipe\blewright-control'
        try:
            try:
                pipe = open(pipe_path, 'r+b', buffering=0)
            except OSError as exc:
                if getattr(exc, 'winerror', None) == 231:
                    import ctypes
                    if not ctypes.windll.kernel32.WaitNamedPipeW(pipe_path, 3000):
                        return
                    pipe = open(pipe_path, 'r+b', buffering=0)
                else:
                    raise
            with pipe:
                pipe.write(b'{"apiVersion":1,"action":"status"}\n')
                pipe.flush()
                buf = bytearray()
                while len(buf) < 200000:
                    chunk = pipe.read(1)
                    if not chunk or chunk == b'\n':
                        break
                    buf.extend(chunk)
            if buf:
                response = json.loads(buf)
                if response.get('result', {}).get('busy'):
                    raise SystemExit('BLEWright 正在操作固件，请完成后再安装更新')
        except (FileNotFoundError, ConnectionRefusedError, OSError):
            pass
        return
    if hasattr(socket, 'AF_UNIX'):
        try:
            with socket.socket(socket.AF_UNIX) as sock:
                sock.settimeout(3)
                sock.connect('/var/run/blewright/control.sock')
                sock.sendall(b'{"apiVersion":1,"action":"status"}\n')
                response = json.loads(sock.makefile('rb').readline(200000))
                if response.get('result', {}).get('busy'):
                    raise SystemExit('BLEWright 正在操作固件，请完成后再安装更新')
        except (FileNotFoundError, ConnectionRefusedError):
            pass


def _find_standalone_esptool():
    exe_name = 'esptool.exe' if os.name == 'nt' else 'esptool'
    exe_dir = os.path.dirname(sys.executable)
    dirs = [exe_dir]
    resolved_dir = os.path.dirname(os.path.realpath(sys.executable))
    if resolved_dir != exe_dir:
        dirs.append(resolved_dir)
    candidates = []
    for d in dirs:
        candidates.append(os.path.join(d, exe_name))
        candidates.append(os.path.join(d, 'esptool-cli', exe_name))
    for candidate in candidates:
        if os.path.isfile(candidate) and (os.name == 'nt' or os.access(candidate, os.X_OK)):
            return candidate
    return None


def dispatch(argv=None):
    args = sys.argv if argv is None else argv
    if len(args) > 1 and args[1] == '--check-idle':
        _check_idle()
    elif len(args) > 1 and args[1] == '--windows-service':
        sys.argv = [args[0], *args[2:]]
        from win_supervisor import run_windows_service
        run_windows_service()
    elif len(args) > 1 and args[1] in ('--android-auto', '--android-run'):
        if _is_privileged_user():
            raise SystemExit('Android helpers require the logged-in user')
        root = pathlib.Path(sys.executable).resolve().parents[1] / 'resources'
        name = 'auto_connect.py' if args[1] == '--android-auto' else 'run.py'
        script = root / 'android/launcher' / name
        sys.argv = [str(script), *args[2:]]
        sys.path.insert(0, str(script.parent))
        runpy.run_path(str(script), run_name='__main__')
    elif len(args) > 1 and args[1] == '--esptool':
        standalone = _find_standalone_esptool()
        if standalone is not None:
            raise SystemExit(subprocess.call([standalone, *args[2:]]))
        importlib.import_module('esptool').main(args[2:])
    elif len(args) > 1 and args[1].endswith('worker.py'):
        root = pathlib.Path(sys.executable).resolve().parents[1] / 'resources'
        allowed = [(root / 'mac/backends' / mode / 'worker.py').resolve() for mode in ('esp32-scan', 'esp32-controlled')]
        script = pathlib.Path(args[1]).resolve()
        if script not in allowed:
            raise SystemExit('Unknown worker')
        sys.argv = args[1:]
        sys.path.insert(0, str(script.parent))
        runpy.run_path(str(script), run_name='__main__')
    else:
        from manager import main
        main()


if __name__ == '__main__':
    dispatch()
