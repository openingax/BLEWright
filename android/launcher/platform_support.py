"""Cross-platform path, dual-ABI frida-server, process, and lock utilities."""
import lzma
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile

SUPPORTED_ABIS = {
    'arm64-v8a': ('arm64', 183),
    'x86_64': ('x86_64', 62),
}


def is_windows():
    return os.name == 'nt'


def sdk_root():
    for key in ('ANDROID_SDK_ROOT', 'ANDROID_HOME'):
        value = os.environ.get(key, '').strip()
        if value:
            return Path(value).expanduser()
    if is_windows():
        local_app_data = os.environ.get('LOCALAPPDATA', '').strip()
        base = Path(local_app_data) if local_app_data else (Path.home() / 'AppData/Local')
        return base / 'Android/Sdk'
    if sys.platform == 'darwin':
        return Path.home() / 'Library/Android/sdk'
    return Path.home() / 'Android/Sdk'


def adb_executable(repo_root):
    exe = 'adb.exe' if is_windows() else 'adb'
    bundled = Path(repo_root) / 'android/tools' / exe
    if bundled.is_file():
        return str(bundled)
    sdk_adb = sdk_root() / 'platform-tools' / exe
    if sdk_adb.is_file():
        return str(sdk_adb)
    found = shutil.which('adb')
    if not found and is_windows():
        found = shutil.which('adb.exe')
    if found:
        return found
    return str(sdk_adb)


def java_home():
    env_java = os.environ.get('JAVA_HOME', '').strip()
    if env_java:
        return Path(env_java).expanduser()
    if sys.platform == 'darwin':
        try:
            output = subprocess.check_output(
                ['/usr/libexec/java_home'],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
            if output:
                return Path(output)
        except (OSError, subprocess.CalledProcessError):
            pass
    javac = shutil.which('javac')
    if not javac and is_windows():
        javac = shutil.which('javac.exe')
    if javac:
        javac_path = Path(javac)
        if javac_path.is_symlink():
            javac_path = javac_path.resolve()
        return javac_path.parent.parent
    raise RuntimeError('未找到 JDK；请设置 JAVA_HOME 或将 javac 加入 PATH')


def jdk_tool(name, java_dir=None):
    base = Path(java_dir) if java_dir is not None else java_home()
    bin_dir = base / 'bin'
    if is_windows():
        candidates = [name] if name.lower().endswith('.exe') else [f'{name}.exe', name]
        for candidate in candidates:
            path = bin_dir / candidate
            if path.is_file():
                return path
        return bin_dir / candidates[0]
    return bin_dir / name


def build_tool(sdk_dir, version, name):
    tools_dir = Path(sdk_dir) / 'build-tools' / version
    if is_windows():
        lower = name.lower()
        if lower.endswith(('.exe', '.bat', '.cmd')):
            candidates = [name]
        else:
            # Prefer .exe/.bat/.cmd over extensionless POSIX shell wrappers shipped in Windows SDK.
            candidates = [f'{name}.exe', f'{name}.bat', f'{name}.cmd', name]
        for candidate in candidates:
            path = tools_dir / candidate
            if path.is_file():
                return path
        return tools_dir / candidates[0]
    return tools_dir / name


def verify_elf_abi(data_or_path, expected_abi):
    spec = SUPPORTED_ABIS.get(expected_abi)
    if spec is None:
        return False
    _, expected_machine = spec
    if isinstance(data_or_path, (bytes, bytearray, memoryview)):
        header = bytes(data_or_path[:20])
    else:
        try:
            with open(data_or_path, 'rb') as stream:
                header = stream.read(20)
        except OSError:
            return False
    if len(header) < 20 or header[:4] != b'\x7fELF':
        return False
    return int.from_bytes(header[18:20], 'little') == expected_machine


def _extract_xz_cached(source, cache_root, arch, abi):
    cache_root.mkdir(parents=True, exist_ok=True)
    cached = cache_root / f'frida-server-{arch}'
    stamp = cache_root / f'frida-server-{arch}.meta'
    stat = source.stat()
    signature = f'{source.resolve()}:{stat.st_size}:{stat.st_mtime_ns}'
    try:
        if cached.is_file() and stamp.is_file() and stamp.read_text(encoding='utf-8') == signature:
            if verify_elf_abi(cached, abi):
                return cached
    except OSError:
        pass
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f'frida-server-{arch}-', dir=str(cache_root))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(tmp_fd, 'wb') as out_stream, lzma.open(source, 'rb') as in_stream:
            shutil.copyfileobj(in_stream, out_stream, length=1024 * 1024)
        if not verify_elf_abi(tmp_path, abi):
            tmp_path.unlink(missing_ok=True)
            return None
        if not is_windows():
            os.chmod(tmp_path, 0o755)
        tmp_path.replace(cached)
        stamp.write_text(signature, encoding='utf-8')
        return cached
    except (OSError, lzma.LZMAError, EOFError):
        tmp_path.unlink(missing_ok=True)
        return None


