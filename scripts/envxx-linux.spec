# PyInstaller spec for the Linux binaries.
#
# The Windows and macOS jobs build from the command line and keep doing so:
# their build is not the one that breaks. Linux needs a spec because the fix
# is a spec-only API, and because a spec expresses the shim path and the
# exclusion together instead of through --add-data and --specpath, whose
# interaction already cost this project a release.
#
# Why exclude system libraries: PyInstaller collects every shared object
# reachable from the extensions, including ones that live in /usr/lib and are
# guaranteed to be on any glibc system. pydantic_core (a Rust extension) needs
# libgcc_s.so.1, so the runner's own copy was packed in — and Ubuntu 22.04's
# libgcc_s.so.1 requires GLIBC_2.35, which put a 2.35 floor on a binary whose
# interpreter went to lengths to stay at 2.17. It broke the release on the
# first machine that tried it:
#
#   Failed to load Python shared library '.../libpython3.12.so.1.0':
#   /lib/x86_64-linux-gnu/libm.so.6: version `GLIBC_2.35' not found
#
# A packed libgcc is also actively harmful, not just unnecessary: PyInstaller
# puts _MEIPASS on LD_LIBRARY_PATH for child processes, so a copied libgcc
# shadows the real one for every runtime envxx launches. With this build,
# 'envxx node22' died on the runner's libgcc instead of using the system's.
#
# libpython is exempt because it does not live under /usr/lib: it comes from
# the pinned python-build-standalone interpreter and has to travel with the
# binary. 'exclude_system_libraries' keeps anything matching '*python*'.
import os

shim = os.path.join(SPECPATH, "..", "envxx", "data", "envxx-shim.exe")

a = Analysis(
    [os.path.join(SPECPATH, "..", "envxx", "__main__.py")],
    pathex=[os.path.join(SPECPATH, "..")],
    binaries=[],
    datas=[(shim, "envxx/data")],
    hiddenimports=["envxx"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
a.exclude_system_libraries()

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="envxx",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
