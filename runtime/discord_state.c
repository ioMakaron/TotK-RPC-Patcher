// Live game state (hearts and localized location) for Discord Rich Presence (discord_rpc.c).
//
// Reads Link's live quarter-heart health and active Banc scene from GameDataMgr, walks the resident Player actor for
// world coordinates (with GameDataMgr World_PlayerPos as fallback), and resolves localized place names from the
// player's own RomFS (Pack/ZsDic.pack.zs, Mals/<Lang>.Product.*.sarc.zs, and Banc/{MainField,MinusField}/LocationArea/
// *.locationarea.byml.zs). All guest memory reads go through plat_mem_read so background polling on the Discord IPC
// thread never faults across scene loads or unmapped pages; RomFS tables load lazily only when Rich Presence is on and
// a save is running.
//
// GameDataMgr table layouts and FixedSafeString<64> offsets follow raseruda/totk-recomp-purah-pad (MIT, Copyright (c)
// 2026 Purah Pad for TotK Recomp Contributors) and marcrobledo/savegame-editors (MIT, Copyright (c) 2017-2023 Marc
// Robledo); see THIRD_PARTY_NOTICES.md.
#include "discord_state.h"

#include <ctype.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <zstd.h>

#include "fs.h"
#include "host.h"
#include "ov.h"
#include "platform/platform.h"
#include "utf16.h"

// Declared in runtime/input.h (menu_cursor.c). Forward-declared here so the Discord module and its standalone test
// harness stay free of input.h's other dependencies. On 1.1.0/1.2.1 menu_cursor.c's eui::ScreenMgr offsets are wrong, so
// these safely report no open screen; we therefore call them only under RT_V143.
extern int menu_ui_focus(char *screen, size_t n, uint64_t *node);
extern int menu_ui_open(const char *layout);
extern volatile int lw_taking_log;
extern const char *cfg_value(const char *name);

// menu_ui_open/menu_ui_focus walk the guest eui::ScreenMgr; their first read is the sInstance slot, a direct load that
// ok_at does not cover, and ok_at itself cannot rule out a page the OS has not committed. The Discord thread polls from
// the moment its IPC connects, while main can still be unmapped: that killed the whole game with an access violation
// (FATAL reading 0x7003acf960 = main + 0x3acf960, eui::ScreenMgr::sInstance, with "LoadingFade_00" live in rcx). The
// poll below additionally short-circuits these calls behind the first guest step; the wrappers unwind any residual
// access violation to "nothing open" so one early poll can never take the game down again.
#ifdef _WIN32
#include <windows.h>
static int menu_ui_open_guarded(const char *layout) {
    __try {
        return menu_ui_open(layout);
    } __except (GetExceptionCode() == EXCEPTION_ACCESS_VIOLATION ? EXCEPTION_EXECUTE_HANDLER
                                                                : EXCEPTION_CONTINUE_SEARCH) {
        return 0;
    }
}
static int menu_ui_focus_guarded(char *screen, size_t n, uint64_t *node) {
    __try {
        return menu_ui_focus(screen, n, node);
    } __except (GetExceptionCode() == EXCEPTION_ACCESS_VIOLATION ? EXCEPTION_EXECUTE_HANDLER
                                                                : EXCEPTION_CONTINUE_SEARCH) {
        screen[0] = 0;
        *node = 0;
        return 0;
    }
}
#else
static int menu_ui_open_guarded(const char *layout) { return menu_ui_open(layout); }
static int menu_ui_focus_guarded(char *screen, size_t n, uint64_t *node) { return menu_ui_focus(screen, n, node); }
#endif

#define MAX_ROMFS_READ (64u << 20)
#define MAX_ZS_RAW     (64u << 20)
#define MAX_GD_TABLE   200000

// GameDataMgr slot on 1.4.3; other versions find it once by scanning main's writable segment.
#define GDM_SLOT_V143  0x3ad66b0ull

// GameDataMgr table header offsets (header payload sits at gdm + base + 8: <i32 count, pad4, u64 entries, u64 index,
// u32 used, u32 cap>).
#define GD_BOOL_BASE   0x008u
#define GD_INT_BASE    0x0c8u
#define GD_INT_STRIDE  0x28u
#define GD_INT_VAL     0x1cu
#define GD_ENUM_BASE   0x248u
#define GD_ENUM_STRIDE 0x38u
#define GD_ENUM_VAL    0x1cu
#define GD_VEC3_BASE   0x3c8u
#define GD_VEC3_STRIDE 0x40u
#define GD_VEC3_VAL    0x24u

// ---- MurmurHash3_x86_32 (seed 0), used by GameDataMgr flag tables

static uint32_t rotl32(uint32_t x, int r) { return (x << r) | (x >> (32 - r)); }

static uint32_t mmh3_32(const char *key, uint32_t seed) {
    const uint8_t *data = (const uint8_t *)key;
    size_t len = strlen(key), nblocks = len / 4;
    uint32_t h1 = seed;
    const uint32_t c1 = 0xcc9e2d51u, c2 = 0x1b873593u;
    for (size_t i = 0; i < nblocks; i++) {
        uint32_t k1;
        memcpy(&k1, data + i * 4, 4);
        k1 *= c1;
        k1 = rotl32(k1, 15);
        k1 *= c2;
        h1 ^= k1;
        h1 = rotl32(h1, 13);
        h1 = h1 * 5u + 0xe6546b64u;
    }
    const uint8_t *tail = data + nblocks * 4;
    uint32_t k1 = 0;
    switch (len & 3) {
    case 3: k1 ^= (uint32_t)tail[2] << 16; /* fallthrough */
    case 2: k1 ^= (uint32_t)tail[1] << 8;  /* fallthrough */
    case 1:
        k1 ^= (uint32_t)tail[0];
        k1 *= c1;
        k1 = rotl32(k1, 15);
        k1 *= c2;
        h1 ^= k1;
    }
    h1 ^= (uint32_t)len;
    h1 ^= h1 >> 16;
    h1 *= 0x85ebca6bu;
    h1 ^= h1 >> 13;
    h1 *= 0xc2b2ae35u;
    h1 ^= h1 >> 16;
    return h1;
}

// ---- UTF-8 JSON escaping, hearts formatting and SET_ACTIVITY builder

static size_t utf8_codepoints(const char *s) {
    size_t n = 0;
    for (const unsigned char *p = (const unsigned char *)s; *p; p++)
        if ((*p & 0xc0) != 0x80) n++;
    return n;
}

size_t discord_json_escape(const char *src, size_t max_codepoints, char *out, size_t cap) {
    if (!cap) return 0;
    if (!src) {
        out[0] = 0;
        return 0;
    }
    const unsigned char *s = (const unsigned char *)src;
    size_t k = 0, cp = 0;
    while (*s && cp < max_codepoints) {
        unsigned char c = *s;
        if (c < 0x80) {
            char esc[8];
            size_t elen = 0;
            switch (c) {
            case '"':  esc[0] = '\\'; esc[1] = '"';  elen = 2; break;
            case '\\': esc[0] = '\\'; esc[1] = '\\'; elen = 2; break;
            case '\b': esc[0] = '\\'; esc[1] = 'b';  elen = 2; break;
            case '\f': esc[0] = '\\'; esc[1] = 'f';  elen = 2; break;
            case '\n': esc[0] = '\\'; esc[1] = 'n';  elen = 2; break;
            case '\r': esc[0] = '\\'; esc[1] = 'r';  elen = 2; break;
            case '\t': esc[0] = '\\'; esc[1] = 't';  elen = 2; break;
            default:
                if (c < 0x20) {
                    snprintf(esc, sizeof esc, "\\u%04x", (unsigned)c);
                    elen = 6;
                } else {
                    esc[0] = (char)c;
                    elen = 1;
                }
                break;
            }
            if (k + elen >= cap) break;
            memcpy(out + k, esc, elen);
            k += elen;
            s++;
            cp++;
        } else {
            size_t seq = c >= 0xf0 && c < 0xf8 ? 4 : c >= 0xe0 ? 3 : c >= 0xc0 ? 2 : 0;
            int valid = seq >= 2;
            for (size_t i = 1; valid && i < seq; i++)
                if ((s[i] & 0xc0) != 0x80) valid = 0;
            if (!valid) {
                s++;
                continue;
            }
            if (k + seq >= cap) break;
            memcpy(out + k, s, seq);
            k += seq;
            s += seq;
            cp++;
        }
    }
    out[k] = 0;
    return k;
}

static void format_quarters(int q, char *out, size_t cap) {
    static const char *const frac[4] = {"", "\xc2\xbc", "\xc2\xbd", "\xc2\xbe"};   // ¼ ½ ¾
    if (q <= 0) {
        snprintf(out, cap, "0");
        return;
    }
    int whole = q / 4, rem = q % 4;
    if (whole > 0 && rem > 0) snprintf(out, cap, "%d%s", whole, frac[rem]);
    else if (whole > 0) snprintf(out, cap, "%d", whole);
    else snprintf(out, cap, "%s", frac[rem]);
}

size_t discord_format_hearts(int life_q, int max_life_q, int extra_life_q, char *out, size_t cap) {
    if (!cap) return 0;
    out[0] = 0;
    if (max_life_q < 4 || max_life_q > 400) return 0;
    if (life_q < 0) life_q = 0;
    if (life_q > max_life_q) life_q = max_life_q;
    if (extra_life_q < 0) extra_life_q = 0;
    if (extra_life_q > 400) extra_life_q = 400;
    char cur_s[16], max_s[16], ext_s[16];
    format_quarters(life_q, cur_s, sizeof cur_s);
    format_quarters((max_life_q + 3) / 4 * 4, max_s, sizeof max_s);
    int n;
    if (extra_life_q > 0) {
        format_quarters(extra_life_q, ext_s, sizeof ext_s);
        n = snprintf(out, cap, "\xe2\x99\xa5 %s / %s (+%s)", cur_s, max_s, ext_s);
    } else {
        n = snprintf(out, cap, "\xe2\x99\xa5 %s / %s", cur_s, max_s);
    }
    return n > 0 && (size_t)n < cap ? (size_t)n : 0;
}

// Ensures a Discord text field satisfies Discord IPC's 2..128 codepoint requirement (e.g. 1-kanji place names).
static void pad_discord_field(const char *in, char *out, size_t cap) {
    if (!in || !*in || !cap) {
        if (cap) out[0] = 0;
        return;
    }
    size_t cp = utf8_codepoints(in);
    if (cp == 1) snprintf(out, cap, "%s ", in);
    else snprintf(out, cap, "%s", in);
}

// Built-in status & fallback strings for every language present in the repository (runtime/ui_text.c,
// runtime/ov_system.c and installer/ini.py: en-US, en-GB, ja, fr, fr-CA, de, it, es, es-419, nl, pt, pt-BR, ru, ko,
// zh-Hans/zh-CN, zh-Hant/zh-TW, plus Vietnamese vi).
typedef struct {
    const char *code;
    const char *main_menu;
    const char *loading;
    const char *afk;
    const char *hyrule;
    const char *sky;
    const char *depths;
    const char *shrine;
    const char *prologue;
} DiscordI18n;

