# MCP server (stdio, no dependencies) for the rome2-bridge: one front end on the rome2bridge library, usable by any
# MCP client. The game side is the @rome2_bridge.pack (lua_scripts/rome2_bridge.lua); see rome2bridge\core.py.
#   python rome2_mcp.py            (started by the MCP client, e.g. through .mcp.json)
#   python rome2_mcp.py --selftest (prints the tool list and the status, no MCP)
import base64, json, os, sys, tempfile, threading, time, traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from rome2bridge import Bridge, BridgeError, PRESETS  # noqa: E402

LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rome2_mcp.log")
_bridge = None


def log(s):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(time.strftime("%H:%M:%S ") + s + "\n")


def B():
    global _bridge
    if _bridge is None:
        _bridge = Bridge()
    return _bridge


def as_text(v):
    return v if isinstance(v, str) else json.dumps(v, indent=1, ensure_ascii=False)
def _is_content(r):
    # a tool's list goes out as MCP content only if it IS content (text/image items); other lists (a game table
    # such as battle units) go out as JSON text (paw-generals 2026-12-20: battle units failed the schema check)
    return isinstance(r, list) and bool(r) and all(isinstance(i, dict) and i.get("type") in ("text", "image") for i in r)


def t_status(a):
    b = B(); r = b.status()
    if r["new_crash_dumps"]:
        r["crash"] = b.crash_sig()
    return as_text(r)


def t_start(a):
    b = B()
    d = a.get("difficulty")
    line = b.start(campaign=a.get("campaign") or (None if a.get("save") else "main_rome"), save=a.get("save") or None,
                   difficulty=None if d is None or d == "" else int(d), mod_list=a.get("mod_list") or None,
                   keep_reshade=bool(a.get("keep_reshade")), force=bool(a.get("force")))
    if b.mod_list_problems:
        warn_mods = "WARNING, mod lines the game skips: %s. " % "; ".join(b.mod_list_problems)
    else:
        warn_mods = ""
    warn = ("WARNING, the bridge will not run: %s. " % "; ".join(b.pack_problems)) if b.pack_problems else ""
    return warn + warn_mods + ("launched with %s (%s%s); user.script.txt goes back to normal in %d s. A new campaign plays its first "
            "faction. Loading takes ~1-3 min: then call wait_bridge. %s; %s; quit_game puts them back. %s."
            % (line, b.display, ("; " + b.difficulty_note) if b.difficulty_note else "", b.cfg.startup_restore_s,
               b.save_note, b.reshade_note, b.lock_note))


def t_wait_bridge(a):
    r = B().wait_bridge(float(a.get("timeout", 300)), player_turn=bool(a.get("player_turn")))
    if r.get("crashes"):
        r["crash"] = B().crash_sig()
    return as_text(r)


def t_lua(a): return as_text(B().lua(a["code"], float(a.get("timeout", 30))))
def t_ui_tree(a): return as_text(B().ui_tree(a.get("root"), a.get("ctx"), int(a.get("maxd", 16)), bool(a.get("interactive")),
                                             bool(a.get("all")), int(a.get("max", 1500))))
def t_ui_info(a): return as_text(B().ui_info(a["id"], a.get("ctx")))
def t_click(a): return as_text(B().click(a["id"], a.get("ctx"), bool(a.get("force")), bool(a.get("press"))))
def t_recruitment(a): return as_text(B().recruitment(a.get("cqi"), close_list=bool(a.get("close_list"))))
def t_research(a): return as_text(B().research(a["tech"], not a.get("keep_open")))
def t_raise_army(a): return as_text(B().raise_army(a["province"], int(a.get("candidate", 0)), int(a.get("bodyguard", 1))))
def t_factions(a): return as_text(B().factions(a.get("name")))
def t_panels(a): return as_text(B().panels())


def t_auto_click(a):
    n = B().auto_click(a.get("rules", ""))
    return "auto-click rules set (%d lines)" % n if n else "auto-click rules cleared"


def t_end_turn(a):
    r = B().end_turn(wait=a.get("wait", True), timeout=float(a.get("timeout", 900)), stall=float(a.get("stall", 90)))
    if r.get("stalled") and not r.get("hint"):
        r["hint"] = "click the dialog's button (click/auto_click), then call wait_turn"
    if r.get("game_exited") and r.get("crashes"):
        r["crash"] = B().crash_sig()
    return as_text(r)


def t_wait_turn(a): return as_text(B().wait_turn(float(a.get("timeout", 900)), float(a.get("stall", 90))))


def t_screenshot(a):
    p = os.path.join(tempfile.gettempdir(), "rome2bridge_shot.png")
    crop = a.get("crop")
    msg = B().screenshot(p, full=bool(a.get("full")), crop=crop if crop else None,
                         no_tooltip=bool(a.get("no_tooltip")))
    return [{"type": "image", "data": base64.b64encode(open(p, "rb").read()).decode(), "mimeType": "image/png"},
            {"type": "text", "text": msg}]


