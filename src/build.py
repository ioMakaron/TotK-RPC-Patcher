#!/usr/bin/env python3
"""Builds TotK-Discord-Patcher.exe from this repository.

    python3 src/build.py                       # downloads llvm-mingw + zstd headers into build/ (Linux host)
    python3 src/build.py --host-test           # also runs the payload parser self-test with the host compiler
    python3 src/build.py --llvm <toolchain> --zstd-include <dir> --out my.exe

Steps:
  1. writes build/gen/layout.h (the one constant the runtime sources need from the game build's generated header)
  2. fetches the pinned llvm-mingw toolchain (Linux host) and the pinned zstd headers, unless given explicitly
  3. compiles the payload objects (v2/v3) from runtime/ (-gline-tables-only, they live inside the exe)
  4. packs them with src/apply_patch.py and the runtime sources into build/payload.h (src/make_payload.py)
  5. compiles the GUI (TotK-RPC-Patcher.c) and links TotK-Discord-Patcher.exe

On a Windows host pass a native llvm-mingw toolchain (MSYS2 UCRT64 or the llvm-mingw release zip) with --llvm;
the pinned download is the Linux-host cross toolchain the release kit builds with.
"""
import argparse
import subprocess
import sys
import tarfile
import urllib.request
import shutil
from pathlib import Path

SRC = Path(__file__).resolve().parent
ROOT = SRC.parent
BUILD = ROOT / 'build'

LLVM_MINGW_TAG = '20261020'
LLVM_LINUX_URL = (f'https://github.com/mstorsjo/llvm-mingw/releases/download/{LLVM_MINGW_TAG}/'
                  f'llvm-mingw-{LLVM_MINGW_TAG}-ucrt-ubuntu-22.04-x86_64.tar.xz')
ZSTD_TAG = 'v1.5.6'
ZSTD_RAW = f'https://raw.githubusercontent.com/facebook/zstd/{ZSTD_TAG}/lib'
ZSTD_HEADERS = ('zstd.h', 'zstd_errors.h', 'zdict.h')
OBJ_SOURCES = ('discord_state', 'discord_rpc', 'menu_cursor', 'cfg')


def fetch(url, dst):
    print(f'fetch {url}')
    urllib.request.urlretrieve(url, dst)


def prepare_zstd(include):
    include.mkdir(parents=True, exist_ok=True)
    for name in ZSTD_HEADERS:
        dst = include / name
        if dst.is_file():
            continue
        fetch(f'{ZSTD_RAW}/{name}', dst)


def prepare_llvm(llvm, work):
    if llvm:
        llvm = Path(llvm).resolve()
        if not (llvm / 'bin' / 'x86_64-w64-mingw32-clang.exe').is_file() and \
           not (llvm / 'bin' / 'x86_64-w64-mingw32-clang').is_file():
            sys.exit(f'build: {llvm} has no bin/x86_64-w64-mingw32-clang')
        return llvm
    tool = shutil.which('x86_64-w64-mingw32-clang')
    if tool:
        return Path(tool).resolve().parent.parent
    if not sys.platform.startswith('linux'):
        sys.exit('build: pass --llvm <llvm-mingw toolchain> (a native Windows toolchain: MSYS2 UCRT64 or '
                 f'the llvm-mingw {LLVM_MINGW_TAG} release zip)')
    tar = work / f'llvm-mingw-{LLVM_MINGW_TAG}.tar.xz'
    if not tar.is_file():
        fetch(LLVM_LINUX_URL, tar)
    out = work / 'llvm-mingw'
    if not (out / 'bin' / 'x86_64-w64-mingw32-clang').is_file():
        print('unpacking the toolchain...')
        with tarfile.open(tar) as t:
            t.extractall(out)
    return (out / f'llvm-mingw-{LLVM_MINGW_TAG}-ucrt-ubuntu-22.04-x86_64').resolve()


def run(cmd):
    print(' '.join(str(c) for c in cmd))
    subprocess.run([str(c) for c in cmd], check=True)


def main():
    ap = argparse.ArgumentParser(description='build TotK-Discord-Patcher.exe')
    ap.add_argument('--llvm', help='llvm-mingw toolchain folder (bin/x86_64-w64-mingw32-clang); '
                                   'downloaded on a Linux host by default')
    ap.add_argument('--zstd-include', type=Path, help='folder with zstd.h, zstd_errors.h, zdict.h '
                                                      '(downloaded by default)')
    ap.add_argument('--out', type=Path, default=ROOT / 'TotK-Discord-Patcher.exe')
    ap.add_argument('--host-test', action='store_true',
                    help='build and run the payload parser self-test with the host compiler (gcc/clang)')
    args = ap.parse_args()

    gen = BUILD / 'gen'
    gen.mkdir(parents=True, exist_ok=True)
    (gen / 'layout.h').write_text(
        '// Stand-in for the game build\'s generated layout.h: main\'s guest base is the same for every game\n'
        '// version (host.h: MOD_<X>_BASE from layout.h, from 0x70_0000_0000). Written by src/build.py.\n'
        '#define MOD_MAIN_BASE 0x7000000000ull\n', encoding='utf-8')

    zstd_inc = args.zstd_include.resolve() if args.zstd_include else BUILD / 'zstd-include'
    prepare_zstd(zstd_inc)
    llvm = prepare_llvm(args.llvm, BUILD)
    clang = llvm / 'bin' / 'x86_64-w64-mingw32-clang'
    if not clang.is_file():
        clang = clang.with_suffix('.exe')

    common = ['-std=gnu11', '-O2', '-fno-strict-aliasing', '-fms-extensions', '-Wall', '-Wextra', '-Werror',
              '-Wno-unused-parameter', '-D_CRT_SECURE_NO_WARNINGS', '-DWIN32_LEAN_AND_MEAN', '-DNOMINMAX',
              f'-I{gen}', f'-I{ROOT / "runtime"}', f'-I{zstd_inc}']

    objdir = BUILD / 'obj'
    for variant, arch in (('v2', '-march=x86-64-v2'), ('v3', '-march=x86-64-v3')):
        out = objdir / variant
        out.mkdir(parents=True, exist_ok=True)
        for src in OBJ_SOURCES:
            run([clang, *common, arch, '-gline-tables-only', '-c', ROOT / 'runtime' / f'{src}.c',
                 '-o', out / f'{src}.o'])

    run([sys.executable, SRC / 'make_payload.py', '--objdir', objdir, '--out', BUILD / 'payload.h'])

    run([clang, '-std=gnu11', '-O2', '-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter', '-DUNICODE',
         '-D_UNICODE', f'-I{BUILD}', SRC / 'TotK-RPC-Patcher.c', '-o', args.out,
         '-municode', '-mwindows', '-lshell32', '-lole32', '-lgdi32'])
    print(f'built {args.out}')

    if args.host_test:
        cc = shutil.which('gcc') or shutil.which('clang')
        if not cc:
            sys.exit('build: --host-test needs gcc or clang on PATH')
        run([cc, '-std=gnu11', '-O2', '-Wall', '-Wextra', f'-I{BUILD}', '-DPARSER_TEST',
             SRC / 'TotK-RPC-Patcher.c', '-o', BUILD / 'paytest'])
        run([BUILD / 'paytest'])


if __name__ == '__main__':
    main()