static const DiscordI18n s_i18n[] = {
    {"en",      "Main Menu",       "Loading...",       "AFK",       "Hyrule", "Sky",      "Depths",      "Shrine",     "Prologue"},
    {"en-US",   "Main Menu",       "Loading...",       "AFK",       "Hyrule", "Sky",      "Depths",      "Shrine",     "Prologue"},
    {"en-GB",   "Main Menu",       "Loading...",       "AFK",       "Hyrule", "Sky",      "Depths",      "Shrine",     "Prologue"},
    {"ru",      "Главное меню",    "Загружается...",   "АФК",       "Хайрул", "Небо",     "Каверны",     "Святилище",  "Пролог"},
    {"ja",      "メインメニュー",  "ロード中...",      "離席中",    "ハイラル", "空",     "地底",        "祠",         "プロローグ"},
    {"fr",      "Menu principal",  "Chargement...",    "AFK",       "Hyrule", "Ciel",     "Profondeurs", "Sanctuaire", "Prologue"},
    {"fr-CA",   "Menu principal",  "Chargement...",    "AFK",       "Hyrule", "Ciel",     "Profondeurs", "Sanctuaire", "Prologue"},
    {"de",      "Hauptmenü",       "Wird geladen...",  "AFK",       "Hyrule", "Himmel",   "Untergrund",  "Schrein",    "Prolog"},
    {"it",      "Menu principale", "Caricamento...",   "AFK",       "Hyrule", "Cielo",    "Sottosuolo",  "Sacrario",   "Prologo"},
    {"es",      "Menú principal",  "Cargando...",      "AFK",       "Hyrule", "Cielo",    "Subsuelo",    "Santuario",  "Prólogo"},
    {"es-419",  "Menú principal",  "Cargando...",      "AFK",       "Hyrule", "Cielo",    "Subsuelo",    "Santuario",  "Prólogo"},
    {"nl",      "Hoofdmenu",       "Laden...",         "AFK",       "Hyrule", "Lucht",    "Nederrijk",   "Tempel",     "Proloog"},
    {"pt",      "Menu principal",  "A carregar...",    "AFK",       "Hyrule", "Céu",      "Profundezas", "Santuário",  "Prólogo"},
    {"pt-BR",   "Menu principal",  "Carregando...",    "AFK",       "Hyrule", "Céu",      "Profundezas", "Santuário",  "Prólogo"},
    {"ko",      "메인 메뉴",       "로딩 중...",       "자리 비움", "하이랄", "하늘",     "지하",        "사당",       "프롤로그"},
    {"zh-Hans", "主菜单",          "加载中...",        "挂机",      "海拉鲁", "天空",     "地底",        "神庙",       "序章"},
    {"zh-CN",   "主菜单",          "加载中...",        "挂机",      "海拉鲁", "天空",     "地底",        "神庙",       "序章"},
    {"zh-Hant", "主選單",          "載入中...",        "暫離",      "海拉魯", "天空",     "地底",        "神廟",       "序章"},
    {"zh-TW",   "主選單",          "載入中...",        "暫離",      "海拉魯", "天空",     "地底",        "神廟",       "序章"},
    {"vi",      "Menu chính",      "Đang tải...",      "AFK",       "Hyrule", "Bầu trời", "Lòng đất",    "Đền thờ",    "Mở đầu"},
};

static const DiscordI18n *discord_i18n(const char *lang) {
    if (lang && *lang) {
        for (size_t i = 0; i < sizeof s_i18n / sizeof *s_i18n; i++)
            if (!strcmp(lang, s_i18n[i].code)) return &s_i18n[i];
        size_t base_n = strcspn(lang, "-_");
        if (base_n > 0 && base_n < 16 && lang[base_n]) {
            char base[16];
            memcpy(base, lang, base_n);
            base[base_n] = 0;
            if (!strcmp(base, "zh")) return &s_i18n[15];   // zh-Hans
            for (size_t i = 0; i < sizeof s_i18n / sizeof *s_i18n; i++)
                if (!strcmp(base, s_i18n[i].code)) return &s_i18n[i];
        }
    }
    return &s_i18n[0];
}

// The status's parts the player picked in totk.ini ([discord]) or the settings menu; anything but "0" shows the part.
// All four rows are LIVE: the Discord thread reads them on every poll, so a change applies at once.
typedef struct { int location, hearts, coords, afk; } DiscordShow;

static DiscordShow discord_show_opts(void) {
    DiscordShow s;
    s.location = strcmp(cfg_value("TOTK_DISCORD_LOCATION"), "0") != 0;
    s.hearts = strcmp(cfg_value("TOTK_DISCORD_HEARTS"), "0") != 0;
    s.coords = strcmp(cfg_value("TOTK_DISCORD_COORDS"), "0") != 0;
    s.afk = strcmp(cfg_value("TOTK_DISCORD_AFK"), "0") != 0;
    return s;
}

static int tag_starts_vi(const char *s) {
    return s && s[0] == 'v' && s[1] == 'i' && (s[2] == 0 || s[2] == '-' || s[2] == '_');
}

// Resolves the active language code across all repository languages, including Vietnamese (ui_text.c / installer/text/vi.json)
// when TOTK_MENU_LANG or the host UI language is Vietnamese and TOTK_LANG was not explicitly pinned to another language.
static void discord_effective_lang(char out[16]) {
    const char *sw = ov_language();
    if (tag_starts_vi(sw)) {
        snprintf(out, 16, "vi");
        return;
    }
    const char *explicit_game = cfg_value("TOTK_LANG");
    const char *menu_lang = cfg_value("TOTK_MENU_LANG");
    const char *sys_ui = plat_ui_language();
    if ((!explicit_game || !*explicit_game) && (tag_starts_vi(menu_lang) || ((!menu_lang || !*menu_lang) && tag_starts_vi(sys_ui)))) {
        snprintf(out, 16, "vi");
        return;
    }
    if (!sw || !*sw) sw = "en-US";
    else if (!strcmp(sw, "zh-CN")) sw = "zh-Hans";
    else if (!strcmp(sw, "zh-TW")) sw = "zh-Hant";
    snprintf(out, 16, "%s", sw);
}

int discord_build_activity_json(char *json, size_t cap, uint32_t nonce, unsigned long pid, int game_ver,
                                const char *port_ver, uint64_t start_sec, const char *image,
                                const DiscordGameState *st) {
    if (!json || !cap || !port_ver || !image) return 0;
    int port_len = (int)strcspn(port_ver, "+");
    char ver_line[96], full_ver[128], details_raw[160], state_raw[128], large_raw[160];
    snprintf(ver_line, sizeof ver_line, "Game %d.%d.%d \xc2\xb7 Recomp %.*s", game_ver / 100, game_ver / 10 % 10,
             game_ver % 10, port_len, port_ver);
    snprintf(full_ver, sizeof full_ver, "TotK Recomp %s", port_ver);

    details_raw[0] = 0;
    state_raw[0] = 0;
    snprintf(large_raw, sizeof large_raw, "%s", full_ver);

    if (!st) {
        snprintf(details_raw, sizeof details_raw, "%s", ver_line);
    } else {
        const DiscordI18n *tr = discord_i18n(st->lang);
        snprintf(large_raw, sizeof large_raw, "Game %d.%d.%d \xc2\xb7 Recomp %s", game_ver / 100,
                 game_ver / 10 % 10, game_ver % 10, port_ver);
        if (st->loading) {
            pad_discord_field(tr->loading, details_raw, sizeof details_raw);
        } else if (!st->in_game) {
            pad_discord_field(tr->main_menu, details_raw, sizeof details_raw);
        } else {
            char afk_tag[32], hearts_buf[64], coords_buf[64], joined[192];
            snprintf(afk_tag, sizeof afk_tag, "%s", tr->afk);
            // The player picks the status's parts in totk.ini ([discord]) or the settings menu; all are live.
            DiscordShow sh = discord_show_opts();
            int has_loc = sh.location && st->location[0] != 0;
            int has_hp = sh.hearts && st->has_hearts && st->hearts[0] != 0;
            int has_afk = sh.afk && st->afk;

            if (has_loc) {
                pad_discord_field(st->location, details_raw, sizeof details_raw);
            } else {
                snprintf(details_raw, sizeof details_raw, "%s", ver_line);
            }

            const char *parts[3];
            int nparts = 0;
            if (has_hp) {
                pad_discord_field(st->hearts, hearts_buf, sizeof hearts_buf);
                parts[nparts++] = hearts_buf;
            }
            if (sh.coords && st->has_pos) {
                // The map compass shows three numbers, zero-padded to four digits: floor(X) and floor(-Z) on the
                // bottom arc ("-0293 0137", north positive) and the altitude at its right edge ("0025"). The game's
                // altitude is the raw world Y shifted by its own origin: in-game (x, y, z) is (x, -z, y - 106)
                // (objmap-totk.zeldamods.org; raw 131 displays as 0025).
                int mx = (int)floorf(st->pos_x), my = (int)floorf(-st->pos_z), malt = (int)floorf(st->pos_y - 106.0f);
                snprintf(coords_buf, sizeof coords_buf, "%s%04d, %s%04d, %s%04d", mx < 0 ? "-" : "",
                         mx < 0 ? -mx : mx, my < 0 ? "-" : "", my < 0 ? -my : my, malt < 0 ? "-" : "",
                         malt < 0 ? -malt : malt);
                parts[nparts++] = coords_buf;
            }
            if (has_afk) parts[nparts++] = afk_tag;

            size_t jl = 0;
            for (int i = 0; i < nparts; i++) {
                size_t pl = strlen(parts[i]);
                if (jl + pl + (jl ? 4 : 0) + 1 > sizeof joined) break;   // " \xc2\xb7 " joins the parts
                if (jl) memcpy(joined + jl, " \xc2\xb7 ", 4), jl += 4;
                memcpy(joined + jl, parts[i], pl);
                jl += pl;
            }
            joined[jl] = 0;
            if (jl) {
                if (jl >= sizeof state_raw) jl = sizeof state_raw - 1;   // the JSON builder caps the field anyway
                memcpy(state_raw, joined, jl);
                state_raw[jl] = 0;
            } else {
                state_raw[0] = 0;
            }
        }
    }

    char details_esc[512], state_esc[256], image_esc[160], large_esc[512];
    discord_json_escape(details_raw, 128, details_esc, sizeof details_esc);
    discord_json_escape(state_raw, 128, state_esc, sizeof state_esc);
    discord_json_escape(image, 128, image_esc, sizeof image_esc);
    discord_json_escape(large_raw, 128, large_esc, sizeof large_esc);

    int n;
    if (state_esc[0]) {
        n = snprintf(json, cap,
                     "{\"cmd\":\"SET_ACTIVITY\",\"nonce\":\"%u\",\"args\":{\"pid\":%lu,\"activity\":{\"details\":\"%s\","
                     "\"state\":\"%s\",\"timestamps\":{\"start\":%llu},\"assets\":{\"large_image\":\"%s\","
                     "\"large_text\":\"%s\"}}}}",
                     nonce, pid, details_esc, state_esc, (unsigned long long)start_sec, image_esc, large_esc);
    } else {
        n = snprintf(json, cap,
                     "{\"cmd\":\"SET_ACTIVITY\",\"nonce\":\"%u\",\"args\":{\"pid\":%lu,\"activity\":{\"details\":\"%s\","
                     "\"timestamps\":{\"start\":%llu},\"assets\":{\"large_image\":\"%s\",\"large_text\":\"%s\"}}}}",
                     nonce, pid, details_esc, (unsigned long long)start_sec, image_esc, large_esc);
    }
    return n > 0 && (size_t)n < cap;
}