def t_post_click(a):
    if a.get("id"):
        return B().post_click_id(a["id"], a.get("ctx"), float(a.get("timeout", 30)), a.get("wait", 1),
                                 bool(a.get("right")), bool(a.get("double")), int(a.get("nth", 1)))
    if a.get("x") is None or a.get("y") is None:
        raise BridgeError("give x and y, or id")
    return B().post_click(a["x"], a["y"], a.get("wait", 1), bool(a.get("right")), bool(a.get("double"))) or "clicked"
def t_post_wheel(a): return B().post_wheel(a["x"], a["y"], int(a.get("notches", 5)))
def t_post_drag(a): return B().post_drag(a["x1"], a["y1"], a["x2"], a["y2"], not a.get("left"))
def t_battle(a): return as_text(_battle(a))
def _battle(a):
    act, v = a["action"], a.get("value")
    if act in ("hide", "show"):
        return B().battle_ui(act == "hide")
    if act in ("deploy", "start"):
        return B().battle_start(act == "deploy")
    if act == "camera":
        return B().battle_camera()
    if act == "units":
        return B().battle_units()
    if v is None:
        raise BridgeError("battle %s needs value" % act)
    if act == "look":
        return B().battle_look(str(v), float(a.get("dist", 30)), float(a.get("rise", 0.35)),
                               float(a.get("secs", 0.5)), a.get("min_height", 1))
    if act == "zoom":
        return B().battle_zoom(float(v), float(a.get("secs", 0.5)), a.get("min_height", 1))
    if act == "speed":
        return B().battle_speed(float(v))
    raise BridgeError("action: deploy, start, hide, show, camera, units, zoom, look or speed")
def t_hover(a): return B().hover(a["id"], a.get("ctx"), float(a.get("wait", 2.5)))
def t_key(a): return B().post_key(int(str(a.get("vk", "0x1B")), 0), a.get("wait", 1)) or "key sent"
def t_skip_intro(a):
    n = B().skip_intro(int(a.get("max", 10)), float(a.get("delay", 5)))
    return as_text({"esc_presses": n, "story_screen": B().story})
def t_quit(a): return "game stopped; " + B().quit()
def t_take_over(a): return B().take_over()


