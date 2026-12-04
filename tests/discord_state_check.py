"""Discord Rich Presence live hearts and localized location state (runtime/discord_state.c), without game files.

Builds synthetic SARC, MSBT (including UTF-16 furigana 0x000E tags with zero group/type words and 0x000F closing tags),
BYML v7 (0xC4 DictionaryWithRemap + 0xC8 MonoTypedArray) and BYML v2 (0xC1 Dictionary + 0xC0 Array) blobs in Python,
compiles runtime/discord_state.c into a harness with mock RomFS and guest memory, compresses the archives with a real
non-zero Zstandard dictionary packed in Pack/ZsDic.pack.zs (both known-size and streaming unknown-size frames), and
verifies:
  - quarter-heart formatting (full, ¼/½/¾, 0 HP, yellow ExtraLife, clamping and invalid bounds)
  - RFC 8259 UTF-8 JSON escaping, 128-codepoint boundary truncation, 1-codepoint padding and SET_ACTIVITY JSON layout
  - title-screen gating (frame_step_world_us < 0 and TitleScene)
  - GameDataMgr fast-path (1.4.3) and dynamic writable-segment scan (1.2.1), Sequence_CurrentBanc FixedSafeString<64>,
    resident Player actor walk (1.4.3 / 1.2.1 / 1.1.0) and World_PlayerPos fallback
  - 3D spatial resolution across explicit volumes, Shrine/Town/Region tiers, Shop filtering, Sky/Surface/Depths layers,
    Banc/GameBancParam/<Scene> transitions (ignoring SmallDungeonBase and DistanceView), live language switching and
    fallback to USen when a build lacks the requested Mals archive.

Run with .venv: python tests/discord_state_check.py [--cc <clang.exe>]
"""
import argparse
import json
import os
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def sarc_hash(name: str) -> int:
    h = 0
    for b in name.encode('utf-8'):
        h = (h * 0x65 + b) & 0xFFFFFFFF
    return h