// ---- RomFS Banc/GameBancParam/<Scene> observer

static PlatMutex s_scene_lock = PLAT_MUTEX_INIT;
static char s_romfs_scene[64];

// AFK tracking: the player is "away" after 60 s without moving in free play (a menu or a cutscene resets the clock).
#define AFK_IDLE_MS 60000u
#define AFK_MOVE_M  1.5f
static uint64_t s_last_active_ms;
static float s_last_pos[3];

static int ascii_ncaseeq(const char *a, const char *b, size_t n) {
    for (size_t i = 0; i < n; i++) {
        unsigned char ca = (unsigned char)a[i], cb = (unsigned char)b[i];
        if (!ca || tolower(ca) != tolower(cb)) return 0;
    }
    return 1;
}

void discord_note_romfs_open(const char *rel_path) {
    static const char prefix[] = "Banc/GameBancParam/";
    enum { PLEN = sizeof prefix - 1 };
    if (!rel_path || !ascii_ncaseeq(rel_path, prefix, PLEN)) return;
    const char *s = rel_path + PLEN;
    size_t len = strcspn(s, "./\\");
    if (!len || len >= sizeof s_romfs_scene) return;
    char name[64];
    memcpy(name, s, len);
    name[len] = 0;
    if (!strcmp(name, "SmallDungeonBase") || strstr(name, "DistanceView")) return;
    plat_mutex_lock(&s_scene_lock);
    memcpy(s_romfs_scene, name, len + 1);
    plat_mutex_unlock(&s_scene_lock);
}

static void get_romfs_scene(char out[64]) {
    plat_mutex_lock(&s_scene_lock);
    memcpy(out, s_romfs_scene, sizeof s_romfs_scene);
    plat_mutex_unlock(&s_scene_lock);
}

// ---- Binary helpers: SARC, ZsDic, MSBT and BYML (v2..v7)

static int rd_u16(const uint8_t *p, size_t n, size_t off, uint16_t *v) {
    if (off > n || n - off < 2) return 0;
    memcpy(v, p + off, 2);
    return 1;
}

static int rd_u32(const uint8_t *p, size_t n, size_t off, uint32_t *v) {
    if (off > n || n - off < 4) return 0;
    memcpy(v, p + off, 4);
    return 1;
}

static uint8_t *read_romfs_raw(const char *rel, size_t *out_n) {
    *out_n = 0;
    char path[256];
    int pl = snprintf(path, sizeof path, "content:/%s", rel);
    if (pl <= 0 || (size_t)pl >= sizeof path) return NULL;
    uint64_t h = 0, got = 0;
    int64_t sz = 0;
    if (romfs_open(&h, path, FS_OPEN_READ)) return NULL;
    if (romfs_size(&sz, h) || sz <= 0 || (uint64_t)sz > MAX_ROMFS_READ) {
        romfs_close(h);
        return NULL;
    }
    uint8_t *buf = malloc((size_t)sz);
    if (!buf || romfs_read(&got, h, 0, buf, (uint64_t)sz) || got != (uint64_t)sz) {
        free(buf);
        romfs_close(h);
        return NULL;
    }
    romfs_close(h);
    *out_n = (size_t)sz;
    return buf;
}

typedef int (*SarcIterCb)(const char *name, const uint8_t *data, size_t size, void *ctx);

static int sarc_foreach(const uint8_t *p, size_t n, SarcIterCb cb, void *ctx) {
    uint16_t head, bom, count;
    uint32_t data_off;
    if (n < 0x14 || memcmp(p, "SARC", 4) || !rd_u16(p, n, 4, &head) || !rd_u16(p, n, 6, &bom) || bom != 0xfeff ||
        !rd_u32(p, n, 12, &data_off) || (size_t)head + 12 > n || memcmp(p + head, "SFAT", 4) ||
        !rd_u16(p, n, (size_t)head + 6, &count))
        return 0;
    size_t names = (size_t)head + 12 + (size_t)count * 16;
    if (names + 8 > n || memcmp(p + names, "SFNT", 4)) return 0;
    names += 8;
    for (unsigned i = 0; i < count; i++) {
        uint32_t attr, lo, hi;
        size_t e = (size_t)head + 12 + (size_t)i * 16;
        if (!rd_u32(p, n, e + 4, &attr) || !rd_u32(p, n, e + 8, &lo) || !rd_u32(p, n, e + 12, &hi)) return 0;
        if (lo > hi || (size_t)data_off + hi > n) return 0;
        const char *mname = "";
        if (attr >> 24) {
            size_t s = names + (size_t)(attr & 0xffffffu) * 4;
            if (s >= n) return 0;
            const void *nul = memchr(p + s, 0, n - s);
            if (!nul) return 0;
            mname = (const char *)(p + s);
        }
        if (!cb(mname, p + data_off + lo, hi - lo, ctx)) break;
    }
    return 1;
}

typedef struct {
    unsigned id;
    ZSTD_DDict *dd;
} ZsDicItem;

typedef struct {
    ZsDicItem items[16];
    int count;
} ZsDicSet;

static void zsdic_free(ZsDicSet *zs) {
    for (int i = 0; i < zs->count; i++) ZSTD_freeDDict(zs->items[i].dd);
    zs->count = 0;
}

static uint8_t *decompress_zs(const ZsDicSet *zs, const uint8_t *in, size_t n, size_t *out_n) {
    *out_n = 0;
    if (!in || !n) return NULL;
    uint32_t magic = 0;
    if (n < 4 || !rd_u32(in, n, 0, &magic) || magic != 0xfd2fb528u) {
        uint8_t *copy = malloc(n);
        if (!copy) return NULL;
        memcpy(copy, in, n);
        *out_n = n;
        return copy;
    }
    unsigned want_id = ZSTD_getDictID_fromFrame(in, n);
    const ZSTD_DDict *dd = NULL;
    if (want_id && zs) {
        for (int i = 0; i < zs->count; i++)
            if (zs->items[i].id == want_id) {
                dd = zs->items[i].dd;
                break;
            }
        if (!dd) return NULL;
    }
    unsigned long long raw_sz = ZSTD_getFrameContentSize(in, n);
    if (raw_sz == ZSTD_CONTENTSIZE_ERROR || (raw_sz != ZSTD_CONTENTSIZE_UNKNOWN && raw_sz > MAX_ZS_RAW)) return NULL;

    ZSTD_DCtx *dctx = ZSTD_createDCtx();
    if (!dctx) return NULL;

    if (raw_sz != ZSTD_CONTENTSIZE_UNKNOWN) {
        size_t cap = (size_t)raw_sz;
        uint8_t *out = malloc(cap ? cap : 1);
        if (!out) {
            ZSTD_freeDCtx(dctx);
            return NULL;
        }
        size_t got = dd ? ZSTD_decompress_usingDDict(dctx, out, cap, in, n, dd)
                        : ZSTD_decompressDCtx(dctx, out, cap, in, n);
        ZSTD_freeDCtx(dctx);
        if (ZSTD_isError(got) || got != cap) {
            free(out);
            return NULL;
        }
        *out_n = cap;
        return out;
    }

    if (dd && ZSTD_isError(ZSTD_DCtx_refDDict(dctx, dd))) {
        ZSTD_freeDCtx(dctx);
        return NULL;
    }
    size_t cap = n < 4096 ? 4096 : n * 4;
    if (cap > MAX_ZS_RAW) cap = MAX_ZS_RAW;
    uint8_t *out = malloc(cap);
    if (!out) {
        ZSTD_freeDCtx(dctx);
        return NULL;
    }
    ZSTD_inBuffer zin = {in, n, 0};
    ZSTD_outBuffer zout = {out, cap, 0};
    while (zin.pos < zin.size) {
        if (zout.pos == zout.size) {
            if (cap >= MAX_ZS_RAW) {
                free(out);
                ZSTD_freeDCtx(dctx);
                return NULL;
            }
            size_t ncap = cap * 2 > MAX_ZS_RAW ? MAX_ZS_RAW : cap * 2;
            uint8_t *nbuf = realloc(out, ncap);
            if (!nbuf) {
                free(out);
                ZSTD_freeDCtx(dctx);
                return NULL;
            }
            out = nbuf;
            cap = ncap;
            zout.dst = out;
            zout.size = cap;
        }
        size_t rc = ZSTD_decompressStream(dctx, &zout, &zin);
        if (ZSTD_isError(rc)) {
            free(out);
            ZSTD_freeDCtx(dctx);
            return NULL;
        }
        if (rc == 0 && zin.pos == zin.size) break;
    }
    ZSTD_freeDCtx(dctx);
    *out_n = zout.pos;
    return out;
}

static int zsdic_member_cb(const char *name, const uint8_t *data, size_t size, void *ctx) {
    (void)name;
    ZsDicSet *zs = ctx;
    if (zs->count >= (int)(sizeof zs->items / sizeof *zs->items) || !size) return 1;
    ZSTD_DDict *dd = ZSTD_createDDict(data, size);
    if (dd) {
        zs->items[zs->count].id = ZSTD_getDictID_fromDDict(dd);
        zs->items[zs->count].dd = dd;
        zs->count++;
    }
    return 1;
}

static void zsdic_load(ZsDicSet *zs) {
    memset(zs, 0, sizeof *zs);
    size_t raw_n = 0, pack_n = 0;
    uint8_t *raw = read_romfs_raw("Pack/ZsDic.pack.zs", &raw_n);
    if (!raw) return;
    uint8_t *pack = decompress_zs(NULL, raw, raw_n, &pack_n);
    free(raw);
    if (!pack) return;
    sarc_foreach(pack, pack_n, zsdic_member_cb, zs);
    free(pack);
}

// ---- Localized MSBT string map (LocationMsg/Location.msbt + LocationMsg/Dungeon.msbt)

typedef struct {
    uint32_t hash;
    uint32_t key_off;
    uint32_t val_off;
} MsgSlot;

typedef struct {
    char *arena;
    size_t arena_len, arena_cap;
    MsgSlot *slots;
    uint32_t used, cap;
} MsgMap;

