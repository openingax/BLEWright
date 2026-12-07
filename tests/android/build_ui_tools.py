#!/usr/bin/env python3
"""Build a shell uiautomator test JAR; no additional APK is installed on the phone."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER_DIR = str(ROOT / 'android/launcher')
if LAUNCHER_DIR not in sys.path:
    sys.path.insert(0, LAUNCHER_DIR)

from platform_support import build_tool, java_home, jdk_tool, sdk_root

SDK = sdk_root()
JAVA = java_home()
PLATFORM = SDK / 'platforms/android-35'
LIBS = [PLATFORM / 'android.jar', PLATFORM / 'uiautomator.jar', PLATFORM / 'optional/android.test.base.jar', PLATFORM / 'optional/android.test.runner.jar']
SOURCE = ROOT / 'tests/android/ui-tools'
OUT = ROOT / 'dist/tests/android/ui-tools'
OUT.mkdir(parents=True, exist_ok=True)
classes = OUT / 'classes'
if classes.exists(): shutil.rmtree(classes)
classes.mkdir()
def run(args): subprocess.run(list(map(str, args)), check=True, env={**os.environ, 'JAVA_HOME': str(JAVA)})
run([jdk_tool('javac', JAVA), '-encoding', 'UTF-8', '-source', '8', '-target', '8', '-Xlint:-options', '-classpath', os.pathsep.join(map(str, LIBS)), '-d', classes, *sorted(SOURCE.rglob('*.java'))])
run([build_tool(SDK, '36.0.0', 'd8'), *[arg for lib in LIBS for arg in ['--lib', lib]], '--min-api', '35', '--output', OUT, *sorted(classes.rglob('*.class'))])
jar = OUT / 'blewright-ui-tools.jar'
with zipfile.ZipFile(jar, 'w') as z: z.write(OUT / 'classes.dex', 'classes.dex')
print(jar)
