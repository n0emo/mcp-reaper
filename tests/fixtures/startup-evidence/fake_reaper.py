#!/usr/bin/env python3
"""Controlled fake host for scripts/test-startup-evidence.py.

This is never REAPER. It consumes the launcher's private argv/environment,
writes only fixture logs and markers, and never creates the readiness file.
"""
import os
from pathlib import Path
import signal
import sys
import time

mode = os.environ.get("STARTUP_EVIDENCE_MODE", "basic")
if mode.startswith("lua_"):
    lua = os.environ["STARTUP_EVIDENCE_LUA"]
    driver = os.environ["STARTUP_EVIDENCE_LUA_DRIVER"]
    cfgfile = sys.argv.index("-cfgfile")
    os.environ["STARTUP_EVIDENCE_FAKE_PID"] = str(os.getpid())
    os.execv(lua, [lua, driver, *sys.argv[cfgfile + 1:cfgfile + 4]])
secret = os.environ.get("MCP_STARTUP_EVIDENCE_SECRET", "")
probe = Path(os.environ["MCP_REAPER_PROBE_DIR"])
scratch = Path(os.environ.get("MCP_REAPER_TEST_SCRATCH", probe))

splash = None
for index, argument in enumerate(sys.argv):
    if argument == "-splashlog" and index + 1 < len(sys.argv):
        splash = Path(sys.argv[index + 1])

print("fake-reaper: controlled startup failure", flush=True)
print("fake-reaper: private fixture child", flush=True)
if secret:
    # Prove that captured evidence records must not serialize the environment.
    print("fake-reaper: environment secret is present in the child", flush=True)

if mode != "missing_startup" and splash is not None:
    text = "controlled startup log line\n"
    if mode == "oversize":
        text = "controlled startup log line\n" * 20000
    # Keep fixture bytes identical across hosts; text mode would otherwise
    # translate newlines to CRLF on Windows.
    splash.write_text(text, encoding="utf-8", newline="\n")

if mode == "oversize":
    print("controlled reaper log line\n" * 20000, flush=True)

if mode not in ("missing_probe", "basic"):
    (probe / "bootstrap-started").write_text("fixture bootstrap marker\n", encoding="utf-8")
    (probe / "probe-started").write_text("fixture probe marker\n", encoding="utf-8")

if mode in ("startup_error", "oversize"):
    (probe / "startup-error").write_text(
        "fixture startup traceback\nRuntimeError: fixture bridge error\n", encoding="utf-8")
if mode == "marker_only":
    (probe / "ready").write_text("unverified marker\n", encoding="utf-8")

# Deliberately never write ready. Keep the child alive long enough for the
# launcher's injected startup timeout and then allow the owned SIGTERM.
signal.signal(signal.SIGTERM, signal.SIG_DFL)
time.sleep(30)