static void msgmap_free(MsgMap *m) {
    free(m->arena);
    free(m->slots);
    memset(m, 0, sizeof *m);
}

static uint32_t msgmap_push_str(MsgMap *m, const char *s) {
    size_t n = strlen(s) + 1;
    if (m->arena_len + n > m->arena_cap) {
        size_t ncap = m->arena_cap ? m->arena_cap * 2 : 65536;
        while (ncap < m->arena_len + n) ncap *= 2;
        char *na = realloc(m->arena, ncap);
        if (!na) return UINT32_MAX;
        m->arena = na;
        m->arena_cap = ncap;
    }
    uint32_t off = (uint32_t)m->arena_len;
    memcpy(m->arena + off, s, n);
    m->arena_len += n;
    return off;
}

static int msgmap_grow(MsgMap *m) {
    uint32_t ncap = m->cap ? m->cap * 2 : 2048;
    MsgSlot *ns = calloc(ncap, sizeof *ns);
    if (!ns) return 0;
    for (uint32_t i = 0; i < m->cap; i++) {
        if (!m->slots[i].hash) continue;
        uint32_t s = m->slots[i].hash & (ncap - 1);
        while (ns[s].hash) s = (s + 1) & (ncap - 1);
        ns[s] = m->slots[i];
    }
    free(m->slots);
    m->slots = ns;
    m->cap = ncap;
    return 1;
}

static void msgmap_put(MsgMap *m, const char *key, const char *val) {
    if (!key || !*key || !val || !*val) return;
    if ((m->used + 1) * 10 >= m->cap * 7 && !msgmap_grow(m)) return;
    uint32_t h = mmh3_32(key, 0);
    if (!h) h = 1;
    uint32_t s = h & (m->cap - 1);
    while (m->slots[s].hash) {
        if (m->slots[s].hash == h && !strcmp(m->arena + m->slots[s].key_off, key)) {
            uint32_t vo = msgmap_push_str(m, val);
            if (vo != UINT32_MAX) m->slots[s].val_off = vo;
            return;
        }
        s = (s + 1) & (m->cap - 1);
    }
    uint32_t ko = msgmap_push_str(m, key), vo = msgmap_push_str(m, val);
    if (ko == UINT32_MAX || vo == UINT32_MAX) return;
    m->slots[s] = (MsgSlot){h, ko, vo};
    m->used++;
}

static const char *msgmap_get(const MsgMap *m, const char *key) {
    if (!m || !m->cap || !key || !*key) return NULL;
    uint32_t h = mmh3_32(key, 0);
    if (!h) h = 1;
    uint32_t s = h & (m->cap - 1);
    for (uint32_t probes = 0; probes < m->cap && m->slots[s].hash; probes++) {
        if (m->slots[s].hash == h && !strcmp(m->arena + m->slots[s].key_off, key))
            return m->arena + m->slots[s].val_off;
        s = (s + 1) & (m->cap - 1);
    }
    return NULL;
}

// Strips MSBT control codes (0x000E variable-size tags including furigana/ruby and 0x000F closing tags) before UTF-8
// conversion so embedded 0x0000 group/type words inside tags never terminate the string early.
static size_t clean_msbt_utf16(const uint8_t *raw, size_t byte_len, char *out, size_t cap) {
    size_t units = byte_len / 2, k = 0;
    uint16_t clean[256];
    for (size_t i = 0; i < units && k + 1 < sizeof clean / sizeof *clean;) {
        uint16_t c;
        memcpy(&c, raw + i * 2, 2);
        if (c == 0) break;
        if (c == 0x000e) {
            uint16_t plen = 0;
            if (i + 3 < units) memcpy(&plen, raw + (i + 3) * 2, 2);
            size_t skip = 4 + ((size_t)plen + 1) / 2;
            i = i + skip <= units ? i + skip : units;
            continue;
        }
        if (c == 0x000f) {
            i = i + 3 <= units ? i + 3 : units;
            continue;
        }
        if (c == '\r' || c == '\n' || c == '\t') c = ' ';
        if (c < 0x0020) {
            i++;
            continue;
        }
        clean[k++] = c;
        i++;
    }
    clean[k] = 0;
    size_t u8len = utf16_to_utf8(clean, k, out, cap);
    // Trim leading/trailing spaces and collapse double spaces.
    size_t r = 0, w = 0;
    while (r < u8len && out[r] == ' ') r++;
    for (; r < u8len; r++) {
        if (out[r] == ' ' && (w == 0 || out[w - 1] == ' ')) continue;
        out[w++] = out[r];
    }
    if (w > 0 && out[w - 1] == ' ') w--;
    out[w] = 0;
    return w;
}

static int parse_msbt_into_map(const uint8_t *p, size_t n, MsgMap *m) {
    uint16_t bom, sec_count;
    if (n < 0x20 || memcmp(p, "MsgStdBn", 8) || !rd_u16(p, n, 8, &bom) || bom != 0xfeff || p[0x0c] != 1 ||
        !rd_u16(p, n, 0x0e, &sec_count))
        return 0;
    size_t lbl_base = 0, lbl_size = 0, txt_base = 0, txt_size = 0, pos = 0x20;
    for (unsigned s = 0; s < sec_count && pos + 16 <= n; s++) {
        uint32_t sz = 0;
        if (!rd_u32(p, n, pos + 4, &sz) || pos + 16 + sz > n) return 0;
        if (!memcmp(p + pos, "LBL1", 4)) lbl_base = pos + 16, lbl_size = sz;
        else if (!memcmp(p + pos, "TXT2", 4)) txt_base = pos + 16, txt_size = sz;
        pos = (pos + 16 + (size_t)sz + 15) & ~(size_t)15;
    }
    if (!lbl_base || !txt_base || lbl_size < 4 || txt_size < 4) return 0;
    uint32_t grp_count = 0, msg_count = 0;
    if (!rd_u32(p, n, lbl_base, &grp_count) || !rd_u32(p, n, txt_base, &msg_count)) return 0;
    if ((size_t)grp_count * 8 + 4 > lbl_size || (size_t)msg_count * 4 + 4 > txt_size) return 0;

    for (uint32_t g = 0; g < grp_count; g++) {
        uint32_t cnt = 0, off = 0;
        if (!rd_u32(p, n, lbl_base + 4 + 8 * (size_t)g, &cnt) ||
            !rd_u32(p, n, lbl_base + 8 + 8 * (size_t)g, &off))
            return 0;
        size_t at = lbl_base + off;
        for (uint32_t j = 0; j < cnt; j++) {
            if (at + 5 > lbl_base + lbl_size) return 0;
            uint8_t klen = p[at];
            if (!klen || at + 1 + klen + 4 > lbl_base + lbl_size) {
                at += 1 + (size_t)klen + 4;
                continue;
            }
            char key[128];
            if (klen >= sizeof key) {
                at += 1 + (size_t)klen + 4;
                continue;
            }
            memcpy(key, p + at + 1, klen);
            key[klen] = 0;
            uint32_t idx = 0;
            memcpy(&idx, p + at + 1 + klen, 4);
            at += 1 + (size_t)klen + 4;
            if (idx >= msg_count) continue;

            uint32_t m_lo = 0, m_hi = (uint32_t)txt_size;
            if (!rd_u32(p, n, txt_base + 4 + 4 * (size_t)idx, &m_lo) || m_lo >= txt_size) continue;
            if (idx + 1 < msg_count) {
                uint32_t next_off = 0;
                if (rd_u32(p, n, txt_base + 4 + 4 * (size_t)(idx + 1), &next_off) && next_off > m_lo &&
                    next_off <= txt_size)
                    m_hi = next_off;
            }
            char val[256];
            if (clean_msbt_utf16(p + txt_base + m_lo, m_hi - m_lo, val, sizeof val) > 0)
                msgmap_put(m, key, val);
        }
    }
    return 1;
}

static int mals_member_cb(const char *name, const uint8_t *data, size_t size, void *ctx) {
    MsgMap *m = ctx;
    if (!strcmp(name, "LocationMsg/Location.msbt") || !strcmp(name, "LocationMsg/Dungeon.msbt"))
        parse_msbt_into_map(data, size, m);
    return 1;
}

static const char *switch_to_mals_lang(const char *sw) {
    static const struct { const char *sw, *mals; } map[] = {
        {"en", "USen"},     {"en-US", "USen"},   {"en-GB", "EUen"},
        {"pt", "USpt"},     {"pt-BR", "USpt"},
        {"es-419", "USes"}, {"es", "EUes"},
        {"fr-CA", "USfr"},  {"fr", "EUfr"},
        {"de", "EUde"},     {"it", "EUit"},      {"nl", "EUnl"},    {"ru", "EUru"},
        {"ja", "JPja"},     {"ko", "KRko"},
        {"zh-Hans", "CNzh"}, {"zh-CN", "CNzh"},
        {"zh-Hant", "TWzh"}, {"zh-TW", "TWzh"},
        {"vi", "USen"},
    };
    if (sw)
        for (size_t i = 0; i < sizeof map / sizeof *map; i++)
            if (!strcmp(sw, map[i].sw)) return map[i].mals;
    return "USen";
}

static const char *mals_sibling_lang(const char *mals) {
    static const struct { const char *a, *b; } pairs[] = {
        {"USen", "EUen"}, {"EUen", "USen"},
        {"USfr", "EUfr"}, {"EUfr", "USfr"},
        {"USes", "EUes"}, {"EUes", "USes"},
        {"CNzh", "TWzh"}, {"TWzh", "CNzh"},
    };
    if (mals)
        for (size_t i = 0; i < sizeof pairs / sizeof *pairs; i++)
            if (!strcmp(mals, pairs[i].a)) return pairs[i].b;
    return NULL;
}

typedef struct {
    const char *want_lang;
    const char *alt_lang;
    char best_want[128], best_alt[128], best_usen[128], best_any[128];
    int ver_want, ver_alt, ver_usen, ver_any;
} MalsPick;

