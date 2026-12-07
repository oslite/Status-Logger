#!/usr/bin/env python3
# ─────────────────────────────────────────────
#  Discord Status Logger  —  with Webhook Logs
#  Context : Windows / Linux / macOS · Python 3.8+
#  Arch    : WebSocket (Discord GW v10) + urllib webhook push
#  Deps    : websocket-client
# ─────────────────────────────────────────────

import json
import os
import sys
import time
import random
import signal
import threading
import urllib.request
import urllib.error
from datetime import datetime, timezone

import websocket


# ── ANSI ────────────────────────────────────────────────────────────────────

ansiok = False


def enableansi():
    global ansiok
    if sys.platform != "win32":
        ansiok = True
        return
    try:
        import ctypes, ctypes.wintypes as wt
        kernel = ctypes.windll.kernel32
        for hid in (-11, -12):
            h = kernel.GetStdHandle(hid)
            if not h or h == wt.HANDLE(-1).value:
                continue
            mode = wt.DWORD()
            if not kernel.GetConsoleMode(h, ctypes.byref(mode)):
                continue
            if kernel.SetConsoleMode(h, mode.value | 0x0001 | 0x0004):
                ansiok = True
                return
    except Exception:
        pass
    if sys.stdout.isatty():
        ansiok = True


enableansi()


def _c(s):    return s if ansiok else ""
def grey():   return _c("\033[38;2;128;132;142m")
def green():  return _c("\033[38;2;35;165;90m")
def yellow(): return _c("\033[38;2;240;178;50m")
def red():    return _c("\033[38;2;242;63;67m")
def reset():  return _c("\033[0m")


# ── CONFIG ───────────────────────────────────────────────────────────────────

GATEWAY = "wss://gateway.discord.gg/?v=10&encoding=json"
LOGDIR  = "logs"

STATUS_COLOR   = {"online": green, "idle": yellow, "dnd": red, "offline": grey}
STATUS_LABEL   = {"online": "Online", "idle": "Idle", "dnd": "DND", "offline": "Offline"}
STATUS_EMOJI   = {"online": "🟢", "idle": "🌙", "dnd": "🔴", "offline": "⚫"}
PLATFORM_LABEL = {"desktop": "Desktop", "mobile": "Phone", "web": "Web",
                  "console": "Console", "vr": "VR"}
PLATFORM_ORDER = ("desktop", "mobile", "web", "console", "vr")
STATUS_PRIO    = {"dnd": 3, "online": 2, "idle": 1, "offline": 0}

EMBED_COLOR = {"online": 0x23A55A, "idle": 0xF0B232, "dnd": 0xF23F43, "offline": 0x80848E}

KEEPALIVE_INTERVAL = 600   # seconds

token       = ""
targets     = {}      # uid -> display name
lastseen    = {}      # uid -> {"status": str|None, "clientstatus": dict, "profile": dict}
                      # status=None means "not yet seen this session"
webhook_url = ""
wsapp       = None
_backoff    = 5
_hb_stop    = None    # threading.Event — signals current heartbeat thread to exit


# ── UTILS ────────────────────────────────────────────────────────────────────

def clear():
    os.system("cls" if sys.platform == "win32" else "clear")


def blurtoken(t):
    if len(t) <= 8:
        return "*" * len(t)
    return t[:4] + "*" * (len(t) - 8) + t[-4:]


def nowts():
    return datetime.now().strftime("%H:%M")


def safeprint(colored, plain=""):
    try:
        print(colored)
    except Exception:
        try:
            print(plain or colored)
        except Exception:
            pass


def log(msg, tag=None, status=None):
    ts = nowts()
    if tag:
        fn    = STATUS_COLOR.get(status, grey)
        inner = tag[1:-1]
        rest  = msg[len(tag):]
        col   = f"{grey()}[{reset()}{fn()}{inner}{reset()}{grey()}]{reset()}{grey()}{rest}{reset()}"
        safeprint(f"{grey()}[{ts}]{reset()} {col}", f"[{ts}] {msg}")
    else:
        safeprint(f"{grey()}[{ts}] {msg}{reset()}", f"[{ts}] {msg}")


# ── WEBHOOK ──────────────────────────────────────────────────────────────────