def resolve_frida_server(repo_root, abi, temp_dir=None):
    spec = SUPPORTED_ABIS.get(abi)
    if spec is None:
        raise RuntimeError('请使用 Android 15 / API 35 的 ARM64 或 x86_64 模拟器')
    arch, _ = spec
    repo = Path(repo_root)
    candidates = [
        repo / 'android/tools' / f'frida-server-{arch}',
        repo / 'android/tools' / f'frida-server-{arch}.xz',
        repo / 'dist' / f'frida-server-{arch}',
        repo / 'dist' / f'frida-server-{arch}.xz',
        repo / 'android/tools/frida-server',
        repo / 'dist/frida-server',
        repo / 'dist/frida-server.xz',
    ]
    cache_root = Path(temp_dir) if temp_dir is not None else user_state_dir()
    for candidate in candidates:
        if not candidate.is_file():
            continue
        if candidate.suffix == '.xz':
            try:
                with lzma.open(candidate, 'rb') as stream:
                    header = stream.read(20)
            except (OSError, lzma.LZMAError, EOFError):
                continue
            if not verify_elf_abi(header, abi):
                continue
            cached = _extract_xz_cached(candidate, cache_root, arch, abi)
            if cached is not None:
                return cached
            continue
        if verify_elf_abi(candidate, abi):
            return candidate
    raise RuntimeError(f'缺少适用于 {abi}（{arch}）模拟器的 frida-server，或现有文件 ELF 架构不匹配')


def user_state_dir():
    if is_windows():
        local_app_data = os.environ.get('LOCALAPPDATA', '').strip()
        base = Path(local_app_data) if local_app_data else (Path.home() / 'AppData/Local')
        return base / 'BLEWright/android'
    if sys.platform == 'darwin':
        return Path.home() / 'Library/Application Support/BLEWright/android'
    xdg_state = os.environ.get('XDG_STATE_HOME', '').strip()
    base = Path(xdg_state) if xdg_state else (Path.home() / '.local/state')
    return base / 'BLEWright/android'


def default_control_endpoint():
    if is_windows():
        return r'\\.\pipe\blewright-control'
    return '/var/run/blewright/control.sock'


def _is_windows_system_sid():
    try:
        import ctypes
        from ctypes import wintypes

        TOKEN_QUERY = 0x0008
        TokenUser = 1
        kernel32 = ctypes.windll.kernel32
        advapi32 = ctypes.windll.advapi32

        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p

        advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        advapi32.OpenProcessToken.restype = wintypes.BOOL
        advapi32.GetTokenInformation.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        advapi32.GetTokenInformation.restype = wintypes.BOOL
        advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL

        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
            return False
        try:
            size = wintypes.DWORD(0)
            advapi32.GetTokenInformation(token, TokenUser, None, 0, ctypes.byref(size))
            if not size.value:
                return False
            buf = ctypes.create_string_buffer(size.value)
            if not advapi32.GetTokenInformation(token, TokenUser, buf, size.value, ctypes.byref(size)):
                return False
            sid_ptr = ctypes.c_void_p.from_buffer(buf).value
            sid_str_ptr = ctypes.c_void_p()
            if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(sid_str_ptr)):
                return False
            try:
                return ctypes.wstring_at(sid_str_ptr.value) == 'S-1-5-18'
            finally:
                kernel32.LocalFree(sid_str_ptr)
        finally:
            kernel32.CloseHandle(token)
    except Exception:
        return False


def ensure_non_service_user():
    message = '安卓自动连接必须以登录用户运行'
    if is_windows():
        if os.environ.get('USERNAME', '').strip().upper() == 'SYSTEM' or _is_windows_system_sid():
            raise SystemExit(message)
        return
    geteuid = getattr(os, 'geteuid', None)
    if geteuid is not None and geteuid() == 0:
        raise SystemExit(message)


def try_lock_file(path):
    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open('a+b')
    try:
        if is_windows():
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except OSError:
        handle.close()
        return None


def parent_alive(parent_pid):
    if parent_pid is None:
        return True
    if parent_pid <= 0:
        return False
    if is_windows():
        import ctypes

        SYNCHRONIZE = 0x00100000
        WAIT_TIMEOUT = 0x00000102
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(SYNCHRONIZE, False, int(parent_pid))
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(handle)
    return os.getppid() == parent_pid


def terminate_process_tree(proc, timeout=6):
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=timeout)
        return
    except subprocess.TimeoutExpired:
        pass
    if is_windows():
        subprocess.run(
            ['taskkill', '/F', '/T', '/PID', str(proc.pid)],
            capture_output=True,
            check=False,
        )
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
    else:
        try:
            os.killpg(proc.pid, getattr(signal, 'SIGKILL', 9))
        except ProcessLookupError:
            pass
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