static int mals_list_cb(const char *name, int kind, uint64_t size, void *ctx) {
    (void)size;
    if (kind != PLAT_FS_FILE) return 1;
    MalsPick *pk = ctx;
    const char *dot = strstr(name, ".Product.");
    size_t len = strlen(name);
    if (!dot || len < 18 || strcmp(name + len - 8, ".sarc.zs")) return 1;
    size_t l_len = (size_t)(dot - name);
    const char *v_str = dot + 9;
    int ver = 0;
    for (const char *p = v_str; *p && *p != '.'; p++)
        if (isdigit((unsigned char)*p)) ver = ver * 10 + (*p - '0');
    if (l_len == strlen(pk->want_lang) && !memcmp(name, pk->want_lang, l_len) && ver >= pk->ver_want) {
        pk->ver_want = ver;
        snprintf(pk->best_want, sizeof pk->best_want, "Mals/%s", name);
    }
    if (pk->alt_lang && l_len == strlen(pk->alt_lang) && !memcmp(name, pk->alt_lang, l_len) && ver >= pk->ver_alt) {
        pk->ver_alt = ver;
        snprintf(pk->best_alt, sizeof pk->best_alt, "Mals/%s", name);
    }
    if (l_len == 4 && (!memcmp(name, "USen", 4) || !memcmp(name, "EUen", 4)) && ver >= pk->ver_usen) {
        // Prefer USen over EUen at equal version so the English fallback stays deterministic.
        if (ver > pk->ver_usen || !memcmp(name, "USen", 4) || !pk->best_usen[0]) {
            pk->ver_usen = ver;
            snprintf(pk->best_usen, sizeof pk->best_usen, "Mals/%s", name);
        }
    }
    if (ver >= pk->ver_any) {
        pk->ver_any = ver;
        snprintf(pk->best_any, sizeof pk->best_any, "Mals/%s", name);
    }
    return 1;
}

// ---- BYML v2..v7 reader & LocationArea spatial database

typedef struct {
    const uint8_t *p;
    size_t n;
    uint32_t keys, strs, root;
} BymlDoc;

static int byml_open(const uint8_t *p, size_t n, BymlDoc *b) {
    uint16_t ver = 0;
    if (!p || n < 16 || memcmp(p, "YB", 2) || !rd_u16(p, n, 2, &ver) || ver < 1 || ver > 10 ||
        !rd_u32(p, n, 4, &b->keys) || !rd_u32(p, n, 8, &b->strs) || !rd_u32(p, n, 12, &b->root))
        return 0;
    b->p = p;
    b->n = n;
    return b->root != 0 && b->root < n;
}

static const char *byml_table_str(const BymlDoc *b, uint32_t tbl, uint32_t idx) {
    uint32_t head, rel;
    if (!tbl || !rd_u32(b->p, b->n, tbl, &head) || (head & 0xff) != 0xc2 || idx >= (head >> 8) ||
        !rd_u32(b->p, b->n, tbl + 4 + 4 * (size_t)idx, &rel) || tbl + (size_t)rel >= b->n)
        return NULL;
    const void *nul = memchr(b->p + tbl + rel, 0, b->n - tbl - rel);
    return nul ? (const char *)(b->p + tbl + rel) : NULL;
}

static int byml_is_dict(uint8_t t) { return t == 0xc1 || t == 0xc4; }
static int byml_is_array(uint8_t t) { return t == 0xc0 || t == 0xc8; }

static int byml_dict_count(const BymlDoc *b, uint32_t node, uint32_t *count) {
    uint32_t head;
    if (!rd_u32(b->p, b->n, node, &head) || !byml_is_dict((uint8_t)(head & 0xff))) return 0;
    *count = head >> 8;
    return (size_t)node + 4 + 8 * (size_t)*count <= b->n;
}

static int byml_dict_entry(const BymlDoc *b, uint32_t node, uint32_t i, const char **key, uint8_t *vtype,
                           uint32_t *val) {
    uint32_t e, v;
    if (!rd_u32(b->p, b->n, node + 4 + 8 * (size_t)i, &e) || !rd_u32(b->p, b->n, node + 8 + 8 * (size_t)i, &v))
        return 0;
    *key = byml_table_str(b, b->keys, e & 0xffffffu);
    *vtype = (uint8_t)(e >> 24);
    *val = v;
    return *key != NULL;
}

static int byml_dict_find(const BymlDoc *b, uint32_t node, const char *want, uint8_t *vtype, uint32_t *val) {
    uint32_t count;
    if (!byml_dict_count(b, node, &count)) return 0;
    for (uint32_t i = 0; i < count; i++) {
        const char *k;
        uint8_t t;
        uint32_t v;
        if (byml_dict_entry(b, node, i, &k, &t, &v) && !strcmp(k, want)) {
            *vtype = t;
            *val = v;
            return 1;
        }
    }
    return 0;
}

static int byml_array_count(const BymlDoc *b, uint32_t node, uint32_t *count) {
    uint32_t head;
    if (!rd_u32(b->p, b->n, node, &head) || !byml_is_array((uint8_t)(head & 0xff))) return 0;
    *count = head >> 8;
    size_t vals = (head & 0xff) == 0xc8 ? (size_t)node + 8 : (size_t)node + 4 + (((size_t)*count + 3) & ~(size_t)3);
    return vals + 4 * (size_t)*count <= b->n;
}

static int byml_array_elem(const BymlDoc *b, uint32_t node, uint32_t i, uint8_t *vtype, uint32_t *val) {
    uint32_t head;
    if (!rd_u32(b->p, b->n, node, &head) || i >= (head >> 8)) return 0;
    uint8_t kind = (uint8_t)(head & 0xff);
    if (kind == 0xc8) {
        if ((size_t)node + 8 + 4 * ((size_t)i + 1) > b->n) return 0;
        *vtype = b->p[node + 4];
        return rd_u32(b->p, b->n, (size_t)node + 8 + 4 * (size_t)i, val);
    }
    if (kind == 0xc0) {
        uint32_t count = head >> 8;
        size_t vals = (size_t)node + 4 + (((size_t)count + 3) & ~(size_t)3);
        if (vals + 4 * ((size_t)i + 1) > b->n) return 0;
        *vtype = b->p[node + 4 + i];
        return rd_u32(b->p, b->n, vals + 4 * (size_t)i, val);
    }
    return 0;
}

static int byml_num_as_float(uint8_t t, uint32_t raw, float *out) {
    if (t == 0xd2) {
        memcpy(out, &raw, 4);
        return isfinite(*out);
    }
    if (t == 0xd1) {
        int32_t iv;
        memcpy(&iv, &raw, 4);
        *out = (float)iv;
        return 1;
    }
    if (t == 0xd3) {
        *out = (float)raw;
        return 1;
    }
    return 0;
}

static int byml_read_vec3(const BymlDoc *b, uint8_t t, uint32_t node, float out[3]) {
    if (byml_is_array(t)) {
        uint32_t cnt = 0;
        if (!byml_array_count(b, node, &cnt) || cnt < 3) return 0;
        for (int k = 0; k < 3; k++) {
            uint8_t et;
            uint32_t ev;
            if (!byml_array_elem(b, node, (uint32_t)k, &et, &ev) || !byml_num_as_float(et, ev, &out[k])) return 0;
        }
        return 1;
    }
    if (byml_is_dict(t)) {
        static const char *const axes[3] = {"X", "Y", "Z"};
        for (int k = 0; k < 3; k++) {
            uint8_t et;
            uint32_t ev;
            if (!byml_dict_find(b, node, axes[k], &et, &ev) || !byml_num_as_float(et, ev, &out[k])) return 0;
        }
        return 1;
    }
    return 0;
}

// Reads either vector idx from a list-of-vec3 [[x,y,z], ...] or a single vec3 [x,y,z] (returned for idx == 0, or
// broadcast for Scale/Rotate).
static int byml_vec3_at(const BymlDoc *b, uint8_t t, uint32_t node, uint32_t idx, int broadcast, float out[3]) {
    if (byml_is_dict(t)) return (idx == 0 || broadcast) ? byml_read_vec3(b, t, node, out) : 0;
    if (!byml_is_array(t)) return 0;
    uint32_t cnt = 0;
    if (!byml_array_count(b, node, &cnt) || !cnt) return 0;
    uint8_t e0t;
    uint32_t e0v;
    if (!byml_array_elem(b, node, 0, &e0t, &e0v)) return 0;
    if (e0t == 0xd2 || e0t == 0xd1 || e0t == 0xd3)
        return (idx == 0 || broadcast) ? byml_read_vec3(b, t, node, out) : 0;
    if (idx >= cnt || !byml_array_elem(b, node, idx, &e0t, &e0v)) return 0;
    return byml_read_vec3(b, e0t, e0v, out);
}

static uint32_t byml_vec3_list_len(const BymlDoc *b, uint8_t t, uint32_t node) {
    if (byml_is_dict(t)) return 1;
    if (!byml_is_array(t)) return 0;
    uint32_t cnt = 0;
    uint8_t e0t;
    uint32_t e0v;
    if (!byml_array_count(b, node, &cnt) || !cnt || !byml_array_elem(b, node, 0, &e0t, &e0v)) return 0;
    return (e0t == 0xd2 || e0t == 0xd1 || e0t == 0xd3) ? (cnt >= 3 ? 1u : 0u) : cnt;
}

enum {
    LOC_CAT_DUNGEON = 0,   // LargeDungeon* (Temples, Hyrule Castle)
    LOC_CAT_CITY    = 1,   // Settlements, villages, Lookout Landing, Korok Forest
    LOC_CAT_POI     = 2,   // Stables, Skyview Towers, Shrines, Lightroots, Caves/Wells
    LOC_CAT_MIDDLE  = 3,   // Bridges, ruins, springs, mines, coliseums, groves
    LOC_CAT_SKY_ARC = 4,   // Sky Archipelagos (Great Sky Island, etc.)
    LOC_CAT_BIG     = 5,   // Major regions and subregions
};

typedef struct {
    float pos[3];
    float scale[3];
    float rot[3];
    float radius_xz;
    uint32_t name_off;     // offset into LocDb.names
    uint8_t cat;
    uint8_t is_depths;
    uint8_t has_vol;
    uint8_t has_rot;
    uint8_t shape;         // 0 = sphere, 2 = box, 3 = cylinder
} LocEntry;

typedef struct {
    int ready;
    int tried;
    char lang[16];
    MsgMap msgs;           // kept for direct DungeonNNN / LargeDungeon* scene lookups
    LocEntry *entries;
    size_t count, cap;
    char *names;
    size_t names_len, names_cap;
} LocDb;

static LocDb s_loc;

static void locdb_reset(LocDb *db) {
    msgmap_free(&db->msgs);
    free(db->entries);
    free(db->names);
    memset(db, 0, sizeof *db);
}

static uint32_t locdb_intern(LocDb *db, const char *s) {
    size_t n = strlen(s) + 1;
    if (db->names_len + n > db->names_cap) {
        size_t ncap = db->names_cap ? db->names_cap * 2 : 32768;
        while (ncap < db->names_len + n) ncap *= 2;
        char *nn = realloc(db->names, ncap);
        if (!nn) return UINT32_MAX;
        db->names = nn;
        db->names_cap = ncap;
    }
    uint32_t off = (uint32_t)db->names_len;
    memcpy(db->names + off, s, n);
    db->names_len += n;
    return off;
}

static void extract_basename(const char *path, char *out, size_t cap) {
    if (!path || !cap) {
        if (cap) out[0] = 0;
        return;
    }
    const char *slash = strrchr(path, '/');
    const char *base = slash ? slash + 1 : path;
    size_t len = strcspn(base, ".");
    if (len >= cap) len = cap - 1;
    memcpy(out, base, len);
    out[len] = 0;
}