def build_sarc(files: dict[str, bytes]) -> bytes:
    items = sorted(files.items(), key=lambda kv: sarc_hash(kv[0]))
    sfnt_body = bytearray()
    name_offs = []
    for name, _ in items:
        name_offs.append(len(sfnt_body) // 4)
        raw = name.encode('utf-8') + b'\x00'
        while len(raw) % 4:
            raw += b'\x00'
        sfnt_body += raw

    data_body = bytearray()
    sfat_nodes = bytearray()
    for (name, payload), noff in zip(items, name_offs):
        while len(data_body) % 8:
            data_body += b'\x00'
        lo = len(data_body)
        data_body += payload
        hi = len(data_body)
        attr = (1 << 24) | noff
        sfat_nodes += struct.pack('<IIII', sarc_hash(name), attr, lo, hi)

    sarc_hdr_sz = 0x14
    sfat_hdr = struct.pack('<4sHHII', b'SFAT', 12, len(items), 0x65, 0)[:12]
    sfnt_hdr = struct.pack('<4sHH', b'SFNT', 8, 0)
    meta_len = sarc_hdr_sz + len(sfat_hdr) + len(sfat_nodes) + len(sfnt_hdr) + len(sfnt_body)
    data_off = (meta_len + 15) & ~15
    pad = b'\x00' * (data_off - meta_len)
    total = data_off + len(data_body)
    sarc_hdr = struct.pack('<4sHHIII', b'SARC', sarc_hdr_sz, 0xFEFF, total, data_off, 0x0100)
    return bytes(sarc_hdr + sfat_hdr + sfat_nodes + sfnt_hdr + sfnt_body + pad + data_body)


def msbt_label_hash(label: str, groups: int) -> int:
    h = 0
    for b in label.encode('ascii'):
        h = (h * 0x492 + b) & 0xFFFFFFFF
    return h % groups


def build_msbt(entries: list[tuple[str, bytes]]) -> bytes:
    groups = 7
    buckets: list[list[tuple[str, int]]] = [[] for _ in range(groups)]
    for idx, (key, _) in enumerate(entries):
        buckets[msbt_label_hash(key, groups)].append((key, idx))

    lbl_header = bytearray(4 + groups * 8)
    struct.pack_into('<I', lbl_header, 0, groups)
    lbl_records = bytearray()
    for g in range(groups):
        off = len(lbl_header) + len(lbl_records)
        struct.pack_into('<II', lbl_header, 4 + g * 8, len(buckets[g]), off)
        for key, idx in buckets[g]:
            kb = key.encode('ascii')
            lbl_records += struct.pack('<B', len(kb)) + kb + struct.pack('<I', idx)
    lbl_payload = bytes(lbl_header + lbl_records)
    lbl_pad = b'\xAB' * (((len(lbl_payload) + 15) & ~15) - len(lbl_payload))
    lbl_sec = struct.pack('<4sI8x', b'LBL1', len(lbl_payload)) + lbl_payload + lbl_pad

    txt_offs = bytearray(4 + len(entries) * 4)
    struct.pack_into('<I', txt_offs, 0, len(entries))
    txt_data = bytearray()
    for idx, (_, u16_raw) in enumerate(entries):
        struct.pack_into('<I', txt_offs, 4 + idx * 4, len(txt_offs) + len(txt_data))
        txt_data += u16_raw + b'\x00\x00'
    txt_payload = bytes(txt_offs + txt_data)
    txt_pad = b'\xAB' * (((len(txt_payload) + 15) & ~15) - len(txt_payload))
    txt_sec = struct.pack('<4sI8x', b'TXT2', len(txt_payload)) + txt_payload + txt_pad

    body = lbl_sec + txt_sec
    hdr = struct.pack('<8sH2xBBH2xI10x', b'MsgStdBn', 0xFEFF, 1, 3, 2, 0x20 + len(body))
    return hdr + body


def u16_text(s: str) -> bytes:
    return s.encode('utf-16-le')


def u16_ruby_tag(ruby_reading: str) -> bytes:
    rb = ruby_reading.encode('utf-16-le')
    param = struct.pack('<HH', 4, len(rb)) + rb
    if len(param) % 2:
        param += b'\x00'
    # group = 0, type = 0 (note the 0x0000 words right after 0x000E!)
    return struct.pack('<HHHH', 0x000E, 0x0000, 0x0000, len(param)) + param


def u16_close_tag() -> bytes:
    return struct.pack('<HHH', 0x000F, 0x0000, 0x0002)


def build_str_table(strings: list[str]) -> bytes:
    count = len(strings)
    offs_sz = 4 + (count + 1) * 4
    pool = bytearray()
    rel = []
    for s in strings:
        rel.append(offs_sz + len(pool))
        pool += s.encode('utf-8') + b'\x00'
    rel.append(offs_sz + len(pool))
    out = bytearray()
    out += struct.pack('<I', 0xC2 | (count << 8))
    for r in rel:
        out += struct.pack('<I', r)
    out += pool
    while len(out) % 4:
        out += b'\x00'
    return bytes(out)


def build_location_byml(categories: dict[str, list[dict]], v7: bool) -> bytes:
    key_set = set(categories.keys()) | {'RigidBodyShapeType'}
    str_set = set()
    for items in categories.values():
        for it in items:
            key_set.update(it.keys())
            str_set.add(it['LocationName'])
    keys = sorted(key_set)
    strs = sorted(str_set)
    k_idx = {k: i for i, k in enumerate(keys)}
    s_idx = {s: i for i, s in enumerate(strs)}

    buf = bytearray(16)
    key_off = len(buf)
    buf += build_str_table(keys)
    str_off = len(buf)
    buf += build_str_table(strs)

    dict_tag = 0xC4 if v7 else 0xC1

    def emit_f32_vec3(v):
        off = len(buf)
        if v7:
            buf.extend(struct.pack('<IB3xfff', 0xC8 | (3 << 8), 0xD2, v[0], v[1], v[2]))
        else:
            buf.extend(struct.pack('<IBBBBfff', 0xC0 | (3 << 8), 0xD2, 0xD2, 0xD2, 0, v[0], v[1], v[2]))
        return (0xC8 if v7 else 0xC0), off

    def emit_vec3_list(vecs):
        sub = [emit_f32_vec3(v) for v in vecs]
        off = len(buf)
        n = len(sub)
        if v7:
            buf.extend(struct.pack('<IB3x', 0xC8 | (n << 8), sub[0][0]))
            for _, soff in sub:
                buf.extend(struct.pack('<I', soff))
            return 0xC8, off
        buf.extend(struct.pack('<I', 0xC0 | (n << 8)))
        for st, _ in sub:
            buf.append(st)
        while len(buf) % 4:
            buf.append(0)
        for _, soff in sub:
            buf.extend(struct.pack('<I', soff))
        return 0xC0, off

    def emit_dict(kv_pairs):
        ordered = sorted(kv_pairs, key=lambda kv: k_idx[kv[0]])
        off = len(buf)
        buf.extend(struct.pack('<I', dict_tag | (len(ordered) << 8)))
        for k, (vt, vv) in ordered:
            buf.extend(struct.pack('<II', k_idx[k] | (vt << 24), vv))
        if v7:
            # DictionaryWithRemap trails with remap bytes that readers ignore past count * 8.
            buf.extend(b'\x00\x00\x00\x00')
        return dict_tag, off

    cat_entries = []
    for cname, items in categories.items():
        item_nodes = []
        for it in items:
            kv = [('LocationName', (0xA0, s_idx[it['LocationName']]))]
            kv.append(('Trans', emit_vec3_list(it['Trans'])))
            if 'Scale' in it:
                kv.append(('Scale', emit_vec3_list(it['Scale'])))
            if 'Shape' in it:
                kv.append(('RigidBodyShapeType', (0xD1, it['Shape'])))
            item_nodes.append(emit_dict(kv))
        arr_off = len(buf)
        n = len(item_nodes)
        if v7 and n > 0:
            buf.extend(struct.pack('<IB3x', 0xC8 | (n << 8), dict_tag))
            for _, ioff in item_nodes:
                buf.extend(struct.pack('<I', ioff))
            cat_entries.append((cname, (0xC8, arr_off)))
        else:
            buf.extend(struct.pack('<I', 0xC0 | (n << 8)))
            for it_t, _ in item_nodes:
                buf.append(it_t)
            while len(buf) % 4:
                buf.append(0)
            for _, ioff in item_nodes:
                buf.extend(struct.pack('<I', ioff))
            cat_entries.append((cname, (0xC0, arr_off)))

    _, root_off = emit_dict(cat_entries)
    ver = 7 if v7 else 2
    struct.pack_into('<2sHIII', buf, 0, b'YB', ver, key_off, str_off, root_off)
    return bytes(buf)


def c_array(name: str, data: bytes) -> str:
    hexes = ', '.join(f'0x{b:02x}' for b in data)
    return f'static const uint8_t {name}[{len(data)}] = {{{hexes}}};\n'


def make_blobs_h() -> str:
    usen_loc = build_msbt([
        ('RegionAlpha', u16_text('Alpha Plains')),
        ('TownAlpha', u16_text('Alpha Outpost')),
        ('ShopAlpha', u16_text('General Shop Counter')),
        ('SkyCluster01', u16_text('High Sky Cluster')),
        ('VolVault', u16_text('Inner Vault')),
        ('DepthsMine', u16_text('Subterranean Forge')),
        ('MinusField', u16_text('The Chasm')),
    ])
    usen_dng = build_msbt([
        ('ShrineBeta', u16_text('Beta Trial Shrine')),
        ('Dungeon001', u16_text('Chamber of Trial')),
        ('LargeDungeonWind', u16_text('Gale Citadel')),
    ])
    jpja_loc = build_msbt([
        # Starts with a 0x000E 0x0000 0x0000 ruby tag AND a 0x000F closing tag, plus a 1-kanji sky name!
        ('TownAlpha', u16_ruby_tag('あるふぁ') + u16_text('試練砦') + u16_close_tag()),
        ('RegionAlpha', u16_text('平原')),
        ('SkyCluster01', u16_text('空')),   # 1 Unicode codepoint -> padded to "空 " in SET_ACTIVITY
        ('MinusField', u16_text('地底')),
    ])
    jpja_dng = build_msbt([
        ('Dungeon001', u16_ruby_tag('しれん') + u16_text('試練の祠')),
    ])

    usen_sarc = build_sarc({
        'LocationMsg/Location.msbt': usen_loc,
        'LocationMsg/Dungeon.msbt': usen_dng,
    })
    jpja_sarc = build_sarc({
        'LocationMsg/Location.msbt': jpja_loc,
        'LocationMsg/Dungeon.msbt': jpja_dng,
    })

    main_byml = build_location_byml({
        'SpotBig': [{
            'LocationName': 'Work/Location/RegionAlpha.game__location__Location.gyml',
            'Trans': [(100.0, 120.0, 200.0)],
        }],
        'City': [{
            'LocationName': 'Work/Location/TownAlpha.game__location__Location.gyml',
            'Trans': [(100.0, 120.0, 200.0)],
        }],
        'ShopGeneral': [{
            'LocationName': 'Work/Location/ShopAlpha.game__location__Location.gyml',
            'Trans': [(100.0, 120.0, 200.0)],
        }],
        'Shrine': [{
            'LocationName': 'Work/Location/ShrineBeta.game__location__Location.gyml',
            'Trans': [(400.0, 120.0, 200.0)],
        }],
        'SkyArchipelago': [{
            'LocationName': 'Work/Location/SkyCluster01.game__location__Location.gyml',
            'Trans': [(100.0, 1100.0, 200.0)],
        }],
        'SpotMiddle': [{
            'LocationName': 'Work/Location/VolVault.game__location__Location.gyml',
            'Trans': [(800.0, 150.0, 800.0)],
            'Scale': [(20.0, 20.0, 20.0)],
            'Shape': 2,
        }],
    }, v7=True)

    minus_byml = build_location_byml({
        'SpotMiddle': [{
            'LocationName': 'Work/Location/DepthsMine.game__location__Location.gyml',
            'Trans': [(100.0, -450.0, 200.0)],
        }],
    }, v7=False)

    return (
        c_array('BLOB_USEN_SARC', usen_sarc)
        + c_array('BLOB_JPJA_SARC', jpja_sarc)
        + c_array('BLOB_MAIN_BYML', main_byml)
        + c_array('BLOB_MINUS_BYML', minus_byml)
    )


HARNESS = r'''
#include <assert.h>
#include <math.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <zdict.h>
#include <zstd.h>

#include "discord_state.h"
#include "fs.h"
#include "host.h"
#include "ov.h"
#include "platform/platform.h"
#include "test_blobs.h"

// ---- Runtime & platform stubs for isolated testing

extern int test_game_version(int set_to);

static int64_t g_world_us = -1;
int64_t frame_step_world_us(void) { return g_world_us; }

static uint64_t g_ticks = 60;
uint64_t frame_step_ticks(void) { return g_ticks; }

volatile int lw_taking_log = 0;

static const char *g_lang = "en-US";
const char *ov_language(void) { return g_lang; }

static const char *g_cfg_lang = "";
static const char *g_cfg_menu_lang = "";
static const char *g_cfg_discord_loc = "1", *g_cfg_discord_hearts = "1", *g_cfg_discord_coords = "1",
                  *g_cfg_discord_afk = "1";
static const char *g_sys_ui_lang = "en";
const char *cfg_value(const char *name) {
    if (!strcmp(name, "TOTK_LANG")) return g_cfg_lang;
    if (!strcmp(name, "TOTK_MENU_LANG")) return g_cfg_menu_lang;
    if (!strcmp(name, "TOTK_DISCORD_LOCATION")) return g_cfg_discord_loc;
    if (!strcmp(name, "TOTK_DISCORD_HEARTS")) return g_cfg_discord_hearts;
    if (!strcmp(name, "TOTK_DISCORD_COORDS")) return g_cfg_discord_coords;
    if (!strcmp(name, "TOTK_DISCORD_AFK")) return g_cfg_discord_afk;
    return "";
}
const char *plat_ui_language(void) { return g_sys_ui_lang; }

static uint64_t g_now_ms = 10000;
uint64_t plat_now_ns(void) { return g_now_ms * 1000000ull; }

void plat_mutex_init(PlatMutex *m) { (void)m; }
void plat_mutex_lock(PlatMutex *m) { (void)m; }
void plat_mutex_unlock(PlatMutex *m) { (void)m; }

void rt_log(const char *fmt, ...) {
    (void)fmt;
}

// Simulated open-screen state for the menu/UI and AFK checks. In the game these live in runtime/input.h (menu_cursor.c);
// here we drive them from the test so the Discord module can be exercised without the real ScreenMgr.
static char g_focus_screen[48];
static char g_open_screen[48];
static long g_menu_ui_focus_calls, g_menu_ui_open_calls;
int menu_ui_focus(char *screen, size_t n, uint64_t *node) {
    g_menu_ui_focus_calls++;
    *node = 0;
    if (g_focus_screen[0]) { snprintf(screen, n, "%s", g_focus_screen); return 1; }
    screen[0] = 0;
    return 0;
}
int menu_ui_open(const char *layout) {
    g_menu_ui_open_calls++;
    return g_open_screen[0] && !strcmp(g_open_screen, layout);
}

// Sparse guest virtual memory backed by regions.
typedef struct {
    uint64_t base;
    size_t size;
    uint8_t *data;
} GuestRegion;

static GuestRegion g_regions[16];
static int g_nregions;
static RtLoaded g_main_mod;

const RtLoaded *ldr_module(int i) { return i == 0 ? &g_main_mod : NULL; }

static uint8_t *alloc_region(uint64_t base, size_t size) {
    assert(g_nregions < 16);
    uint8_t *p = calloc(1, size);
    assert(p != NULL);
    g_regions[g_nregions++] = (GuestRegion){base, size, p};
    return p;
}

static void reset_guest(void) {
    for (int i = 0; i < g_nregions; i++) free(g_regions[i].data);
    g_nregions = 0;
    memset(&g_main_mod, 0, sizeof g_main_mod);
}

int plat_mem_read(uint64_t addr, void *out, size_t n) {
    for (int i = 0; i < g_nregions; i++) {
        GuestRegion *r = &g_regions[i];
        if (addr >= r->base && addr <= r->base + r->size && n <= r->base + r->size - addr) {
            memcpy(out, r->data + (addr - r->base), n);
            return 1;
        }
    }
    return 0;
}

static void guest_wr(uint64_t addr, const void *src, size_t n) {
    for (int i = 0; i < g_nregions; i++) {
        GuestRegion *r = &g_regions[i];
        if (addr >= r->base && addr <= r->base + r->size && n <= r->base + r->size - addr) {
            memcpy(r->data + (addr - r->base), src, n);
            return;
        }
    }
    assert(!"guest_wr out of range");
}

static void guest_u32(uint64_t addr, uint32_t v) { guest_wr(addr, &v, 4); }
static void guest_i32(uint64_t addr, int32_t v) { guest_wr(addr, &v, 4); }
static void guest_u64(uint64_t addr, uint64_t v) { guest_wr(addr, &v, 8); }
static void guest_f32(uint64_t addr, float v) { guest_wr(addr, &v, 4); }

// ---- Mock RomFS

typedef struct {
    const char *path;
    uint8_t *data;
    size_t size;
    int enabled;
} MockFile;

static MockFile g_files[16];
static int g_nfiles;
static int g_romfs_ready = 1;

static void add_mock_file(const char *path, const uint8_t *data, size_t size) {
    assert(g_nfiles < 16);
    uint8_t *copy = malloc(size ? size : 1);
    assert(copy != NULL);
    if (size) memcpy(copy, data, size);
    g_files[g_nfiles++] = (MockFile){path, copy, size, 1};
}

int romfs_owns(const char *path) {
    return g_romfs_ready && path && !strncmp(path, "content:/", 9);
}

uint32_t romfs_open(uint64_t *out, const char *path, int mode) {
    (void)mode;
    if (!romfs_owns(path)) return 1;
    const char *rel = path + 9;
    while (*rel == '/') rel++;
    for (int i = 0; i < g_nfiles; i++) {
        if (g_files[i].enabled && !strcmp(g_files[i].path, rel)) {
            *out = (uint64_t)(i + 1);
            discord_note_romfs_open(rel);
            return 0;
        }
    }
    return 1;
}

uint32_t romfs_size(int64_t *out, uint64_t h) {
    if (h < 1 || h > (uint64_t)g_nfiles) return 1;
    *out = (int64_t)g_files[h - 1].size;
    return 0;
}

uint32_t romfs_read(uint64_t *got, uint64_t h, int64_t off, void *buf, uint64_t sz) {
    if (h < 1 || h > (uint64_t)g_nfiles || off < 0) return 1;
    MockFile *f = &g_files[h - 1];
    if ((uint64_t)off >= f->size) { *got = 0; return 0; }
    uint64_t avail = f->size - (uint64_t)off;
    uint64_t n = sz < avail ? sz : avail;
    memcpy(buf, f->data + off, (size_t)n);
    *got = n;
    return 0;
}

void romfs_close(uint64_t h) { (void)h; }

uint32_t romfs_list(const char *path, int (*cb)(const char *name, int kind, uint64_t size, void *ctx), void *ctx) {
    if (!romfs_owns(path)) return 1;
    const char *dir = path + 9;
    while (*dir == '/') dir++;
    size_t dlen = strlen(dir);
    for (int i = 0; i < g_nfiles; i++) {
        if (!g_files[i].enabled) continue;
        const char *p = g_files[i].path;
        if (!strncmp(p, dir, dlen) && p[dlen] == '/' && !strchr(p + dlen + 1, '/'))
            if (!cb(p + dlen + 1, PLAT_FS_FILE, g_files[i].size, ctx)) break;
    }
    return 0;
}

// Builds a minimal single-member SARC wrapping ZsDic's zs.zsdic so runtime/discord_state.c parses it identically.
static uint8_t *wrap_single_sarc(const char *mname, const uint8_t *payload, size_t plen, size_t *out_n) {
    uint32_t h = 0;
    for (const unsigned char *p = (const unsigned char *)mname; *p; p++) h = h * 0x65u + *p;
    size_t nlen = (strlen(mname) + 4) & ~(size_t)3;
    size_t meta = 0x14 + 12 + 16 + 8 + nlen;
    size_t data_off = (meta + 15) & ~(size_t)15;
    size_t total = data_off + plen;
    uint8_t *b = calloc(1, total);
    assert(b != NULL);
    uint16_t hdr_sz = 0x14, bom = 0xfeff, ver = 0x0100, sfat_sz = 12, cnt = 1, sfnt_sz = 8;
    uint32_t tot32 = (uint32_t)total, doff32 = (uint32_t)data_off, mult = 0x65, attr = 0x01000000u, lo = 0,
             hi = (uint32_t)plen;
    memcpy(b + 0, "SARC", 4);
    memcpy(b + 4, &hdr_sz, 2);
    memcpy(b + 6, &bom, 2);
    memcpy(b + 8, &tot32, 4);
    memcpy(b + 12, &doff32, 4);
    memcpy(b + 16, &ver, 2);
    memcpy(b + 0x14, "SFAT", 4);
    memcpy(b + 0x18, &sfat_sz, 2);
    memcpy(b + 0x1a, &cnt, 2);
    memcpy(b + 0x1c, &mult, 4);
    memcpy(b + 0x20, &h, 4);
    memcpy(b + 0x24, &attr, 4);
    memcpy(b + 0x28, &lo, 4);
    memcpy(b + 0x2c, &hi, 4);
    memcpy(b + 0x30, "SFNT", 4);
    memcpy(b + 0x34, &sfnt_sz, 2);
    memcpy(b + 0x38, mname, strlen(mname));
    memcpy(b + data_off, payload, plen);
    *out_n = total;
    return b;
}

static uint8_t *compress_with_dict(const ZSTD_CDict *cd, const uint8_t *src, size_t n, int unknown_size,
                                   size_t *out_n) {
    ZSTD_CCtx *cctx = ZSTD_createCCtx();
    assert(cctx != NULL);
    if (cd) assert(!ZSTD_isError(ZSTD_CCtx_refCDict(cctx, cd)));
    assert(!ZSTD_isError(ZSTD_CCtx_setParameter(cctx, ZSTD_c_contentSizeFlag, unknown_size ? 0 : 1)));
    size_t cap = ZSTD_compressBound(n) + 128;
    uint8_t *dst = malloc(cap);
    assert(dst != NULL);
    ZSTD_inBuffer zin = {src, n, 0};
    ZSTD_outBuffer zout = {dst, cap, 0};
    size_t rem = ZSTD_compressStream2(cctx, &zout, &zin, ZSTD_e_end);
    assert(!ZSTD_isError(rem) && rem == 0);
    ZSTD_freeCCtx(cctx);
    *out_n = zout.pos;
    return dst;
}

static void setup_mock_romfs(void) {
    // Build a genuine formatted Zstd dictionary with a non-zero dictID using ZDICT_finalizeDictionary.
    size_t sample_sizes[4] = {sizeof BLOB_USEN_SARC, sizeof BLOB_JPJA_SARC, sizeof BLOB_MAIN_BYML,
                              sizeof BLOB_MINUS_BYML};
    size_t total_samples = sample_sizes[0] + sample_sizes[1] + sample_sizes[2] + sample_sizes[3];
    uint8_t *samples = malloc(total_samples);
    assert(samples != NULL);
    size_t at = 0;
    memcpy(samples + at, BLOB_USEN_SARC, sizeof BLOB_USEN_SARC); at += sizeof BLOB_USEN_SARC;
    memcpy(samples + at, BLOB_JPJA_SARC, sizeof BLOB_JPJA_SARC); at += sizeof BLOB_JPJA_SARC;
    memcpy(samples + at, BLOB_MAIN_BYML, sizeof BLOB_MAIN_BYML); at += sizeof BLOB_MAIN_BYML;
    memcpy(samples + at, BLOB_MINUS_BYML, sizeof BLOB_MINUS_BYML);

    uint8_t dict_buf[4096];
    ZDICT_params_t zparams;
    memset(&zparams, 0, sizeof zparams);
    zparams.compressionLevel = 3;
    zparams.dictID = 0x42421337u;
    size_t dlen = ZDICT_finalizeDictionary(dict_buf, sizeof dict_buf, BLOB_USEN_SARC, sizeof BLOB_USEN_SARC,
                                           samples, sample_sizes, 4, zparams);
    free(samples);
    assert(!ZDICT_isError(dlen));

    ZSTD_CDict *cd = ZSTD_createCDict(dict_buf, dlen, 3);
    assert(cd != NULL);

    size_t zsdic_sarc_n = 0, zsdic_zs_n = 0;
    uint8_t *zsdic_sarc = wrap_single_sarc("zs.zsdic", dict_buf, dlen, &zsdic_sarc_n);
    uint8_t *zsdic_zs = compress_with_dict(NULL, zsdic_sarc, zsdic_sarc_n, 0, &zsdic_zs_n);
    add_mock_file("Pack/ZsDic.pack.zs", zsdic_zs, zsdic_zs_n);
    free(zsdic_sarc);
    free(zsdic_zs);

    // Known-size dict-compressed Mals + unknown-content-size streaming dict-compressed LocationArea!
    size_t z_n = 0;
    uint8_t *z = compress_with_dict(cd, BLOB_USEN_SARC, sizeof BLOB_USEN_SARC, 0, &z_n);
    add_mock_file("Mals/USen.Product.143.sarc.zs", z, z_n);
    free(z);

    z = compress_with_dict(cd, BLOB_JPJA_SARC, sizeof BLOB_JPJA_SARC, 1, &z_n);
    add_mock_file("Mals/JPja.Product.143.sarc.zs", z, z_n);
    free(z);

    z = compress_with_dict(cd, BLOB_MAIN_BYML, sizeof BLOB_MAIN_BYML, 1, &z_n);
    add_mock_file("Banc/MainField/LocationArea/MainField.locationarea.byml.zs", z, z_n);
    free(z);

    z = compress_with_dict(cd, BLOB_MINUS_BYML, sizeof BLOB_MINUS_BYML, 0, &z_n);
    add_mock_file("Banc/MinusField/LocationArea/MinusField.locationarea.byml.zs", z, z_n);
    free(z);

    // Dummy BancParam files so romfs_open triggers discord_note_romfs_open.
    static const uint8_t dummy[4] = {'Y', 'B', 7, 0};
    add_mock_file("Banc/GameBancParam/TitleScene.engine__banc__BancParam.bgyml", dummy, sizeof dummy);
    add_mock_file("Banc/GameBancParam/MainField.engine__banc__BancParam.bgyml", dummy, sizeof dummy);
    add_mock_file("Banc/GameBancParam/Dungeon001.engine__banc__BancParam.bgyml", dummy, sizeof dummy);
    add_mock_file("Banc/GameBancParam/SmallDungeonBase.engine__banc__BancParam.bgyml", dummy, sizeof dummy);
    add_mock_file("Banc/GameBancParam/MainField_DistanceView.engine__banc__BancParam.bgyml", dummy, sizeof dummy);

    ZSTD_freeCDict(cd);
}

// ---- Guest GameDataMgr + Player actor layout builder

static uint32_t test_mmh3(const char *s) {
    // Verify against known hashes in main().
    const uint8_t *d = (const uint8_t *)s;
    size_t len = strlen(s), nb = len / 4;
    uint32_t h1 = 0, c1 = 0xcc9e2d51u, c2 = 0x1b873593u;
    for (size_t i = 0; i < nb; i++) {
        uint32_t k1;
        memcpy(&k1, d + i * 4, 4);
        k1 *= c1; k1 = (k1 << 15) | (k1 >> 17); k1 *= c2;
        h1 ^= k1; h1 = (h1 << 13) | (h1 >> 19); h1 = h1 * 5u + 0xe6546b64u;
    }
    uint32_t k1 = 0;
    const uint8_t *t = d + nb * 4;
    switch (len & 3) {
    case 3: k1 ^= (uint32_t)t[2] << 16; /* fallthrough */
    case 2: k1 ^= (uint32_t)t[1] << 8;  /* fallthrough */
    case 1: k1 ^= (uint32_t)t[0]; k1 *= c1; k1 = (k1 << 15) | (k1 >> 17); k1 *= c2; h1 ^= k1;
    }
    h1 ^= (uint32_t)len;
    h1 ^= h1 >> 16; h1 *= 0x85ebca6bu; h1 ^= h1 >> 13; h1 *= 0xc2b2ae35u; h1 ^= h1 >> 16;
    return h1;
}

static void write_gd_table(uint64_t gdm, uint32_t base_off, int32_t count, uint64_t entries, uint64_t index,
                           uint32_t cap) {
    guest_i32(gdm + base_off + 8 + 0, count);
    guest_u64(gdm + base_off + 8 + 8, entries);
    guest_u64(gdm + base_off + 8 + 16, index);
    guest_u32(gdm + base_off + 8 + 24, (uint32_t)count);
    guest_u32(gdm + base_off + 8 + 28, cap);
}

static void insert_gd_index(uint64_t index_base, uint32_t cap, uint32_t hash, uint32_t row_idx) {
    uint32_t slot = hash % cap;
    for (;;) {
        uint32_t cur = 0;
        plat_mem_read(index_base + 8ull * slot, &cur, 4);
        if (!cur) {
            guest_u32(index_base + 8ull * slot + 0, hash);
            guest_u32(index_base + 8ull * slot + 4, row_idx);
            return;
        }
        slot = (slot + 1) % cap;
    }
}

typedef struct {
    uint64_t gdm;
    uint64_t int_entries;
    uint64_t str64_entries;
    uint64_t vec3_entries;
    uint64_t actor_pos_addr;
    uint64_t player_slot_addr;
} GuestHandles;

static GuestHandles build_guest_world(int game_ver, uint64_t gdm_slot_off) {
    reset_guest();
    test_game_version(game_ver);
    g_main_mod.base = 0x10000000ull;
    g_main_mod.size = 0x05000000ull;
    g_main_mod.text_end = 0x03800000ull;
    g_main_mod.data_off = 0x03800000ull;
    // Allocate writable segment of main plus heap.
    alloc_region(g_main_mod.base + g_main_mod.data_off, g_main_mod.size - g_main_mod.data_off);
    uint64_t heap = 0x40000000ull;
    alloc_region(heap, 0x200000);

    GuestHandles gh;
    memset(&gh, 0, sizeof gh);
    gh.gdm = heap + 0x1000;
    guest_u64(g_main_mod.base + gdm_slot_off, gh.gdm);

    // T_BOOL (+0x008)
    write_gd_table(gh.gdm, 0x008, 4, heap + 0x4000, heap + 0x5000, 16);

    // T_INT (+0x0C8): MaxLife (0), Life (1), ExtraLife (2)
    gh.int_entries = heap + 0x6000;
    uint64_t int_idx = heap + 0x7000;
    write_gd_table(gh.gdm, 0x0c8, 3, gh.int_entries, int_idx, 16);
    insert_gd_index(int_idx, 16, test_mmh3("PlayerStatus.MaxLife"), 0);
    insert_gd_index(int_idx, 16, test_mmh3("PlayerStatus.Life"), 1);
    insert_gd_index(int_idx, 16, test_mmh3("PlayerStatus.ExtraLife"), 2);
    guest_i32(gh.int_entries + 0 * 0x28 + 0x1c, 60);   // 15 hearts
    guest_i32(gh.int_entries + 1 * 0x28 + 0x1c, 55);   // 13¾ hearts
    guest_i32(gh.int_entries + 2 * 0x28 + 0x1c, 12);   // +3 yellow hearts

    // T_VEC3 (+0x3C8): World_PlayerPos (0)
    gh.vec3_entries = heap + 0x8000;
    uint64_t vec3_idx = heap + 0x9000;
    write_gd_table(gh.gdm, 0x3c8, 1, gh.vec3_entries, vec3_idx, 8);
    insert_gd_index(vec3_idx, 8, test_mmh3("World_PlayerPos"), 0);
    guest_f32(gh.vec3_entries + 0x24 + 0, 100.0f);
    guest_f32(gh.vec3_entries + 0x24 + 4, -450.0f);
    guest_f32(gh.vec3_entries + 0x24 + 8, 200.0f);

    // FixedSafeString<64> table at k = 12 (0x008 + 12 * 0x60 = 0x488), stride = 0x70, soff = 0x20
    gh.str64_entries = heap + 0xa000;
    uint64_t str64_idx = heap + 0xb000;
    write_gd_table(gh.gdm, 0x008 + 12 * 0x60, 2, gh.str64_entries, str64_idx, 8);
    insert_gd_index(str64_idx, 8, test_mmh3("Sequence_CurrentBanc"), 0);
    insert_gd_index(str64_idx, 8, test_mmh3("DummyStrFlag"), 1);
    for (int r = 0; r < 2; r++) {
        uint64_t sobj = gh.str64_entries + (uint64_t)r * 0x70 + 0x20;
        guest_u64(sobj + 0, sobj + 0x0c);
        guest_i32(sobj + 8, 64);
    }
    guest_wr(gh.str64_entries + 0x20 + 0x0c, "MainField", 10);

    // Resident Player actor chain
    uint64_t pslot_off = game_ver == 143 ? 0x3add238ull : game_ver == 110 ? 0x4630a68ull : 0x4728538ull;
    gh.player_slot_addr = g_main_mod.base + pslot_off;
    uint64_t mod_obj = heap + 0x10000;
    uint64_t scene = heap + 0x11000;
    uint64_t comps = heap + 0x12000;
    uint64_t res = heap + 0x13000;
    uint64_t links = heap + 0x14000;
    uint64_t ldata = heap + 0x15000;
    uint64_t actor = heap + 0x16000;
    uint64_t aname = heap + 0x17000;

    if (game_ver == 110) {
        uint64_t outer = heap + 0x0f000;
        guest_u64(gh.player_slot_addr, outer);
        guest_u64(outer + 0x28, mod_obj);
    } else {
        guest_u64(gh.player_slot_addr, mod_obj);
    }
    guest_u64(mod_obj + 0x1e8, scene);
    guest_i32(scene + 0x50, 20);
    guest_u64(scene + 0x58, comps);
    guest_u64(comps + 13 * 8, res);
    guest_i32(res + 0x20, 1);
    guest_u64(res + 0x28, links);
    guest_u64(links + 8, ldata);
    guest_u64(ldata + 0x40, actor);
    uint64_t name_off = game_ver == 143 ? 0x1f8 : 0x1f0;
    uint64_t pos_off = game_ver == 143 ? 0x2b0 : 0x2a8;
    guest_u64(actor + name_off, aname);
    guest_wr(aname, "Player", 7);
    gh.actor_pos_addr = actor + pos_off;
    guest_f32(gh.actor_pos_addr + 0, 100.0f);
    guest_f32(gh.actor_pos_addr + 4, 120.0f);
    guest_f32(gh.actor_pos_addr + 8, 200.0f);
    return gh;
}

static void set_actor_pos(const GuestHandles *gh, float x, float y, float z) {
    guest_f32(gh->actor_pos_addr + 0, x);
    guest_f32(gh->actor_pos_addr + 4, y);
    guest_f32(gh->actor_pos_addr + 8, z);
}

static void test_hearts_and_json(void) {
    assert(test_mmh3("PlayerStatus.MaxLife") == 0xfbe01da1u);
    assert(test_mmh3("PlayerStatus.Life") == 0x31ab5580u);
    assert(test_mmh3("PlayerStatus.ExtraLife") == 0x8703cb91u);
    assert(test_mmh3("Sequence_CurrentBanc") == 0x1d6189dau);

    char buf[64];
    assert(discord_format_hearts(12, 12, 0, buf, sizeof buf) > 0 && !strcmp(buf, "♥ 3 / 3"));
    assert(discord_format_hearts(1, 16, 0, buf, sizeof buf) > 0 && !strcmp(buf, "♥ ¼ / 4"));
    assert(discord_format_hearts(14, 16, 0, buf, sizeof buf) > 0 && !strcmp(buf, "♥ 3½ / 4"));
    assert(discord_format_hearts(15, 16, 0, buf, sizeof buf) > 0 && !strcmp(buf, "♥ 3¾ / 4"));
    assert(discord_format_hearts(0, 20, 0, buf, sizeof buf) > 0 && !strcmp(buf, "♥ 0 / 5"));
    assert(discord_format_hearts(60, 60, 12, buf, sizeof buf) > 0 && !strcmp(buf, "♥ 15 / 15 (+3)"));
    assert(discord_format_hearts(15, 16, 2, buf, sizeof buf) > 0 && !strcmp(buf, "♥ 3¾ / 4 (+½)"));
    assert(discord_format_hearts(99, 20, 0, buf, sizeof buf) > 0 && !strcmp(buf, "♥ 5 / 5"));
    assert(discord_format_hearts(12, 0, 0, buf, sizeof buf) == 0);
    assert(discord_format_hearts(12, 404, 0, buf, sizeof buf) == 0);

    // UTF-8 boundary truncation & RFC 8259 escaping
    char esc[64];
    discord_json_escape("A\"B\\C\n\x01", 128, esc, sizeof esc);
    assert(!strcmp(esc, "A\\\"B\\\\C\\n\\u0001"));

    // 5 multi-byte kanji truncated at 3 codepoints must equal 9 bytes, never splitting a 3-byte sequence.
    discord_json_escape("試練の祠砦", 3, esc, sizeof esc);
    assert(!strcmp(esc, "試練の"));

    // Title screen JSON vs in-game JSON (including 1-kanji padding "空" -> "空 ")
    char json[1536];
    assert(discord_build_activity_json(json, sizeof json, 7, 1234, 143, "0.3.7+abcdef0", 1700000000ull,
                                       "totk_512x512", NULL));
    assert(strstr(json, "\"details\":\"Game 1.4.3 · Recomp 0.3.7\"") != NULL);
    assert(strstr(json, "\"state\":") == NULL);
    assert(strstr(json, "\"large_text\":\"TotK Recomp 0.3.7+abcdef0\"") != NULL);

    DiscordGameState st;
    memset(&st, 0, sizeof st);
    st.in_game = 1;
    st.has_hearts = 1;
    snprintf(st.location, sizeof st.location, "空");
    snprintf(st.hearts, sizeof st.hearts, "♥ 15 / 15");
    assert(discord_build_activity_json(json, sizeof json, 8, 1234, 143, "0.3.7+abcdef0", 1700000000ull,
                                       "totk_512x512", &st));
    assert(strstr(json, "\"details\":\"空 \"") != NULL);
    assert(strstr(json, "\"state\":\"♥ 15 / 15\"") != NULL);
    assert(strstr(json, "\"large_text\":\"Game 1.4.3 · Recomp 0.3.7+abcdef0\"") != NULL);
    printf("JSON_SAMPLE:%s\n", json);
}

int main(void) {
    test_hearts_and_json();
    setup_mock_romfs();

    // 1.4.3 fast-path at GDM_SLOT_V143 (0x3ad66b0)
    GuestHandles gh = build_guest_world(143, 0x3ad66b0ull);
    DiscordGameState st;

    // Title screen gating: before world steps
    g_world_us = -1;
    discord_poll_game_state(&st);
    assert(!st.in_game);

    // Title screen gating: TitleScene open in RomFS
    g_world_us = 16666;
    uint64_t fh = 0;
    assert(!romfs_open(&fh, "content:/Banc/GameBancParam/TitleScene.engine__banc__BancParam.bgyml", FS_OPEN_READ));
    discord_poll_game_state(&st);
    assert(!st.in_game);

    // Enter MainField -> City beats SpotBig, ShopGeneral is ignored, and hearts read 13¾ / 15 (+3)
    assert(!romfs_open(&fh, "content:/Banc/GameBancParam/MainField.engine__banc__BancParam.bgyml", FS_OPEN_READ));
    discord_poll_game_state(&st);
    assert(st.in_game && st.has_hearts);
    assert(!strcmp(st.hearts, "♥ 13¾ / 15 (+3)"));
    assert(!strcmp(st.location, "Alpha Outpost"));

    // Walk outside City radius into RegionAlpha (SpotBig)
    set_actor_pos(&gh, 700.0f, 120.0f, 200.0f);
    discord_poll_game_state(&st);
    assert(!strcmp(st.location, "Alpha Plains"));

    // Walk next to ShrineBeta -> POI Shrine tier beats SpotBig
    set_actor_pos(&gh, 410.0f, 122.0f, 205.0f);
    discord_poll_game_state(&st);
    assert(!strcmp(st.location, "Beta Trial Shrine"));

    // Step inside explicit 3D Box volume VolVault
    set_actor_pos(&gh, 805.0f, 152.0f, 795.0f);
    discord_poll_game_state(&st);
    assert(!strcmp(st.location, "Inner Vault"));

    // Ascend to Sky Archipelago at y = 1100 -> resolves SkyCluster01, NOT RegionAlpha below
    set_actor_pos(&gh, 100.0f, 1100.0f, 200.0f);
    discord_poll_game_state(&st);
    assert(!strcmp(st.location, "High Sky Cluster"));

    // Enter Shrine interior via RomFS open; SmallDungeonBase and DistanceView opens must NOT clobber it!
    guest_wr(gh.str64_entries + 0x20 + 0x0c, "Dungeon001", 11);
    assert(!romfs_open(&fh, "content:/Banc/GameBancParam/Dungeon001.engine__banc__BancParam.bgyml", FS_OPEN_READ));
    assert(!romfs_open(&fh, "content:/Banc/GameBancParam/SmallDungeonBase.engine__banc__BancParam.bgyml", FS_OPEN_READ));
    assert(!romfs_open(&fh, "content:/Banc/GameBancParam/MainField_DistanceView.engine__banc__BancParam.bgyml", FS_OPEN_READ));
    discord_poll_game_state(&st);
    assert(!strcmp(st.location, "Chamber of Trial"));

    // LargeDungeon floor suffix fallback (LargeDungeonWind_2F -> LargeDungeonWind)
    guest_wr(gh.str64_entries + 0x20 + 0x0c, "LargeDungeonWind_2F", 20);
    discord_poll_game_state(&st);
    assert(!strcmp(st.location, "Gale Citadel"));

    // Live language switch to Japanese ("ja" -> JPja): strips 0x000E 0x0000 0x0000 ruby + 0x000F tags cleanly!
    g_lang = "ja";
    guest_wr(gh.str64_entries + 0x20 + 0x0c, "MainField", 10);
    assert(!romfs_open(&fh, "content:/Banc/GameBancParam/MainField.engine__banc__BancParam.bgyml", FS_OPEN_READ));
    set_actor_pos(&gh, 100.0f, 120.0f, 200.0f);
    discord_poll_game_state(&st);
    assert(!strcmp(st.location, "試練砦"));

    // 1.2.1 build: GameDataMgr found dynamically by scanning writable segment, plus World_PlayerPos fallback in Depths!
    g_now_ms += 5000;
    g_lang = "pt-BR";   // USpt absent -> falls back to USen!
    GuestHandles gh121 = build_guest_world(121, 0x3f12340ull);
    guest_u64(gh121.player_slot_addr, 0);   // clear resident Player actor so World_PlayerPos (100, -450, 200) is used
    guest_i32(gh121.int_entries + 2 * 0x28 + 0x1c, 0);   // no yellow hearts
    assert(!romfs_open(&fh, "content:/Banc/GameBancParam/MainField.engine__banc__BancParam.bgyml", FS_OPEN_READ));
    discord_poll_game_state(&st);
    assert(st.in_game && st.has_hearts);
    assert(!strcmp(st.hearts, "♥ 13¾ / 15"));
    assert(!strcmp(st.location, "Subterranean Forge"));

    // 1.1.0 build: double-indirection resident Player actor walk (+0x28)
    g_now_ms += 5000;
    GuestHandles gh110 = build_guest_world(110, 0x4100800ull);
    set_actor_pos(&gh110, 100.0f, 120.0f, 200.0f);
    discord_poll_game_state(&st);
    assert(st.in_game && !strcmp(st.location, "Alpha Outpost"));

    // ---- Main Menu, Loading Screen, no in-game inventory override, and AFK checks
    test_game_version(143);
    g_now_ms += 5000;
    g_lang = "ru";
    GuestHandles gh143m = build_guest_world(143, 0x3ad66b0ull);

    // 1. Startup prewarm (lw_taking_log == 1 or frame_step_ticks == 0) -> "Загружается...". The LoadingFade_00 probe
    // reads guest memory, so the poll must short-circuit it away while the guest has not stepped yet: it crashed the
    // game with an access violation at main+0x3acf960 (eui::ScreenMgr::sInstance) when the Discord thread polled early.
    g_world_us = -1;
    lw_taking_log = 1;
    long open_calls_before = g_menu_ui_open_calls, focus_calls_before = g_menu_ui_focus_calls;
    discord_poll_game_state(&st);
    assert(st.loading && !st.in_game && !strcmp(st.lang, "ru"));
    assert(g_menu_ui_open_calls == open_calls_before && g_menu_ui_focus_calls == focus_calls_before);
    {
        char j[1536];
        assert(discord_build_activity_json(j, sizeof j, 9, 1234, 143, "0.3.7+abcdef0", 1700000000ull,
                                           "totk_512x512", &st));
        assert(strstr(j, "\"details\":\"Загружается...\"") != NULL);
        assert(strstr(j, "\"state\":") == NULL);
    }

    // 2. Window up on TitleScene before save load -> "Главное меню" (RU) / "Main Menu" (EN)
    lw_taking_log = 0;
    g_ticks = 60;
    assert(!romfs_open(&fh, "content:/Banc/GameBancParam/TitleScene.engine__banc__BancParam.bgyml", FS_OPEN_READ));
    discord_poll_game_state(&st);
    assert(!st.loading && !st.in_game && !strcmp(st.lang, "ru"));
    {
        char j[1536];
        assert(discord_build_activity_json(j, sizeof j, 10, 1234, 143, "0.3.7+abcdef0", 1700000000ull,
                                           "totk_512x512", &st));
        assert(strstr(j, "\"details\":\"Главное меню\"") != NULL);
        assert(strstr(j, "\"state\":") == NULL);
    }
    g_lang = "en-US";
    discord_poll_game_state(&st);
    assert(!st.loading && !st.in_game && !strcmp(st.lang, "en-US"));
    {
        char j[1536];
        assert(discord_build_activity_json(j, sizeof j, 11, 1234, 143, "0.3.7+abcdef0", 1700000000ull,
                                           "totk_512x512", &st));
        assert(strstr(j, "\"details\":\"Main Menu\"") != NULL);
        assert(strstr(j, "\"state\":") == NULL);
    }

    // 3. Selecting a save on the Main Menu opens MainField while world_us < 0 -> "Loading..."
    assert(!romfs_open(&fh, "content:/Banc/GameBancParam/MainField.engine__banc__BancParam.bgyml", FS_OPEN_READ));
    discord_poll_game_state(&st);
    assert(st.loading && !st.in_game);
    {
        char j[1536];
        assert(discord_build_activity_json(j, sizeof j, 12, 1234, 143, "0.3.7+abcdef0", 1700000000ull,
                                           "totk_512x512", &st));
        assert(strstr(j, "\"details\":\"Loading...\"") != NULL);
    }

    // 4. Save finishes loading (world_us >= 0); opening Inventory (Pouch_00) or Map (AppMap_00) must NOT show a menu
    // label — normal location + hearts stay visible!
    g_world_us = 50000;
    set_actor_pos(&gh143m, 100.0f, 120.0f, 200.0f);   // Alpha Outpost
    snprintf(g_focus_screen, sizeof g_focus_screen, "Pouch_00");
    g_open_screen[0] = 0;
    discord_poll_game_state(&st);
    assert(st.in_game && !st.loading);
    assert(!strcmp(st.location, "Alpha Outpost"));
    {
        char j[1536];
        assert(discord_build_activity_json(j, sizeof j, 13, 1234, 143, "0.3.7+abcdef0", 1700000000ull,
                                           "totk_512x512", &st));
        assert(strstr(j, "\"details\":\"Alpha Outpost\"") != NULL);
        assert(strstr(j, "Inventory") == NULL);
        assert(strstr(j, "♥ 13¾ / 15") != NULL);
    }

    // 5. Fast-travel / shrine transition opens LoadingFade_00 -> "Загружается..."
    g_lang = "ru";
    g_focus_screen[0] = 0;
    snprintf(g_open_screen, sizeof g_open_screen, "LoadingFade_00");
    discord_poll_game_state(&st);
    assert(st.loading && !st.in_game && !strcmp(st.lang, "ru"));
    {
        char j[1536];
        assert(discord_build_activity_json(j, sizeof j, 14, 1234, 143, "0.3.7+abcdef0", 1700000000ull,
                                           "totk_512x512", &st));
        assert(strstr(j, "\"details\":\"Загружается...\"") != NULL);
    }

    // 6. AFK detection: stand still in free play (HUD up, no menu) for 60+ s -> "· АФК", cleared on movement
    g_focus_screen[0] = 0;
    snprintf(g_open_screen, sizeof g_open_screen, "PlayerStatus_00");   // HUD visible, no menu
    set_actor_pos(&gh143m, 100.0f, 120.0f, 200.0f);
    discord_poll_game_state(&st);
    assert(st.in_game && !st.loading && !st.afk);
    g_now_ms += 61000;
    discord_poll_game_state(&st);
    assert(st.afk && !strcmp(st.lang, "ru"));
    {
        char j[1536];
        assert(discord_build_activity_json(j, sizeof j, 15, 1234, 143, "0.3.7+abcdef0", 1700000000ull,
                                           "totk_512x512", &st));
        assert(strstr(j, "♥ 13¾ / 15 (+3)") != NULL && strstr(j, "· АФК") != NULL);
    }
    set_actor_pos(&gh143m, 500.0f, 120.0f, 200.0f);
    g_now_ms += 1000;
    discord_poll_game_state(&st);
    assert(!st.afk);

    // 7. All repository languages (16 Switch codes + aliases zh-CN/zh-TW + Vietnamese UI language)
    static const struct {
        const char *code;
        const char *menu;
        const char *load;
        const char *afk;
        const char *sky;
        const char *shrine_json;
    } langs[] = {
        {"en-US",   "Main Menu",       "Loading...",       "AFK",       "Sky",      "Shrine"},
        {"en-GB",   "Main Menu",       "Loading...",       "AFK",       "Sky",      "Shrine"},
        {"ru",      "Главное меню",    "Загружается...",   "АФК",       "Небо",     "Святилище"},
        {"ja",      "メインメニュー",  "ロード中...",      "離席中",    "空",       "祠 "},
        {"fr",      "Menu principal",  "Chargement...",    "AFK",       "Ciel",     "Sanctuaire"},
        {"fr-CA",   "Menu principal",  "Chargement...",    "AFK",       "Ciel",     "Sanctuaire"},
        {"de",      "Hauptmenü",       "Wird geladen...",  "AFK",       "Himmel",   "Schrein"},
        {"it",      "Menu principale", "Caricamento...",   "AFK",       "Cielo",    "Sacrario"},
        {"es",      "Menú principal",  "Cargando...",      "AFK",       "Cielo",    "Santuario"},
        {"es-419",  "Menú principal",  "Cargando...",      "AFK",       "Cielo",    "Santuario"},
        {"nl",      "Hoofdmenu",       "Laden...",         "AFK",       "Lucht",    "Tempel"},
        {"pt",      "Menu principal",  "A carregar...",    "AFK",       "Céu",      "Santuário"},
        {"pt-BR",   "Menu principal",  "Carregando...",    "AFK",       "Céu",      "Santuário"},
        {"ko",      "메인 메뉴",       "로딩 중...",       "자리 비움", "하늘",     "사당"},
        {"zh-Hans", "主菜单",          "加载中...",        "挂机",      "天空",     "神庙"},
        {"zh-CN",   "主菜单",          "加载中...",        "挂机",      "天空",     "神庙"},
        {"zh-Hant", "主選單",          "載入中...",        "暫離",      "天空",     "神廟"},
        {"zh-TW",   "主選單",          "載入中...",        "暫離",      "天空",     "神廟"},
        {"vi",      "Menu chính",      "Đang tải...",      "AFK",       "Bầu trời", "Đền thờ"},
    };
    for (size_t i = 0; i < sizeof langs / sizeof *langs; i++) {
        char j[1536], pat[160];
        if (!strcmp(langs[i].code, "vi")) {
            g_lang = "en-US";
            g_cfg_lang = "";
            g_cfg_menu_lang = "vi";   // Vietnamese selected as host menu language
        } else {
            g_lang = langs[i].code;
            g_cfg_lang = langs[i].code;
            g_cfg_menu_lang = "";
        }

        // Main menu
        g_world_us = -1;
        g_open_screen[0] = 0;
        assert(!romfs_open(&fh, "content:/Banc/GameBancParam/TitleScene.engine__banc__BancParam.bgyml", FS_OPEN_READ));
        discord_poll_game_state(&st);
        assert(!st.in_game && !st.loading);
        assert(discord_build_activity_json(j, sizeof j, 20, 1234, 143, "0.3.7", 1700000000ull, "totk_512x512", &st));
        snprintf(pat, sizeof pat, "\"details\":\"%s\"", langs[i].menu);
        assert(strstr(j, pat) != NULL);

        // Loading screen
        assert(!romfs_open(&fh, "content:/Banc/GameBancParam/MainField.engine__banc__BancParam.bgyml", FS_OPEN_READ));
        snprintf(g_open_screen, sizeof g_open_screen, "LoadingFade_00");
        discord_poll_game_state(&st);
        assert(st.loading);
        assert(discord_build_activity_json(j, sizeof j, 21, 1234, 143, "0.3.7", 1700000000ull, "totk_512x512", &st));
        snprintf(pat, sizeof pat, "\"details\":\"%s\"", langs[i].load);
        assert(strstr(j, pat) != NULL);

        // Open-sky fallback far from any LocationArea entry + AFK tag
        g_world_us = 80000;
        snprintf(g_open_screen, sizeof g_open_screen, "PlayerStatus_00");
        guest_wr(gh143m.str64_entries + 0x20 + 0x0c, "MainField", 10);
        set_actor_pos(&gh143m, 20000.0f, 2500.0f, 20000.0f);
        discord_poll_game_state(&st);
        assert(st.in_game && !strcmp(st.location, langs[i].sky));
        st.afk = 1;
        assert(discord_build_activity_json(j, sizeof j, 22, 1234, 143, "0.3.7", 1700000000ull, "totk_512x512", &st));
        assert(strstr(j, langs[i].afk) != NULL);

        // Unknown shrine scene fallback (including 1-kanji padding "祠" -> "祠 ")
        guest_wr(gh143m.str64_entries + 0x20 + 0x0c, "Dungeon999", 11);
        discord_poll_game_state(&st);
        assert(st.in_game);
        assert(discord_build_activity_json(j, sizeof j, 23, 1234, 143, "0.3.7", 1700000000ull, "totk_512x512", &st));
        snprintf(pat, sizeof pat, "\"details\":\"%s\"", langs[i].shrine_json);
        assert(strstr(j, pat) != NULL);
    }

    // 8. Coordinates in the status + the per-part toggles (totk.ini [discord], all live)
    g_cfg_discord_loc = g_cfg_discord_hearts = g_cfg_discord_coords = g_cfg_discord_afk = "1";
    g_lang = "ru";
    g_cfg_lang = "ru";
    g_cfg_menu_lang = "";
    g_world_us = 90000;
    g_open_screen[0] = 0;
    guest_wr(gh143m.str64_entries + 0x20 + 0x0c, "MainField", 10);
    set_actor_pos(&gh143m, 1234.0f, 56.0f, -789.0f);
    discord_poll_game_state(&st);
    assert(st.in_game && st.has_pos && st.pos_x == 1234.0f && st.pos_z == -789.0f);
    {
        char j[1536];
        assert(discord_build_activity_json(j, sizeof j, 30, 1234, 143, "0.3.7", 1700000000ull, "totk_512x512", &st));
        assert(strstr(j, "1234, 0789, -0050") != NULL);   // compass triple: floor(X), floor(-Z), floor(Y - 106)
        assert(strstr(j, "♥ 13¾ / 15") != NULL);
        assert(strstr(j, "АФК") == NULL);   // not idle yet

        // The numbers match the compass exactly, including its altitude origin (in-game z = raw y - 106): the
        // user's sample raw (-292.3, 131.0, -137.6) displays as "-0293, 0137, 0025".
        set_actor_pos(&gh143m, -292.3f, 131.0f, -137.6f);
        discord_poll_game_state(&st);
        assert(st.has_pos);
        assert(discord_build_activity_json(j, sizeof j, 35, 1234, 143, "0.3.7", 1700000000ull, "totk_512x512", &st));
        assert(strstr(j, "-0293, 0137, 0025") != NULL);
        set_actor_pos(&gh143m, -300.5f, -432.75f, 200.0f);
        discord_poll_game_state(&st);
        assert(discord_build_activity_json(j, sizeof j, 36, 1234, 143, "0.3.7", 1700000000ull, "totk_512x512", &st));
        assert(strstr(j, "-0301, -0200, -0539") != NULL);
        set_actor_pos(&gh143m, 1234.0f, 56.0f, -789.0f);   // back for the toggle tests

        // discord_coords = 0 hides the coordinates
        g_cfg_discord_coords = "0";
        discord_poll_game_state(&st);
        assert(discord_build_activity_json(j, sizeof j, 31, 1234, 143, "0.3.7", 1700000000ull, "totk_512x512", &st));
        assert(strstr(j, "1234, 0789") == NULL);
        assert(strstr(j, "♥ 13¾ / 15") != NULL);

        // discord_hearts = 0 + discord_location = 0: version line in details, no hearts, no state at all
        g_cfg_discord_hearts = "0";
        g_cfg_discord_loc = "0";
        discord_poll_game_state(&st);
        assert(discord_build_activity_json(j, sizeof j, 32, 1234, 143, "0.3.7", 1700000000ull, "totk_512x512", &st));
        assert(strstr(j, "♥") == NULL);
        assert(strstr(j, "\"details\":\"Game 1.4.3 · Recomp 0.3.7\"") != NULL);
        assert(strstr(j, "\"state\":\"") == NULL);

        // discord_afk = 0 keeps the away suffix out even while idle; back on it joins the shown parts with " · "
        g_cfg_discord_loc = "1";
        g_cfg_discord_coords = "1";
        g_cfg_discord_afk = "0";
        discord_poll_game_state(&st);
        st.afk = 1;   // the poll recomputes afk (the idle clock just reset); the JSON test pins it directly
        assert(discord_build_activity_json(j, sizeof j, 33, 1234, 143, "0.3.7", 1700000000ull, "totk_512x512", &st));
        assert(strstr(j, "АФК") == NULL);
        g_cfg_discord_afk = "1";
        discord_poll_game_state(&st);
        st.afk = 1;
        assert(discord_build_activity_json(j, sizeof j, 34, 1234, 143, "0.3.7", 1700000000ull, "totk_512x512", &st));
        assert(strstr(j, "1234, 0789, -0050 · АФК") != NULL);
    }

    reset_guest();
    return 0;
}
'''


def find_zstd_flags():
    flags = []
    deps = ROOT / 'runtime' / 'deps'
    if (deps / 'include' / 'zstd.h').exists():
        flags += ['-I', str(deps / 'include')]
    if (deps / 'lib').exists():
        flags += ['-L', str(deps / 'lib')]
    flags += ['-lzstd', '-lm']
    return flags


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--cc', default='clang')
    args = ap.parse_args()

    with tempfile.TemporaryDirectory(prefix='totk-discord-state-') as tmp:
        folder = Path(tmp)
        is_clang = 'clang' in Path(args.cc).name.lower()
        inc_dir = ROOT / 'runtime'
        c_src = ROOT / 'runtime' / 'discord_state.c'
        if not is_clang:
            inc_dir = folder / 'rt_inc'
            for hpath in (ROOT / 'runtime').rglob('*.h'):
                dst = inc_dir / hpath.relative_to(ROOT / 'runtime')
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(hpath.read_bytes())
            (inc_dir / 'cpu.h').write_text(
                '#pragma once\n#include <stdint.h>\n'
                'typedef struct Cpu { uint64_t x[32], sp, v[32]; } Cpu;\n'
                'typedef void (*GuestFn)(Cpu *);\n'
                '#define LD64(a) (*(const uint64_t *)(uintptr_t)(a))\n',
                encoding='utf-8',
            )
            c_src = inc_dir / 'discord_state.c'
            c_src.write_bytes((ROOT / 'runtime' / 'discord_state.c').read_bytes())
        (folder / 'ver_stub.c').write_text(
            'int rt_game_version = 143;\n'
            'const char rt_port_version[] = "0.3.7+abcdef0";\n'
            'int test_game_version(int v) { rt_game_version = v; return v; }\n',
            encoding='utf-8',
        )
        (folder / 'test_blobs.h').write_text(make_blobs_h(), encoding='utf-8')
        (folder / 'harness.c').write_text(HARNESS, encoding='utf-8')
        exe = folder / ('check.exe' if os.name == 'nt' else 'check')
        cmd = [
            args.cc, '-std=gnu11', '-O2', '-g', '-Wall', '-Wextra', '-Werror',
            '-I', str(folder), '-I', str(inc_dir),
            str(c_src),
            str(folder / 'ver_stub.c'),
            str(folder / 'harness.c'),
            '-o', str(exe),
            *find_zstd_flags(),
        ]
        subprocess.run(cmd, check=True)
        proc = subprocess.run([str(exe)], capture_output=True, text=True)
        if proc.returncode != 0:
            sys.exit(f'discord_state_check: the harness exited {proc.returncode}\n{proc.stdout}\n{proc.stderr}')
        sample_lines = [ln[len('JSON_SAMPLE:'):] for ln in proc.stdout.splitlines() if ln.startswith('JSON_SAMPLE:')]
        assert len(sample_lines) == 1, proc.stdout
        parsed = json.loads(sample_lines[0])
        act = parsed['args']['activity']
        assert act['details'] == '空 ' and len(act['details']) >= 2
        assert act['state'] == '♥ 15 / 15'
        assert act['assets']['large_image'] == 'totk_512x512'
        assert act['assets']['large_text'] == 'Game 1.4.3 · Recomp 0.3.7+abcdef0'
    print('discord_state_check: OK')


if __name__ == '__main__':
    main()
