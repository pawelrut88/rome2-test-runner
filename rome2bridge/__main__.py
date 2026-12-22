"""Command line:  python -m rome2bridge <command> [options]      (python -m rome2bridge -h for the list)

Prints JSON (or plain text for text results). Exit code 1 on an error.
"""
import argparse
import json
import os
import sys

from . import Bridge, BridgeError, PRESETS, load_config


def out(v):
    if isinstance(v, str):
        print(v)
    else:
        print(json.dumps(v, indent=1, ensure_ascii=False))


def main(argv=None):
    # game text (names, Lua results) can hold characters the Windows console code page (cp1252) can't print:
    # print UTF-8 instead of crashing with UnicodeEncodeError
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    p = argparse.ArgumentParser(prog="python -m rome2bridge", description="Control and read a running Total War: Rome II.")
    p.add_argument("--config", help="config file (default: $ROME2BRIDGE_CONFIG, rome2bridge.json, %%APPDATA%%\\rome2bridge)")
    p.add_argument("--game", help="rome2 (default), attila or tob (Thrones of Britannia); also $ROME2BRIDGE_GAME. "
                   "Attila and ToB: start, quit, lua, click, hover, end-turn, screenshot (testrun is Rome II only)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("config", help="show the paths in use and where they came from")
    sub.add_parser("status", help="game running?, Steam running?, bridge heartbeat, crash dumps since launch")
    s = sub.add_parser("start", help="start the game straight into a new campaign or a save (Steam must run)")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--campaign", help="campaign key, e.g. main_rome (the campaign's first faction is played)")
    g.add_argument("--save", help="save file name as in save_games")
    g.add_argument("--menu", action="store_true", help="start into the main menu (no startup line)")
    s.add_argument("--no-wait", action="store_true", help="return right after launching")
    s.add_argument("--timeout", type=float, default=300)
    s.add_argument("--skip-intro", action="store_true", help="press Esc while the campaign intro shows")
    s.add_argument("--no-steam-check", action="store_true")
    s.add_argument("--mod-list", metavar="FILE",
                   help="run with this mod list instead of yours: a UTF-8 text file, one user.script.txt line per line "
                        "(mod \"x.pack\";, add_working_directory \"...\";, DISABLE_BINK true; ...) or a bare pack name; "
                        "quit puts your list back (also after a crash)")
    s.add_argument("--difficulty", type=int, choices=range(-3, 2), metavar="{1,0,-1,-2,-3}",
                   help="campaign difficulty of a new campaign: 1 easy, 0 normal, -1 hard, -2 very hard, -3 legendary "
                        "(in preferences.script.txt; yours back on quit). The game reports it as \"difficulty\" in wait/status")
    s.add_argument("--force", action="store_true",
                   help="kill a running game that no session's game lock fits (started by hand or by an older bridge); "
                        "only after the user agreed. Never overrides another session's lock (that needs take-over)")
    s.add_argument("--keep-reshade", action="store_true",
                   help="leave ReShade on (by default a ReShade dll next to the exe, e.g. dxgi.dll, is renamed off "
                        "for the run; quit puts it back)")
    s.add_argument("--keep-display", action="store_true",
                   help="launch with your own display settings (default: windowed 1920x1080, yours back on quit)")
    w = sub.add_parser("wait", help="wait until the bridge ticks"); w.add_argument("--timeout", type=float, default=300)
    w.add_argument("--player-turn", action="store_true", help="then also wait until it is your turn (a save made during "
                                                              "the AI turns, e.g. auto_save, goes on with them)")
    sub.add_parser("lock", help="who holds the game lock: free, yours, other (another session's game), stale (its game "
                   "is gone) or unowned (a game runs with no lock); holder, project, folder, since")
    sub.add_parser("take-over", help="make a game that another AI session started this session's (the bridge refuses "
                   "commands to it otherwise); only when that session or the user agrees")
    sub.add_parser("quit", help="kill the game, remove any startup line from user.script.txt, put back the display "
                                "settings and the auto_save.save that start backed up (not the mod list: see disable)")
    l = sub.add_parser("lua", help="run Lua in the game; 'return x' prints x")
    l.add_argument("code", nargs="?", help="Lua code (or use -f)"); l.add_argument("-f", "--file")
    l.add_argument("--timeout", type=float, default=30)
    t = sub.add_parser("tree", help="UI tree of shown components")
    t.add_argument("--root"); t.add_argument("--ctx"); t.add_argument("--maxd", type=int, default=16)
    t.add_argument("--interactive", action="store_true"); t.add_argument("--all", action="store_true")
    t.add_argument("--max", type=int, default=1500)
    i = sub.add_parser("info", help="one UI component"); i.add_argument("id"); i.add_argument("--ctx")
    c = sub.add_parser("click", help="click a UI component by id"); c.add_argument("id"); c.add_argument("--ctx")
    c.add_argument("--force", action="store_true")
    c.add_argument("--press", action="store_true", help="set the state 'down' first, like a real mouse press (for "
                                                        "buttons that ignore a plain click, e.g. button_recruitment)")
    rc = sub.add_parser("recruitment", help="open the recruitment panel (of the army led by --cqi, else the selected "
                                            "one) and list the unit keys recruitable there")
    rc.add_argument("--close-list", action="store_true", help="then close the units list (for screenshots)")
    rc.add_argument("--cqi", type=int, help="the general's character cqi (= the N of character_row_N)")
    rs = sub.add_parser("research", help="queue a technology by its key (tries each tab of the technology panel)")
    rs.add_argument("tech"); rs.add_argument("--keep-open", action="store_true", help="leave the panel open")
    ra = sub.add_parser("raise-army", help="raise a new army in a province you own; prints the new general's cqi and units")
    ra.add_argument("province", help="province key, e.g. emp_narbonensis (row_entry_<key> in the Provinces list)")
    ra.add_argument("--candidate", type=int, default=0, help="which general candidate, from 0")
    ra.add_argument("--bodyguard", type=int, default=1, help="which bodyguard card, from 1 (DeI asks for one)")
    f = sub.add_parser("factions", help="factions with land, or one"); f.add_argument("name", nargs="?")
    sub.add_parser("panels", help="shown top-level panels and their buttons")
    a = sub.add_parser("autoclick", help="set auto-click rules: a preset name (%s), rules text, or --clear" % ", ".join(PRESETS))
    a.add_argument("rules", nargs="?"); a.add_argument("--clear", action="store_true")
    e = sub.add_parser("end-turn", help="end the turn and wait for the next player turn")
    e.add_argument("--no-wait", action="store_true"); e.add_argument("--timeout", type=float, default=900)
    e.add_argument("--stall", type=float, default=90, help="report the screen if one faction's turn takes longer")
    wt = sub.add_parser("wait-turn", help="wait until it is the player's turn without ending the turn")
    wt.add_argument("--timeout", type=float, default=900); wt.add_argument("--stall", type=float, default=90)
    sh = sub.add_parser("screenshot", help="PNG of the game window (968 px wide unless --full or --crop)")
    sh.add_argument("out", nargs="?"); sh.add_argument("-o", "--out", dest="out_opt", metavar="OUT", help="same as the first argument")
    sh.add_argument("--full", action="store_true", help="the window's own size")
    sh.add_argument("--no-tooltip", action="store_true", help="first move the mouse to the title bar, so no tooltip shows")
    sh.add_argument("--crop", type=int, nargs=4, metavar=("LEFT", "TOP", "WIDTH", "HEIGHT"),
                    help="a part of the window at full size, window pixels (title bar included)")
    k = sub.add_parser("key", help="post a key to the game window"); k.add_argument("vk", nargs="?", default="0x1B",
                                                                                   help="virtual key code, default Esc (on the map with no popup open, Esc opens the game menu)")
    pc = sub.add_parser("post-click", help="posted click at client pixel x y, or (--id) at a component once it is shown")
    pc.add_argument("x", type=int, nargs="?"); pc.add_argument("y", type=int, nargs="?")
    pc.add_argument("--id", help="component id: waits until shown, clicks its centre"); pc.add_argument("--ctx")
    pc.add_argument("--timeout", type=float, default=30)
    pc.add_argument("--right", action="store_true", help="right mouse button")
    pc.add_argument("--double", action="store_true", help="double click (custom battle roster: adds the unit)")
    pc.add_argument("--nth", type=int, default=1, help="with --id: the Nth shown component with that id (from 1)")
    pw = sub.add_parser("post-wheel", help="posted mouse wheel at client pixel x y (battle: + zooms in to that point)")
    pw.add_argument("x", type=int); pw.add_argument("y", type=int)
    pw.add_argument("notches", type=int, nargs="?", default=5, help="+ = up / zoom in, - = down (default 5)")
    pd = sub.add_parser("post-drag", help="posted mouse drag between client pixels (right button by default)")
    for a in ("x1", "y1", "x2", "y2"):
        pd.add_argument(a, type=int)
    pd.add_argument("--left", action="store_true", help="left button instead of right")
    bt = sub.add_parser("battle", help="campaign battles: hide/show the UI, camera zoom, battle speed (for screenshots)")
    bt.add_argument("action", choices=["deploy", "start", "hide", "show", "camera", "zoom", "look", "units", "speed"],
                    help="deploy: wait for the battle to load and press Start deployment in the weather box if it "
                         "shows; start: the same, then Start Battle; hide/show the UI (advisor "
                         "too); camera: where it is; zoom F: F times as far from what it "
                         "looks at (0.5 = twice as close); look REF: camera on a unit (REF from units, e.g. 1/1/3); "
                         "units: every unit (ref, unit key, men, position); speed X: 1 normal, 0.05 almost still")
    bt.add_argument("value", nargs="?", help="zoom factor, unit ref (look) or speed")
    bt.add_argument("--secs", type=float, default=0.5, help="zoom/look: camera move time in seconds")
    bt.add_argument("--min-height", type=float, default=1, help="zoom/look: lowest camera height in metres (default "
                    "1; the game's own limit is higher)")
    bt.add_argument("--dist", type=float, default=30, help="look: metres from the unit (default 30)")
    bt.add_argument("--rise", type=float, default=0.35, help="look: camera height above the unit as a share of dist")
    hv = sub.add_parser("hover", help="move the real mouse over a UI component and wait (tooltips for a screenshot)")
    hv.add_argument("id"); hv.add_argument("--ctx"); hv.add_argument("--wait", type=float, default=2.5)
    si = sub.add_parser("skip-intro", help="press Esc while the campaign intro shows")
    si.add_argument("--max", type=int, default=10); si.add_argument("--delay", type=float, default=5)
    sub.add_parser("gui", help="open the desktop window")
    tr = sub.add_parser("testrun", help="unattended test run: new campaign(s) as faction(s), N end turns each")
    tr.add_argument("--mods", default="Vanilla", help="Vanilla, \"DeI (data folder)\" or \"DeI (Steam)\"")
    tr.add_argument("--campaign", help="campaign label or menu button id (default: all)")
    tr.add_argument("--faction", help="faction key (default: all playable)")
    tr.add_argument("--turns", type=int, default=1); tr.add_argument("--save-every", type=int, default=0, help="save every N turns (0 = off)")
    tr.add_argument("--map-every", type=int, default=0, help="world map screenshot without fog every N turns (0 = off)")
    tr.add_argument("--legio", type=int, default=0, help="Legio Invicta: your faction N times stronger (1000, or a pack "
                    "built with tools\\build_legio_invicta.ps1 -Times N); 0 = off")
    rf = sub.add_parser("read-factions", help="read the playable factions of every campaign from the main menu")
    rf.add_argument("--mods", default="Vanilla")
    sub.add_parser("mods", help="mod list in user.script.txt")
    for name, h in (("enable", "add a pack to the mod list (first line; one already there keeps its place). The "
                               "file before it is copied to user.script.txt.bak_rome2bridge; quit does not undo it: use disable"),
                    ("disable", "remove a pack from the mod list (copy of the file before it: user.script.txt.bak_rome2bridge)")):
        x = sub.add_parser(name, help=h); x.add_argument("pack", nargs="?", default="@rome2_bridge.pack")
    rp = sub.add_parser("replace", help="put a pack in another one's place in the mod list (same load order); copy "
                                        "of the file before it: user.script.txt.bak_rome2bridge")
    rp.add_argument("old"); rp.add_argument("new")
    ins = sub.add_parser("install", help="copy a pack into the game's data folder"); ins.add_argument("path")
    un = sub.add_parser("uninstall", help="delete a pack from the data folder"); un.add_argument("name", nargs="?", default="@rome2_bridge.pack")

    args = p.parse_args(argv)
    if args.game:
        from .config import game_key
        os.environ["ROME2BRIDGE_GAME"] = game_key(args.game)
    cfg = load_config(args.config)
    if args.cmd == "config":
        return out(cfg.as_dict())
    b = Bridge(cfg)
    cmd = args.cmd
    if cmd == "status":
        return out(b.status())
    if cmd == "start":
        line = b.start(campaign=args.campaign, save=args.save, check_steam=not args.no_steam_check, menu=args.menu,
                       windowed=not args.keep_display, difficulty=args.difficulty,
                       mod_list=open(args.mod_list, encoding="utf-8-sig").read().splitlines() if args.mod_list else None,
                       keep_reshade=args.keep_reshade, force=args.force)
        r = {"launched": line, "display": b.display, "autosave": b.save_note, "reshade": b.reshade_note,
             "lock": b.lock_note,
             "auto_click": "cleared; for unattended end turns set them now: autoclick test"}
        if b.difficulty_note:
            r["difficulty_set"] = b.difficulty_note
        r["mods"] = b.mods() if b.mod_list_used is None else b.mod_list_used
        if b.mod_list_used is not None:
            r["mod_list"] = "this run's list; quit puts yours back"
        if b.mod_list_problems:
            r["mod_warning"] = b.mod_list_problems
            for p in b.mod_list_problems:
                print("WARNING: " + p, file=sys.stderr, flush=True)
        if b.pack_problems:
            r["warning"] = "the bridge will not run: " + "; ".join(b.pack_problems)
            print("WARNING: " + r["warning"], file=sys.stderr, flush=True)  # at once, not after the whole wait
        if not args.no_wait and not args.menu:
            r.update(b.wait_bridge(args.timeout, min_ticks=1))
            if r.get("alive"):
                r["window"] = b.restore_window()
            if args.skip_intro and r.get("alive"):  # wait_bridge says story_screen "shown"; skip_intro closes it
                r["intro_esc"] = b.skip_intro()
                if b.story:
                    r["story_screen"] = "closed (%s)" % b.story
        b.wait_restore()  # take the startup line out of user.script.txt before this process ends
        return out(r)
    if cmd == "wait":
        return out(b.wait_bridge(args.timeout, player_turn=args.player_turn))
    if cmd == "lock":
        return out(b.game_lock())
    if cmd == "take-over":
        return out(b.take_over())
    if cmd == "quit":
        return out(b.quit())
    if cmd == "lua":
        code = open(args.file, encoding="utf-8").read() if args.file else args.code
        if not code:
            raise BridgeError("give Lua code or -f file")
        return out(b.lua(code, args.timeout))
    if cmd == "tree":
        return out(b.ui_tree(args.root, args.ctx, args.maxd, args.interactive, args.all, args.max))
    if cmd == "info":
        return out(b.ui_info(args.id, args.ctx))
    if cmd == "click":
        return out(b.click(args.id, args.ctx, args.force, args.press))
    if cmd == "recruitment":
        return out(b.recruitment(args.cqi, close_list=args.close_list))
    if cmd == "research":
        return out(b.research(args.tech, close=not args.keep_open))
    if cmd == "raise-army":
        return out(b.raise_army(args.province, args.candidate, args.bodyguard))
    if cmd == "factions":
        return out(b.factions(args.name))
    if cmd == "panels":
        return out(b.panels())
    if cmd == "autoclick":
        n = b.auto_click("" if args.clear else (args.rules or ""))
        return out("auto-click rules: %d line(s)" % n if n else "auto-click rules cleared")
    if cmd == "end-turn":
        return out(b.end_turn(wait=not args.no_wait, timeout=args.timeout, stall=args.stall))
    if cmd == "wait-turn":
        return out(b.wait_turn(args.timeout, args.stall))
    if cmd == "screenshot":
        path = args.out_opt or args.out
        if not path:
            raise BridgeError("give the output file: screenshot shot.png (or -o shot.png)")
        return out(b.screenshot(path, full=args.full, crop=args.crop, no_tooltip=args.no_tooltip))
    if cmd == "key":
        return out(b.post_key(int(args.vk, 0)))
    if cmd == "post-click":
        if args.id:
            return out(b.post_click_id(args.id, args.ctx, args.timeout, right=args.right, double=args.double,
                                       nth=args.nth))
        if args.x is None or args.y is None:
            raise BridgeError("give x y, or --id")
        if args.nth != 1:
            raise BridgeError("--nth needs --id")
        return out(b.post_click(args.x, args.y, right=args.right, double=args.double))
    if cmd == "post-wheel":
        return out(b.post_wheel(args.x, args.y, args.notches))
    if cmd == "post-drag":
        return out(b.post_drag(args.x1, args.y1, args.x2, args.y2, right=not args.left))
    if cmd == "battle":
        if args.action in ("hide", "show"):
            return out(b.battle_ui(args.action == "hide"))
        if args.action in ("deploy", "start"):
            return out(b.battle_start(args.action == "deploy"))
        if args.action == "camera":
            return out(b.battle_camera())
        if args.action == "units":
            return out(b.battle_units())
        if args.value is None:
            raise BridgeError("battle %s needs a value" % args.action)
        if args.action == "look":
            return out(b.battle_look(args.value, args.dist, args.rise, args.secs, args.min_height))
        try:
            v = float(args.value)
        except ValueError:
            raise BridgeError("battle %s needs a number" % args.action)
        if args.action == "zoom":
            return out(b.battle_zoom(v, args.secs, args.min_height))
        return out(b.battle_speed(v))
    if cmd == "hover":
        return out(b.hover(args.id, args.ctx, args.wait))
    if cmd == "skip-intro":
        return out({"esc_presses": b.skip_intro(args.max, args.delay)})
    if cmd == "gui":
        from .gui import main as gui_main
        return gui_main()
    if cmd in ("testrun", "read-factions"):
        from .testrun import Runner, load_factions
        r = Runner(b)
        if cmd == "read-factions":
            r.read_factions(args.mods); return 0
        data = load_factions(args.mods)
        if not data:
            raise BridgeError("no faction list for %s: run read-factions first" % args.mods)
        t = [(btn, c["label"], g, f) for btn, c in data.items() if c.get("groups")
             if not args.campaign or args.campaign in (btn, c["label"])
             for g, gd in c["groups"].items() for f in gd["factions"] if not args.faction or f == args.faction]
        if not t:
            raise BridgeError("nothing matches --campaign/--faction")
        return out(r.run(args.mods, t, args.turns, args.save_every, args.map_every, super_soldiers=args.legio))
    if cmd == "mods":
        for p in b.mod_problems():
            print("WARNING: " + p, file=sys.stderr, flush=True)
        return out(b.mods())
    if cmd == "enable":
        return out(b.set_pack_enabled(args.pack, True))
    if cmd == "disable":
        return out(b.set_pack_enabled(args.pack, False))
    if cmd == "replace":
        return out(b.replace_pack(args.old, args.new))
    if cmd == "install":
        return out(b.install_pack(args.path))
    if cmd == "uninstall":
        return out(b.uninstall_pack(args.name))


if __name__ == "__main__":
    try:
        main()
    except BridgeError as e:
        print("error: %s" % e, file=sys.stderr)
        sys.exit(1)