static int classify_loc_category(const char *cat, uint8_t *out_cat, float *out_radius) {
    *out_radius = 0.0f;
    if (!strcmp(cat, "Dungeon")) { *out_cat = LOC_CAT_DUNGEON; return 1; }
    if (!strcmp(cat, "City")) { *out_cat = LOC_CAT_CITY; return 1; }
    if (!strcmp(cat, "Stable")) { *out_cat = LOC_CAT_POI; *out_radius = 85.0f; return 1; }
    if (!strcmp(cat, "Tower")) { *out_cat = LOC_CAT_POI; *out_radius = 65.0f; return 1; }
    if (!strcmp(cat, "CheckPoint")) { *out_cat = LOC_CAT_POI; *out_radius = 65.0f; return 1; }
    if (!strncmp(cat, "CaveEntrance", 12)) { *out_cat = LOC_CAT_POI; *out_radius = 40.0f; return 1; }
    if (!strcmp(cat, "Shrine")) { *out_cat = LOC_CAT_POI; *out_radius = 35.0f; return 1; }
    if (!strncmp(cat, "SpotMiddle", 10)) { *out_cat = LOC_CAT_MIDDLE; return 1; }
    if (!strcmp(cat, "SkyArchipelago")) { *out_cat = LOC_CAT_SKY_ARC; return 1; }
    if (!strncmp(cat, "SpotBig", 7)) { *out_cat = LOC_CAT_BIG; return 1; }
    return 0;   // skip Shop* and DragonTears so shop counters never override town names
}

static void parse_location_area_byml(LocDb *db, const uint8_t *data, size_t size, int is_depths) {
    BymlDoc b;
    uint32_t ncats = 0;
    if (!byml_open(data, size, &b) || !byml_dict_count(&b, b.root, &ncats)) return;

    for (uint32_t c = 0; c < ncats; c++) {
        const char *cat_name;
        uint8_t cat_type;
        uint32_t cat_arr, nitems = 0;
        uint8_t cat_id;
        float poi_radius;
        if (!byml_dict_entry(&b, b.root, c, &cat_name, &cat_type, &cat_arr) || !byml_is_array(cat_type) ||
            !classify_loc_category(cat_name, &cat_id, &poi_radius) || !byml_array_count(&b, cat_arr, &nitems))
            continue;

        for (uint32_t i = 0; i < nitems; i++) {
            uint8_t et, lt, tt, st = 0, rt = 0, sht = 0;
            uint32_t ev, lv, tv, sv = 0, rv = 0, shv = 0;
            if (!byml_array_elem(&b, cat_arr, i, &et, &ev) || !byml_is_dict(et)) continue;
            if (!byml_dict_find(&b, ev, "LocationName", &lt, &lv) || lt != 0xa0) continue;
            const char *raw_lname = byml_table_str(&b, b.strs, lv);
            char lid[96];
            extract_basename(raw_lname, lid, sizeof lid);
            const char *disp = msgmap_get(&db->msgs, lid);
            if (!disp || !*disp) continue;

            if (!byml_dict_find(&b, ev, "Trans", &tt, &tv)) continue;
            int has_scale_node = byml_dict_find(&b, ev, "Scale", &st, &sv);
            int has_rot_node = byml_dict_find(&b, ev, "Rotate", &rt, &rv) ||
                               byml_dict_find(&b, ev, "Rotation", &rt, &rv);
            uint8_t shape = 2;
            if (byml_dict_find(&b, ev, "RigidBodyShapeType", &sht, &shv) && (sht == 0xd1 || sht == 0xd3) && shv <= 3)
                shape = (uint8_t)shv;

            uint32_t ntrans = byml_vec3_list_len(&b, tt, tv);
            if (!ntrans) continue;
            uint32_t name_off = locdb_intern(db, disp);
            if (name_off == UINT32_MAX) return;

            for (uint32_t t_idx = 0; t_idx < ntrans; t_idx++) {
                float pos[3], scl[3] = {0, 0, 0}, rot[3] = {0, 0, 0};
                if (!byml_vec3_at(&b, tt, tv, t_idx, 0, pos)) continue;
                int hv = has_scale_node && byml_vec3_at(&b, st, sv, t_idx, 1, scl) &&
                         (scl[0] > 1.0f || scl[1] > 1.0f || scl[2] > 1.0f);
                int hr = hv && has_rot_node && byml_vec3_at(&b, rt, rv, t_idx, 1, rot) &&
                         (fabsf(rot[0]) > 1e-5f || fabsf(rot[1]) > 1e-5f || fabsf(rot[2]) > 1e-5f);

                if (db->count == db->cap) {
                    size_t ncap = db->cap ? db->cap * 2 : 1024;
                    LocEntry *ne = realloc(db->entries, ncap * sizeof *ne);
                    if (!ne) return;
                    db->entries = ne;
                    db->cap = ncap;
                }
                LocEntry *dst = &db->entries[db->count++];
                memcpy(dst->pos, pos, sizeof pos);
                memcpy(dst->scale, scl, sizeof scl);
                memcpy(dst->rot, rot, sizeof rot);
                dst->radius_xz = poi_radius;
                dst->name_off = name_off;
                dst->cat = cat_id;
                dst->is_depths = (uint8_t)(is_depths || pos[1] < -220.0f);
                dst->has_vol = (uint8_t)hv;
                dst->has_rot = (uint8_t)hr;
                dst->shape = shape;
            }
        }
    }
}

static void locdb_ensure_loaded(const char *eff_lang) {
    const char *mals_lang = switch_to_mals_lang(eff_lang);
    if (s_loc.tried && !strcmp(s_loc.lang, mals_lang)) return;
    if (!romfs_owns("content:/")) return;

    locdb_reset(&s_loc);
    s_loc.tried = 1;
    snprintf(s_loc.lang, sizeof s_loc.lang, "%s", mals_lang);

    ZsDicSet zsdic;
    zsdic_load(&zsdic);

    MalsPick pk;
    memset(&pk, 0, sizeof pk);
    pk.want_lang = mals_lang;
    pk.alt_lang = mals_sibling_lang(mals_lang);
    pk.ver_want = pk.ver_alt = pk.ver_usen = pk.ver_any = -1;
    romfs_list("content:/Mals", mals_list_cb, &pk);
    const char *mals_rel = pk.ver_want >= 0 ? pk.best_want
                         : pk.ver_alt >= 0  ? pk.best_alt
                         : pk.ver_usen >= 0 ? pk.best_usen
                         : pk.ver_any >= 0  ? pk.best_any
                                            : NULL;
    if (mals_rel) {
        size_t z_n = 0, sarc_n = 0;
        uint8_t *z = read_romfs_raw(mals_rel, &z_n);
        uint8_t *sarc = z ? decompress_zs(&zsdic, z, z_n, &sarc_n) : NULL;
        free(z);
        if (sarc) {
            sarc_foreach(sarc, sarc_n, mals_member_cb, &s_loc.msgs);
            free(sarc);
        }
    }

    static const struct { const char *rel; int depths; } fields[2] = {
        {"Banc/MainField/LocationArea/MainField.locationarea.byml.zs", 0},
        {"Banc/MinusField/LocationArea/MinusField.locationarea.byml.zs", 1},
    };
    for (int f = 0; f < 2 && s_loc.msgs.used > 0; f++) {
        size_t z_n = 0, byml_n = 0;
        uint8_t *z = read_romfs_raw(fields[f].rel, &z_n);
        uint8_t *byml = z ? decompress_zs(&zsdic, z, z_n, &byml_n) : NULL;
        free(z);
        if (byml) {
            parse_location_area_byml(&s_loc, byml, byml_n, fields[f].depths);
            free(byml);
        }
    }

    zsdic_free(&zsdic);
    s_loc.ready = s_loc.msgs.used > 0;
    if (s_loc.ready)
        rt_log("discord: loaded %u localized names (%s) and %zu map locations", s_loc.msgs.used, mals_lang,
               s_loc.count);
}

static int point_in_volume(const LocEntry *e, const float p[3], float *vol_out) {
    float dx = p[0] - e->pos[0], dy = p[1] - e->pos[1], dz = p[2] - e->pos[2];
    if (e->has_rot) {
        // Inverse ZYX Euler rotation: Rx(-rx) * Ry(-ry) * Rz(-rz)
        float cz = cosf(-e->rot[2]), sz = sinf(-e->rot[2]);
        float cy = cosf(-e->rot[1]), sy = sinf(-e->rot[1]);
        float cx = cosf(-e->rot[0]), sx = sinf(-e->rot[0]);
        float x1 = cz * dx - sz * dy, y1 = sz * dx + cz * dy, z1 = dz;
        float x2 = cy * x1 + sy * z1, y2 = y1, z2 = -sy * x1 + cy * z1;
        dx = x2;
        dy = cx * y2 - sx * z2;
        dz = sx * y2 + cx * z2;
    }
    float hx = e->scale[0] * 0.5f, hy = e->scale[1] * 0.5f, hz = e->scale[2] * 0.5f;
    if (hx <= 0.01f || hy <= 0.01f || hz <= 0.01f) return 0;
    *vol_out = e->scale[0] * e->scale[1] * e->scale[2];
    if (e->shape == 0) {
        float q = (dx / hx) * (dx / hx) + (dy / hy) * (dy / hy) + (dz / hz) * (dz / hz);
        return q <= 1.0f;
    }
    if (e->shape == 3) {
        float q = (dx / hx) * (dx / hx) + (dz / hz) * (dz / hz);
        return q <= 1.0f && fabsf(dy) <= hy;
    }
    return fabsf(dx) <= hx && fabsf(dy) <= hy && fabsf(dz) <= hz;
}

