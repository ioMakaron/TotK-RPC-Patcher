// Live game state (main menu, loading screen, hearts, localized location, AFK) for Discord Rich Presence.
#pragma once
#include <stddef.h>
#include <stdint.h>

typedef struct {
    int in_game;           // 1 when a save/world is active (0 on the main menu or loading screen)
    int loading;           // 1 while startup shader prewarm or an in-game loading screen is active
    int has_hearts;        // 1 when life_q and max_life_q are valid
    int life_q;            // current red health in quarter-hearts (0..max_life_q)
    int max_life_q;        // max red health in quarter-hearts (4..400)
    int extra_life_q;      // temporary yellow health in quarter-hearts (>= 0)
    char hearts[48];       // formatted UTF-8 hearts line, e.g. "♥ 3¾ / 4" or "♥ 15 / 15 (+3)"
    char location[128];    // localized UTF-8 place name, empty when not yet available
    int afk;               // 1 when the player has been still in free play for a while
    int has_pos;           // 1 when pos_x/pos_y/pos_z are valid (Player actor or GameDataMgr World_PlayerPos)
    float pos_x, pos_y, pos_z;   // live player position in world units (the map's X east, Y up, Z south)
    char lang[16];         // active language tag ("en-US", "ru", "ja", "fr", "de", "it", "es", "nl", "pt-BR", "ko",
                           // "zh-Hans", "zh-Hant", "vi", ...) covering every language in the repository
} DiscordGameState;

// Called from romfs.c romfs_open with the RomFS-relative path; records Banc/GameBancParam/<Scene> transitions.
void discord_note_romfs_open(const char *rel_path);

// Formats quarter-heart counts into out (UTF-8, NUL-terminated); returns bytes written before NUL (0 when invalid).
size_t discord_format_hearts(int life_q, int max_life_q, int extra_life_q, char *out, size_t cap);

// Appends src as a JSON-escaped UTF-8 string body (without surrounding quotes) into out[0..cap), truncating cleanly
// on UTF-8 codepoint boundaries and at max_codepoints; returns bytes written before NUL.
size_t discord_json_escape(const char *src, size_t max_codepoints, char *out, size_t cap);

// Builds the Discord IPC SET_ACTIVITY JSON frame into json[0..cap); returns 1 on success, 0 if truncated.
int discord_build_activity_json(char *json, size_t cap, uint32_t nonce, unsigned long pid, int game_ver,
                                const char *port_ver, uint64_t start_sec, const char *image,
                                const DiscordGameState *st);

// Polls live game state on the Discord IPC thread. Lazy-loads RomFS Mals + LocationArea tables once the world is
// active and RomFS is mounted. Safe to call from a background host thread.
void discord_poll_game_state(DiscordGameState *out);