S = lambda **p: {"type": "object", "properties": p}
STR, NUM, BOOL = {"type": "string"}, {"type": "number"}, {"type": "boolean"}
TOOLS = [
    ("game_status", "Is Rome2 running, is Steam running; bridge heartbeat (turn, human_turn, current faction, tick); crash dumps since launch; lock = who holds the game (state free, yours, other, stale or unowned; holder, project, folder, since).", S(), t_status),
    ("start_game", "Kill the game and start it straight into a new campaign (its first faction) or a save, no menus. Steam must be running. Does not change the mod list (the rome2-bridge pack must be in it).",
     S(campaign={"type": "string", "description": "campaign key, e.g. main_rome, main_emperor, main_punic"},
       save={"type": "string", "description": "save name as in save_games; loads it instead"},
       mod_list={"type": "array", "items": {"type": "string"}, "description": "run with this mod list instead of the player's: user.script.txt lines or bare pack names, in load order; quit_game puts the player's back"},
       difficulty={"type": "integer", "description": "campaign difficulty of a new campaign: 1 easy, 0 normal, -1 hard, -2 very hard, -3 legendary (default: the player's setting)"},
       keep_reshade={"type": "boolean", "description": "leave ReShade on (default: a ReShade dll next to the exe is renamed off for the run; quit_game puts it back)"},
       force={"type": "boolean", "description": "kill a running game that no session's game lock fits (started by hand or by an older bridge); only after the user or hub agreed. Never overrides another session's lock (that needs take_over)"}), t_start),
    ("wait_bridge", "Wait until the bridge ticks after start_game (heartbeat fresh); reports crashes, the campaign's difficulty (as the game uses it) and a 'Press any key' story screen still shown (skip_intro closes it). player_turn=true also waits until it is the player's turn (a save made during the AI turns, e.g. auto_save, goes on with them).", S(timeout=NUM, player_turn=BOOL), t_wait_bridge),
    ("lua", "Run Lua in the game's campaign state (global scope; helpers in ROME2_BRIDGE / B: B.game(), B.find(id,ctx), B.find_shown, B.info(c), B.U(address) = UI component, B.click, B.tree, B.factions, B.items(list), B.turn()). 'return x' sends x back as JSON.",
     {"type": "object", "properties": {"code": STR, "timeout": NUM}, "required": ["code"]}, t_lua),
    ("ui_tree", "UI component tree (shown ones only unless all): 'id [I] | text' lines. interactive=true lists only clickable ids.",
     S(root=STR, ctx=STR, maxd=NUM, interactive=BOOL, all=BOOL, max=NUM), t_ui_tree),
    ("ui_info", "Details of one component: visible, shown (all parents visible), interactive, text, state, position, size.",
     {"type": "object", "properties": {"id": STR, "ctx": STR}, "required": ["id"]}, t_ui_info),
    ("click", "SimulateClick a UI component by id (first shown one), searched inside ctx if given. Only if shown, unless force. press=true sets the state 'down' first like a real mouse press: needed by buttons that ignore a plain click (button_recruitment).",
     {"type": "object", "properties": {"id": STR, "ctx": STR, "force": BOOL, "press": BOOL}, "required": ["id"]}, t_click),
    ("recruitment", "Open the recruitment panel for the army whose general has this character cqi (the N of character_row_N), or the selected army, and return the unit keys on its cards (units) and which of them are greyed out (locked: not recruitable now). close_list=true then closes the units list (for screenshots).",
     S(cqi=NUM, close_list=BOOL), t_recruitment),
    ("research", "Queue a technology by its key through the technology panel (tries each category tab); returns the tab, its state before/after (active, not_available, researching) and queued. Closes the panel unless keep_open.",
     {"type": "object", "properties": {"tech": STR, "keep_open": BOOL}, "required": ["tech"]}, t_research),
    ("raise_army", "Raise a new army in a province you own (province key, e.g. emp_narbonensis) with general candidate N (from 0) and, where the game asks (DeI), bodyguard card K (from 1); returns the new general's cqi and its units (units[0] = bodyguard).",
     {"type": "object", "properties": {"province": STR, "candidate": NUM, "bodyguard": NUM}, "required": ["province"]}, t_raise_army),
    ("panels", "Shown top-level panels and their buttons (what is on screen).", S(), t_panels),
    ("end_turn", "End the turn (retried every 15 s while a dialog blocks it) and by default wait for the next player turn. Returns stalled + panels if a dialog waits, with evidence (a folder with a screenshot, window hung?, the game's CPU use, the bridge log's last lines); reports crashes.",
     S(wait=BOOL, timeout=NUM, stall=NUM), t_end_turn),
    ("wait_turn", "Wait until it is the player's turn without sending end turn (after clearing a stalled end_turn, or after loading a save made during the AI turns).", S(timeout=NUM, stall=NUM), t_wait_turn),
    ("factions", "Factions with land (or one by name): human, treasury, regions, forces, units, food.", S(name=STR), t_factions),
    ("auto_click", "Set auto-click rules, one per line '<context id> <button id>' ('-' = anywhere), one click per second while shown; or a preset name (%s: autoresolve battles, decline diplomacy offers, accept war declarations, decline an ally's call to war (join it if a mod hides the decline button), a dilemma's first open option, accept objectives, appoint the general offered when an army lost its own). Empty clears." % ", ".join(PRESETS),
     S(rules=STR), t_auto_click),
    ("skip_intro", "Close a 'Press any key to continue' story screen (DeI Alexander), then, while the campaign intro shows, wait `delay` s and press Esc (never on the map).", S(max=NUM, delay=NUM), t_skip_intro),
    ("screenshot", "Screenshot of the game window: 968 px wide by default (the reply gives the window size and the saved size); full=true for the window's own size; crop=[left, top, width, height] for a part at full size, in window pixels (title bar included, same pixels as a full picture). no_tooltip=true first moves the real mouse to the title bar, so no tooltip covers the picture.",
     S(full=BOOL, no_tooltip=BOOL, crop={"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4}), t_screenshot),
    ("post_click", "Fallback for buttons that ignore click: posted mouse click at client pixel x,y (window 1920x1080), or with id at that component's centre once it is shown (waits up to timeout s; a hidden component's position is wrong). right=true posts a right click (works: moves a selected army on the map; on a unit card or building slot opens the encyclopedia). Give x,y in client pixels, not the UI's own coordinates (they differ when the UI is scaled); id does the scaling.",
     S(x=NUM, y=NUM, id=STR, ctx=STR, timeout=NUM, right=BOOL, double=BOOL, nth=NUM), t_post_click),
    ("post_wheel", "Posted mouse wheel at client pixel x,y (real cursor moved there): notches + = up (in battle: zoom in towards that point), - = down. Works where the bridge's Lua doesn't run (custom battles from the menu). Only while the game window has focus (IA: no zoom once it lost focus).",
     {"type": "object", "properties": {"x": NUM, "y": NUM, "notches": NUM}, "required": ["x", "y"]}, t_post_wheel),
    ("post_drag", "Posted mouse drag from client x1,y1 to x2,y2 (real cursor moved along), right button unless left=true. In battle a right drag places the selected unit along the line.",
     {"type": "object", "properties": {"x1": NUM, "y1": NUM, "x2": NUM, "y2": NUM, "left": BOOL}, "required": ["x1", "y1", "x2", "y2"]}, t_post_drag),
    ("battle", "Campaign battles (the bridge runs there too; not custom battles from the menu): action deploy = wait for the battle to load and press Start deployment in the weather box if it shows, start = the same, then Start Battle; hide/show = the battle UI and advisor box (shown again by itself when the battle ends); camera = position/target/distance; units = every unit (ref alliance/army/unit, unit key, men, routing, position [x, height, z]); zoom with value F = camera F times as far from what it looks at (0.5 = twice as close; min_height m lets it go lower than the game's limit, default 1); look with value REF (e.g. \"1/1/3\") = camera on that unit, dist m away (default 30), rise x dist above; speed with value X = battle speed (1 normal, 0.05 almost still for screenshots). The bridge runs in battle time: while the battle is paused or over it waits for a mouse move over the UI (done for you; moves the real cursor), and with the UI hidden and the battle paused it can't answer until unpaused.",
     {"type": "object", "properties": {"action": {"type": "string", "enum": ["deploy", "start", "hide", "show", "camera", "units", "zoom", "look", "speed"]}, "value": {"type": ["number", "string"]}, "secs": NUM, "min_height": NUM, "dist": NUM, "rise": NUM}, "required": ["action"]}, t_battle),
    ("hover", "Move the REAL mouse cursor over a UI component (centre) and wait, so its tooltip shows in a screenshot. Brings the game window to the front.",
     {"type": "object", "properties": {"id": STR, "ctx": STR, "wait": NUM}, "required": ["id"]}, t_hover),
    ("key", "Post a key to the game window (virtual key code, default 0x1B = Esc).", S(vk=STR), t_key),
    ("take_over", "Make a running game that another AI session started this session's: otherwise the bridge refuses start, quit, Lua, clicks and keys on it. Only when that session or the user has agreed.", S(), t_take_over),
    ("quit_game", "Kill the game, remove any startup line from user.script.txt, put back the display settings and "
                  "the auto_save.save that start_game backed up, clear the auto-click rules.", S(), t_quit),
]
BY_NAME = {t[0]: t for t in TOOLS}
send_lock = threading.Lock()


def send(msg):
    with send_lock:
        sys.stdout.buffer.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
        sys.stdout.buffer.flush()


def handle(m):
    mid, meth = m.get("id"), m.get("method")
    if mid is None:
        return  # notification
    if meth == "initialize":
        pv = (m.get("params") or {}).get("protocolVersion", "2025-06-18")
        return send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": pv, "capabilities": {"tools": {}},
                     "serverInfo": {"name": "rome2", "version": "2"}}})
    if meth == "ping":
        return send({"jsonrpc": "2.0", "id": mid, "result": {}})
    if meth == "tools/list":
        return send({"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": n, "description": d, "inputSchema": s} for n, d, s, _ in TOOLS]}})
    if meth == "tools/call":
        p = m.get("params") or {}
        t = BY_NAME.get(p.get("name"))
        if not t:
            return send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown tool"}})
        try:
            r = t[3](p.get("arguments") or {})
            content = r if _is_content(r) else [{"type": "text", "text": str(r)[:60000]}]
            return send({"jsonrpc": "2.0", "id": mid, "result": {"content": content}})
        except Exception as e:
            if not isinstance(e, BridgeError):
                log("tool %s error: %s" % (p.get("name"), traceback.format_exc()))
            return send({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": "error: %s" % e}], "isError": True}})
    send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found: %s" % meth}})


def main():
    # whose game it is (Bridge.session_ids): an MCP server may not get the client's session id, but its parent is the
    # client's process (Claude Code gives its own shell commands the same number as CLAUDE_PID)
    os.environ.setdefault("CLAUDE_PID", str(os.getppid()))
    if "--selftest" in sys.argv:
        print([t[0] for t in TOOLS]); print(t_status({})); return
    log("server start")
    calls = []
    for line in sys.stdin.buffer:
        line = line.strip()
        if not line:
            continue
        try:
            m = json.loads(line)
        except ValueError:
            continue
        # tool calls can block for minutes (end_turn): run each in a thread so pings still get answers
        if m.get("method") == "tools/call":
            th = threading.Thread(target=handle, args=(m,), daemon=True); th.start(); calls.append(th)
        else:
            handle(m)
    for th in calls:
        th.join(timeout=5)
    try:
        log("server stop: " + B().strip_startup_lines())
    except Exception as e:
        log("server stop: %s" % e)


if __name__ == "__main__":
    main()