static const char *resolve_overworld(const LocDb *db, const DiscordI18n *tr, const float p[3], int depths_hint, int sky_hint) {
    int in_depths = depths_hint || p[1] < -220.0f;
    int in_sky = !in_depths && (sky_hint || p[1] > 680.0f);

    if (db->ready && db->count > 0) {
        // 1. Smallest containing explicit 3D volume, if any.
        const LocEntry *best_vol = NULL;
        float best_vol_size = 0.0f;
        for (size_t i = 0; i < db->count; i++) {
            const LocEntry *e = &db->entries[i];
            if (!e->has_vol || (int)e->is_depths != in_depths) continue;
            float vsz = 0.0f;
            if (point_in_volume(e, p, &vsz) && (!best_vol || vsz < best_vol_size)) {
                best_vol = e;
                best_vol_size = vsz;
            }
        }
        if (best_vol) return db->names + best_vol->name_off;

        // 2. Priority tiers: Dungeon -> City -> POI -> SpotMiddle -> SkyArchipelago / SpotBig.
        const LocEntry *best[5] = {NULL, NULL, NULL, NULL, NULL};
        float best_score[5] = {1e30f, 1e30f, 1e30f, 1e30f, 1e30f};

        for (size_t i = 0; i < db->count; i++) {
            const LocEntry *e = &db->entries[i];
            if ((int)e->is_depths != in_depths) continue;
            float dx = p[0] - e->pos[0], dy = p[1] - e->pos[1], dz = p[2] - e->pos[2];
            float ady = fabsf(dy), horiz = sqrtf(dx * dx + dz * dz);

            switch (e->cat) {
            case LOC_CAT_DUNGEON:
                if (horiz <= 320.0f && ady <= 240.0f) {
                    float sc = horiz + 1.5f * ady;
                    if (sc < best_score[0]) best_score[0] = sc, best[0] = e;
                }
                break;
            case LOC_CAT_CITY:
                if (horiz <= 220.0f && ady <= 140.0f) {
                    float sc = horiz + 1.5f * ady;
                    if (sc < best_score[1]) best_score[1] = sc, best[1] = e;
                }
                break;
            case LOC_CAT_POI:
                if (e->radius_xz > 0.0f && horiz <= e->radius_xz && ady <= 45.0f) {
                    float sc = horiz / e->radius_xz + 0.01f * ady;
                    if (sc < best_score[2]) best_score[2] = sc, best[2] = e;
                }
                break;
            case LOC_CAT_MIDDLE:
                if (horiz <= 190.0f && ady <= 140.0f) {
                    float sc = horiz + 1.5f * ady;
                    if (sc < best_score[3]) best_score[3] = sc, best[3] = e;
                }
                break;
            case LOC_CAT_SKY_ARC:
                if (horiz <= 950.0f && ady <= 450.0f) {
                    float sc = horiz + 3.0f * ady;
                    if (sc < best_score[4]) best_score[4] = sc, best[4] = e;
                }
                break;
            case LOC_CAT_BIG:
                if (e->pos[1] > 680.0f) {
                    if (horiz <= 950.0f && ady <= 450.0f) {
                        float sc = horiz + 3.0f * ady;
                        if (sc < best_score[4]) best_score[4] = sc, best[4] = e;
                    }
                } else if (in_depths || p[1] <= 880.0f) {
                    if (horiz <= 2600.0f && ady <= 650.0f) {
                        float sc = horiz + 3.5f * ady;
                        if (sc < best_score[4]) best_score[4] = sc, best[4] = e;
                    }
                }
                break;
            }
        }
        for (int t = 0; t < 5; t++)
            if (best[t]) return db->names + best[t]->name_off;
    }

    if (in_depths) {
        const char *m = msgmap_get(&db->msgs, "MinusField");
        return m ? m : tr->depths;
    }
    return in_sky ? tr->sky : tr->hyrule;
}

static const char *resolve_scene_location(const LocDb *db, const DiscordI18n *tr, const char *scene, const float *pos,
                                          int sky_hint) {
    if (scene && *scene) {
        if (!strncmp(scene, "Dungeon", 7) || !strncmp(scene, "LargeDungeon", 12)) {
            const char *d = msgmap_get(&db->msgs, scene);
            if (d && *d) return d;
            // Strip floor suffix (e.g. LargeDungeonWind_1F -> LargeDungeonWind).
            const char *us = strchr(scene, '_');
            if (us) {
                char base[64];
                size_t len = (size_t)(us - scene);
                if (len < sizeof base) {
                    memcpy(base, scene, len);
                    base[len] = 0;
                    d = msgmap_get(&db->msgs, base);
                    if (d && *d) return d;
                }
            }
            return !strncmp(scene, "Dungeon", 7) ? tr->shrine : NULL;
        }
        if (!strcmp(scene, "OpeningField")) {
            const char *m = msgmap_get(&db->msgs, "OpeningField");
            if (!m) m = msgmap_get(&db->msgs, "LargeDungeonHyruleCastle");
            return m ? m : tr->prologue;
        }
    }
    if (pos) {
        int depths_hint = scene && !strcmp(scene, "MinusField");
        return resolve_overworld(db, tr, pos, depths_hint, sky_hint);
    }
    return NULL;
}

// ---- Guest memory probing: GameDataMgr + resident Player actor

typedef struct {
    int32_t count;
    uint64_t entries;
    uint64_t index;
    uint32_t cap;
} GdTableHdr;

static uint64_t s_gdm_slot_off;
static uint64_t s_last_gdm_scan_ms;
static uint64_t s_str64_cached_gdm;
static uint32_t s_str64_base;
static uint32_t s_str64_stride;
static uint32_t s_str64_off;

static int mem_u32(uint64_t addr, uint32_t *v) { return plat_mem_read(addr, v, 4); }
static int mem_i32(uint64_t addr, int32_t *v) { return plat_mem_read(addr, v, 4); }
static int mem_u64(uint64_t addr, uint64_t *v) { return plat_mem_read(addr, v, 8); }

static int is_heap_ptr(const RtLoaded *main_mod, uint64_t p) {
    if (p < 0x100000ull || p >= (1ull << 47) || (p & 7u) != 0) return 0;
    if (main_mod && p >= main_mod->base && p < main_mod->base + main_mod->size) return 0;
    return 1;
}

static int gd_read_hdr(const RtLoaded *main_mod, uint64_t gdm, uint32_t base_off, GdTableHdr *out) {
    uint8_t raw[0x20];
    if (!plat_mem_read(gdm + base_off + 8, raw, sizeof raw)) return 0;
    int32_t count;
    uint64_t entries, index;
    uint32_t cap;
    memcpy(&count, raw + 0, 4);
    memcpy(&entries, raw + 8, 8);
    memcpy(&index, raw + 16, 8);
    memcpy(&cap, raw + 28, 4);
    if (count <= 0 || count > MAX_GD_TABLE || cap < (uint32_t)count || cap > (uint32_t)(2 * MAX_GD_TABLE) ||
        !is_heap_ptr(main_mod, entries) || !is_heap_ptr(main_mod, index))
        return 0;
    *out = (GdTableHdr){count, entries, index, cap};
    return 1;
}

static int gd_lookup_idx(const GdTableHdr *hdr, uint32_t hash, uint32_t *out_idx) {
    if (!hash || !hdr->cap) return 0;
    uint32_t slot = hash % hdr->cap;
    uint32_t limit = hdr->cap < 64 ? hdr->cap : 64;
    for (uint32_t i = 0; i < limit; i++) {
        uint32_t cell[2];
        if (!plat_mem_read(hdr->index + 8ull * slot, cell, sizeof cell)) return 0;
        if (cell[0] == 0) return 0;
        if (cell[0] == hash) {
            if (cell[1] >= (uint32_t)hdr->count) return 0;
            *out_idx = cell[1];
            return 1;
        }
        slot = (slot + 1) % hdr->cap;
    }
    return 0;
}

static int validate_gdm(const RtLoaded *main_mod, uint64_t cand) {
    GdTableHdr b_hdr, i_hdr;
    uint32_t idx_max = 0, idx_cur = 0;
    if (!is_heap_ptr(main_mod, cand) || !gd_read_hdr(main_mod, cand, GD_BOOL_BASE, &b_hdr) ||
        !gd_read_hdr(main_mod, cand, GD_INT_BASE, &i_hdr))
        return 0;
    return gd_lookup_idx(&i_hdr, 0xfbe01da1u, &idx_max) &&   // PlayerStatus.MaxLife
           gd_lookup_idx(&i_hdr, 0x31ab5580u, &idx_cur);     // PlayerStatus.Life
}

static uint64_t find_gdm(const RtLoaded *main_mod) {
    if (!main_mod || !main_mod->base || main_mod->size < 0x10000) return 0;
    uint64_t cand = 0;
    if (s_gdm_slot_off) {
        if (mem_u64(main_mod->base + s_gdm_slot_off, &cand) && validate_gdm(main_mod, cand)) return cand;
        s_gdm_slot_off = 0;
    }
    if (RT_V143 && GDM_SLOT_V143 + 8 <= main_mod->size && mem_u64(main_mod->base + GDM_SLOT_V143, &cand) &&
        validate_gdm(main_mod, cand)) {
        s_gdm_slot_off = GDM_SLOT_V143;
        return cand;
    }
    uint64_t now = plat_now_ms();
    if (s_last_gdm_scan_ms && now - s_last_gdm_scan_ms < 2000) return 0;
    s_last_gdm_scan_ms = now;

    uint64_t start = main_mod->data_off ? main_mod->data_off : main_mod->text_end;
    start &= ~7ull;
    uint64_t buf[4096];
    uint64_t prev = 0;
    for (uint64_t off = start; off + 8 <= main_mod->size;) {
        size_t chunk = main_mod->size - off < sizeof buf ? (size_t)((main_mod->size - off) & ~7ull) : sizeof buf;
        if (!chunk) break;
        if (!plat_mem_read(main_mod->base + off, buf, chunk)) {
            off += 4096;
            continue;
        }
        size_t words = chunk / 8;
        for (size_t i = 0; i < words; i++) {
            uint64_t p = buf[i];
            if (p == prev || !is_heap_ptr(main_mod, p)) continue;
            prev = p;
            if (validate_gdm(main_mod, p)) {
                s_gdm_slot_off = off + i * 8;
                return p;
            }
        }
        off += chunk;
    }
    return 0;
}

static int gd_int(const GdTableHdr *i_hdr, const char *name, int32_t *out) {
    uint32_t idx = 0;
    if (!gd_lookup_idx(i_hdr, mmh3_32(name, 0), &idx)) return 0;
    return mem_i32(i_hdr->entries + (uint64_t)idx * GD_INT_STRIDE + GD_INT_VAL, out);
}

static int gd_enum(const RtLoaded *main_mod, uint64_t gdm, const char *name, uint32_t *out) {
    GdTableHdr hdr;
    uint32_t idx = 0;
    if (!gd_read_hdr(main_mod, gdm, GD_ENUM_BASE, &hdr) || !gd_lookup_idx(&hdr, mmh3_32(name, 0), &idx)) return 0;
    return mem_u32(hdr.entries + (uint64_t)idx * GD_ENUM_STRIDE + GD_ENUM_VAL, out);
}

static int pos_valid(const float xyz[3]) {
    for (int i = 0; i < 3; i++)
        if (!isfinite(xyz[i]) || fabsf(xyz[i]) > 50000.0f) return 0;
    return xyz[0] != 0.0f || xyz[1] != 0.0f || xyz[2] != 0.0f;
}

static int gd_vec3(const RtLoaded *main_mod, uint64_t gdm, const char *name, float out[3]) {
    GdTableHdr hdr;
    uint32_t idx = 0;
    if (!gd_read_hdr(main_mod, gdm, GD_VEC3_BASE, &hdr) || !gd_lookup_idx(&hdr, mmh3_32(name, 0), &idx)) return 0;
    if (!plat_mem_read(hdr.entries + (uint64_t)idx * GD_VEC3_STRIDE + GD_VEC3_VAL, out, 12)) return 0;
    return pos_valid(out);
}

