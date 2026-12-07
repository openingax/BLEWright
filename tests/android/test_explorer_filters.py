#!/usr/bin/env python3
"""Run filter boundary tests on the JVM against the actual app class."""
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER_DIR = str(ROOT / 'android/launcher')
if LAUNCHER_DIR not in sys.path:
    sys.path.insert(0, LAUNCHER_DIR)

from platform_support import java_home, jdk_tool, sdk_root

SDK = sdk_root()
JAVA = java_home()
OUT = ROOT / 'dist/tests/explorer-filter-policy'
OUT.mkdir(parents=True, exist_ok=True)
JAR = SDK / 'platforms/android-35/android.jar'
source = ROOT / 'android/explorer/src/space/nomoloop/blewright/explorer/ScanFilterState.java'
test = ROOT / 'tests/android/explorer/space/nomoloop/blewright/explorer/FilterPolicyTest.java'
subprocess.run([str(jdk_tool('javac', JAVA)), '-encoding', 'UTF-8', '-classpath', str(JAR), '-d', str(OUT), str(source), str(test)], check=True)
subprocess.run([str(jdk_tool('java', JAVA)), '-classpath', str(OUT) + os.pathsep + str(JAR), 'space.nomoloop.blewright.explorer.FilterPolicyTest'], check=True)
