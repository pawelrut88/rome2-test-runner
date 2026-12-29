"""Talk to a running Rome II through the in-game bridge (lua_scripts/rome2_bridge.lua in the rome2-bridge pack).

File protocol, all in the game folder:
  rome2_bridge_cmd.lua    we write: first line "--id <n>", then Lua; the game runs it within ~1 s and deletes it
  rome2_bridge_out.json   game writes: {"id", "ok", "result"|"error"}
  rome2_bridge_alive.json game writes every tick: turn, human_turn, current faction, tick, ...
  rome2_bridge_click.txt  we write: auto-click rules "<context id> <button id>", one click per tick while shown
  rome2_bridge_log.txt    game appends its log
Windows only for now (process checks, posted keys/clicks and screenshots).
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from .config import FROZEN, NO_WINDOW, ROOT, load_config

BRIDGE_PACK = "@rome2_bridge.pack"

# rules for unattended end-turn tests (rome2-bridge project, 2026-11-07): decline AI diplomacy offers and then press
# the end-diplomacy button, accept war declarations (only an OK button), decline an ally's call to war (or join it when a mod hides decline), take the first
# dilemma option that is open, accept objective popups. The offer screen itself is button_set2: never accept there.
PRESETS = {
    "test": "\n".join([
        # battles: autoresolve (ids and order from the IA project's autoplay run, 2026-11-06)
        "battle_results button_dismiss",
        # captives after a won battle (Release / Enslave / Kill): the first choice, like dilemmas (a 20-turn Grand
        # Campaign run stalled on it after a sea battle, 2026-11-08)
        "popup_battle_results button_release",
        "autoresolve_panel button_balanced",
        "button_set_attack button_autoresolve",
        "diplomacy_dropdown button_cancel",
        "diplomacy_dropdown button_ok_war_declared",
        "button_set3 button_accept",
        "events decline_button",
        # an ally's call to war whose decline button a mod hides (IA 2026-11-13: event_ally_attacked shows only
        # assist_button1): join. Rules go in order and the first shown one is clicked, so decline wins when shown
        "events assist_button1",
        # each choice has its own window (dilemma1_window .. dilemma4_window, all with a dilemma_button), and a choice
        # can be greyed out: search the whole panel; the bridge skips greyed-out buttons (IA 2026-12-13)
        "events dilemma_button",
        "events button_accept",
        # "Duty Calls" (an army lost its general): the tick appoints the general shown. IA 2026-11-16: panels lists
        # events ['button_hire'] and clicking it closed the dialog; a posted click on the tick did nothing
        "events button_hire",
    ]),
}


def missing_preset_rules(panels, rules):
    """`test` preset rules that are not in `rules` but whose button shows in `panels` (B.panels(): [{id, buttons}]),
    under its context when the context is a top-level panel. Lines like "diplomacy_dropdown button_ok_war_declared"."""
    if not isinstance(panels, list):
        return []
    have = {" ".join(l.split()) for l in rules}
    tops = {p.get("id") for p in panels if isinstance(p, dict)}
    out = []
    for line in PRESETS["test"].splitlines():
        parts = line.split()
        if len(parts) != 2 or " ".join(parts) in have:
            continue
        ctx, btn = parts
        for p in panels:
            if not isinstance(p, dict) or not isinstance(p.get("buttons"), list) or btn not in p["buttons"]:
                continue
            # events and diplomacy_dropdown are top-level panels (seen in panels output): they must match exactly;
            # other contexts (button_set3, ...) sit inside a panel
            # a nested context: the generic button_accept only when the context itself is listed in that panel (panels
            # lists ids with "button" in them: button_set3 shows, as in game 2026-11-22); the offer screen button_set2
            # has a button_accept too, and the preset never accepts an offer
            nested_ok = (ctx not in tops and ctx not in ("events", "diplomacy_dropdown")
                         and (btn != "button_accept" or ctx in p["buttons"]))
            if ctx == p.get("id") or ctx == "-" or nested_ok:
                out.append(line)
                break
    return out


class BridgeError(RuntimeError):
    pass


# Calls that break the game's Lua state or stop the bridge timer for good (the game keeps running, the bridge is dead
# until a restart). Tested in game, vanilla main_rome, 2026-11-08/09 (NOTES.md). lua() refuses code that names them.
UNSAFE_LUA = {
    "SetImageColour": "(UIComponent) breaks the game's Lua state: every value read after it is wrong (a function) and "
                      "the bridge stops ticking. Tested with 3 and 4 numbers, 2026-11-09.",
    "scroll_camera(": "stops the bridge timer for good (scroll_camera_with_direction is harmless but does nothing).",
    "render_campaign_to_file": "stops the bridge timer for good and writes no file.",
    "cai_strategic_stance_manager_force_stance_update_between_factions":
        "stops every add_time_trigger timer (the bridge stops answering; turn_number reads back as a function). "
        "Reported by IA 2026-11-13 (DeI, FT diplomacy tests), not reproduced by the bridge project. "
        "promote_specified_stance and block_all_stances_but_that_specified were fine there.",
}

BROKEN_STATE = ("the game's script state is broken: the campaign model returns garbage (turn reads as %r) and the bridge "
                "timer stopped in the tick of command %s. Nothing can repair that from Lua: quit and start the game again. "
                "Known causes: string.find with an init or plain argument (s:find(x, 1, true)), SetImageColour; "
                "see UNSAFE_LUA in rome2bridge/core.py")


def unsafe_find(code):
    """The first string.find call in code with an init or plain argument (s:find(p, i[, plain]), string.find(s, p, i
    [, plain])), else None. In the game's Lua such a call returns nothing and breaks the script state for good: every
    model value reads as a function afterwards and the bridge stops ticking (tested 2026-12-28, DeI GC, bridge
    project; reported by dei-script-speed). Two-argument finds are fine. Skips strings and comments."""
    i, n = 0, len(code)
    while i < n:
        c = code[i]
        if code.startswith("--", i):  # comment: --[[ ]] block or to the end of the line
            if code.startswith("--[[", i):
                j = code.find("]]", i + 4); i = n if j < 0 else j + 2
            else:
                j = code.find("\n", i); i = n if j < 0 else j + 1
            continue
        if c in "\"'":
            j = i + 1
            while j < n and code[j] != c:
                j += 2 if code[j] == "\\" else 1
            i = j + 1
            continue
        if code.startswith("[[", i):
            j = code.find("]]", i + 2); i = n if j < 0 else j + 2
            continue
        m = _FIND_RE.match(code, i) if c in ":s" else None
        if m and (c == ":" or i == 0 or not (code[i - 1].isalnum() or code[i - 1] in "_.")):
            start = i
            j = m.end()
            depth, args, empty = 0, 1, True
            while j < n:
                d = code[j]
                if d in "\"'":
                    k = j + 1
                    while k < n and code[k] != d:
                        k += 2 if code[k] == "\\" else 1
                    j = k + 1; empty = False
                    continue
                if d in "([{":
                    depth += 1
                elif d in ")]}":
                    if depth == 0:
                        break
                    depth -= 1
                elif d == "," and depth == 0:
                    args += 1
                if not d.isspace():
                    empty = False
                j += 1
            if empty:
                args = 0
            limit = 2 if m.group(1).startswith(":") else 3
            if args >= limit:
                return code[start:j + 1]
            i = m.end()
            continue
        i += 1
    return None


_FIND_RE = re.compile(r"(:\s*find|string\s*\.\s*find)\s*\(")


def broken_state(hb):
    """The broken-script-state message if the heartbeat shows it (turn read back as a function), else None."""
    t = (hb or {}).get("turn")
    if isinstance(t, str) and t.startswith("function"):
        return BROKEN_STATE % (t, hb.get("last_id"))
    return None


def lua_str(s):
    """Lua string literal (or nil)."""
    return "nil" if s is None else json.dumps(str(s))


class Bridge:
    LAUNCH_GRACE_S = 120  # wait_bridge: how long after start the game's process may take to appear

    def __init__(self, cfg=None):
        self.cfg = cfg or load_config()
        if not self.cfg.game_dir or not os.path.isdir(self.cfg.game_dir):
            raise BridgeError("Rome II folder not found (set game_dir in rome2bridge.json or ROME2_GAME_DIR)")
        g = self.cfg.game
        self.CMD, self.OUT, self.ALIVE = g("rome2_bridge_cmd.lua"), g("rome2_bridge_out.json"), g("rome2_bridge_alive.json")
        self.CLICK, self.LOG = g("rome2_bridge_click.txt"), g("rome2_bridge_log.txt")
        self.launched = 0.0
        self.launch_line = ""
        self.pack_problems = []  # bridge_pack_problems() at the last start
        self.story = None  # story screen closed by the last skip_intro
        self.difficulty_note = ""  # what start's difficulty= did
        self.reshade_note = ""  # what start did with ReShade
        self.mod_list_used, self.mod_list_problems = None, []  # start's mod_list= / mod_problems()
        # command ids must differ across processes too (two CLI calls in the same second got the same id and the
        # second read the first one's answer, seen 2026-11-08): pid + counter
        self.seq = 0
        self.lock = threading.Lock()
        self._restore_thread = None

    # ---- processes ----------------------------------------------------------------------------------------------
    @staticmethod
    def _tasklist(image):
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq %s" % image, "/FO", "CSV", "/NH"],
                           capture_output=True, text=True, creationflags=NO_WINDOW)
        return image.lower() in r.stdout.lower()

    def running(self):
        return self._tasklist(self.cfg.exe)

    def game_start_time(self):
        """Start time (epoch s) of the running game process, or None (a new process, e.g. the CLI, didn't launch it)."""
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-Command",
                                "(Get-Process %s -ErrorAction Stop | Select-Object -First 1).StartTime.ToUniversalTime()"
                                ".Subtract([datetime]'1970-01-01').TotalSeconds" % self.cfg.process], capture_output=True, text=True, timeout=30,
                               creationflags=NO_WINDOW)
            return float(r.stdout.strip().replace(",", "."))
        except (ValueError, subprocess.SubprocessError):
            return None

    def run_start(self):
        """Start time of the current (or last) game run: our own launch, else the running game's process start, else
        the one remembered in rome2_bridge_game_start.txt. Every start time seen is written there, so a later process
        still knows it after the game has crashed (IA 2026-11-12: game started by a script, crashed in end-turn;
        end-turn and status listed no dump, since the process was gone and nothing else knew the start)."""
        t = self.launched or self.game_start_time()
        f = self.cfg.game("rome2_bridge_game_start.txt")
        if t:
            try:
                if not os.path.exists(f) or abs(float(open(f).read().strip() or 0) - t) > 1:
                    with open(f, "w") as g:
                        g.write("%.3f" % t)
            except (OSError, ValueError):
                pass
            return t
        try:
            return float(open(f).read().strip())
        except (OSError, ValueError):
            return None

    def steam_running(self):
        return self._tasklist("steam.exe")

    # ---- whose game is it ------------------------------------------------------------------------------------------
    # Several AI sessions share one game, one at a time. start records which session started it; another session's
    # start, quit, Lua, clicks, keys and auto-click rules are then refused (2026-12-13: after a refused start one
    # session's chained scripts acted on another's running game). A person at a terminal or in the window has no
    # session id and is never refused.
    @staticmethod
    def session_ids():
        """What identifies this AI session, [] for a person: $ROME2BRIDGE_OWNER if set, else Claude Code's session ids
        and the process id of the AI client (an MCP server has only that: rome2_mcp.py sets it)."""
        e = os.environ
        if e.get("ROME2BRIDGE_OWNER"):
            return [e["ROME2BRIDGE_OWNER"]]
        return [v for v in (e.get("CLAUDE_CODE_HOST_SESSION_ID"), e.get("CLAUDE_CODE_SESSION_ID"),
                            e.get("CLAUDE_PID") and "pid:" + e["CLAUDE_PID"]) if v]

    @property
    def owner_file(self):
        return self.cfg.game("rome2_bridge_owner.json")

    def _set_owner(self):
        ids = self.session_ids()
        if ids:
            tmp = "%s.%d.tmp" % (self.owner_file, os.getpid())
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"ids": ids, "launched": time.time(), "folder": os.getcwd(),
                           "project": os.path.basename(os.getcwd().rstrip("\\/")), "pid": os.getpid()}, f)
            os.replace(tmp, self.owner_file)
        else:
            self._clear_owner()

    def _clear_owner(self):
        if os.path.exists(self.owner_file):
            os.remove(self.owner_file)

    def _owner_record(self):
        try:
            with open(self.owner_file, encoding="utf-8") as f:
                rec = json.load(f)
            rec["ids"], rec["launched"] = list(rec["ids"]), float(rec["launched"])
            return rec
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _record_fits(self, rec, running=None):
        """True if the record belongs to the game now running or starting (not to an earlier game that was closed by
        hand or crashed): written less than LAUNCH_GRACE_S ago, or it fits the running process's start time."""
        t = rec["launched"]
        if time.time() - t < self.LAUNCH_GRACE_S:  # starting: the process may not be there yet
            return True
        if not (self.running() if running is None else running):
            return False
        p = self.game_start_time()
        return p is None or t - 10 <= p <= t + self.LAUNCH_GRACE_S

    def other_owner(self):
        """The record of another session that started the game now running (or starting), else None. A record left by
        an earlier game (closed by hand, crashed) doesn't count: it must fit the running process's start time."""
        rec = self._owner_record()
        if not rec:
            return None
        me = self.session_ids()
        if not me or set(me) & set(rec["ids"]):
            return None
        return rec if self._record_fits(rec) else None

    def game_lock(self):
        """Who holds the game (the game lock, hub/user 2026-12-22): state free (no game, no lock), yours, other (another
        session's game: start, quit, Lua, clicks and keys from here are refused), stale (a lock whose game is gone: the
        next start takes it over) or unowned (a game runs that no session's lock fits: started by hand or by an older
        bridge; an AI session's start refuses to kill it without force)."""
        running = self.running()
        rec = self._owner_record()
        r = {"game_running": running}
        if rec:
            r.update({"holder": rec["ids"][0], "project": rec.get("project") or os.path.basename(
                str(rec.get("folder") or "").rstrip("\\/")), "folder": rec.get("folder"), "pid": rec.get("pid"),
                "since": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(rec["launched"]))})
            if rec.get("taken_from"):
                r["taken_from"] = rec["taken_from"][0]
        if rec and self._record_fits(rec, running):
            me = self.session_ids()
            r["state"] = "yours" if me and set(me) & set(rec["ids"]) else "other"
            if r["state"] == "other" and not me:
                r["note"] = "you have no session id (a person): the bridge never refuses you"
        else:
            r["state"] = "unowned" if running else ("stale" if rec else "free")
            if running:
                r["note"] = "a game runs that no session's lock fits (started by hand or by an older bridge)"
            if rec:
                r["note"] = ((r["note"] + "; ") if running else "") + (
                    "the lock is stale: its game is gone (closed by hand or crashed); the next start takes it over")
        return r

    def _check_owner(self, what):
        rec = self.other_owner()
        if rec:
            raise BridgeError("%s refused: the game lock is held by another session (project %s, %s, since %s, from %s). "
                              "Wait until it is done, or ask it or the user; `take-over` makes the game yours if they "
                              "agree" % (what, rec.get("project") or os.path.basename(str(rec.get("folder") or "").rstrip(
                                  "\\/")), rec["ids"][0], time.strftime("%H:%M:%S", time.localtime(rec["launched"])),
                                         rec.get("folder")))

    def take_over(self):
        """Make the running game this session's (only when the session that started it, or the user, agrees)."""
        rec = self.other_owner()
        if not rec:
            return "nothing to take over: no other session started the game that is running"
        rec["taken_from"] = rec["ids"]; rec["ids"] = self.session_ids()  # "launched" stays: it fits the process
        with open(self.owner_file, "w", encoding="utf-8") as f:
            json.dump(rec, f)
        return "the game is this session's now (was %s)" % rec["taken_from"][0]

    def kill(self):
        subprocess.run(["taskkill", "/F", "/IM", self.cfg.exe], capture_output=True, creationflags=NO_WINDOW)
        for _ in range(20):
            if not self.running():
                return
            time.sleep(0.5)

    def _ps(self, script, *args, timeout=60):
        if script != "game_shot.ps1":  # a picture is harmless; keys, clicks and mouse moves are not
            self._check_owner("input (%s)" % script)
        r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                            os.path.join(self.cfg.tools_dir, script), *map(str, args)],
                           capture_output=True, text=True, timeout=timeout, creationflags=NO_WINDOW)
        out = (r.stdout + r.stderr).strip()
        if r.returncode != 0:
            raise BridgeError("%s failed: %s" % (script, out))
        return out

    # ---- state ----------------------------------------------------------------------------------------------------
    def heartbeat(self, tries=5):
        # The bridge rewrites this file every second: for a moment it can be missing (between its remove and rename)
        # or half-written (written in place while we had it open), so a failed read is tried again a few times before
        # it counts as "no heartbeat" (popsupply 2026-11-11: "bridge not alive (heartbeat None)" in a healthy game).
        for i in range(tries):
            try:
                with open(self.ALIVE, encoding="utf-8") as f:
                    hb = json.load(f)
                hb["age_s"] = round(time.time() - os.path.getmtime(self.ALIVE), 1)
                return hb
            except (OSError, ValueError):
                if i + 1 < tries:
                    time.sleep(0.05)
        return None

    def _broken(self, hb):
        """broken_state(hb), only for a heartbeat written in this game run (an old file from an earlier game is not)."""
        msg = broken_state(hb)
        if not msg:
            return None
        start = self.run_start()
        if start and time.time() - (hb.get("age_s") or 0) < start - 5:
            return None
        return msg

    def alive(self, max_age=10):
        hb = self.heartbeat()
        return bool(hb and hb["age_s"] <= max_age and (hb.get("tick") or 0) > 0)

    def new_crashes(self):
        d = self.cfg.crash_dir
        if not os.path.isdir(d):
            return []
        # only dumps since this game run: our launch, else the running game's start; unknown -> none (a "last hour"
        # guess listed old dumps and made game_status run the slow crash analysis, seen 2026-11-08)
        since = self.run_start()
        if not since:
            return []
        return sorted(os.path.join(d, n) for n in os.listdir(d)
                      if n.lower().endswith(".mdmp") and os.path.getmtime(os.path.join(d, n)) > since)

    def crash_sig(self):
        if FROZEN:  # no python.exe next to the exe: run tools\crashsig.py in this process
            import contextlib, io, runpy
            buf, argv = io.StringIO(), sys.argv
            try:
                sys.argv = ["crashsig.py", self.cfg.crash_dir, "1"]
                with contextlib.redirect_stdout(buf):
                    runpy.run_path(os.path.join(self.cfg.tools_dir, "crashsig.py"), run_name="__main__")
            except Exception as e:
                buf.write("crashsig failed: %s" % e)
            finally:
                sys.argv = argv
            return buf.getvalue().strip()
        try:
            r = subprocess.run([sys.executable, os.path.join(self.cfg.tools_dir, "crashsig.py"), self.cfg.crash_dir, "1"],
                               capture_output=True, text=True, timeout=120, creationflags=NO_WINDOW)
            return (r.stdout + r.stderr).strip()
        except Exception as e:
            return "crashsig failed: %s" % e

    def status(self):
        c = self.new_crashes()
        running = self.running()
        r = {"running": running, "steam": self.steam_running(), "heartbeat": self.heartbeat(),
             "launched": time.strftime("%H:%M:%S", time.localtime(self.launched)) if self.launched else None,
             "launch": self.launch_line, "new_crash_dumps": c, "registry_mod_version_ok": self.mod_version_ok(),
             "auto_click_rules": len(self.auto_click_rules())}
        left = [n for n, p in (("mod list", self.us_backup), ("preferences", self.prefs_backup),
                               ("auto_save.save", self.autosave_backup))
                if os.path.exists(p)]
        if running and self._broken(r["heartbeat"]):
            r["script_state_broken"] = self._broken(r["heartbeat"])
        lk = self.game_lock()
        r["lock"] = lk
        if lk["state"] == "other":
            r["started_by"] = "another session (%s, from %s): its game, commands from here are refused" % (
                lk["holder"], lk.get("folder"))
        if self.reshade_left():
            left.append("ReShade off (%s)" % ", ".join(n + self.RESHADE_OFF for n in self.reshade_left()))
        if left and not running:
            # the game is gone but quit never ran (closed by hand, crashed, or the driving process was stopped)
            r["not_put_back"] = "%s still from start: run quit to put yours back" % " and ".join(left)
        kept = self.kept_autosave_backups()
        if kept:
            r["kept_autosave_backups"] = "%d files, %d MB in save_games (auto_save.save.rome2bridge_backup_*): earlier " \
                "runs' backups set aside, never deleted by the bridge" % (len(kept), sum(s for _, s in kept) // 10**6)
        return r

    def kept_autosave_backups(self):
        """[(path, bytes)] of the dated autosave backups set aside by earlier starts (the .json records not counted)."""
        d = self.cfg.save_dir
        try:
            names = os.listdir(d)
        except OSError:
            return []
        pre = os.path.basename(self.autosave_backup) + "_"
        return [(os.path.join(d, n), os.path.getsize(os.path.join(d, n))) for n in sorted(names)
                if n.startswith(pre) and not n.endswith(".json")]

    # ---- user.script.txt (UTF-16 LE as the game/launcher writes it) ---------------------------------------------------
    def _read_us(self):
        if not os.path.exists(self.cfg.user_script):
            return "", "utf-16"  # a game never started on this PC has none yet (Attila, ToB: 2026-11-12)
        b = open(self.cfg.user_script, "rb").read()
        if b[:2] == b"\xff\xfe":
            return b.decode("utf-16"), "utf-16"
        return b.decode("utf-8-sig", errors="replace"), "utf-8"

    def _write_us(self, text, enc):
        os.makedirs(os.path.dirname(self.cfg.user_script), exist_ok=True)
        with open(self.cfg.user_script, "wb") as f:
            f.write(text.encode("utf-16") if enc == "utf-16" else text.encode("utf-8"))

    def strip_startup_lines(self):
        """Remove game_startup_mode lines from user.script.txt; everything else stays as it was."""
        if not os.path.exists(self.cfg.user_script):
            return "no user.script.txt"
        text, enc = self._read_us()
        lines = text.splitlines(keepends=True)
        keep = [l for l in lines if not l.strip().startswith("game_startup_mode")]
        if len(keep) == len(lines):
            return "no startup line"
        self._write_us("".join(keep).rstrip() + "\r\n", enc)
        return "removed %d startup line(s)" % (len(lines) - len(keep))

    def mods(self):
        text, _ = self._read_us()
        return [l.strip()[5:].strip().rstrip(";").strip().strip('"') for l in text.splitlines() if l.strip().startswith("mod ")]

    def working_dirs(self):
        text, _ = self._read_us()
        return [m.group(1) for m in re.finditer(r'(?m)^\s*add_working_directory\s+"([^"]+)"', text)]

    def mod_problems(self):
        """Mod lines the game would skip (IA 2026-11-22): a name without ".pack" (the game ignored
        `mod "@@@@@PAW_First_Triumvirate";` silently), or a pack in neither data nor an add_working_directory folder."""
        out = []
        dirs = [self.cfg.game("data")] + self.working_dirs()
        for m in self.mods():
            if not m.lower().endswith(".pack"):
                out.append('mod "%s" has no ".pack": the game skips it' % m)
            elif not any(os.path.exists(os.path.join(d, m)) for d in dirs):
                out.append("%s is in neither data nor an add_working_directory folder" % m)
        return out

    @property
    def us_backup(self):
        return self.cfg.user_script + ".rome2bridge_backup"

    @property
    def us_written(self):
        return self.cfg.user_script + ".rome2bridge_written"

    def use_mod_list(self, entries):
        """Write a mod list of our own into user.script.txt for one run (IA 2026-11-22: the player's list held only
        Consul, so a test ran without DeI). `entries`: user.script lines (mod "x.pack";, add_working_directory "...";,
        DISABLE_BINK true; ...) or bare pack names (x.pack -> mod "x.pack";). The player's file is backed up once (a
        backup left by a run without quit is still theirs) and quit puts it back. Returns the mod names written."""
        lines = []
        for e in entries:
            e = e.strip()
            if not e or e.startswith("#"):
                continue
            if re.match(r"^[^\s\";]+$", e):  # a bare name
                e = 'mod "%s";' % e
            lines.append(e)
        if not any(l.startswith("mod ") for l in lines):
            raise BridgeError("the mod list has no mod lines")
        if not os.path.exists(self.us_backup):
            if os.path.exists(self.cfg.user_script):
                shutil.copy2(self.cfg.user_script, self.us_backup)
            else:
                open(self.us_backup, "wb").close()  # empty backup = there was no file
        text = "\r\n".join(lines) + "\r\n"
        self._write_us(text, "utf-16")
        open(self.us_written, "w", encoding="utf-8", newline="").write(text)
        return self.mods()

    def restore_user_script(self):
        """Put the player's user.script.txt back after a run with use_mod_list, unless it was changed since (then
        keep it and keep the backup under a dated name)."""
        if not os.path.exists(self.us_backup):
            return ""
        text, _ = self._read_us()
        now = "".join(l for l in text.splitlines(keepends=True) if not l.strip().startswith("game_startup_mode"))
        try:
            written = open(self.us_written, encoding="utf-8", newline="").read()
        except OSError:
            written = None
        norm = lambda s: [l.strip() for l in s.splitlines() if l.strip()]
        if written is not None and norm(now) != norm(written):
            kept = self.us_backup + time.strftime("_%Y%m%d_%H%M%S")
            os.replace(self.us_backup, kept)
            msg = "mod list changed since start: kept as it is; yours is in %s" % kept
        elif os.path.getsize(self.us_backup) == 0:
            if os.path.exists(self.cfg.user_script):
                os.remove(self.cfg.user_script)
            os.remove(self.us_backup)
            msg = "mod list removed again (there was none before start)"
        else:
            os.replace(self.us_backup, self.cfg.user_script)
            msg = "your mod list put back"
        if os.path.exists(self.us_written):
            os.remove(self.us_written)
        return msg

    def set_pack_enabled(self, pack, enabled=True):
        """Add (as the first mod line) or remove `mod "<pack>";` in user.script.txt. Backs the file up first.
        A pack already in the list keeps its place (load order), except the bridge pack: it always goes first, since its
        lua_scripts/all_scripted.lua must win over Consul's (the earlier mod line wins, NOTES 2026-11-08)."""
        text, enc = self._read_us()
        lines = text.splitlines()
        line = 'mod "%s";' % pack
        if enabled and pack != BRIDGE_PACK and any(l.strip() == line for l in lines):
            return self.mods()  # already there: leave the file alone (IA 2026-11-12: it was moved to the top)
        if os.path.exists(self.cfg.user_script):  # a game never started has none: _write_us creates it (UTF-16)
            shutil.copyfile(self.cfg.user_script, self.cfg.user_script + ".bak_rome2bridge")
        lines = [l for l in lines if l.strip() != line]
        if enabled:
            i = next((n for n, l in enumerate(lines) if l.strip().startswith("mod ")), None)
            if i is None:
                i = next((n + 1 for n, l in enumerate(lines) if l.strip().startswith("add_working_directory")), 0)
            lines.insert(i, line)
        self._write_us("\r\n".join(lines).rstrip() + "\r\n", enc)
        return self.mods()

    def replace_pack(self, old, new):
        """Put `mod "<new>";` where `mod "<old>";` is in user.script.txt (same load order), removing old. Backs the
        file up first. Fails if old is not in the list."""
        text, enc = self._read_us()
        lines = text.splitlines()
        i = next((n for n, l in enumerate(lines) if l.strip() == 'mod "%s";' % old), None)
        if i is None:
            raise BridgeError("%s is not in the mod list: %s" % (old, ", ".join(self.mods()) or "(empty)"))
        shutil.copyfile(self.cfg.user_script, self.cfg.user_script + ".bak_rome2bridge")
        lines[i] = 'mod "%s";' % new
        lines = [l for n, l in enumerate(lines) if n == i or l.strip() != 'mod "%s";' % new]
        self._write_us("\r\n".join(lines).rstrip() + "\r\n", enc)
        return self.mods()

    def bridge_pack_problems(self):
        """Why the bridge would not run in the next start, or [] : the pack is not in the mod list, not in data, or
        not the current build in pack\\build (IA 2026-11-12: start waited 400 s with no word why)."""
        out = []
        mods = self.mods()
        if BRIDGE_PACK not in mods:
            out.append('%s is not in the mod list (user.script.txt): add it with `enable`' % BRIDGE_PACK)
        else:
            before = [m for m in mods[:mods.index(BRIDGE_PACK)] if "consul" in m.lower()]
            if before:
                out.append("%s comes after %s in the mod list, so Consul's all_scripted.lua wins: `enable` puts "
                           "it first" % (BRIDGE_PACK, before[0]))
        dst = self.cfg.game("data", BRIDGE_PACK)
        rp = self.cfg.profile.get("rpfm", "rome_2")
        src = os.path.join(ROOT, "pack", "build", *(() if rp == "rome_2" else (rp,)), BRIDGE_PACK)
        if not os.path.exists(dst):
            out.append("%s is not in the game's data folder: copy it there with `install %s`" % (BRIDGE_PACK, src))
        elif os.path.exists(src) and open(src, "rb").read() != open(dst, "rb").read():
            out.append("the %s in data is not the current build (%s): `install` it again" % (BRIDGE_PACK, src))
        return out

    # ---- pack ------------------------------------------------------------------------------------------------------
    def install_pack(self, src):
        dst = self.cfg.game("data", os.path.basename(src))
        shutil.copyfile(src, dst)
        return dst

    def uninstall_pack(self, name):
        p = self.cfg.game("data", name)
        if os.path.exists(p):
            os.remove(p)
            return "removed " + p
        return "not installed"

    # ---- start / stop -----------------------------------------------------------------------------------------------
    MOD_VERSION = 0x00020004  # registry last_game_version; without it the "out-of-date mods" dialog stops the launch

    def mod_version_ok(self):
        if not self.cfg.profile.get("reg"):
            return True  # Rome II only (Attila's / ToB's out-of-date mods dialog not seen yet)
        try:
            import winreg
            k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"SOFTWARE\The Creative Assembly" + "\\" + self.cfg.profile["reg"])
            v, _ = winreg.QueryValueEx(k, "last_game_version")
            winreg.CloseKey(k)
            return v == self.MOD_VERSION
        except OSError:
            return False

    def ensure_mod_version(self):
        """Set HKCU\\SOFTWARE\\The Creative Assembly\\Rome2 last_game_version before every launch (the game removes it
        again, and without it the out-of-date mods dialog stops the start). Checked by reading it back."""
        if not self.cfg.profile.get("reg"):
            return "no registry step for this game"
        if self.mod_version_ok():
            return "registry ok"
        try:
            import winreg
            k = winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"SOFTWARE\The Creative Assembly" + "\\" + self.cfg.profile["reg"])
            winreg.SetValueEx(k, "last_game_version", 0, winreg.REG_DWORD, self.MOD_VERSION)
            winreg.CloseKey(k)
        except OSError as e:
            raise BridgeError("could not set registry last_game_version: %s" % e)
        if not self.mod_version_ok():
            raise BridgeError("registry last_game_version did not stick")
        return "registry set"

    def start(self, campaign=None, save=None, check_steam=True, menu=False, windowed=True, backup_save=True,
              difficulty=None, mod_list=None, keep_reshade=False, force=False):
        """Kill the game and start it straight into a new campaign (the campaign's first faction) or a save, or
        (menu=True) into the main menu.

        Writes `game_startup_mode ...;` into user.script.txt, launches the game's exe, and removes the line again after
        cfg.startup_restore_s seconds (the game reads the file at startup only). Does not touch the mod list, unless
        mod_list (see use_mod_list) is given: then that list is used for this run and quit() puts the player's back.
        windowed: launch windowed 1920x1080 (preferences.script.txt backed up first; quit() puts it back).
        difficulty: campaign difficulty for a new campaign (1 easy, 0 normal, -1 hard, -2 very hard, -3 legendary),
        written as campaign_difficulty into preferences.script.txt (backed up; quit() puts it back). A direct start
        uses it (tested 2026-11-17: 1 and -1 read back by model():difficulty_level()); a save keeps its own.
        ReShade (a dll such as dxgi.dll next to the exe) is renamed off for the run unless keep_reshade; quit() puts
        it back.
        Game lock: refused while another AI session's game runs (see lock()); for an AI session also while a game runs
        that no lock fits, unless force (start would kill it). A stale lock is taken over (lock_note says so).
        """
        if not campaign and not save and not menu:
            raise BridgeError("give a campaign key or a save name (or menu=True)")
        if difficulty is not None and int(difficulty) not in range(-3, 2):
            raise BridgeError("difficulty must be 1 (easy), 0 (normal), -1 (hard), -2 (very hard) or -3 (legendary)")
        if check_steam and not self.steam_running():
            raise BridgeError("Steam is not running: start Steam first (the game crashes while loading without it)")
        self._check_owner("start")
        lk = self.game_lock()
        self.lock_note = "game lock taken"
        if lk["state"] == "unowned" and self.session_ids() and not force:
            raise BridgeError("start refused: a Rome II runs that no session's lock fits (started by hand, by an older "
                              "bridge, or by a tool outside the bridge), and start would kill it. Ask the user or the hub "
                              "whose it is; pass force (CLI --force) only once they agree")
        if lk.get("holder") and lk["state"] in ("stale", "unowned"):
            self.lock_note = "game lock taken over from %s (%s, since %s): its game was gone" % (
                lk["holder"], lk.get("project"), lk.get("since"))
        elif lk["state"] == "unowned":
            self.lock_note = "game lock taken; the game that ran without a lock was closed (force)"
        self._set_owner()
        running = lk["game_running"]
        keep_leftover = self.leftover_is_original(running, self.game_start_time() if running else None)
        self.kill()
        # the auto-click rules too: left from the last game they silently closed every popup in the next one (IA
        # 2026-11-13); set them again after start (the test runner does)
        for p in (self.CMD, self.OUT, self.ALIVE, self.CLICK, self.cfg.game("rome2_bridge_running.txt")):
            if os.path.exists(p):
                os.remove(p)
        self.strip_startup_lines()
        self.mod_list_used = self.use_mod_list(mod_list) if mod_list is not None else None
        self.mod_list_problems = self.mod_problems()
        if menu:
            line = "(main menu)"
        else:
            text, enc = self._read_us()
            line = ('game_startup_mode campaign_load "%s";' % save) if save else ("game_startup_mode campaign %s;" % campaign)
            self._write_us(text.rstrip() + "\r\n" + line + "\r\n", enc)
        self.ensure_mod_version()
        self.pack_problems = self.bridge_pack_problems()  # reported, not fixed: the mod list is the player's
        self.display = self.windowed_for_start() if windowed else "display settings as they are"
        self.difficulty_note = self.set_difficulty(difficulty) if difficulty is not None else ""
        self.requested_difficulty = None if difficulty is None or save else int(difficulty)
        self.launched_at_start = time.time()  # this run's id: the autosave backup's record and self.launched share it
        if backup_save:
            self.save_note = self.backup_autosave(keep_leftover)
        else:
            old = self._set_leftover_backup_aside()  # else this run's quit would put an earlier run's backup back
            self.save_note = "autosave not backed up (caller does it)" + (
                "; an earlier run's backup kept as %s%s" % (os.path.basename(old), (
                    " -- it is the player's own autosave (never put back), auto_save.save now is a test autosave: "
                    "put %s back as auto_save.save when done" % os.path.basename(old)) if keep_leftover else "")
                if old else "")
        self.reshade_note = "ReShade kept as it is" if keep_reshade else self.reshade_off()
        self.launched = self.launched_at_start; self.launch_line = line
        self.run_start()  # remembered for later processes (status/end-turn after a crash)
        self._set_owner()
        self._launch_detached()

        def restore():
            time.sleep(self.cfg.startup_restore_s)
            self.strip_startup_lines()
        self._restore_thread = threading.Thread(target=restore, daemon=True)
        self._restore_thread.start()
        return line

    def _launch_detached(self):
        """Launch the game so that stopping the process that called start does not kill it (IA 2026-11-17: stopping
        a background Python job killed Rome2.exe and skipped quit's put-back). Through `cmd /c start`, so the game's
        parent is gone at once (a process-tree kill doesn't reach it), and out of the caller's job object where the
        job allows that. `quit` (also with no game running) puts the files back."""
        exe = self.cfg.game(self.cfg.exe)
        cmd = ["cmd", "/c", "start", "", exe]
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | NO_WINDOW
        try:
            subprocess.Popen(cmd, cwd=self.cfg.game_dir, creationflags=flags | 0x01000000)  # CREATE_BREAKAWAY_FROM_JOB
        except OSError:  # the job doesn't allow breakaway
            subprocess.Popen(cmd, cwd=self.cfg.game_dir, creationflags=flags)

    # ---- windowed 1920x1080 for start, the player's own display settings back on quit -------------------------------
    @property
    def prefs(self):
        return self.cfg.app("scripts", "preferences.script.txt")

    @property
    def prefs_backup(self):
        return self.prefs + ".rome2bridge_backup"

    def set_windowed(self):
        """Write windowed 1920x1080 into preferences.script.txt (fullscreen ignores posted clicks and can minimize).
        Returns True if the file changed. Every other line stays as it was."""
        if not os.path.exists(self.prefs):
            return False
        t0 = open(self.prefs, encoding="utf-8", errors="replace").read()
        t = t0
        for k, v in (("gfx_fullscreen", "false"), ("x_res", "1920"), ("y_res", "1080")):
            t, n = re.subn(r"(?m)^%s [^;\r\n]*;" % k, "%s %s;" % (k, v), t)
            if n == 0:
                t = t.rstrip("\r\n") + "\n%s %s;\n" % (k, v)
        if t == t0:
            return False
        open(self.prefs, "w", encoding="utf-8", newline="").write(t)
        return True

    def windowed_for_start(self):
        # back up the player's file once: a backup left by a start without quit is still the player's own file
        if not os.path.exists(self.prefs):
            # a game never closed normally on this PC has none (Attila 2026-11-12: the first launch was fullscreen):
            # write just these three lines; an EMPTY backup means "there was no file", so quit deletes it again
            if not os.path.isdir(os.path.dirname(self.prefs)):
                return "no scripts folder"
            if not os.path.exists(self.prefs_backup):
                open(self.prefs_backup, "wb").close()
            open(self.prefs, "w", encoding="utf-8", newline="").write(
                "gfx_fullscreen false;\nx_res 1920;\ny_res 1080;\n")
            return "windowed 1920x1080 (new preferences.script.txt, removed on quit)"
        if self.is_windowed():
            return "already windowed 1920x1080"
        if not os.path.exists(self.prefs_backup):
            shutil.copy2(self.prefs, self.prefs_backup)
        self.set_windowed()
        return "windowed 1920x1080 (your settings back on quit)"

    def set_difficulty(self, d):
        """Write campaign_difficulty `d` into preferences.script.txt (backed up first, like the window settings)."""
        d = int(d)
        if not os.path.exists(self.prefs):
            return "no preferences.script.txt: difficulty not set"
        if not os.path.exists(self.prefs_backup):
            shutil.copy2(self.prefs, self.prefs_backup)
        t = open(self.prefs, encoding="utf-8", errors="replace").read()
        t, n = re.subn(r"(?m)^campaign_difficulty [^;\r\n]*;", "campaign_difficulty %d;" % d, t)
        if n == 0:
            t = t.rstrip("\r\n") + "\ncampaign_difficulty %d;\n" % d
        open(self.prefs, "w", encoding="utf-8", newline="").write(t)
        return "campaign difficulty %d (yours back on quit)" % d

    def restore_prefs(self):
        """Put the player's preferences.script.txt back (from start's backup), after the game has exited: the game
        rewrites the file when it closes."""
        if not os.path.exists(self.prefs_backup):
            return "preferences not changed"
        if os.path.exists(self.prefs) and not self.is_windowed():
            # not what start wrote: the player changed the display settings since, keep theirs, but put their
            # campaign_difficulty back (start may have set it)
            m = re.search(r"(?m)^campaign_difficulty [^;\r\n]*;",
                          open(self.prefs_backup, encoding="utf-8", errors="replace").read())
            t = open(self.prefs, encoding="utf-8", errors="replace").read()
            if m:
                t2 = re.sub(r"(?m)^campaign_difficulty [^;\r\n]*;", lambda _: m.group(0), t)
                if t2 != t:
                    open(self.prefs, "w", encoding="utf-8", newline="").write(t2)
            os.remove(self.prefs_backup)
            return "preferences changed by the player since start: kept"
        if os.path.getsize(self.prefs_backup) == 0:
            # there was no file before start
            if os.path.exists(self.prefs):
                os.remove(self.prefs)
            os.remove(self.prefs_backup)
            return "preferences removed again (there was none before start)"
        os.replace(self.prefs_backup, self.prefs)
        return "preferences put back"

    # ---- the player's autosave: the game rewrites save_games/auto_save.save at every end turn -----------------------
    @property
    def autosave(self):
        return os.path.join(self.cfg.save_dir, "auto_save.save")

    @property
    def autosave_backup(self):
        return self.autosave + ".rome2bridge_backup"

    @property
    def autosave_record(self):
        return self.autosave_backup + ".json"

    @staticmethod
    def _md5(path):
        h = hashlib.md5()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

    def _set_leftover_backup_aside(self):
        """A backup left by an earlier run (a start without quit, or a script that put the autosave back itself) is
        never put back and never thrown away: it is kept under a dated name, with its record. Returns that name."""
        if not os.path.exists(self.autosave_backup):
            return None
        base = "%s_%s" % (self.autosave_backup, time.strftime("%Y%m%d_%H%M%S",
                                                             time.localtime(os.path.getmtime(self.autosave_backup))))
        old, n = base, 1
        while os.path.exists(old) or os.path.exists(old + ".json"):  # the name is the autosave's own time: never
            n += 1                                                     # replace an earlier one with the same time
            old = "%s_%d" % (base, n)
        os.replace(self.autosave_backup, old)
        if os.path.exists(self.autosave_record):
            os.replace(self.autosave_record, old + ".json")
        return old

    def _read_autosave_record(self):
        """The backup's record if it is whole and its md5 still fits the backup file, else None."""
        try:
            with open(self.autosave_record, encoding="utf-8") as f:
                rec = json.load(f)
            rec["run"] = float(rec["run"])
            if self._md5(self.autosave_backup) != rec["md5"]:
                return None
            return rec
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def leftover_is_original(self, running, game_t):
        """Before start kills the game: True if the backup left by an earlier bridge run (never put back) is still the
        player's own autosave, so that auto_save.save now is only that run's test autosave (ia-startpos 2026-12-29:
        quit found the game still running, the next start backed up the test autosave as the player's and set the
        player's aside; the final quit put the test autosave back). Proven only when
          - the game now running is that run's game (its process start fits the record's launch time): every autosave
            since was written by it (start after start without quit is the common case), or
          - that run's quit gave up with the game still running (the record has quit_failed_at, written after the
            kill) and auto_save.save has not been written since: no later game can have written it.
        Otherwise (no record, a crash, a game closed by hand, a game started by hand since) nobody can tell whose the
        autosave is: the leftover is set aside under a dated name and auto_save.save is backed up as before."""
        if not os.path.exists(self.autosave_backup):
            return False
        rec = self._read_autosave_record()
        if not rec:
            return False
        if running:
            return game_t is not None and rec["run"] - 10 <= game_t <= rec["run"] + self.LAUNCH_GRACE_S
        q = rec.get("quit_failed_at")
        try:
            return q is not None and (not os.path.exists(self.autosave) or
                                      os.path.getmtime(self.autosave) <= float(q) + 2)
        except (OSError, ValueError, TypeError):
            return False

    def backup_autosave(self, keep_leftover=False):
        """Copy the player's auto_save.save aside before a start (dei-population-rules 2026-11-12: a CLI end-turn
        overwrote it), with a record of the run that made it (launch time, md5): quit puts back only a backup of its
        own run (hub 2026-12-28: a stale backup from an earlier run was put over the player's newer autosave).
        keep_leftover (leftover_is_original() was True): the earlier run's backup is the player's own file; it stays the
        backup and is given to this run, and auto_save.save (that run's test autosave) is not backed up."""
        if keep_leftover:
            rec = self._read_autosave_record()
            if rec:
                rec.pop("quit_failed_at", None)
                rec["carried_from"] = rec.get("carried_from") or rec["run"]
                rec["run"] = self.launched_at_start
                with open(self.autosave_record, "w", encoding="utf-8") as f:
                    json.dump(rec, f)
                return ("autosave backup of an earlier bridge run kept: it was never put back, so it is still yours "
                        "(auto_save.save now is that run's test autosave)")
        self._set_leftover_backup_aside()
        if not os.path.exists(self.autosave):
            return "no autosave"
        shutil.copy2(self.autosave, self.autosave_backup)
        with open(self.autosave_record, "w", encoding="utf-8") as f:
            json.dump({"run": self.launched_at_start, "md5": self._md5(self.autosave_backup), "made": time.time(),
                       "folder": os.getcwd()}, f)
        return "autosave backed up"

    def _backup_is_this_runs(self):
        """True if auto_save.save.rome2bridge_backup was made by the start of the game run now ending: its record's
        launch time fits this run (this process's own launch, or the run's start time as run_start() knows it, which
        may be the process start a few seconds later) and its md5 is unchanged."""
        try:
            with open(self.autosave_record, encoding="utf-8") as f:
                rec = json.load(f)
            run, md5 = float(rec["run"]), rec["md5"]
        except (OSError, ValueError, KeyError, TypeError):
            return False  # no record: made by an older bridge or by hand; nobody can tell whose it is
        t = self.launched or self.run_start()
        if t is None or not (run - 10 <= t <= run + self.LAUNCH_GRACE_S):
            return False
        try:
            return self._md5(self.autosave_backup) == md5
        except OSError:
            return False

    def restore_autosave(self):
        if not os.path.exists(self.autosave_backup):
            return "autosave not backed up"
        if not self._backup_is_this_runs():
            old = self._set_leftover_backup_aside()
            return ("autosave NOT put back: the backup there was not made by this run's start (left by an earlier run "
                    "or another tool); kept as %s, auto_save.save left as it is" % os.path.basename(old))
        try:
            older = os.path.getmtime(self.autosave) < os.path.getmtime(self.autosave_backup) - 2
        except OSError:
            older = False  # no auto_save.save now: put the backup back
        if older:
            # auto_save.save is OLDER than the backup: after the start, somebody put an older file back (a script
            # that restores the player's autosave itself; population-supply 2026-12-29: kill, start again, own restore,
            # then `quit` put the second start's test autosave over the player's). A run only ever makes it newer.
            old = self._set_leftover_backup_aside()
            return ("autosave NOT put back: auto_save.save is older than this run's backup, so it was put back "
                    "already (by a script?); kept the backup as %s, auto_save.save left as it is" % os.path.basename(old))
        os.replace(self.autosave_backup, self.autosave)
        if os.path.exists(self.autosave_record):
            os.remove(self.autosave_record)
        return "autosave put back"

    # ---- ReShade off for test runs, back on quit (user 2026-12-06 via IA: "ReShade off when you test and take pictures")
    # ReShade sits next to the exe under a DirectX/OpenGL dll name; renaming it lets Windows' own dll load.
    RESHADE_DLLS = ("dxgi.dll", "d3d9.dll", "d3d10.dll", "d3d11.dll", "opengl32.dll", "dinput8.dll")
    RESHADE_OFF = ".rome2bridge_off"

    def _is_reshade(self, path):
        try:
            with open(path, "rb") as f:
                return b"ReShade" in f.read()
        except OSError:
            return False

    def reshade_off(self):
        """Rename a ReShade dll in the game folder to <name>.rome2bridge_off (game not running). Returns a note."""
        done, notes = [], []
        for name in self.RESHADE_DLLS:
            p = self.cfg.game(name)
            off = p + self.RESHADE_OFF
            if os.path.exists(off):
                if os.path.exists(p):
                    # both: a dll came back while ours was off (reinstalled?): leave both, say so
                    notes.append("%s and %s both exist: left as they are" % (name, name + self.RESHADE_OFF))
                else:
                    notes.append("%s already off (from an earlier start)" % name)
                continue
            if os.path.exists(p) and self._is_reshade(p):
                os.replace(p, off)
                done.append(name)
        other = [f for f in os.listdir(self.cfg.game_dir) if "reshade_off" in f.lower() and
                 not f.endswith(self.RESHADE_OFF)]
        if other:
            notes.append("renamed by another tool, left alone: " + ", ".join(other))
        if done:
            notes.insert(0, "ReShade off (%s renamed; quit puts it back)" % ", ".join(done))
        return "; ".join(notes) or "no ReShade found"

    def reshade_left(self):
        return [n for n in self.RESHADE_DLLS if os.path.exists(self.cfg.game(n) + self.RESHADE_OFF)]

    def reshade_on(self):
        """Put back what reshade_off renamed (game not running). Returns a note, empty if nothing was off."""
        back, notes = [], []
        for name in self.reshade_left():
            p = self.cfg.game(name)
            if os.path.exists(p):
                notes.append("%s exists again, so %s was kept" % (name, name + self.RESHADE_OFF))
                continue
            os.replace(p + self.RESHADE_OFF, p)
            back.append(name)
        if back:
            notes.insert(0, "ReShade back on (%s)" % ", ".join(back))
        return "; ".join(notes)

    def is_windowed(self):
        t = open(self.prefs, encoding="utf-8", errors="replace").read()
        return all(re.search(r"(?m)^%s;" % kv, t) for kv in ("gfx_fullscreen false", "x_res 1920", "y_res 1080"))

    def wait_restore(self):
        if self._restore_thread:
            self._restore_thread.join()

    QUIT_WAIT_S = 60  # quit: how long to wait for the game to end after the kill, before giving up

    def _mark_quit_failed(self):
        """quit gave up with the game still running: note it in this run's autosave record, so the next start knows
        the backup is still the player's own as long as auto_save.save is not written after now (leftover_is_original)."""
        if not os.path.exists(self.autosave_backup) or not self._backup_is_this_runs():
            return ""
        rec = self._read_autosave_record()
        if not rec:
            return ""
        rec["quit_failed_at"] = time.time()
        with open(self.autosave_record, "w", encoding="utf-8") as f:
            json.dump(rec, f)
        return " (the next start keeps this run's autosave backup as yours)"

    def quit(self):
        self._check_owner("quit")
        self.kill()
        t0 = time.time()
        while self.running() and time.time() - t0 < self.QUIT_WAIT_S:  # a big DeI game can take longer than kill's
            subprocess.run(["taskkill", "/F", "/IM", self.cfg.exe], capture_output=True, creationflags=NO_WINDOW)
            time.sleep(2)                                              # 10 s to end (ia-startpos 2026-12-29)
        if self.running():
            note = self._mark_quit_failed()
            return self.strip_startup_lines() + ("; game still running %d s after the kill, preferences and autosave "
                                                 "not put back: run quit again once Rome2.exe is gone%s" % (
                                                     time.time() - t0 + 10, note))
        rules = "auto-click rules cleared" if self.auto_click_rules() else ""
        self.auto_click("")
        self._clear_owner()
        sv = self.restore_autosave()
        r = "; ".join(x for x in (self.strip_startup_lines(), self.restore_user_script(), self.restore_prefs(),
                                  sv, self.reshade_on(), rules) if x)
        if sv != "autosave not backed up":
            self._log_put_back("quit", r)
        return r

    def wait_bridge(self, timeout=300, min_ticks=1, screen=None, since=None, player_turn=False, turn_timeout=900):
        """Wait until the bridge ticks (heartbeat fresh and tick >= min_ticks) after the last start (or `since`), on
        `screen` ("menu" or "campaign") if given. player_turn: on a campaign, then also wait (up to turn_timeout) until
        it's the player's turn; the result's "player_turn" is True/False, and "turn" is wait_turn's result (a dialog that
        stops the AI turns shows there as stalled; set auto_click rules after start to have offers answered)."""
        t0 = time.time(); seen = False
        since = self.launched if since is None else since
        while time.time() - t0 < timeout:
            hb = self.heartbeat()
            if hb and hb["age_s"] < 5 and (hb.get("tick") or 0) >= min_ticks and \
                    os.path.getmtime(self.ALIVE) >= since and (screen is None or hb.get("screen", "campaign") == screen):
                r = {"alive": True, "heartbeat": hb}
                if hb.get("has_game"):
                    r["difficulty"] = hb.get("difficulty")
                    want = getattr(self, "requested_difficulty", None)
                    if want is not None and hb.get("difficulty") is not None and hb["difficulty"] != want:
                        # IA 2026-11-17: DeI's prologue_0N campaigns load at 0 from the menu whatever the setting
                        # (a direct start follows it)
                        r["difficulty_warning"] = "asked for %d, the campaign uses %d (it overrides the setting)" % (
                            want, hb["difficulty"])
                    # "campaign" also shows behind a "Press any key" story screen (DeI: a campaign, or a loading-screen
                    # row, IA 2026-11-17): say so, skip_intro closes it
                    try:
                        if any(self.lua('return ROME2_BRIDGE.find_shown("%s") ~= nil' % p, 10) for p in self.STORY_PANELS):
                            r["story_screen"] = "shown: the map is not up yet; skip_intro closes it"
                    except BridgeError:
                        pass
                    if player_turn:
                        r["turn"] = self.wait_turn(turn_timeout)
                        r["player_turn"] = bool(r["turn"].get("ended"))
                        r["alive"] = not r["turn"].get("game_exited")
                        r["heartbeat"] = r["turn"].pop("heartbeat", None) or hb
                return r
            # right after start the process may not be there yet (IA 2026-12-08: not running 2 s after the launch,
            # running a moment later): "not running" counts as an exit only once the process was seen, or after
            # LAUNCH_GRACE_S without it
            if self.launched:
                if self.running():
                    seen = True
                elif seen or time.time() - self.launched > self.LAUNCH_GRACE_S:
                    c = self.new_crashes()
                    r = {"alive": False, "running": False, "crashes": c}
                    if not seen:
                        r["why"] = "%s never appeared in the %d s after the launch" % (self.cfg.exe, self.LAUNCH_GRACE_S)
                    r["put_back"] = self.put_back_after_exit()
                    return r
            time.sleep(1)
        r = {"alive": False, "running": self.running(), "waited_s": timeout, "heartbeat": self.heartbeat()}
        why = self.pack_problems if self.launched else self.bridge_pack_problems()  # `wait` from another process
        if why:
            r["why"] = why
        return r

    def put_back_after_exit(self):
        """The game exited on its own (crash, closed by hand): put back what start changed, as quit does, so a script
        that never reaches quit leaves no 1920x1080 preferences behind (IA 2026-11-17). The test's autosave is kept as
        auto_save.save.rome2bridge_after_exit (overwritten each time) before the player's comes back."""
        if self.running():
            return "game still running: nothing put back"
        if self.other_owner():
            return "another session is starting the game: nothing put back"
        try:
            if os.path.exists(self.autosave_backup) and os.path.exists(self.autosave):
                shutil.copy2(self.autosave, self.autosave + ".rome2bridge_after_exit")
        except OSError:
            pass
        r = self.quit()
        self._log_put_back("put_back_after_exit", r)
        return r

    def _log_put_back(self, what, result):
        """One line per put-back into rome2_bridge_putback_log.txt in the game folder: who did it (process, parent,
        command line, session, caller). Hub 2026-12-29: an unknown process put the files back between a script's kill
        and its next start; a put-back with no line here came from older bridge code (an MCP server not restarted)."""
        try:
            import traceback
            stack = " < ".join("%s:%d %s" % (os.path.basename(f.filename), f.lineno, f.name)
                               for f in traceback.extract_stack()[-6:-2][::-1])
            line = "%s %s pid %d parent %d session %s cwd %s argv %s caller %s -> %s\n" % (
                time.strftime("%Y-%m-%d %H:%M:%S"), what, os.getpid(), os.getppid(), ",".join(self.session_ids()) or "-",
                os.getcwd(), " ".join(sys.argv)[:300], stack, str(result)[:300])
            with open(self.cfg.game("rome2_bridge_putback_log.txt"), "a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            pass  # a log line is only a help

    def _exit_cause(self, cid, since):
        """After the game exited during lua(cid): was the command running (rome2_bridge_running.txt names it while it
        runs), never read, or done? Plus any new crash dump."""
        running = self.cfg.game("rome2_bridge_running.txt")
        try:
            in_cmd = open(running, encoding="utf-8").read().strip() == cid
        except OSError:
            in_cmd = False
        if in_cmd:
            what = "it closed WHILE this command ran (the command may have crashed it, or the game was closed then)"
        elif os.path.exists(self.CMD):
            what = "the command was never read"
        else:
            what = "the command was read, but not running when the game closed"
        d = self.cfg.crash_dir
        dumps = sorted(os.path.join(d, n) for n in (os.listdir(d) if os.path.isdir(d) else [])
                       if n.lower().endswith(".mdmp") and os.path.getmtime(os.path.join(d, n)) > since - 5)
        return what + ("; crash dump: %s" % dumps[-1] if dumps else "; no crash dump")

    # ---- commands ---------------------------------------------------------------------------------------------------
    def lua(self, code, timeout=30):
        """Run Lua in the game's campaign state; returns the decoded `return` value. Raises BridgeError on failure."""
        for name, why in UNSAFE_LUA.items():
            if name in code:
                raise BridgeError("not sent: %s %s" % (name, why))
        bad = unsafe_find(code)
        if bad:
            raise BridgeError("not sent: %s -- string.find with an init or plain argument returns nothing in the game's "
                              "Lua and breaks its script state for good (every model value reads as a function, the "
                              "bridge stops ticking; tested 2026-12-28). Use the two-argument form with an escaped "
                              "pattern (s:find(\"rom%%_arverni\")), or compare substrings with s:sub()" % bad)
        if not self.running():
            raise BridgeError("game is not running")
        self._check_owner("command")
        hb = self.heartbeat()
        if self._broken(hb):
            raise BridgeError("not sent: " + self._broken(hb))
        if hb and hb.get("no_game") and not hb.get("has_game"):
            raise BridgeError("this campaign has no game interface (no campaigns/<key>/scripting.lua: that file loads "
                              "EpisodicScripting, which makes it), so the bridge can't run commands here")
        # battle: the bridge's timer runs in battle time, so it stands still while the battle is paused and after its
        # end. A mouse move over the UI fires ComponentMouseOn, which runs one tick (tested 2026-12-07): nudge then.
        nudge = bool(hb and hb.get("screen") == "battle" and hb["age_s"] > 3)
        if not nudge and (not hb or hb["age_s"] > 10):
            raise BridgeError("bridge not alive (heartbeat %s)" % (hb and ("%ss old" % hb["age_s"])))
        with self.lock:
            self.seq += 1
            cid = "%d_%d_%d" % (os.getpid(), int(time.time() * 1000) % 10000000, self.seq)
            tmp = self.CMD + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                f.write("--id %s\n%s\n" % (cid, code))
            os.replace(tmp, self.CMD)
            t0 = time.time()
            n_nudge = 0
            while time.time() - t0 < timeout:
                time.sleep(0.25)
                if time.time() - t0 > 1 + 2 * n_nudge and os.path.exists(self.CMD):
                    # (checked while waiting too: the heartbeat can be fresh when sent, the battle paused right after)
                    hb2 = self.heartbeat() or {}
                    nudge = nudge or (hb2.get("screen") == "battle" and (hb2.get("age_s") or 0) > 3)
                if nudge and os.path.exists(self.CMD) and time.time() - t0 > 1 + 2 * n_nudge:
                    # moves the real cursor: the screen centre (results panel), the unit cards, the speed buttons
                    x, y = ((960, 540), (960, 1040), (1803, 1056))[n_nudge % 3]
                    n_nudge += 1
                    try:
                        self._ps("post_move.ps1", "-X", x, "-Y", y, "-Process", self.cfg.process,
                                 "-Title", self.cfg.window_title or "*")
                    except Exception:
                        pass  # a nudge is only a help; the wait goes on
                try:
                    with open(self.OUT, encoding="utf-8", errors="replace") as f:
                        res = json.load(f)
                except (OSError, ValueError):
                    continue
                if str(res.get("id")) == cid:
                    if not res.get("ok"):
                        raise BridgeError("Lua error: %s" % res.get("error"))
                    return res.get("result")
                if not self.running():
                    cause = self._exit_cause(cid, t0)
                    raise BridgeError("game exited while waiting: %s; put back: %s" % (cause, self.put_back_after_exit()))
            # say what the bridge was doing, so a bug report shows whether the game's timer stopped or the command hung
            hb = self.heartbeat() or {}
            if self._broken(hb):
                raise BridgeError("no answer in %ss: %s" % (timeout, self._broken(hb)))
            if nudge:
                raise BridgeError("no answer in %ss: the battle is paused or over, and the bridge runs in battle time "
                                  "(mouse moves over the UI didn't reach it; with the UI hidden there is nothing to "
                                  "move over). Unpause in the game; the command stays queued" % timeout)
            raise BridgeError("no answer in %ss (loading or AI turn? the command stays queued; heartbeat %ss old, "
                              "tick %s, command %s)" % (timeout, hb.get("age_s"), hb.get("tick"),
                                                        "not read yet" if os.path.exists(self.CMD) else "read"))

    def ui_tree(self, root=None, ctx=None, maxd=16, interactive=False, all=False, max=1500):
        opts = "{root=%s, ctx=%s, maxd=%d, interactive=%s, all=%s, max=%d}" % (
            lua_str(root), lua_str(ctx), int(maxd), str(bool(interactive)).lower(), str(bool(all)).lower(), int(max))
        return self.lua("return ROME2_BRIDGE.tree(%s)" % opts, 60)

    def ui_info(self, id, ctx=None):
        return self.lua("local c = ROME2_BRIDGE.find(%s, %s); if not c then return 'not found' end; return ROME2_BRIDGE.info(c)"
                        % (lua_str(id), lua_str(ctx)))

    def click(self, id, ctx=None, force=False, press=False):
        """SimulateClick a component by id. press=True sets its state "down" first, as a real mouse press does: some
        buttons (button_recruitment) do nothing on SimulateClick alone."""
        return self.lua("return ROME2_BRIDGE.click(%s, %s, %s, %s)" % (lua_str(id), lua_str(ctx), str(bool(force)).lower(),
                                                                     str(bool(press)).lower()))

    def recruitment(self, cqi=None, timeout=10, close_list=False):
        """Open the recruitment panel (for the army with this character cqi, else the selected one) and return
        {"opened": bool, "units": [unit keys on the cards], "locked": [those of them greyed out now]}; the cards are
        <unit key>_recruitable. The panel lists units the army can't recruit too at times (DeI 2026-12-13: 10 cards,
        then 24 with 14 greyed out, after closing and opening it): only units not in "locked" can be recruited.
        close_list: then close the units list at the top right, which picking the army by cqi opens (for pictures)."""
        if cqi is not None:
            if not self.lua("return ROME2_BRIDGE.find_shown('character_row_%d', 'units_dropdown') ~= nil" % int(cqi)):
                self.click("tab_units")
                # the rows can take longer than a second (IA 2026-12-13: "not found" right after a battle)
                self._wait_shown("character_row_%d" % int(cqi), "units_dropdown")
            r = self.click("character_row_%d" % int(cqi), "units_dropdown")
            if r != "clicked":
                raise BridgeError("army %s: %s (character_row_%d in the units list)" % (cqi, r, int(cqi)))
            time.sleep(1.5)
        read = ("local B = ROME2_BRIDGE; local p = B.find_shown('recruitment_options'); if not p then return nil end; "
                "local r = {}; local function w(c, d) if d > 8 then return end; local id = ''; "
                "pcall(function() id = tostring(c:Id()) end); local k = id:match('^(.+)_recruitable$'); "
                "if k then r[#r + 1] = k .. (tostring(c:CurrentState()):find('inactive') and '|locked' or ''); return end; "
                "local n = 0; pcall(function() n = c:ChildCount() end); "
                "for i = 0, n - 1 do pcall(function() w(B.U(c:Find(i)), d + 1) end) end end; w(p, 0); return r")
        units = self.lua(read)
        if units is None:
            r = self.click("button_recruitment", press=True)
            if r != "clicked":
                raise BridgeError("button_recruitment: %s (no army selected, or it can't recruit here?)" % r)
            t0 = time.time()
            while units is None and time.time() - t0 < timeout:
                time.sleep(0.5)
                units = self.lua(read)
        opened = units is not None
        if close_list and self._shown("button_close", "units_dropdown"):
            self.click("button_close", "units_dropdown")
        units = units or []
        return {"opened": opened, "units": [u.split("|")[0] for u in units],
                "locked": [u.split("|")[0] for u in units if u.endswith("|locked")]}

    def _shown(self, id, ctx=None):
        return bool(self.lua("return ROME2_BRIDGE.find_shown(%s, %s) ~= nil" % (lua_str(id), lua_str(ctx))))

    def _wait_shown(self, id, ctx=None, timeout=6):
        t0 = time.time()
        while not self._shown(id, ctx):
            if time.time() - t0 > timeout:
                return False
            time.sleep(0.5)
        return True

    def _state(self, id, ctx=None):
        return self.lua("local c = ROME2_BRIDGE.find_shown(%s, %s); if not c then return nil end; "
                        "return tostring(c:CurrentState())" % (lua_str(id), lua_str(ctx)))

    TECH_TABS = ("military_button", "infantry_button", "cavalry_button", "siege_button", "civil_button")

    def research(self, tech, close=True):
        """Queue a technology through the technology panel (IA 2026-11-22: the nodes, whose ids are the tech keys,
        show only after a category tab is picked; DeI's Roman reforms are under infantry_button). Tries each tab.
        Returns {"tab", "state_before", "state_after", "queued"}; state is active, not_available (a prerequisite is
        missing) or researching. Closes the panel unless close=False (a second click on button_technology: a posted
        Esc did not close it in vanilla, 2026-11-22). Vanilla has only military_button and civil_button. One tech at a
        time: a later pick replaces the one being researched (vanilla and DeI, 2026-11-22)."""
        if not self._shown("technology_panel"):
            # vanilla 2026-11-22: the first click right after the campaign loaded did not open it, the second did
            for _ in range(2):
                r = self.click("button_technology", force=True)
                if r != "clicked":
                    raise BridgeError("button_technology: %s" % r)
                if self._wait_shown("technology_panel", timeout=5):
                    break
            else:
                raise BridgeError("the technology panel did not open (2 clicks)")
            time.sleep(1)
        found = None
        for tab in self.TECH_TABS:
            if not self._shown(tab):
                continue
            # press: a plain click shows the tab's nodes but leaves the tab states alone, so a later click on the tab
            # still marked "selected" does nothing (DeI 2026-11-22: the panel reopened on infantry, military clicked,
            # then infantry showed nothing); pressed, the states follow
            self.click(tab, force=True, press=True)
            if self._wait_shown(tech, timeout=3):
                found = tab
                break
        if not found:
            res = {"queued": False, "error": "%s not found under any tab (%s)" % (tech, ", ".join(self.TECH_TABS))}
        else:
            before = self._state(tech)
            res = {"tab": found, "state_before": before}
            if before == "researching":
                res["queued"] = True
                res["note"] = "already being researched"
            elif before == "researched":
                res["queued"] = False
                res["note"] = "already researched"
            elif before and "not_available" in before:
                res["queued"] = False
                res["note"] = "a prerequisite is missing"
            else:
                self.click(tech, force=True)
                time.sleep(1.5)
                res["state_after"] = self._state(tech)
                res["queued"] = res["state_after"] == "researching"
        if close and self._shown("technology_panel"):
            self.click("button_technology", force=True)
            time.sleep(1)
            res["closed"] = not self._shown("technology_panel")
        return res

    def _forces(self):
        """{general cqi: [unit keys]} of the human faction's military forces."""
        r = self.lua("local B = ROME2_BRIDGE; local f = B.game():model():world():faction_by_key(B.human_key); "
                     "local out = {}; for _, m in ipairs(B.items(f:military_force_list())) do "
                     "local ok, cqi = pcall(function() return m:general_character():cqi() end); "
                     "if ok then local u = {}; for _, x in ipairs(B.items(m:unit_list())) do u[#u + 1] = x:unit_key() end; "
                     "out[tostring(cqi)] = u end end; return out")
        return r if isinstance(r, dict) else {}

    def raise_army(self, province, candidate=0, bodyguard=1, timeout=10):
        """Raise a new army in a province you own (IA 2026-11-22): lists panel Provinces tab, row_entry_<province>
        clicked twice (selects its main settlement), button_create_army, general_candidate_<n> in
        general_selection_panel, button_raise_army (all three need a press); in DeI then bodyguard_candidate_<bodyguard>
        (1-based) and button_confirm. Returns {"raised", "general_cqi", "units", "candidates", "bodyguards"}: the
        new force found by comparing the forces before and after; units[0] is the bodyguard."""
        row = "row_entry_%s" % province
        if not self._shown(row):
            self.click("tab_regions")
            if not self._wait_shown(row, timeout=4):
                raise BridgeError("%s not shown in the Provinces list (a province key you own? a dialog open?)" % row)
        before = self._forces()
        for _ in range(2):
            r = self.click(row)
            if r != "clicked":
                raise BridgeError("%s: %s" % (row, r))
            time.sleep(1)
        if not self._wait_shown("button_create_army", timeout=4):
            raise BridgeError("button_create_army not shown after selecting %s (not your province?)" % province)
        r = self.click("button_create_army", press=True)
        if r != "clicked":
            raise BridgeError("button_create_army: %s (army limit or money?)" % r)
        if not self._wait_shown("general_candidate_0", "general_selection_panel", timeout):
            raise BridgeError("no general candidates shown after %d s" % timeout)
        n = self.lua("local B = ROME2_BRIDGE; local n = 0; while B.find_shown('general_candidate_' .. n, "
                     "'general_selection_panel') do n = n + 1 end; return n")
        if not (0 <= int(candidate) < (n or 0)):
            raise BridgeError("candidate %s: there are %s (0..%s)" % (candidate, n, (n or 1) - 1))
        r = self.click("general_candidate_%d" % int(candidate), "general_selection_panel", press=True)
        if r != "clicked":
            raise BridgeError("general_candidate_%d: %s" % (int(candidate), r))
        time.sleep(1)
        r = self.click("button_raise_army", press=True)
        if r != "clicked":
            # vanilla 2026-11-22: inactive at the army limit (the panel showed 4/4 in red); the Raise Forces panel stays
            # open (no close button; a posted Esc did not close it)
            raise BridgeError("button_raise_army: %s (army limit reached, or not enough money?); the Raise Forces "
                              "panel is left open" % r)
        res = {"candidates": n}
        t0 = time.time()
        new = {}
        bg_done = False
        while not new and time.time() - t0 < timeout:
            time.sleep(0.5)
            new = {k: v for k, v in self._forces().items() if k not in before}
            if new or bg_done or not self._shown("bodyguard_candidate_1"):
                continue
            # DeI (IA 2026-11-22): "Select bodyguard unit" follows: bodyguard_candidate_1..N (1-based, no unit key
            # in ids or text) and button_confirm ("Recruit"); no army until one is picked and confirmed
            nb = self.lua("local B = ROME2_BRIDGE; local n = 0; while B.find_shown('bodyguard_candidate_' .. (n + 1)) "
                          "do n = n + 1 end; return n") or 0
            res["bodyguards"] = nb
            if not (1 <= int(bodyguard) <= nb):
                raise BridgeError("bodyguard %s: there are %s (1..%s); the panel is left open" % (bodyguard, nb, nb))
            r = self.click("bodyguard_candidate_%d" % int(bodyguard), press=True)
            if r != "clicked":
                raise BridgeError("bodyguard_candidate_%d: %s" % (int(bodyguard), r))
            time.sleep(1)
            r = self.click("button_confirm", press=True)
            if r != "clicked":
                raise BridgeError("button_confirm (Recruit): %s" % r)
            bg_done = True
            t0 = time.time()  # the army appears a few seconds after Recruit
        if not new:
            res.update(raised=False, error="no new force after %d s" % timeout)
            return res
        cqi, units = next(iter(new.items()))
        res.update(raised=True, general_cqi=int(cqi), units=units)
        return res

    def factions(self, name=None):
        return self.lua("return ROME2_BRIDGE.factions(%s)" % lua_str(name), 60)

    def panels(self):
        return self.lua("return ROME2_BRIDGE.panels()", 20)

    def auto_click(self, rules):
        """Set auto-click rules (text, one '<context id> <button id>' per line, or a preset name); empty clears."""
        self._check_owner("auto-click rules")
        rules = PRESETS.get((rules or "").strip(), rules or "").strip()
        if not rules:
            if os.path.exists(self.CLICK):
                os.remove(self.CLICK)
            return 0
        with open(self.CLICK, "w", encoding="utf-8", newline="\n") as f:
            f.write(rules + "\n")
        return len(rules.splitlines())

    def auto_click_rules(self):
        """The auto-click rules in force (lines of rome2_bridge_click.txt), [] if none."""
        try:
            return [l.strip() for l in open(self.CLICK, encoding="utf-8") if l.strip() and not l.strip().startswith("#")]
        except OSError:
            return []

    def end_turn(self, wait=True, timeout=900, stall=90, send=True, start_n=None):
        """End the turn (the bridge retries every 15 s while a dialog blocks it) and wait for the next player turn.

        Returns {"ended": True, ...}, or {"stalled": True, "panels": [...]} when one faction's turn (or our pending
        end turn) takes longer than `stall` seconds (usually a dialog waiting for the player), or {"game_exited": True}.
        """
        self.run_start()  # note the game's start now, while it runs: needed to find a crash dump afterwards
        hb0 = self.heartbeat()
        if start_n is None:  # wait_turn gives its own count (a turn may start between its reading and this one)
            start_n = hb0["turn_starts"] if hb0 else 0
        if send:
            r = self.lua("return ROME2_BRIDGE.end_turn()")
            if str(r).startswith("not the player's turn"):
                return {"ended": False, "refused": r}
            if not wait:
                return {"sent": r}
        t0 = time.time()
        while time.time() - t0 < timeout:
            time.sleep(2)
            if not self.running():
                c = self.new_crashes()  # before the put-back: quit clears nothing it needs, but keep the order clear
                return {"ended": False, "game_exited": True, "crashes": c, "put_back": self.put_back_after_exit()}
            hb = self.heartbeat()
            if hb and hb.get("defeated"):
                # game over: the player's faction was destroyed; the game shows its Defeat screen (scripts stop)
                return {"ended": False, "defeated": hb["defeated"], "seconds": round(time.time() - t0), "heartbeat": hb}
            if hb and hb["turn_starts"] > start_n and hb["human_turn"]:
                return {"ended": True, "seconds": round(time.time() - t0), "heartbeat": hb}
            if hb and hb["age_s"] > max(180, 2 * stall) and time.time() - t0 > max(180, 2 * stall):
                # the game is open but its scripts stopped (a full-screen panel such as the Defeat screen)
                return {"ended": False, "stalled": True, "no_heartbeat": True, "seconds": round(time.time() - t0),
                        "heartbeat": hb, "panels": "the game stopped running scripts (heartbeat %ss old)" % hb["age_s"],
                        "evidence": self.stall_evidence(hb)}
            if hb and (hb.get("current_for_s") or 0) > stall and time.time() - t0 > stall:
                try:
                    panels = self.panels()
                except BridgeError as e:
                    panels = str(e)
                r = {"ended": False, "stalled": True, "seconds": round(time.time() - t0), "heartbeat": hb,
                     "panels": panels, "evidence": self.stall_evidence(hb)}
                etb = r["evidence"].get("end_turn_button")
                if isinstance(etb, dict) and hb.get("want_end") and etb.get("state") not in (None, "active"):
                    # the game refuses the end turn while something waits for the player (IA 2026-11-17)
                    r["end_turn_disabled"] = "End Turn is %s: %s" % (etb.get("state"), etb.get("tooltip") or "no tooltip")
                rules = self.auto_click_rules()
                if not rules:
                    # IA 2026-11-16: AI offers and dilemmas stopped every turn; no rules were set (start clears them)
                    r["hint"] = ("no auto-click rules are set (start and quit clear them): `autoclick test` answers "
                                 "AI offers, war declarations, dilemmas and battles")
                else:
                    # IA 2026-11-22: its own rule list lacked the war declaration's OK, and the run stalled on it
                    missing = missing_preset_rules(panels, rules)
                    if missing:
                        r["hint"] = ("the open dialog has a button the `test` preset clicks, but your rules don't: "
                                     "add %s (or use `autoclick test`)" % " / ".join(missing))
                return r
        return {"ended": False, "waited_s": timeout, "heartbeat": self.heartbeat()}

    def stall_evidence(self, hb=None):
        """What can be seen of the game at a stall, saved to a new folder (IA 2026-11-17: a long run stalled with the
        heartbeat stopped and nothing to tell why). Works without the bridge: a screenshot, whether Windows calls the
        window hung, the game's CPU use over 3 s (busy = still computing, ~0 = waiting or frozen), the bridge log's
        last lines; and, while the bridge still answers, the shown panels. Returns a summary with the folder."""
        import ctypes
        from ctypes import wintypes as wt
        d = os.path.join(tempfile.gettempdir(), "rome2bridge_stalls", time.strftime("%Y%m%d_%H%M%S"))
        os.makedirs(d, exist_ok=True)
        r = {"folder": d}
        try:
            self.screenshot(os.path.join(d, "screen.png"), full=True)
            r["screenshot"] = os.path.join(d, "screen.png")
        except Exception as e:
            r["screenshot"] = "failed: %s" % e
        try:
            u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
            hwnd = self.game_hwnd()
            if hwnd:
                r["window_hung"] = bool(u32.IsHungAppWindow(hwnd))
                pid = wt.DWORD()
                u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                h = k32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
                if h:
                    def cpu():
                        c, e, kt, ut = wt.FILETIME(), wt.FILETIME(), wt.FILETIME(), wt.FILETIME()
                        k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kt), ctypes.byref(ut))
                        return ((kt.dwHighDateTime << 32 | kt.dwLowDateTime) + (ut.dwHighDateTime << 32 | ut.dwLowDateTime)) / 1e7
                    c0 = cpu(); time.sleep(3); c1 = cpu()
                    k32.CloseHandle(h)
                    r["cpu_cores_busy"] = round((c1 - c0) / 3.0, 2)
        except Exception as e:
            r["window"] = "failed: %s" % e
        try:
            lines = open(self.cfg.game("rome2_bridge_log.txt"), encoding="utf-8", errors="replace").read().splitlines()
            r["log_tail"] = lines[-15:]
            open(os.path.join(d, "bridge_log_tail.txt"), "w", encoding="utf-8").write("\n".join(lines[-200:]))
        except OSError:
            r["log_tail"] = []
        hb = hb or self.heartbeat()
        if hb and hb.get("age_s", 99) < 10:
            try:
                r["panels"] = self.panels()
            except BridgeError as e:
                r["panels"] = str(e)
            try:
                # End Turn's state and tooltip (a disabled button's tooltip may say why), and the Event Messages list
                # (msgN entries, title text and state) (IA 2026-11-17: End Turn greyed out, no panel open)
                r["end_turn_button"] = self.lua(
                    "local B = ROME2_BRIDGE; local c = B.find('button_end_turn'); if not c then return nil end; "
                    "local ok, tt = pcall(function() return c:GetTooltipText() end); "
                    "return {state = c:CurrentState(), shown = B.shown(c), tooltip = ok and tt or nil}", 10)
                r["event_messages"] = self.lua(
                    "local B = ROME2_BRIDGE; local box = B.find('list_box', 'events_dropdown'); if not box then return nil end; "
                    "local out = {}; for k = 0, box:ChildCount() - 1 do local m = B.U(box:Find(k)); "
                    "local t = m:Find('dy_title'); t = t and B.U(t); out[#out + 1] = m:Id() .. ' [' .. tostring(m:CurrentState()) .. '] ' .. "
                    "(t and (tostring(t:GetStateText()) .. ' [' .. tostring(t:CurrentState()) .. ']') or '') end; return out", 10)
            except BridgeError as e:
                r["end_turn_button"] = str(e)
        json.dump(dict(r, heartbeat=hb), open(os.path.join(d, "stall.json"), "w", encoding="utf-8"), indent=1,
                  ensure_ascii=False)
        return r

    def wait_turn(self, timeout=900, stall=90, settle=10):
        """Wait until it is the player's turn, without ending one: {"ended": True, ...} ("already" if it was), or what
        end_turn returns at a stall, a defeat or a game exit. Also right after a load: a save made during the AI turns
        (auto_save) goes on with them while the map and the bridge are up (IA 2026-12-13). Until the first turn start
        after a load the bridge only guesses that it's the player's turn: that counts once it held for `settle` s."""
        t0 = time.time()
        while True:
            hb = self.heartbeat()
            if not (hb and hb["human_turn"] and not hb["want_end"]):
                return self.end_turn(timeout=max(1, timeout - (time.time() - t0)), stall=stall, send=False,
                                     start_n=hb["turn_starts"] if hb else None)
            if hb["turn_starts"] > 0 or time.time() - t0 >= settle:
                return {"ended": True, "already": True, "heartbeat": hb}
            time.sleep(1)

    # ---- main menu: faction lists and starting as a chosen faction (2026-11-08) ------------------------------------
    # The bridge also runs in the front end (all_scripted.lua is loaded there too) and clicks the menu by id:
    # campaign button (button_new_campaign_<key> / button_dlc_campaign_<n>, force: its menu is hidden until hovered)
    # -> culture group (faction_group_button_group) -> faction (faction_button_group) -> button_start_campaign.
    def wait_shown(self, id, timeout=30):
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                if self.lua("return ROME2_BRIDGE.find_shown(%s) ~= nil" % lua_str(id)):
                    return True
            except BridgeError:
                pass
            time.sleep(1)
        return False

    def children(self, id, all=False):
        return self.lua("return ROME2_BRIDGE.children(%s, nil, %s)" % (lua_str(id), "true" if all else "false")) or []

    def menu_campaign_buttons(self):
        """[(button id, label)] of the New Campaign entries (not Load, not unowned DLC)."""
        out = []
        for cont in ("main_container", "dlc_container"):
            for k in self.children(cont, all=True):
                if k.startswith("button_") and not k.endswith("_unowned") and k != "button_load_campaign":
                    label = self.lua("local c = ROME2_BRIDGE.find(%s); local s = c and ROME2_BRIDGE.U(c:Find('string'));"
                                     " return s and s:GetStateText() or ''" % lua_str(k))
                    out.append((k, label))
        return out

    def menu_factions(self, log=print):
        """Playable factions of every campaign, read from the New Campaign screen (game in the main menu):
        {button: {"label", "groups": {group: {"name", "factions": [...]}}}}. A campaign without a faction choice
        (the prologue) has no groups."""
        out = {}
        for btn, label in self.menu_campaign_buttons():
            self.click(btn, force=True)
            time.sleep(4)
            camp = {"label": label, "groups": {}}
            for g in self.children("faction_group_button_group"):
                self.click(g)
                time.sleep(1.5)
                name = self.lua("local c = ROME2_BRIDGE.find('dy_faction/group_name'); return c and ROME2_BRIDGE.info(c).text or ''")
                camp["groups"][g] = {"name": name, "factions": self.children("faction_button_group")}
            log("%s (%s): %d groups" % (label, btn, len(camp["groups"])))
            out[btn] = camp
        return out

    def shown_ids(self, contains="", prefix=("rom_", "emp_", "gaul_", "pun_", "pel_", "inv_", "3c_", "pro_")):
        """Ids of shown UI components containing `contains` (with "" : faction-like keys by prefix). For error messages."""
        try:
            return self.lua(
                "local B = ROME2_BRIDGE; local out, seen = {}, {}; local want, pre = %s, {%s}"
                # no plain flag: string.find(s, x, 1, true) crashes Rome II at the main menu (SHARED_KNOWLEDGE.md);
                # `contains` is matched as a pattern, so pass only letters, digits and "_"
                " local function hit(id) if want ~= '' then return id:find(want) ~= nil end"
                " for _, p in ipairs(pre) do if id:sub(1, #p) == p then return true end end return false end"
                " local function walk(c, d) if d > 16 then return end local id = tostring(c:Id())"
                " if hit(id) and B.shown(c) and not seen[id] then seen[id] = true; out[#out + 1] = id end"
                " for i = 0, c:ChildCount() - 1 do pcall(walk, B.U(c:Find(i)), d + 1) end end"
                " pcall(walk, B.root(), 0) table.sort(out) return out"
                % (lua_str(contains), ", ".join(lua_str(p) for p in prefix)), 30) or []
        except BridgeError:
            return []

    def start_faction(self, button, group, faction, timeout=420, check_steam=True, difficulty=None):
        """Start the game into the main menu, then a new campaign (`button`) as `faction` (in culture `group`).
        Waits for the bridge on the campaign map. Returns the wait result (with the campaign's "difficulty") plus the
        human factions found there."""
        self.start(menu=True, check_steam=check_steam, difficulty=difficulty)
        r = self.wait_bridge(240, screen="menu")
        if not r.get("alive"):
            return dict(r, step="main menu")
        try:  # e.g. "v2.4.0  Build 1339.3427123" (for bug reports)
            self.menu_version = self.lua("local c = ROME2_BRIDGE.find('version_number'); return c and ROME2_BRIDGE.info(c).text or nil")
        except BridgeError:
            pass
        # the campaign button sits in a hidden (hover) menu: force. The rest: wait until shown (the New Campaign screen
        # takes longer right after launch than later, seen 2026-11-08), then click.
        res = self.click(button, force=True)
        if res != "clicked":
            return {"alive": False, "step": "click %s: %s" % (button, res)}
        for id in (group, faction, "button_start_campaign"):
            if id == faction and not self.wait_shown(id, 8):
                # one faction in the group (e.g. Caesar in Gaul): the faction row stays hidden and the group click has
                # already selected it (seen 2026-11-08). The human check on the map confirms it.
                if self.lua("local c = ROME2_BRIDGE.find(%s); local row = ROME2_BRIDGE.find('faction_button_group');"
                            " return c ~= nil and row ~= nil and not ROME2_BRIDGE.shown(row)" % lua_str(faction)):
                    continue
            if not self.wait_shown(id, 30):
                r = {"alive": False, "ok": False, "step": "%s not shown after 30 s" % id}
                if id in (group, faction):  # a wrong key is the usual cause (DeI's groups differ from vanilla's)
                    r["shown_here"] = self.shown_ids("_faction_group_" if id == group else "")
                    r["step"] += " (shown on this screen: %s)" % ", ".join(r["shown_here"] or ["none"])
                return r
            time.sleep(1)
            if id == "button_start_campaign":
                t_click = time.time()
            res = self.click(id)
            if res != "clicked":
                return {"alive": False, "step": "click %s: %s" % (id, res)}
        if res != "clicked":
            return {"alive": False, "step": "click button_start_campaign: %s" % res}
        for p in (self.CMD, self.OUT):  # a command left over from the menu would run on the map
            if os.path.exists(p):
                os.remove(p)
        r = self.wait_bridge(timeout, screen="campaign", since=t_click)
        if r.get("alive"):
            try:
                r["human"] = self.lua("local r = {} for _, f in ipairs(ROME2_BRIDGE.items(ROME2_BRIDGE.game():model():world()"
                                      ":faction_list())) do if f:is_human() then r[#r+1] = f:name() end end return r")
            except BridgeError as e:
                r["human"] = "error: %s" % e
        return r

    # ---- window: keys, clicks, screenshots (PowerShell helpers in tools\) -----------------------------------------
    def post_key(self, vk=0x1B, wait=1):
        return self._ps("post_key.ps1", "-Vk", vk, "-Wait", wait, "-Process", self.cfg.process,
                        "-Title", self.cfg.window_title or "*")

    def hover(self, id, ctx=None, wait=2.5):
        """Move the REAL mouse cursor over a UI component (its centre) and wait, so its tooltip shows for a screenshot.
        Brings the game window to the front. The game's UI coordinates are scaled to the window's client pixels
        (they differ, e.g. a 2182x1227 UI in a 1920x1080 window). Returns where the cursor went."""
        import ctypes
        from ctypes import wintypes as wt
        r = self.lua("local B = ROME2_BRIDGE; local c = B.find(%s, %s); if not c then return nil end; "
                     "local x, y = c:Position(); local w, h = c:Dimensions(); local rw, rh = B.root():Dimensions(); "
                     "return {x, y, w, h, rw, rh}" % (lua_str(id), lua_str(ctx)))
        if not r:
            raise BridgeError("component not found: %s" % id)
        x, y, w, h, rw, rh = r
        u32 = ctypes.windll.user32
        hwnd = self.game_hwnd()
        if not hwnd:
            raise BridgeError("game window not found")
        rc = wt.RECT()
        u32.GetClientRect(hwnd, ctypes.byref(rc))
        sx, sy = rc.right / float(rw or rc.right), rc.bottom / float(rh or rc.bottom)
        pt = wt.POINT(int((x + w / 2.0) * sx), int((y + h / 2.0) * sy))
        cx, cy = pt.x, pt.y
        u32.ClientToScreen(hwnd, ctypes.byref(pt))
        u32.SetForegroundWindow(hwnd)
        # first off the window (its title bar), so the game closes an open tooltip: hovering the same spot again kept
        # the old tooltip text after it changed (popsupply, 2026-11-09)
        off = wt.POINT(rc.right // 2, 0)
        u32.ClientToScreen(hwnd, ctypes.byref(off))
        u32.SetCursorPos(off.x, max(0, off.y - 10))
        time.sleep(0.5)
        u32.SetCursorPos(pt.x, pt.y)
        time.sleep(0.3)
        u32.SetCursorPos(pt.x + 1, pt.y)  # a second move: the game reacts to mouse movement, not position
        time.sleep(wait)
        return "hover %s: ui %d,%d %dx%d (ui %dx%d, client %dx%d) -> client %d,%d, screen %d,%d" % (
            id, x, y, w, h, rw, rh, rc.right, rc.bottom, cx, cy, pt.x, pt.y)

    # the nth shown component with an id, in tree order (B.find_shown gives the first). IA 2026-12-07: custom battle has
    # two shown button_change_faction (attacker, defender). Here, not in the pack, so no pack rebuild was needed.
    _NTH_SHOWN = ("local B = ROME2_BRIDGE; local id, nth = %s, %d; local start = B.root(); local ctx = %s; "
                  "if ctx then start = B.find(ctx); if not start then return nil end end; "
                  "local hits, hit = 0, nil; local function walk(c, d) "
                  "if hit or d > 20 then return end; local okv, vis = pcall(function() return c:Visible() end); "
                  "if not okv or not vis then return end; local cid; pcall(function() cid = tostring(c:Id()) end); "
                  "if cid == id then hits = hits + 1; if hits == nth then hit = c; return end end; "
                  "local n = 0; pcall(function() n = c:ChildCount() end); "
                  "for i = 0, n - 1 do pcall(function() walk(B.U(c:Find(i)), d + 1) end) end end; "
                  "pcall(walk, start, 0); if hit and B.shown(hit) then return hit end; return nil")

    def client_pos(self, id, ctx=None, nth=1):
        """Centre of a SHOWN component in the window's client pixels (the UI's coordinates scaled to the client area),
        or None while it isn't shown: a hidden component's position is not where it will be drawn (IA 2026-11-17: a
        menu campaign button read (221,836) before its list opened). nth: the nth shown one with that id (from 1)."""
        if int(nth) > 1:
            find = "local c = (function() %s end)()" % (self._NTH_SHOWN % (lua_str(id), int(nth),
                                                                            lua_str(ctx) if ctx else "nil"))
        else:
            find = "local c = ROME2_BRIDGE.find_shown(%s, %s)" % (lua_str(id), lua_str(ctx))
        r = self.lua("local B = ROME2_BRIDGE; %s; if not c then return nil end; "
                     "local x, y = c:Position(); local w, h = c:Dimensions(); local rw, rh = B.root():Dimensions(); "
                     "return {x, y, w, h, rw, rh}" % find)
        if not r:
            return None
        import ctypes
        from ctypes import wintypes as wt
        x, y, w, h, rw, rh = r
        if w < 1 or h < 1:
            # faction-switch 2026-11-23: a row in its own copy of the Load Game list (shown) gave 0,0 with no size, and
            # post-click hit client 0,0 = the Menu button. Vanilla list rows report real positions (tested).
            raise BridgeError("%s reports position %s,%s and size %sx%s (not laid out?): no place to click; try "
                              "`click %s`" % (id, x, y, w, h, id))
        hwnd = self.game_hwnd()
        if not hwnd:
            raise BridgeError("game window not found")
        rc = wt.RECT()
        ctypes.windll.user32.GetClientRect(hwnd, ctypes.byref(rc))
        return int((x + w / 2.0) * rc.right / float(rw or rc.right)), int((y + h / 2.0) * rc.bottom / float(rh or rc.bottom))

    def post_click_id(self, id, ctx=None, timeout=30, wait=1, right=False, double=False, nth=1):
        """Posted click (post_click) at a component's centre, once it is shown (waits up to `timeout` s). For buttons
        that ignore SimulateClick. right=True posts a right click, double=True a double click; nth = the nth shown
        component with that id (from 1). Returns where it clicked."""
        t0 = time.time()
        while True:
            try:
                p = self.client_pos(id, ctx, nth)
                empty = None
            except BridgeError as e:
                # no size yet: maybe not laid out yet (faction-switch 2026-11-23: rows made visible and laid out while
                # their panel was still hidden; the first poll may come before the game placed them). Keep waiting.
                if "size" not in str(e):
                    raise
                p, empty = None, e
            if p:
                break
            if time.time() - t0 > timeout:
                raise empty or BridgeError("%s%s not shown after %d s" % (
                    id, " (no. %d)" % int(nth) if int(nth) > 1 else "", timeout))
            time.sleep(1)
        self.post_click(p[0], p[1], wait, right, double)
        return "posted %s%sclick on %s%s at client %d,%d" % ("right " if right else "", "double " if double else "", id,
                                                            " (no. %d)" % int(nth) if int(nth) > 1 else "", p[0], p[1])

    def post_click(self, x, y, wait=1, right=False, double=False):
        """Posted mouse click at client pixel x,y (the real cursor is moved there too). right=True: right button;
        double=True: a double click."""
        a = ["-X", int(x), "-Y", int(y), "-Wait", wait, "-Process", self.cfg.process,
             "-Title", self.cfg.window_title or "*", "-Button", "right" if right else "left"]
        if double:
            a.append("-Double")
        return self._ps("post_click.ps1", *a)

    def post_wheel(self, x, y, notches=5):
        """Posted mouse wheel at client pixel x,y (real cursor moved there): + = up (battle: zoom in to the cursor)."""
        self._ps("post_wheel.ps1", "-X", int(x), "-Y", int(y), "-N", int(notches), "-Process", self.cfg.process,
                 "-Title", self.cfg.window_title or "*")
        return "posted wheel %+d at client %d,%d" % (int(notches), int(x), int(y))

    def post_drag(self, x1, y1, x2, y2, right=True):
        """Posted mouse drag between client pixels (real cursor moved along). Right button by default (battle: place
        the selected unit along the line)."""
        self._ps("post_drag.ps1", "-X1", int(x1), "-Y1", int(y1), "-X2", int(x2), "-Y2", int(y2),
                 "-Button", "right" if right else "left", "-Process", self.cfg.process,
                 "-Title", self.cfg.window_title or "*")
        return "posted %s drag client %d,%d -> %d,%d" % ("right" if right else "left", x1, y1, x2, y2)

    # ---- battle (campaign battles: the bridge sets its battle script with add_custom_battlefield, 2026-12-07) --------
    def battle_ui(self, hide=True):
        """Hide (True) or show the battle UI, advisor box included (as the game's cutscenes do; for screenshots).
        The bridge shows it again by itself when the battle ends (victory countdown)."""
        return self.lua("return ROME2_BRIDGE.battle_ui(%s)" % ("true" if hide else "false"))

    # what a battle waits for before it starts: (step, the panel its button_battle_start is in), as in the live UI
    # (2026-12-13: the game renames the layout file's pre_battle_wait to waiting_panel)
    BATTLE_STEPS = (("weather", "waiting_panel"), ("deployment", "deployment_end_sp"))

    def _battle_step(self):
        """The start button showing now: "weather", "deployment", or None."""
        return self.lua("for _, s in ipairs({%s}) do if ROME2_BRIDGE.find_shown('button_battle_start', s[2], true) then "
                        "return s[1] end end return nil" % ", ".join("{'%s', '%s'}" % s for s in self.BATTLE_STEPS))

    def battle_start(self, deploy_only=False, timeout=240):
        """From a loading battle to the fight: press "Start deployment" in the weather box (shown only when the attacker
        may wait for better weather), then "Start Battle". deploy_only: stop at deployment, with the soldiers on the
        field. The UI is shown while it works and hidden again if it was. Returns {"phase", "pressed": [steps]}."""
        t0 = time.time(); pressed = []; hidden = False; tries = {}; phase = None
        try:
            while time.time() - t0 < timeout:
                if not self.running():
                    raise BridgeError("the game exited")
                hb = self.heartbeat()
                if not hb or hb.get("screen") != "battle":  # still loading
                    # the campaign's timer stops when the battle loads: still ticking = no battle is coming
                    if hb and hb["age_s"] < 3 and time.time() - t0 > 30:
                        raise BridgeError("no battle is loading: the game is still on the %s screen" % hb.get("screen"))
                    time.sleep(1)
                    continue
                phase = hb.get("battle_phase")
                if phase in ("Deployed", "VictoryCountdown", "Complete"):
                    return {"phase": phase, "pressed": pressed}
                if hb.get("battle_ui_hidden"):
                    self.battle_ui(False); hidden = True
                    time.sleep(1)
                step = self._battle_step()
                if step == "deployment" and deploy_only:
                    return {"phase": phase, "pressed": pressed}
                if step:
                    ctx = dict(self.BATTLE_STEPS)[step]
                    n = tries[step] = tries.get(step, 0) + 1
                    # a UI click first; if the button is still there after it, a posted click
                    if n % 2:
                        self.click("button_battle_start", ctx)
                    else:
                        self.post_click_id("button_battle_start", ctx, timeout=5)
                    if step not in pressed:
                        pressed.append(step)
                    time.sleep(3)
                time.sleep(1)
            raise BridgeError("the battle did not %s in %d s (pressed: %s, heartbeat %s)" % (
                "reach deployment" if deploy_only else "start", timeout, ", ".join(pressed) or "nothing", self.heartbeat()))
        finally:
            # not once it is over: the results panel must stay visible
            if hidden and phase not in ("VictoryCountdown", "Complete") and self.running():
                self.battle_ui(True)

    def battle_camera(self):
        """Battle camera: position, target (what it looks at) and distance between them, in metres."""
        return self.lua("return ROME2_BRIDGE.battle_camera()")

    def battle_zoom(self, factor, secs=0.5, min_height=1):
        """Camera `factor` times as far from what it looks at (0.5 = twice as close, 2 = twice as far), over secs
        seconds. The camera's lowest height is set to min_height metres first, so it can go closer than the game lets
        the mouse wheel (None keeps the game's limit)."""
        mh = "false" if min_height is None else repr(float(min_height))
        return self.lua("return ROME2_BRIDGE.battle_zoom(%r, %r, %s)" % (float(factor), float(secs), mh))

    def battle_units(self):
        """Every unit in the battle: ref ("alliance/army/unit", from 1; alliance 1 is usually the player's), unit key,
        men alive, routing, position [x, height, z] in metres."""
        return self.lua("return ROME2_BRIDGE.battle_units()")

    def battle_look(self, ref, dist=30, rise=0.35, secs=0.5, min_height=1):
        """Camera on a unit (ref from battle_units, e.g. "1/1/3"): dist metres away on the side the camera is now,
        rise x dist above it, looking at the unit."""
        mh = "false" if min_height is None else repr(float(min_height))
        return self.lua("return ROME2_BRIDGE.battle_look(%s, %r, %r, %r, %s)" % (
            lua_str(str(ref)), float(dist), float(rise), float(secs), mh))

    def battle_speed(self, speed=1):
        """Battle speed: 1 normal, below 1 slow motion (0.05 almost still, for screenshots). The bridge ticks in
        battle time; from 0.05 up it still answers about once a second. The game's own pause stops it."""
        return self.lua("return ROME2_BRIDGE.battle_speed(%r)" % float(speed))

    def game_hwnd(self):
        """The game's main window: by title if the profile has one, else the largest visible top-level window of the
        game's process (Attila's and ToB's titles not checked yet). 0 if none."""
        import ctypes
        from ctypes import wintypes as wt
        u32 = ctypes.windll.user32
        if self.cfg.window_title:
            return u32.FindWindowW(None, self.cfg.window_title) or 0
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq %s" % self.cfg.exe, "/FO", "CSV", "/NH"],
                           capture_output=True, text=True, creationflags=NO_WINDOW)
        pids = {int(l.split('","')[1]) for l in r.stdout.splitlines() if l.lower().startswith('"%s"' % self.cfg.exe.lower())}
        best = [0, 0]

        @ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
        def cb(h, _):
            pid = wt.DWORD(); u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
            if pid.value in pids and u32.IsWindowVisible(h) and not u32.GetWindow(h, 4):  # GW_OWNER: top level only
                rc = wt.RECT(); u32.GetWindowRect(h, ctypes.byref(rc))
                area = max(1, (rc.right - rc.left) * (rc.bottom - rc.top))
                if area > best[1]:
                    best[0], best[1] = h, area
            return True
        if pids:
            u32.EnumWindows(cb, 0)
        return best[0] or 0

    def restore_window(self, wait=1.5):
        """If the game window is minimized, show it again at its last size WITHOUT activating it (no focus taken from
        the player's window). A minimized window screenshots as 160x28 (consul-work 2026-11-11: windowed, but
        minimized after start). Returns "restored", "not minimized" or "no window"."""
        import ctypes
        u32 = ctypes.windll.user32
        hwnd = self.game_hwnd()
        if not hwnd:
            return "no window"
        if not u32.IsIconic(hwnd):
            return "not minimized"
        u32.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
        time.sleep(wait)  # let the game draw again before a screenshot
        return "restored" if not u32.IsIconic(hwnd) else "still minimized"

    def clear_tooltip(self, wait=1.5):
        """Move the real cursor to the game window's title bar, so no tooltip covers the picture: works from the map
        and from buttons (tested 2026-12-13). Full screen has no title bar; the cursor then goes to the top edge."""
        import ctypes
        from ctypes import wintypes
        r = wintypes.RECT()
        ctypes.windll.user32.GetClientRect(self.game_hwnd(), ctypes.byref(r))
        self._ps("post_move.ps1", "-X", (r.right or 1920) // 2, "-Y", -18, "-Process", self.cfg.process,
                 "-Title", self.cfg.window_title or "*")
        time.sleep(wait)

    def screenshot(self, out, full=False, crop=None, no_tooltip=False):
        """PNG of the game window: 968 px wide by default, the window's own size if full, or crop=(left, top, width,
        height) in window pixels (top-left corner of the window, title bar included, is 0,0) at full size.
        no_tooltip: first move the real cursor off the game's picture (clear_tooltip).
        Returns e.g. "printwindow=True window 1936x1119 saved 968x559"."""
        self.restore_window()
        if no_tooltip:
            self.clear_tooltip()
        args = ["-Out", out]
        if crop:
            left, top, width, height = map(int, crop)
            args += ["-Left", left, "-Top", top, "-Width", width, "-Height", height]
        elif full:
            args.append("-Full")
        msg = self._ps("game_shot.ps1", *args, "-Process", self.cfg.process)
        if "ALL_BLACK" in (msg or ""):
            # saved anyway, but a test must not take a black picture as proof (IA 2026-11-17)
            import ctypes
            hwnd = self.game_hwnd()
            u32 = ctypes.windll.user32
            state = "minimized" if hwnd and u32.IsIconic(hwnd) else "not minimized"
            fg = "in front" if hwnd and u32.GetForegroundWindow() == hwnd else "not in front"
            raise BridgeError("screenshot is all black (window capture and screen copy both): %s; saved anyway to %s; "
                              "game window %s, %s. A locked or disconnected desktop (e.g. a minimized remote session) "
                              "or the display turned off can do this" % (msg, out, state, fg))
        return msg

    def intro_shown(self):
        return bool(self.lua('return ROME2_BRIDGE.find_shown("cinematic_bars") ~= nil'))

    def _intro_shown_retry(self, tries=3):
        # once in ~30 test games (Grand Campaign, 2026-11-08) one call during the intro got no answer in 30 s;
        # the calls before it worked, so ask again before giving up
        for i in range(tries):
            try:
                return self.intro_shown()
            except BridgeError:
                if i == tries - 1 or not self.running():
                    raise
                time.sleep(5)

    def _tob_start_screen(self, timeout=120):
        """Thrones of Britannia (2026-11-12): a new campaign first shows a "New Campaign" screen (continue_campaign,
        button Start Campaign = button_continue), then a movie during which the game's Lua doesn't tick. Click the
        button, then press Esc while the heartbeat is stopped (the movie). Returns the number of Esc presses.
        Also when the button was already clicked by hand and the movie plays (heartbeat stopped: consul-work
        2026-11-12, skip-intro then said "bridge not alive")."""
        hb = self.heartbeat()
        if not (hb and hb["age_s"] > 2.5):
            try:
                shown = self.lua('return ROME2_BRIDGE.find_shown("button_continue", "continue_campaign") ~= nil')
            except BridgeError:
                shown = False
            if not shown:
                return 0
            self.click("button_continue", "continue_campaign")
            t0 = time.time()
            while time.time() - t0 < 20:  # the movie starts a few seconds later: the heartbeat stops
                time.sleep(1)
                hb = self.heartbeat()
                if not hb or hb["age_s"] > 2.5:
                    break
        n, t0 = 0, time.time()
        while time.time() - t0 < timeout and self.running():
            hb = self.heartbeat()
            if hb and hb["age_s"] < 2.5:
                break  # ticking again: the movie is over
            if n < 3:  # one Esc skips the movie (2026-11-12); the rest of the wait is loading
                self.post_key(0x1B, 2)
                n += 1
            time.sleep(3)
        return n

    STORY_PANELS = ("prologue",)

    def story_screen(self, timeout=20):
        """Close a "Press any key to continue" story screen (DeI Alexander = prologue_01, 2026-11-12: top panel
        `prologue`, interactive; keys and Esc do nothing there, a SimulateClick on the panel closes it). The bridge
        already ticks and the heartbeat says "campaign" behind it. Returns the panel's id if one was closed, else None.
        Raises if it is still shown after `timeout` s."""
        for pid in self.STORY_PANELS:
            if not self.lua('return ROME2_BRIDGE.find_shown("%s") ~= nil' % pid):
                continue
            self.click(pid)
            t0 = time.time()
            while time.time() - t0 < timeout:
                time.sleep(1)
                if not self.lua('return ROME2_BRIDGE.find_shown("%s") ~= nil' % pid):
                    return pid
            raise BridgeError("the story screen %s is still shown %d s after clicking it" % (pid, timeout))
        return None

    def skip_intro(self, max_presses=10, delay=5):
        """Close a story screen ("Press any key to continue", see story_screen), then, while the campaign intro shows
        (cinematic_bars), wait `delay` s and press Esc; never presses Esc on the map (that would open the game menu).
        Returns the number of presses."""
        movie = self._tob_start_screen() if self.cfg.game_key == "tob" else 0
        # the bridge may not tick yet (loading after a movie): wait for it instead of failing
        hb = self.heartbeat()
        if self.running() and not (hb and hb["age_s"] < 5):
            self.wait_bridge(120, since=0)
        self.story = self.story_screen()  # before the Esc loop: cinematic_bars is shown behind it too
        n = 0
        while n < max_presses and self._intro_shown_retry():
            time.sleep(delay)
            self.post_key(0x1B, 2)
            n += 1
        return n + movie