// Self-verifying FixedSafeString<64> lookup in GameDataMgr for Sequence_CurrentBanc (0x1d6189da): checks that the
// SafeString header's data pointer equals self + 0x0c and capacity is 32..260 before reading its char buffer.
static int gd_current_banc(const RtLoaded *main_mod, uint64_t gdm, char out[64]) {
    out[0] = 0;
    const uint32_t want_hash = 0x1d6189dau;   // mmh3_32("Sequence_CurrentBanc", 0)
    GdTableHdr hdr;
    uint32_t idx = 0;

    if (s_str64_cached_gdm != gdm || !s_str64_stride) {
        s_str64_cached_gdm = 0;
        s_str64_stride = 0;
        for (uint32_t k = 9; k <= 24; k++) {
            if (k == 17) continue;   // T_STRARR
            uint32_t base = 0x008u + k * 0x60u;
            if (!gd_read_hdr(main_mod, gdm, base, &hdr) || !gd_lookup_idx(&hdr, want_hash, &idx)) continue;
            for (uint32_t soff = 0x10; soff <= 0x40; soff += 4) {
                uint64_t dptr = 0;
                int32_t cap = 0;
                uint64_t e0 = hdr.entries + soff;
                if (!mem_u64(e0, &dptr) || dptr != e0 + 0x0cu || !mem_i32(e0 + 8, &cap) || cap < 32 || cap > 260)
                    continue;
                for (uint32_t stride = 0x50; stride <= 0xc0; stride += 8) {
                    if (hdr.count > 1) {
                        uint64_t dptr1 = 0;
                        int32_t cap1 = 0;
                        uint64_t e1 = hdr.entries + stride + soff;
                        if (!mem_u64(e1, &dptr1) || dptr1 != e1 + 0x0cu || !mem_i32(e1 + 8, &cap1) || cap1 != cap)
                            continue;
                    }
                    s_str64_base = base;
                    s_str64_stride = stride;
                    s_str64_off = soff;
                    s_str64_cached_gdm = gdm;
                    break;
                }
                if (s_str64_stride) break;
            }
            if (s_str64_stride) break;
        }
    }
    if (!s_str64_stride || !gd_read_hdr(main_mod, gdm, s_str64_base, &hdr) || !gd_lookup_idx(&hdr, want_hash, &idx))
        return 0;

    uint64_t str_obj = hdr.entries + (uint64_t)idx * s_str64_stride + s_str64_off;
    uint64_t dptr = 0;
    int32_t cap = 0;
    if (!mem_u64(str_obj, &dptr) || dptr != str_obj + 0x0cu || !mem_i32(str_obj + 8, &cap) || cap < 32 || cap > 260)
        return 0;
    size_t rlen = (size_t)cap < 64 ? (size_t)cap : 63;
    if (!plat_mem_read(str_obj + 0x0cu, out, rlen)) {
        out[0] = 0;
        return 0;
    }
    out[rlen] = 0;
    for (size_t i = 0; out[i]; i++)
        if ((unsigned char)out[i] < 0x20 || (unsigned char)out[i] > 0x7e) {
            out[0] = 0;
            return 0;
        }
    return out[0] != 0;
}

// Multi-version resident Player actor walk (matching runtime/frame_rate.c player_pos, via plat_mem_read).
static int walk_player_actor_chain(uint64_t module, uint64_t name_off, uint64_t pos_off, float xyz[3]) {
    uint64_t scene = 0, components = 0, resident = 0, links = 0;
    int32_t count = 0;
    if (!module || !mem_u64(module + 0x1e8, &scene) || !scene || !mem_i32(scene + 0x50, &count) || count < 14 ||
        count > 256 || !mem_u64(scene + 0x58, &components) || !components ||
        !mem_u64(components + 13 * 8, &resident) || !resident || !mem_i32(resident + 0x20, &count) || count < 1 ||
        count > 64 || !mem_u64(resident + 0x28, &links) || !links)
        return 0;
    for (int32_t i = 0; i < count; i++) {
        uint64_t data = 0, actor = 0, name_ptr = 0;
        char name[8];
        if (!mem_u64(links + (uint64_t)i * 0x70 + 8, &data) || !data || !mem_u64(data + 0x40, &actor) || !actor ||
            !mem_u64(actor + name_off, &name_ptr) || !name_ptr || !plat_mem_read(name_ptr, name, 7) ||
            memcmp(name, "Player", 7))
            continue;
        if (!plat_mem_read(actor + pos_off, xyz, 12)) return 0;
        return pos_valid(xyz);
    }
    return 0;
}

static int read_player_actor_pos(const RtLoaded *main_mod, float xyz[3]) {
    if (!main_mod || !main_mod->base) return 0;
    uint64_t slot = main_mod->base + (RT_V143 ? 0x3add238ull : RT_V110 ? 0x4630a68ull : 0x4728538ull);
    uint64_t first = 0;
    if (!mem_u64(slot, &first) || !first) return 0;
    if (RT_V110) {
        uint64_t mod = 0;
        if (mem_u64(first, &mod) && mod && walk_player_actor_chain(mod, 0x218, 0x2b4, xyz)) return 1;
        if (mem_u64(first + 0x28, &mod) && mod) {
            if (walk_player_actor_chain(mod, 0x218, 0x2b4, xyz)) return 1;
            if (walk_player_actor_chain(mod, 0x1f0, 0x2a8, xyz)) return 1;
        }
        return 0;
    }
    if (walk_player_actor_chain(first, 0x218, 0x2b4, xyz)) return 1;
    return walk_player_actor_chain(first, RT_V143 ? 0x1f8 : 0x1f0, RT_V143 ? 0x2b0 : 0x2a8, xyz);
}

void discord_poll_game_state(DiscordGameState *out) {
    memset(out, 0, sizeof *out);
    discord_effective_lang(out->lang);

    // Startup shader/pipeline prewarm before the first presented frame, or the game's LoadingFade_00 screen. The fade
    // probe reads guest memory, so it stays short-circuited behind the prewarm check: until the guest steps its first
    // frame (frame_step_ticks() == 0) main can be unmapped, and probing it would fault the Discord thread.
    if (lw_taking_log != 0 || frame_step_ticks() == 0 || (RT_V143 && menu_ui_open_guarded("LoadingFade_00"))) {
        out->loading = 1;
        s_last_active_ms = 0;
        return;
    }

    char scene[64] = "";
    get_romfs_scene(scene);

    // Before the first save finishes loading: either on the Main Menu, or loading the chosen save once a world Banc
    // scene (MainField / OpeningField / Dungeon...) has started opening.
    if (frame_step_world_us() < 0) {
        if (scene[0] && strcmp(scene, "TitleScene") != 0) out->loading = 1;
        s_last_active_ms = 0;
        return;
    }

    if (!strcmp(scene, "TitleScene")) {
        s_last_active_ms = 0;
        return;
    }

    const RtLoaded *main_mod = ldr_module(0);
    uint64_t gdm = find_gdm(main_mod);
    char gd_scene[64] = "";
    if (gdm && gd_current_banc(main_mod, gdm, gd_scene)) {
        if (!strcmp(gd_scene, "TitleScene")) {
            s_last_active_ms = 0;
            return;
        }
        if (!scene[0] || !strncmp(gd_scene, "Dungeon", 7) || !strncmp(gd_scene, "LargeDungeon", 12) ||
            !strcmp(gd_scene, "OpeningField"))
            snprintf(scene, sizeof scene, "%s", gd_scene);
    }

    int any_ui = 0;
    int hud_open = 0;
    if (RT_V143) {
        char scr[48] = "";
        uint64_t node = 0;
        any_ui = menu_ui_focus_guarded(scr, sizeof scr, &node) || menu_ui_open_guarded("AppMap_00") ||
                 menu_ui_open_guarded("MessageDialog_00");
        hud_open = menu_ui_open_guarded("PlayerStatus_00");
        if (!(hud_open && !any_ui)) s_last_active_ms = 0;   // pause / inventory / cutscene resets the AFK clock
    }

    float pos[3] = {0, 0, 0};
    int has_actor_pos = read_player_actor_pos(main_mod, pos);
    int has_pos = has_actor_pos || (gdm && gd_vec3(main_mod, gdm, "World_PlayerPos", pos));

    int known_scene = scene[0] && strcmp(scene, "TitleScene");
    if (!has_actor_pos && !known_scene) {
        out->loading = 1;
        s_last_active_ms = 0;
        return;
    }

    int32_t life_q = 0, max_q = 0, extra_q = 0;
    GdTableHdr i_hdr;
    int has_hp = gdm && gd_read_hdr(main_mod, gdm, GD_INT_BASE, &i_hdr) &&
                 gd_int(&i_hdr, "PlayerStatus.MaxLife", &max_q) && max_q >= 4 && max_q <= 400 &&
                 gd_int(&i_hdr, "PlayerStatus.Life", &life_q);
    if (has_hp) {
        if (!gd_int(&i_hdr, "PlayerStatus.ExtraLife", &extra_q) || extra_q < 0) extra_q = 0;
    }

    out->has_pos = has_pos;
    if (has_pos) {
        out->pos_x = pos[0];
        out->pos_y = pos[1];
        out->pos_z = pos[2];
    }

    out->in_game = 1;
    if (has_hp && discord_format_hearts(life_q, max_q, extra_q, out->hearts, sizeof out->hearts) > 0) {
        out->has_hearts = 1;
        out->life_q = life_q < 0 ? 0 : life_q > max_q ? max_q : life_q;
        out->max_life_q = max_q;
        out->extra_life_q = extra_q;
    }

    // ---- AFK detection (position-based, only in free play; an open menu or cutscene is not "away").
    if (!any_ui) {
        uint64_t now = plat_now_ms();
        int free_play = has_pos && (!RT_V143 || hud_open);
        if (free_play) {
            if (s_last_active_ms == 0) {
                s_last_active_ms = now;
            } else {
                float dx = pos[0] - s_last_pos[0], dy = pos[1] - s_last_pos[1], dz = pos[2] - s_last_pos[2];
                if (dx * dx + dy * dy + dz * dz > AFK_MOVE_M * AFK_MOVE_M) s_last_active_ms = now;
            }
            s_last_pos[0] = pos[0];
            s_last_pos[1] = pos[1];
            s_last_pos[2] = pos[2];
            if (now - s_last_active_ms >= AFK_IDLE_MS) out->afk = 1;
        } else if (!RT_V143) {
            s_last_active_ms = 0;
        }
    }

    locdb_ensure_loaded(out->lang);

    int sky_hint = 0;
    uint32_t layer_hash = 0;
    if (gdm && gd_enum(main_mod, gdm, "MapData.CurrentLayer", &layer_hash) && layer_hash == mmh3_32("Sky", 0))
        sky_hint = 1;

    const DiscordI18n *tr = discord_i18n(out->lang);
    const char *loc = resolve_scene_location(&s_loc, tr, scene, has_pos ? pos : NULL, sky_hint);
    if (loc && *loc) snprintf(out->location, sizeof out->location, "%s", loc);
}
