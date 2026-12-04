"""TotK Recomp Discord Rich Presence (HP + Location) patcher backend.
Runs with the bundled Python of build-kit/ or TotK-Setup/ (Python 3.14 stdlib only), or system Python 3."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


def log(msg):
    print(msg, flush=True)


def find_bin(folder, stem):
    folder = Path(folder)
    for suf in (('.exe', '') if os.name == 'nt' else ('', '.exe')):
        cand = folder / (stem + suf)
        if cand.is_file():
            return cand
    return folder / (stem + ('.exe' if os.name == 'nt' else ''))


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for blk in iter(lambda: f.read(1 << 20), b''):
            h.update(blk)
    return h.hexdigest()


def backup_once(path):
    path = Path(path)
    if not path.is_file():
        return
    bak = path.with_name(path.name + '.orig')
    if not bak.exists():
        shutil.copy2(path, bak)
        log(f'  [backup] {path.name} -> {bak.name}')


def patch_romfs_c(romfs_c_path, fallback_romfs_c):
    text = romfs_c_path.read_text(encoding='utf-8')
    if 'discord_note_romfs_open' in text:
        log('  [ok] romfs.c already contains discord_note_romfs_open')
        return
    if '#include "discord_state.h"' not in text:
        if '#include "cfg.h"\n' in text:
            text = text.replace('#include "cfg.h"\n', '#include "cfg.h"\n#include "discord_state.h"\n', 1)
        elif '#include "fs.h"\n' in text:
            text = text.replace('#include "fs.h"\n', '#include "discord_state.h"\n#include "fs.h"\n', 1)
        else:
            log('  [info] replacing romfs.c with bundled version')
            shutil.copy2(fallback_romfs_c, romfs_c_path)
            return
    if 'open_note(p, ov);\n' in text:
        text = text.replace('open_note(p, ov);\n', 'open_note(p, ov);\n            discord_note_romfs_open(p);\n', 1)
    elif '*out = ROMFS_HANDLE_BASE + j;' in text:
        m = re.search(r'(\*out\s*=\s*ROMFS_HANDLE_BASE\s*\+\s*j;.*?plat_mutex_unlock\(&lock\);\r?\n)', text, re.S)
        if m:
            text = text[:m.end()] + '            discord_note_romfs_open(p);\n' + text[m.end():]
        else:
            shutil.copy2(fallback_romfs_c, romfs_c_path)
            return
    else:
        shutil.copy2(fallback_romfs_c, romfs_c_path)
        return
    romfs_c_path.write_text(text, encoding='utf-8', newline='\n')
    log('  [patched] romfs.c (+discord_note_romfs_open)')


def defined_symbols(llvm_nm, archive):
    if not llvm_nm or not Path(llvm_nm).is_file() or not Path(archive).is_file():
        return None
    r = subprocess.run([str(llvm_nm), '--defined-only', str(archive)], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    syms = set()
    for line in r.stdout.splitlines():
        parts = line.split()
        if parts:
            syms.add(parts[-1])
    return syms


def update_archive(llvm_ar, llvm_nm, archive, payload_variant_dir):
    archive = Path(archive)
    if not archive.is_file():
        return False
    backup_once(archive)
    objs = [payload_variant_dir / 'discord_state.o', payload_variant_dir / 'discord_rpc.o']
    defs = defined_symbols(llvm_nm, archive)
    cfg_obj = payload_variant_dir / 'cfg.o'
    if cfg_obj.is_file():
        if defs is None or {'input_prompts_folder', 'input_prompts_pick'}.issubset(defs):
            objs.append(cfg_obj)
            log(f'  [ar] updating {archive.name} with discord_state.o, discord_rpc.o, cfg.o')
        else:
            log(f'  [ar] updating {archive.name} with discord_state.o, discord_rpc.o (keeping existing cfg.o)')
    mc_obj = payload_variant_dir / 'menu_cursor.o'
    if mc_obj.is_file():
        if defs is None or 'menu_ui_open' in defs:
            objs.append(mc_obj)
            log(f'  [ar] updating {archive.name} with menu_cursor.o (guarded eui::ScreenMgr slot read)')
        else:
            log(f'  [ar] keeping the existing menu_cursor.o (archive predates menu_cursor)')
    subprocess.run([str(llvm_ar), 'rcs', str(archive), *[str(o) for o in objs]], check=True)
    return True


# The [discord] status parts the runtime reads (cfg.c metas); written into totk.ini only when absent, so a value the
# player already set is never overwritten.
DISCORD_SHOW_KEYS = ('discord_location', 'discord_hearts', 'discord_coords', 'discord_afk')


def ensure_discord_show_keys(text):
    added = []
    for key in DISCORD_SHOW_KEYS:
        if re.search(r'(?m)^\s*' + re.escape(key) + r'\s*=', text):
            continue
        if '[discord]' in text:
            text = text.replace('[discord]', f'[discord]\n{key} = 1', 1)
        else:
            sep = '' if text.endswith('\n') else '\n'
            text = text + f'{sep}\n[discord]\n{key} = 1\n'
        added.append(key)
    return text, added


def update_ini_enable_discord(ini_path):
    ini_path = Path(ini_path)
    if not ini_path.is_file():
        text, added = ensure_discord_show_keys('[discord]\ndiscord_rpc = 1\n')
        ini_path.write_text(text, encoding='utf-8', newline='\n')
        log('  [ini] created totk.ini with discord_rpc = 1' + (f' and {", ".join(added)}' if added else ''))
        return
    text = ini_path.read_text(encoding='utf-8', errors='replace')
    changed = False
    m = re.search(r'(?m)^(\s*discord_rpc\s*=\s*)([^\s#;]+)(.*)$', text)
    if m:
        cur = m.group(2).strip().lower()
        if cur in ('1', 'true', 'yes', 'on', 'playing'):
            log(f'  [ini] totk.ini already has discord_rpc = {m.group(2).strip()}')
        else:
            backup_once(ini_path)
            text = text[:m.start()] + f'{m.group(1)}1{m.group(3)}' + text[m.end():]
            changed = True
            log('  [ini] updated discord_rpc = 1 in totk.ini')
    else:
        mc = re.search(r'(?m)^(\s*[#;]\s*discord_rpc\s*=\s*\S+.*)$', text)
        backup_once(ini_path)
        if mc:
            text = text[:mc.end()] + '\ndiscord_rpc = 1' + text[mc.end():]
        elif '[discord]' in text:
            text = text.replace('[discord]', '[discord]\ndiscord_rpc = 1', 1)
        else:
            sep = '' if text.endswith('\n') else '\n'
            text = text + f'{sep}\n[discord]\ndiscord_rpc = 1\n'
        changed = True
        log('  [ini] enabled discord_rpc = 1 in totk.ini')
    text, added = ensure_discord_show_keys(text)
    if added:
        if not changed:
            backup_once(ini_path)
        changed = True
        log(f'  [ini] added {", ".join(added)} = 1 to totk.ini ([discord] status parts)')
    if changed:
        ini_path.write_text(text, encoding='utf-8', newline='\n')


def patch_kit_folder(kit_dir, payload_dir):
    kit_dir = Path(kit_dir)
    rt_dir = kit_dir / 'runtime'
    llvm_ar = find_bin(kit_dir / 'llvm' / 'bin', 'llvm-ar')
    llvm_nm = find_bin(kit_dir / 'llvm' / 'bin', 'llvm-nm')
    if not llvm_ar.is_file():
        raise RuntimeError(f'llvm-ar not found at {llvm_ar}')

    shutil.copy2(payload_dir / 'src' / 'discord_state.h', rt_dir / 'discord_state.h')
    log('  [copy] runtime/discord_state.h')
    for name in ('discord_state.c', 'discord_rpc.c', 'menu_cursor.c', 'cfg.c'):
        src = payload_dir / 'src' / name
        if src.is_file():
            backup_once(rt_dir / name)
            shutil.copy2(src, rt_dir / name)
            log(f'  [copy] runtime/{name}')
    romfs_c = rt_dir / 'romfs.c'
    if romfs_c.is_file():
        backup_once(romfs_c)
        patch_romfs_c(romfs_c, payload_dir / 'src' / 'romfs.c')
    else:
        shutil.copy2(payload_dir / 'src' / 'romfs.c', romfs_c)
        log('  [copy] runtime/romfs.c')

    ini_ex = kit_dir / 'totk.ini.example'
    if ini_ex.is_file():
        backup_once(ini_ex)
        shutil.copy2(payload_dir / 'src' / 'totk.ini.example', ini_ex)

    ok_v3 = update_archive(llvm_ar, llvm_nm, rt_dir / 'libtotkrt.a', payload_dir / 'v3')
    ok_v2 = update_archive(llvm_ar, llvm_nm, rt_dir / 'libtotkrt-v2.a', payload_dir / 'v2')
    if not ok_v3 and not ok_v2:
        raise RuntimeError(f'Neither libtotkrt.a nor libtotkrt-v2.a found in {rt_dir}')


def compute_install_stamp(rt_dir, runtime_lib, install_side):
    files = sorted(
        (p for p in rt_dir.rglob('*') if p.is_file() and
         (p.suffix in ('.h', '.inc') or (p.parent == rt_dir and p.name in install_side))),
        key=lambda p: p.relative_to(rt_dir).as_posix()
    )
    h = hashlib.sha256()
    for p in files:
        h.update(f'{p.relative_to(rt_dir).as_posix()} {sha256_file(p)}\n'.encode())
    h.update(f'libtotkrt.a {sha256_file(runtime_lib)}\n'.encode())
    return h.hexdigest() + '\n'


def rebuild_installed_exe(dest_dir, kit_dir):
    dest_dir = Path(dest_dir).resolve()
    kit_dir = Path(kit_dir).resolve()
    exe_name = 'totk.exe' if (os.name == 'nt' or (dest_dir / 'totk.exe').is_file()) else 'totk'
    target_exe = dest_dir / exe_name

    if target_exe.is_file():
        try:
            with open(target_exe, 'r+b'):
                pass
        except PermissionError:
            raise RuntimeError(f'{target_exe} is currently running or locked! Close the game first and run the patcher again.')

    state_path = dest_dir / 'totk-install.json'
    state = json.loads(state_path.read_text(encoding='utf-8')) if state_path.is_file() else {}
    cpu = state.get('steps', {}).get('compile', {}).get('cpu', 'v3')
    ver_str = state.get('steps', {}).get('check', {}).get('update_version', '')

    work_dir = dest_dir / 'build-cache' / 'work'
    build_dir = work_dir / 'build'
    gen_dir = work_dir / 'gen'
    ninja_bin = find_bin(kit_dir / 'bin', 'ninja')
    rt_dir = kit_dir / 'runtime'
    rt_lib = rt_dir / ('libtotkrt-v2.a' if cpu == 'v2' and (rt_dir / 'libtotkrt-v2.a').is_file() else 'libtotkrt.a')

    built_exe = build_dir / exe_name
    build_ninja = build_dir / 'build.ninja'

    env = dict(os.environ)
    env['PATH'] = str(kit_dir / 'llvm' / 'bin') + os.pathsep + str(kit_dir / 'bin') + os.pathsep + env.get('PATH', '')

    if build_ninja.is_file() and ninja_bin.is_file():
        install_side = {'romfs.c', 'patches.c', 'ov_zstd.c', 'mouse_direct.c', 'ov_ability.c', 'plugin_init.c', 'freecam.c'}
        bg = kit_dir / 'tools' / 'build_game.py'
        if bg.is_file():
            m = re.search(r'INSTALL_SIDE\s*=\s*\{([^}]+)\}', bg.read_text(encoding='utf-8', errors='replace'))
            if m:
                parsed = set(re.findall(r"'([^']+)'|\"([^\"]+)\"", m.group(1)))
                install_side = {a or b for a, b in parsed}
        stamp_path = build_dir / 'obj' / 'runtime' / 'inputs.sha256'
        if stamp_path.parent.is_dir():
            stamp_path.write_text(compute_install_stamp(rt_dir, rt_lib, install_side), encoding='utf-8', newline='\n')
        os.utime(rt_dir / 'romfs.c', None)
        built_exe.unlink(missing_ok=True)
        log(f'  [ninja] compiling updated romfs.c and linking {exe_name} ({cpu})...')
        subprocess.run([str(ninja_bin), '-f', str(build_ninja)], cwd=str(kit_dir), env=env, check=True)
    elif (kit_dir / 'tools' / 'build_game.py').is_file() and gen_dir.is_dir():
        if not ver_str:
            for cand in ('1.4.3', '1.2.1', '1.1.0'):
                if (kit_dir / 'tools' / 'data' / f'expected-v{cand}.json').is_file():
                    ver_str = cand
                    break
        vtag = 'v' + ver_str.replace('.', '')
        pgo = kit_dir / 'data' / f'pgo-{vtag}.profdata'
        py_bin = find_bin(kit_dir / 'python', 'python')
        if not py_bin.is_file():
            py_bin = Path(sys.executable)
        cmd = [
            str(py_bin), str(kit_dir / 'tools' / 'build_game.py'),
            '--gen', str(gen_dir), '--out', str(build_dir),
            '--toolchain', str(kit_dir / 'llvm'), '--cpu', cpu,
            '--deps', str(rt_dir / 'deps'), '--runtime', str(rt_dir),
            '--runtime-lib', str(rt_lib), '--ninja', str(ninja_bin),
            '--version', vtag,
            '--expected', str(kit_dir / 'tools' / 'data' / f'expected-v{ver_str}.json'),
            '--exefs', str(dest_dir / 'exefs'), '--romfs', str(dest_dir / 'romfs'),
            '--profile', str(dest_dir / 'profile'), '--portable',
        ]
        if pgo.is_file():
            cmd += ['--pgo', str(pgo)]
        log(f'  [build_game] building {exe_name} ({vtag}, {cpu})...')
        subprocess.run(cmd, cwd=str(kit_dir), env=env, check=True)
    else:
        raise RuntimeError(f'Build cache not found in {work_dir}. Run TotK-Setup once to install/rebuild.')

    if not built_exe.is_file():
        raise RuntimeError(f'Link finished without producing {built_exe}')

    backup_once(target_exe)
    tmp_exe = target_exe.with_name(target_exe.name + '.new')
    shutil.copy2(built_exe, tmp_exe)
    os.replace(tmp_exe, target_exe)
    new_sha = sha256_file(target_exe)
    log(f'  [done] Updated {target_exe} (SHA-256: {new_sha[:16]}...)')

    if state_path.is_file() and 'steps' in state and 'compile' in state['steps']:
        state['steps']['compile']['exe_sha256'] = new_sha
        tmp_st = state_path.with_name(state_path.name + '.tmp')
        tmp_st.write_text(json.dumps(state, indent=2) + '\n', encoding='utf-8', newline='\n')
        os.replace(tmp_st, state_path)

    update_ini_enable_discord(dest_dir / 'totk.ini')


def patch_repo_checkout(repo_dir, payload_dir):
    repo_dir = Path(repo_dir)
    src = payload_dir / 'src'
    for name in ('discord_state.h', 'discord_state.c', 'discord_rpc.c', 'cfg.c', 'romfs.c', 'menu_cursor.c'):
        dst = repo_dir / 'runtime' / name
        backup_once(dst)
        shutil.copy2(src / name, dst)
        log(f'  [repo] runtime/{name}')
    for name in ('totk.ini.example', 'THIRD_PARTY_NOTICES.md'):
        if (src / name).is_file():
            dst = repo_dir / name
            backup_once(dst)
            shutil.copy2(src / name, dst)
            log(f'  [repo] {name}')
    if (src / 'discord_state_check.py').is_file() and (repo_dir / 'tests').is_dir():
        shutil.copy2(src / 'discord_state_check.py', repo_dir / 'tests' / 'discord_state_check.py')
        log('  [repo] tests/discord_state_check.py')


def restore_backups(target_dir):
    target_dir = Path(target_dir).resolve()
    restored = 0
    roots = [target_dir]
    if (target_dir / 'build-kit').is_dir():
        roots.append(target_dir / 'build-kit')
        if (target_dir / 'build-kit' / 'runtime').is_dir():
            roots.append(target_dir / 'build-kit' / 'runtime')
    if (target_dir / 'runtime').is_dir():
        roots.append(target_dir / 'runtime')
    for r in roots:
        for orig in sorted(r.glob('*.orig')):
            dst = orig.with_name(orig.name[:-5])
            shutil.copy2(orig, dst)
            orig.unlink()
            log(f'  [restore] {dst}')
            restored += 1
    return restored


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == '--restore':
        n = restore_backups(sys.argv[2])
        log(f'Restored {n} backup file(s).')
        log('SUCCESS_RESTORE')
        return
    if len(sys.argv) < 3:
        sys.exit('Usage: apply_patch.py <payload_dir> <target_dir>')
    payload_dir = Path(sys.argv[1]).resolve()
    target_dir = Path(sys.argv[2]).resolve()
    log(f'Target folder: {target_dir}')

    if (target_dir / 'build-kit' / 'runtime').is_dir():
        log('Mode: Installed TotK Recomp game folder (build-kit detected)')
        patch_kit_folder(target_dir / 'build-kit', payload_dir)
        rebuild_installed_exe(target_dir, target_dir / 'build-kit')
        log('SUCCESS_INSTALLED')
        return

    if (target_dir / 'runtime' / 'libtotkrt.a').is_file() and (target_dir / 'llvm' / 'bin').is_dir():
        log('Mode: TotK-Setup installer kit folder')
        patch_kit_folder(target_dir, payload_dir)
        log('SUCCESS_SETUP_KIT')
        return

    if (target_dir / 'tools' / 'build_game.py').is_file() and (target_dir / 'runtime' / 'discord_rpc.c').is_file():
        log('Mode: Source repository checkout')
        patch_repo_checkout(target_dir, payload_dir)
        log('SUCCESS_REPO')
        return

    raise RuntimeError(
        f'Folder "{target_dir}" is not a recognized TotK Recomp game folder (no build-kit/), '
        'TotK-Setup folder, or source repository.'
    )


if __name__ == '__main__':
    main()
