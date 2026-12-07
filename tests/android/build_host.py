#!/usr/bin/env python3
"""Build a standalone debug host APK. Does not install or launch anything."""
import os
from pathlib import Path
import subprocess
import sys
import zipfile

root = Path(__file__).resolve().parent
repo_root = root.parents[1]
launcher_dir = str(repo_root / 'android/launcher')
if launcher_dir not in sys.path:
    sys.path.insert(0, launcher_dir)

from platform_support import build_tool, java_home, jdk_tool, sdk_root

sdk = sdk_root()
java = java_home()
build_tools = '36.0.0'
out = repo_root / 'dist/tests/android/host'
out.mkdir(parents=True, exist_ok=True)
classes = out / 'classes'
classes.mkdir(exist_ok=True)
jar = sdk / 'platforms/android-35/android.jar'
def run(args): subprocess.run(list(map(str, args)), check=True, env={**os.environ, 'JAVA_HOME': str(java)})
run([jdk_tool('javac', java), '-encoding', 'UTF-8', '-source', '8', '-target', '8', '-Xlint:-options', '-classpath', jar, '-d', classes, *list((root / 'host').rglob('*.java'))])
run([build_tool(sdk, build_tools, 'd8'), '--lib', jar, '--min-api', '35', '--output', out, *list(classes.rglob('*.class'))])
unsigned = out / 'unsigned.apk'
run([build_tool(sdk, build_tools, 'aapt2'), 'link', '-I', jar, '--manifest', root / 'host/AndroidManifest.xml', '-o', unsigned])
with zipfile.ZipFile(unsigned, 'a') as z: z.write(out / 'classes.dex', 'classes.dex')
aligned = out / 'aligned.apk'
run([build_tool(sdk, build_tools, 'zipalign'), '-f', '4', unsigned, aligned])
key = out / 'debug.keystore'
if not key.exists():
    run([jdk_tool('keytool', java), '-genkeypair', '-keystore', key, '-storepass', 'android', '-keypass', 'android', '-alias', 'androiddebugkey', '-dname', 'CN=BLEWright Debug', '-keyalg', 'RSA', '-validity', '3650'])
apk = out / 'blewright-host.apk'
run([build_tool(sdk, build_tools, 'apksigner'), 'sign', '--ks', key, '--ks-pass', 'pass:android', '--out', apk, aligned])
print(apk)
