#!/usr/bin/env python3
"""Build the standalone native API-35 explorer with the installed Android SDK."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parent
REPO_ROOT = ROOT.parents[1]
LAUNCHER_DIR = str(REPO_ROOT / 'android/launcher')
if LAUNCHER_DIR not in sys.path:
    sys.path.insert(0, LAUNCHER_DIR)

from platform_support import build_tool, java_home, jdk_tool, sdk_root

SDK = sdk_root()
JAVA = java_home()
BUILD_TOOLS = '36.0.0'
JAR = SDK / 'platforms/android-35/android.jar'
OUT = REPO_ROOT / 'dist/android/explorer'
OUT.mkdir(parents=True, exist_ok=True)
CLASSES = OUT / 'classes'
if CLASSES.exists():
    shutil.rmtree(CLASSES)
CLASSES.mkdir()

def run(args):
    subprocess.run(list(map(str, args)), check=True, env={**os.environ, 'JAVA_HOME': str(JAVA)})

run([jdk_tool('javac', JAVA), '-encoding', 'UTF-8', '-source', '8', '-target', '8', '-Xlint:-options', '-classpath', JAR, '-d', CLASSES, *sorted((ROOT/'src').rglob('*.java'))])
run([build_tool(SDK, BUILD_TOOLS, 'd8'), '--lib', JAR, '--min-api', '35', '--output', OUT, *sorted(CLASSES.rglob('*.class'))])
unsigned = OUT/'unsigned.apk'
aapt2 = build_tool(SDK, BUILD_TOOLS, 'aapt2')
run([aapt2, 'compile', '--dir', ROOT/'res', '-o', OUT/'resources.zip'])
run([aapt2, 'link', '-I', JAR, '--manifest', ROOT/'AndroidManifest.xml', '-o', unsigned, OUT/'resources.zip'])
with zipfile.ZipFile(unsigned, 'a') as archive:
    archive.write(OUT/'classes.dex', 'classes.dex')
run([build_tool(SDK, BUILD_TOOLS, 'zipalign'), '-f', '4', unsigned, OUT/'aligned.apk'])
key = OUT/'debug.keystore'
if not key.exists():
    run([jdk_tool('keytool', JAVA), '-genkeypair', '-keystore', key, '-storepass', 'android', '-keypass', 'android', '-alias', 'androiddebugkey', '-dname', 'CN=BLEExplorer Debug', '-keyalg', 'RSA', '-validity', '3650'])
apk = OUT/'blewright-explorer.apk'
apksigner = build_tool(SDK, BUILD_TOOLS, 'apksigner')
run([apksigner, 'sign', '--ks', key, '--ks-pass', 'pass:android', '--out', apk, OUT/'aligned.apk'])
run([apksigner, 'verify', apk])
print(apk)