def _send_webhook(payload: dict, retries: int = 3):
    """Fire-and-forget webhook POST on a daemon thread. Handles 429 retry_after."""
    if not webhook_url:
        return

    def _do():
        body = json.dumps(payload).encode("utf-8")
        for attempt in range(1, retries + 1):
            try:
                req = urllib.request.Request(
                    webhook_url,
                    data=body,
                    headers={"Content-Type": "application/json",
                             "User-Agent":    "DiscordStatusLogger/1.0"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    code = resp.getcode()
                    if code in (200, 204):
                        return
                    if code == 429:
                        wait = json.loads(resp.read()).get("retry_after", 2)
                        time.sleep(wait)
                    else:
                        log(f"[!]  Webhook HTTP {code}", tag="[!]", status="offline")
                        return
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    try:
                        wait = json.loads(e.read()).get("retry_after", 2)
                    except Exception:
                        wait = 2
                    time.sleep(wait)
                else:
                    log(f"[!]  Webhook error {e.code}: {e.reason}", tag="[!]", status="offline")
                    return
            except Exception as exc:
                if attempt < retries:
                    time.sleep(2)
                else:
                    log(f"[!]  Webhook failed after {retries} attempts: {exc}",
                        tag="[!]", status="offline")

    threading.Thread(target=_do, daemon=True).start()


def _fmt_cs_breakdown(cs: dict) -> str:
    """
    Render per-device status lines, e.g.:
        🖥️ Desktop — Online
        📱 Phone   — Idle
    Returns "—" when cs is empty (fully offline).
    """
    PLATFORM_ICON = {
        "desktop": "🖥️", "mobile": "📱", "web": "🌐",
        "console": "🎮", "vr":     "🥽",
    }
    lines = []
    for p in PLATFORM_ORDER:
        if p not in cs:
            continue
        icon  = PLATFORM_ICON.get(p, "•")
        label = PLATFORM_LABEL.get(p, p.capitalize())
        slabel = STATUS_LABEL.get(cs[p], cs[p].capitalize())
        lines.append(f"{icon} {label} — {slabel}")
    return "\n".join(lines) if lines else "—"


def _fmt_platform_diff(oldcs: dict, newcs: dict) -> str:
    """
    One-line summary of what changed in client_status, e.g.:
        +📱 Phone  |  🖥️ Desktop: Online → Idle
    Returns "" when nothing changed (shouldn't be called then, but safe).
    """
    PLATFORM_ICON = {
        "desktop": "🖥️", "mobile": "📱", "web": "🌐",
        "console": "🎮", "vr":     "🥽",
    }
    parts = []
    all_platforms = set(oldcs) | set(newcs)
    for p in PLATFORM_ORDER:
        if p not in all_platforms:
            continue
        icon  = PLATFORM_ICON.get(p, "•")
        plabel = PLATFORM_LABEL.get(p, p.capitalize())
        if p not in oldcs and p in newcs:
            parts.append(f"+{icon} {plabel}")
        elif p in oldcs and p not in newcs:
            parts.append(f"-{icon} {plabel}")
        elif oldcs.get(p) != newcs.get(p):
            os_ = STATUS_LABEL.get(oldcs[p], oldcs[p].capitalize())
            ns_ = STATUS_LABEL.get(newcs[p], newcs[p].capitalize())
            parts.append(f"{icon} {plabel}: {os_} → {ns_}")
    return "  |  ".join(parts) if parts else ""


def webhook_status(uid: str, name: str, newstatus: str, oldstatus: str | None,
                   platforms: str, oldcs: dict | None = None, newcs: dict | None = None):
    emoji  = STATUS_EMOJI.get(newstatus, "⚫")
    color  = EMBED_COLOR.get(newstatus, 0x80848E)
    label  = STATUS_LABEL.get(newstatus, newstatus.capitalize())
    old_lb = STATUS_LABEL.get(oldstatus, oldstatus.capitalize()) if oldstatus else "—"

    # overall status line — show arrow only when it actually changed
    if oldstatus and oldstatus != newstatus:
        desc = f"**Status:** {old_lb} → **{label}**"
    else:
        desc = f"**Status:** {label}"

    fields = []

    # platform diff line — what specifically changed
    if oldcs is not None and newcs is not None:
        diff = _fmt_platform_diff(oldcs, newcs)
        if diff:
            fields.append({"name": "Change", "value": diff, "inline": False})

    # per-device breakdown
    breakdown = _fmt_cs_breakdown(newcs or {})
    fields.append({"name": "Devices", "value": breakdown, "inline": True})
    fields.append({"name": "User ID", "value": f"`{uid}`", "inline": True})

    embed = {
        "title":       f"{emoji}  {name}",
        "description": desc,
        "color":       color,
        "fields":      fields,
        "footer":      {"text": "Discord Status Logger"},
        "timestamp":   datetime.now(timezone.utc).isoformat(),
    }
    _send_webhook({"embeds": [embed]})


def webhook_profile(uid: str, name: str, field: str, oldval: str, newval: str):
    ovs = f"`{oldval}`" if oldval else "*(empty)*"
    nvs = f"`{newval}`" if newval else "*(empty)*"
    embed = {
        "title":       f"✏️  Profile update — {name}",
        "description": f"**{friendlyfield(field)}** changed",
        "color":       0x5865F2,
        "fields": [
            {"name": "Before",  "value": ovs,       "inline": True},
            {"name": "After",   "value": nvs,        "inline": True},
            {"name": "User ID", "value": f"`{uid}`", "inline": False},
        ],
        "footer":    {"text": "Discord Status Logger"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    _send_webhook({"embeds": [embed]})


def webhook_info(msg: str):
    _send_webhook({"content": f"ℹ️  {msg}"})


def _keepalive_loop():
    while True:
        time.sleep(KEEPALIVE_INTERVAL)
        if not webhook_url:
            continue
        watching = ", ".join(targets.values()) if targets else "—"
        now_str  = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        embed = {
            "title":       "💓  Logger heartbeat",
            "description": "Still connected and watching.",
            "color":       0x2B2D31,
            "fields": [
                {"name": "Watching", "value": watching,                      "inline": False},
                {"name": "Time",     "value": f"`{now_str}`",                "inline": True},
                {"name": "Interval", "value": f"`{KEEPALIVE_INTERVAL}s`",    "inline": True},
            ],
            "footer":    {"text": "Discord Status Logger — keepalive"},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        _send_webhook({"embeds": [embed]})


def start_keepalive():
    if not webhook_url:
        return
    threading.Thread(target=_keepalive_loop, daemon=True).start()


# ── JSON LOGGING ─────────────────────────────────────────────────────────────

def writejson(uid, entry):
    os.makedirs(LOGDIR, exist_ok=True)
    path = os.path.join(LOGDIR, f"{uid}.json")
    data = {"uid": uid, "name": targets.get(uid, uid), "history": []}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            pass
    data["history"].append(entry)
    data["lastupdated"] = entry["time"]
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


# ── PROFILE HELPERS ───────────────────────────────────────────────────────────

def extractprofile(user):
    return {
        "globalname": user.get("global_name") or "",
        "username":   user.get("username")    or "",
        "bio":        user.get("bio")         or "",
        "pronouns":   user.get("pronouns")    or "",
    }


def profilediff(old, new):
    return [(k, old.get(k, ""), new.get(k, ""))
            for k in ("globalname", "username", "bio", "pronouns")
            if old.get(k, "") != new.get(k, "")]


def friendlyfield(key):
    return {"globalname": "Name", "username": "Username",
            "bio": "Bio", "pronouns": "Pronouns"}.get(key, key.capitalize())


# ── PRESENCE HELPERS ──────────────────────────────────────────────────────────

def dominantstatus(blob):
    """
    Return the highest-priority status across all active clients.

    Discord sends PRESENCE_UPDATE in two shapes:
      A) user is on at least one device:
           "status": "<overall>",  "client_status": {"desktop": "online", ...}
      B) user just went fully offline:
           "status": "offline",    "client_status": {}   ← key may be absent entirely

    blob["status"] is always the ground-truth summary; we use client_status only
    to find a higher-priority active-device status than the top-level field already
    says (e.g. dnd on desktop while overall shows online).
    """
    cs   = blob.get("client_status") or {}
    best = blob.get("status", "offline")   # authoritative fallback
    for v in cs.values():
        if STATUS_PRIO.get(v, 0) > STATUS_PRIO.get(best, 0):
            best = v
    return best


def fmtplatforms(cs):
    parts = [PLATFORM_LABEL[p] for p in PLATFORM_ORDER if p in cs]
    return " * ".join(parts) if parts else "—"


def buildtag(status):
    return {"offline": "[-]", "dnd": "[~]", "idle": "[*]"}.get(status, "[+]")


# ── EVENT HANDLERS ────────────────────────────────────────────────────────────

def updateuser(uid, blob):
    newstatus = dominantstatus(blob)
    # client_status key may be absent on a full offline event — treat as {}
    newcs     = dict(blob.get("client_status") or {})
    slot      = lastseen.setdefault(uid, {"status": None, "clientstatus": {}, "profile": {}})
    oldstatus = slot["status"]          # None = not yet seen this session
    oldcs     = dict(slot["clientstatus"])  # snapshot before mutation for diff

    # Dedup: skip only when BOTH status string AND per-client dict are identical.
    # An offline event arrives with newcs={} — if oldcs was also {} but status
    # changed (e.g. idle → offline), we must NOT skip it.
    if newstatus == oldstatus and newcs == oldcs:
        return

    slot["status"]       = newstatus
    slot["clientstatus"] = newcs
    tag       = buildtag(newstatus)
    platforms = fmtplatforms(newcs)

    log(f"{tag}  {targets[uid]}: {STATUS_LABEL.get(newstatus, newstatus.capitalize())}"
        f" | {platforms}", tag=tag, status=newstatus)

    writejson(uid, {
        "time":         datetime.now(timezone.utc).isoformat(),
        "event":        "status",
        "status":       newstatus,
        "clientstatus": newcs,
        "platforms":    platforms,
    })

    webhook_status(uid, targets[uid], newstatus, oldstatus, platforms,
                   oldcs=oldcs, newcs=newcs)


def updateprofile(uid, user):
    newprofile = extractprofile(user)
    slot       = lastseen.setdefault(uid, {"status": None, "clientstatus": {}, "profile": {}})
    changes    = profilediff(slot.get("profile", {}), newprofile)
    if not changes:
        return

    slot["profile"] = newprofile

    if targets.get(uid) == uid:
        newname = newprofile.get("globalname") or newprofile.get("username") or uid
        if newname != uid:
            targets[uid] = newname
            log(f"[i]  Auto-labelled {uid} -> {newname}", tag="[i]", status="online")

    for field, ov, nv in changes:
        ovs = f'"{ov}"' if ov else "(empty)"
        nvs = f'"{nv}"' if nv else "(empty)"
        log(f"[i]  {targets.get(uid, uid)}: {friendlyfield(field)} changed"
            f"  {ovs} -> {nvs}", tag="[i]", status="online")
        writejson(uid, {
            "time":   datetime.now(timezone.utc).isoformat(),
            "event":  "profile",
            "field":  field,
            "oldval": ov,
            "newval": nv,
        })
        webhook_profile(uid, targets.get(uid, uid), field, ov, nv)


# ── GATEWAY ───────────────────────────────────────────────────────────────────

def heartbeatloop(ws, intervalms, stop_event: threading.Event):
    """
    Send op-1 heartbeats on the given interval.
    Exits cleanly when stop_event is set (i.e. when the socket this thread
    was started for closes) so stale threads don't pile up across reconnects.
    """
    # jitter: Discord asks for a randomised first beat
    if stop_event.wait(timeout=intervalms / 1000 * random.uniform(0.0, 1.0)):
        return
    while not stop_event.is_set():
        try:
            ws.send(json.dumps({"op": 1, "d": None}))
        except Exception:
            break
        if stop_event.wait(timeout=intervalms / 1000):
            break


def identify():
    return json.dumps({
        "op": 2,
        "d": {
            "token": token,
            "capabilities": 30717,
            "properties": {
                "os":                       "Windows",
                "browser":                  "Discord Client",
                "device":                   "",
                "system_locale":            "en-US",
                "browser_user_agent":       (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "discord/1.0.9163 Chrome/124.0.6367.243 "
                    "Electron/30.4.0 Safari/537.36"
                ),
                "browser_version":          "30.4.0",
                "os_version":               "10",
                "referrer":                 "",
                "referring_domain":         "",
                "referrer_current":         "",
                "referring_domain_current": "",
                "release_channel":          "stable",
                "client_build_number":      350396,
                "client_event_source":      None,
                "design_id":                0,
            },
            "presence":     {"status": "online", "since": 0, "activities": [], "afk": False},
            "compress":     False,
            "client_state": {
                "guild_versions":               {},
                "highest_last_message_id":      "0",
                "read_state_version":           0,
                "user_guild_settings_version":  -1,
                "user_settings_version":        -1,
                "private_channels_version":     "0",
                "api_code_version":             0,
            },
        },
    })


def onmessage(ws, raw):
    global _backoff, _hb_stop
    try:
        msg = json.loads(raw)
    except Exception:
        return

    op   = msg.get("op")
    t    = msg.get("t")
    data = msg.get("d") or {}

    if op == 10:
        interval = data.get("heartbeat_interval", 41250)
        # kill any heartbeat thread from a previous connection on this wsapp
        if _hb_stop:
            _hb_stop.set()
        _hb_stop = threading.Event()
        threading.Thread(
            target=heartbeatloop,
            args=(ws, interval, _hb_stop),
            daemon=True,
        ).start()
        ws.send(identify())
        _backoff = 5

    elif op == 1:
        # server-initiated heartbeat request
        try:
            ws.send(json.dumps({"op": 1, "d": None}))
        except Exception:
            pass

    elif op == 7:
        log("[*]  Discord requested reconnect", tag="[*]", status="offline")
        if _hb_stop:
            _hb_stop.set()
        ws.close()

    elif op == 9:
        log("[!]  Invalid session", tag="[!]", status="offline")
        if not bool(data):
            time.sleep(5)
            ws.send(identify())
        else:
            if _hb_stop:
                _hb_stop.set()
            ws.close()

    elif op == 0:
        if t == "READY":
            msg_text = "Connected — waiting for presences..."
            log(f"[*]  {msg_text}", tag="[*]", status="online")
            webhook_info(msg_text)

        elif t == "READY_SUPPLEMENTAL":
            # Track which targets we actually received a presence for.
            # lastseen slots are initialised with status=None so we can
            # distinguish "pre-populated sentinel" from "actually seen".
            seen_now: set[str] = set()

            mp = data.get("merged_presences") or {}

            # Friends list — primary source for DM-only friends
            for blob in mp.get("friends", []):
                uid = blob.get("user_id", "")
                if uid in targets:
                    updateuser(uid, blob)
                    seen_now.add(uid)
                    u = blob.get("user") or {}
                    if u:
                        updateprofile(uid, u)

            # Guild members — catch targets who share a server but aren't friends
            for glist in mp.get("guilds", []):
                for blob in glist:
                    uid = blob.get("user_id", "")
                    if uid in targets and uid not in seen_now:
                        updateuser(uid, blob)
                        seen_now.add(uid)

            # Warn for targets we got nothing for at all
            for uid, name in targets.items():
                if uid not in seen_now:
                    warn = f"{name} not visible (not a friend or not sharing status)"
                    log(f"[!]  {warn}", tag="[!]", status="offline")
                    webhook_info(f"⚠️  {warn}")

        elif t == "PRESENCE_UPDATE":
            uid = data.get("user", {}).get("id", "")
            if uid in targets:
                updateuser(uid, data)
                u = data.get("user") or {}
                if u:
                    updateprofile(uid, u)

        elif t == "USER_UPDATE":
            uid = data.get("id", "")
            if uid in targets:
                updateprofile(uid, data)

        elif t == "RELATIONSHIP_UPDATE":
            u   = data.get("user") or {}
            uid = u.get("id", "")
            if uid in targets and u:
                updateprofile(uid, u)


def onerror(ws, err):
    log(f"[!]  WS error: {err}", tag="[!]", status="offline")


def onclose(ws, code, reason):
    global _hb_stop
    if _hb_stop:
        _hb_stop.set()
    msg_text = f"WS closed  code={code}"
    log(f"[!]  {msg_text}", tag="[!]", status="offline")
    webhook_info(f"🔌  {msg_text}")


def onopen(ws):
    log("[*]  Socket open", tag="[*]", status="online")


# ── UI ────────────────────────────────────────────────────────────────────────

def printheader():
    clear()
    safeprint(f"{yellow()}Discord Status Logger{reset()}\n")
    safeprint(f"{grey()}Token  :{reset()} {grey()}{blurtoken(token)}{reset()}")
    wh_disp = webhook_url if webhook_url else f"{grey()}(disabled){reset()}"
    safeprint(f"{grey()}Webhook:{reset()} {grey()}{wh_disp}{reset()}\n")
    safeprint(f"{green()}Watching:{reset()}")
    for uid, name in targets.items():
        safeprint(f"  {green()}+{reset()}  {name}  {grey()}({uid}){reset()}",
                  f"  +  {name}  ({uid})")
    print()


def setup():
    global token, webhook_url

    # ── Headless mode: read config from env vars (Railway / Docker / etc.) ──
    env_token   = os.environ.get("DISCORD_TOKEN", "").strip()
    env_webhook = os.environ.get("WEBHOOK_URL", "").strip()
    env_targets = os.environ.get("TARGETS", "").strip()

    if env_token:
        token       = env_token
        webhook_url = env_webhook

        # TARGETS format: "uid1:Name1,uid2:Name2,uid3"
        if not env_targets:
            print("DISCORD_TOKEN set but TARGETS is empty. Exiting.")
            sys.exit(1)
        for entry in env_targets.split(","):
            entry = entry.strip()
            if not entry:
                continue
            if ":" in entry:
                uid, name = entry.split(":", 1)
            else:
                uid, name = entry, entry
            uid  = uid.strip()
            name = name.strip()
            targets[uid]  = name
            lastseen[uid] = {"status": None, "clientstatus": {}, "profile": {}}
            safeprint(f"  {green()}+{reset()}  {name}  {grey()}({uid}){reset()}",
                      f"  +  {name}  ({uid})")
        if not targets:
            print("No valid targets parsed from TARGETS env. Exiting.")
            sys.exit(1)
        return

    # ── Interactive mode: original terminal prompts ──
    clear()
    safeprint(f"{yellow()}Discord Status Logger{reset()}\n")

    sys.stdout.write(f"{grey()}Token  :{reset()} ")
    sys.stdout.flush()
    token = input().strip()
    if not token:
        print("No token. Exiting.")
        sys.exit(1)

    sys.stdout.write(f"{grey()}Webhook:{reset()} {grey()}(leave blank to disable){reset()} ")
    sys.stdout.flush()
    webhook_url = input().strip()

    clear()
    safeprint(f"{yellow()}Discord Status Logger{reset()}\n")
    safeprint(f"{grey()}Token  :{reset()} {grey()}{blurtoken(token)}{reset()}")
    wh_disp = webhook_url if webhook_url else f"{grey()}(disabled){reset()}"
    safeprint(f"{grey()}Webhook:{reset()} {grey()}{wh_disp}{reset()}\n")

    safeprint(f"\n{yellow()}Add targets to watch{reset()}")
    safeprint(f"{grey()}Enter one per line:  <user_id> <display_name>{reset()}")
    safeprint(f"{grey()}Empty line when done.{reset()}\n")

    while True:
        try:
            sys.stdout.write(f"{grey()}>{reset()} ")
            sys.stdout.flush()
            line = input().strip()
        except EOFError:
            break
        if not line:
            break
        parts = line.split(None, 1)
        uid   = parts[0]
        name  = parts[1] if len(parts) > 1 else uid
        targets[uid]  = name
        lastseen[uid] = {"status": None, "clientstatus": {}, "profile": {}}
        safeprint(f"  {green()}+{reset()}  {name}  {grey()}({uid}){reset()}",
                  f"  +  {name}  ({uid})")

    if not targets:
        safeprint(f"{red()}Nothing added. Exiting.{reset()}")
        sys.exit(1)
    clear()


# ── ENTRY POINT ───────────────────────────────────────────────────────────────

def shutdown(sig, frame):
    global _hb_stop
    log("[*]  Shutting down", tag="[*]", status="offline")
    webhook_info("🛑  Logger shutting down.")
    if _hb_stop:
        _hb_stop.set()
    if wsapp:
        wsapp.close()
    sys.exit(0)


def main():
    global wsapp, _backoff
    setup()
    signal.signal(signal.SIGINT,  shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    printheader()
    log(f"[*]  Watching: {', '.join(targets.values())}", tag="[*]", status="online")
    if webhook_url:
        webhook_info(f"👀  Logger started — watching: {', '.join(targets.values())}")
        start_keepalive()
    while True:
        wsapp = websocket.WebSocketApp(
            GATEWAY,
            on_open=onopen,
            on_message=onmessage,
            on_error=onerror,
            on_close=onclose,
        )
        wsapp.run_forever(ping_interval=0)
        delay    = min(_backoff, 60) * random.uniform(0.8, 1.2)
        _backoff = min(_backoff * 2, 60)
        log(f"[*]  Reconnecting in {delay:.1f}s...", tag="[*]", status="offline")
        time.sleep(delay)


if __name__ == "__main__":
    main()
