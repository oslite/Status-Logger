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


AnsiEnabled = False


def EnableAnsi():
    global AnsiEnabled
    if sys.platform != "win32":
        AnsiEnabled = True
        return
    try:
        import ctypes, ctypes.wintypes as wt
        Kernel = ctypes.windll.kernel32
        for Hid in (-11, -12):
            Handle = Kernel.GetStdHandle(Hid)
            if not Handle or Handle == wt.HANDLE(-1).value:
                continue
            Mode = wt.DWORD()
            if not Kernel.GetConsoleMode(Handle, ctypes.byref(Mode)):
                continue
            if Kernel.SetConsoleMode(Handle, Mode.value | 0x0001 | 0x0004):
                AnsiEnabled = True
                return
    except Exception:
        pass
    if sys.stdout.isatty():
        AnsiEnabled = True


EnableAnsi()


def Esc(Value):    return Value if AnsiEnabled else ""
def Grey():        return Esc("\033[38;2;128;132;142m")
def Green():       return Esc("\033[38;2;35;165;90m")
def Yellow():      return Esc("\033[38;2;240;178;50m")
def Red():         return Esc("\033[38;2;242;63;67m")
def Reset():       return Esc("\033[0m")


GATEWAY = "wss://gateway.discord.gg/?v=10&encoding=json"
LOGDIR  = "logs"

StatusColor    = {"online": Green, "idle": Yellow, "dnd": Red, "offline": Grey}
StatusLabel    = {"online": "Online", "idle": "Idle", "dnd": "DND", "offline": "Offline"}
PlatformLabel  = {"desktop": "Desktop", "mobile": "Phone", "web": "Web", "console": "Console", "vr": "VR"}
PlatformOrder  = ("desktop", "mobile", "web", "console", "vr")
StatusPriority = {"dnd": 3, "online": 2, "idle": 1, "offline": 0}
EmbedColor     = {"online": 0x23A55A, "idle": 0xF0B232, "dnd": 0xF23F43, "offline": 0x80848E}

Token         = ""
Targets       = {}
LastSeen      = {}
WebhookUrl    = ""
WsApp         = None
Backoff       = 5
HeartbeatStop = None
MobileMode    = False
SelfAfk       = True
SelfAfkSince  = int(time.time() * 1000)


def ClearScreen():
    os.system("cls" if sys.platform == "win32" else "clear")


def BlurToken(Raw):
    if len(Raw) <= 8:
        return "*" * len(Raw)
    return Raw[:4] + "*" * (len(Raw) - 8) + Raw[-4:]


def Timestamp():
    return datetime.now().strftime("%H:%M")


def SafePrint(Colored, Plain=""):
    try:
        print(Colored)
    except Exception:
        try:
            print(Plain or Colored)
        except Exception:
            pass


def Log(Message, Tag=None, Status=None):
    Ts = Timestamp()
    if Tag:
        ColorFn = StatusColor.get(Status, Grey)
        Inner   = Tag[1:-1]
        Rest    = Message[len(Tag):]
        Line    = f"{Grey()}[{Reset()}{ColorFn()}{Inner}{Reset()}{Grey()}]{Reset()}{Grey()}{Rest}{Reset()}"
        SafePrint(f"{Grey()}[{Ts}]{Reset()} {Line}", f"[{Ts}] {Message}")
    else:
        SafePrint(f"{Grey()}[{Ts}] {Message}{Reset()}", f"[{Ts}] {Message}")


def FriendlyField(Key):
    return {"globalname": "Name", "username": "Username", "bio": "Bio", "pronouns": "Pronouns"}.get(Key, Key.capitalize())


def SendWebhook(Payload, Retries=3):
    if not WebhookUrl:
        return

    def Worker():
        Body = json.dumps(Payload).encode("utf-8")
        for Attempt in range(1, Retries + 1):
            try:
                Req = urllib.request.Request(
                    WebhookUrl,
                    data=Body,
                    headers={"Content-Type": "application/json", "User-Agent": "DiscordStatusLogger/1.0"},
                    method="POST",
                )
                with urllib.request.urlopen(Req, timeout=10) as Resp:
                    Code = Resp.getcode()
                    if Code in (200, 204):
                        return
                    if Code == 429:
                        Wait = json.loads(Resp.read()).get("retry_after", 2)
                        time.sleep(Wait)
                    else:
                        Log(f"[!]  Webhook HTTP {Code}", Tag="[!]", Status="offline")
                        return
            except urllib.error.HTTPError as Err:
                if Err.code == 429:
                    try:
                        Wait = json.loads(Err.read()).get("retry_after", 2)
                    except Exception:
                        Wait = 2
                    time.sleep(Wait)
                else:
                    Log(f"[!]  Webhook error {Err.code}: {Err.reason}", Tag="[!]", Status="offline")
                    return
            except Exception as Exc:
                if Attempt < Retries:
                    time.sleep(2)
                else:
                    Log(f"[!]  Webhook failed after {Retries} attempts: {Exc}", Tag="[!]", Status="offline")

    threading.Thread(target=Worker, daemon=True).start()


def FormatDeviceBreakdown(ClientStatus):
    Lines = []
    for Platform in PlatformOrder:
        if Platform not in ClientStatus:
            continue
        Label  = PlatformLabel.get(Platform, Platform.capitalize())
        SLabel = StatusLabel.get(ClientStatus[Platform], ClientStatus[Platform].capitalize())
        Lines.append(f"{Label} — {SLabel}")
    return "\n".join(Lines) if Lines else "—"


def FormatPlatformDiff(OldCs, NewCs):
    Parts = []
    AllPlatforms = set(OldCs) | set(NewCs)
    for Platform in PlatformOrder:
        if Platform not in AllPlatforms:
            continue
        Label = PlatformLabel.get(Platform, Platform.capitalize())
        if Platform not in OldCs and Platform in NewCs:
            Parts.append(f"+{Label}")
        elif Platform in OldCs and Platform not in NewCs:
            Parts.append(f"-{Label}")
        elif OldCs.get(Platform) != NewCs.get(Platform):
            OldLabel = StatusLabel.get(OldCs[Platform], OldCs[Platform].capitalize())
            NewLabel = StatusLabel.get(NewCs[Platform], NewCs[Platform].capitalize())
            Parts.append(f"{Label}: {OldLabel} → {NewLabel}")
    return "  |  ".join(Parts) if Parts else ""


def WebhookStatus(Uid, Name, NewStatus, OldStatus, Platforms, OldCs=None, NewCs=None):
    Color    = EmbedColor.get(NewStatus, 0x80848E)
    Label    = StatusLabel.get(NewStatus, NewStatus.capitalize())
    OldLabel = StatusLabel.get(OldStatus, OldStatus.capitalize()) if OldStatus else "—"
    TimeStr  = datetime.now(timezone.utc).strftime("%H:%M UTC")

    if OldStatus and OldStatus != NewStatus:
        StatusLine = f"{OldLabel} → **{Label}**"
    else:
        StatusLine = f"**{Label}**"

    Inner = [
        {"type": 10, "content": f"**{Name}**"},
        {"type": 14, "divider": True, "spacing": 1},
        {"type": 10, "content": StatusLine},
    ]

    if OldCs is not None and NewCs is not None:
        Diff = FormatPlatformDiff(OldCs, NewCs)
        if Diff:
            Inner.append({"type": 10, "content": Diff})

    Breakdown = FormatDeviceBreakdown(NewCs or {})
    if Breakdown != "—":
        Inner.append({"type": 14, "divider": True, "spacing": 1})
        Inner.append({"type": 10, "content": Breakdown})

    Inner.append({"type": 14, "divider": True, "spacing": 1})
    Inner.append({"type": 10, "content": f"-# {TimeStr} · `{Uid}`"})

    SendWebhook({
        "flags": 32768,
        "components": [{"type": 17, "accent_color": Color, "components": Inner}],
    })


def WebhookProfile(Uid, Name, Field, OldVal, NewVal):
    OldDisplay = f"`{OldVal}`" if OldVal else "*(empty)*"
    NewDisplay = f"`{NewVal}`" if NewVal else "*(empty)*"
    TimeStr    = datetime.now(timezone.utc).strftime("%H:%M UTC")

    SendWebhook({
        "flags": 32768,
        "components": [{
            "type": 17,
            "accent_color": 0x5865F2,
            "components": [
                {"type": 10, "content": f"**{Name}**"},
                {"type": 14, "divider": True, "spacing": 1},
                {"type": 10, "content": f"**{FriendlyField(Field)}**\n{OldDisplay} → {NewDisplay}"},
                {"type": 14, "divider": True, "spacing": 1},
                {"type": 10, "content": f"-# {TimeStr} · `{Uid}`"},
            ],
        }],
    })


def WebhookInfo(Message):
    SendWebhook({
        "flags": 32768,
        "components": [{
            "type": 17,
            "accent_color": 0x2B2D31,
            "components": [{"type": 10, "content": Message}],
        }],
    })



def WriteJson(Uid, Entry):
    os.makedirs(LOGDIR, exist_ok=True)
    Path = os.path.join(LOGDIR, f"{Uid}.json")
    Data = {"uid": Uid, "name": Targets.get(Uid, Uid), "history": []}
    if os.path.exists(Path):
        try:
            with open(Path, "r", encoding="utf-8") as File:
                Data = json.load(File)
        except Exception:
            pass
    Data["history"].append(Entry)
    Data["lastupdated"] = Entry["time"]
    with open(Path, "w", encoding="utf-8") as File:
        json.dump(Data, File, indent=2)


def ExtractProfile(User):
    return {
        "globalname": User.get("global_name") or "",
        "username":   User.get("username")    or "",
        "bio":        User.get("bio")         or "",
        "pronouns":   User.get("pronouns")    or "",
    }


def ProfileDiff(Old, New):
    return [(Key, Old.get(Key, ""), New.get(Key, ""))
            for Key in ("globalname", "username", "bio", "pronouns")
            if Old.get(Key, "") != New.get(Key, "")]


def DominantStatus(Blob):
    Cs   = Blob.get("client_status") or {}
    Best = Blob.get("status", "offline")
    for Value in Cs.values():
        if StatusPriority.get(Value, 0) > StatusPriority.get(Best, 0):
            Best = Value
    return Best


def FormatPlatforms(Cs):
    Parts = [PlatformLabel[P] for P in PlatformOrder if P in Cs]
    return " * ".join(Parts) if Parts else "—"


def BuildTag(Status):
    return {"offline": "[-]", "dnd": "[~]", "idle": "[*]"}.get(Status, "[+]")


def UpdateUser(Uid, Blob):
    NewStatus = DominantStatus(Blob)
    NewCs     = dict(Blob.get("client_status") or {})
    Slot      = LastSeen.setdefault(Uid, {"status": None, "clientstatus": {}, "profile": {}})
    OldStatus = Slot["status"]
    OldCs     = dict(Slot["clientstatus"])

    if NewStatus == OldStatus and NewCs == OldCs:
        return

    Slot["status"]       = NewStatus
    Slot["clientstatus"] = NewCs
    Tag       = BuildTag(NewStatus)
    Platforms = FormatPlatforms(NewCs)

    Log(f"{Tag}  {Targets[Uid]}: {StatusLabel.get(NewStatus, NewStatus.capitalize())}"
        f" | {Platforms}", Tag=Tag, Status=NewStatus)

    WriteJson(Uid, {
        "time":         datetime.now(timezone.utc).isoformat(),
        "event":        "status",
        "status":       NewStatus,
        "clientstatus": NewCs,
        "platforms":    Platforms,
    })

    WebhookStatus(Uid, Targets[Uid], NewStatus, OldStatus, Platforms, OldCs=OldCs, NewCs=NewCs)


def UpdateProfile(Uid, User):
    NewProfile = ExtractProfile(User)
    Slot       = LastSeen.setdefault(Uid, {"status": None, "clientstatus": {}, "profile": {}})
    Changes    = ProfileDiff(Slot.get("profile", {}), NewProfile)
    if not Changes:
        return

    Slot["profile"] = NewProfile

    if Targets.get(Uid) == Uid:
        NewName = NewProfile.get("globalname") or NewProfile.get("username") or Uid
        if NewName != Uid:
            Targets[Uid] = NewName
            Log(f"[i]  Auto-labelled {Uid} -> {NewName}", Tag="[i]", Status="online")

    for Field, OldVal, NewVal in Changes:
        OldDisplay = f'"{OldVal}"' if OldVal else "(empty)"
        NewDisplay = f'"{NewVal}"' if NewVal else "(empty)"
        Log(f"[i]  {Targets.get(Uid, Uid)}: {FriendlyField(Field)} changed"
            f"  {OldDisplay} -> {NewDisplay}", Tag="[i]", Status="online")
        WriteJson(Uid, {
            "time":   datetime.now(timezone.utc).isoformat(),
            "event":  "profile",
            "field":  Field,
            "oldval": OldVal,
            "newval": NewVal,
        })
        WebhookProfile(Uid, Targets.get(Uid, Uid), Field, OldVal, NewVal)


def HeartbeatLoop(Ws, IntervalMs, StopEvent):
    if StopEvent.wait(timeout=IntervalMs / 1000 * random.uniform(0.0, 1.0)):
        return
    while not StopEvent.is_set():
        try:
            Ws.send(json.dumps({"op": 1, "d": None}))
        except Exception:
            break
        if StopEvent.wait(timeout=IntervalMs / 1000):
            break


def BuildIdentify():
    if MobileMode:
        Browser   = "Discord iOS"
        UserAgent = "Discord/245.0 (iOS; 17.4; iPhone15,2)"
        OsName    = "iOS"
    else:
        Browser   = "Discord Client"
        UserAgent = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                     "AppleWebKit/537.36 (KHTML, like Gecko) "
                     "discord/1.0.9163 Chrome/124.0.6367.243 "
                     "Electron/30.4.0 Safari/537.36")
        OsName    = "Windows"

    return json.dumps({
        "op": 2,
        "d": {
            "token": Token,
            "capabilities": 30717,
            "properties": {
                "os":                       OsName,
                "browser":                  Browser,
                "device":                   "" if not MobileMode else "iPhone15,2",
                "system_locale":            "en-US",
                "browser_user_agent":       UserAgent,
                "browser_version":          "30.4.0" if not MobileMode else "245.0",
                "os_version":               "10" if not MobileMode else "17.4",
                "referrer":                 "",
                "referring_domain":         "",
                "referrer_current":         "",
                "referring_domain_current": "",
                "release_channel":          "stable",
                "client_build_number":      350396,
                "client_event_source":      None,
                "design_id":               0,
            },
            "presence": {
                "status":     "online",
                "status":     "idle" if SelfAfk else "online",
                "since":      SelfAfkSince,
                "activities": [],
                "afk":        SelfAfk,
            },
            "compress":     False,
            "client_state": {
                "guild_versions":              {},
                "highest_last_message_id":     "0",
                "read_state_version":          0,
                "user_guild_settings_version": -1,
                "user_settings_version":       -1,
                "private_channels_version":    "0",
                "api_code_version":            0,
            },
        },
    })


def SetAfk(Ws, Afk):
    global SelfAfk, SelfAfkSince
    SelfAfk      = Afk
    SelfAfkSince = int(time.time() * 1000) if Afk else 0
    try:
        Ws.send(json.dumps({
            "op": 3,
            "d": {
                "status":     "online",
                "status":     "idle" if Afk else "online",
                "since":      SelfAfkSince,
                "activities": [],
                "afk":        Afk,
            },
        }))
    except Exception:
        pass


def PresenceSimulator():
    global SelfAfk, SelfAfkSince
    while True:
        if not MobileMode and WsApp and WsApp.sock and WsApp.sock.connected:
            SetAfk(WsApp, True)
            Log("[*]  Self -> AFK", Tag="[*]", Status="idle")

        AfkDuration = random.uniform(20 * 60, 60 * 60)
        time.sleep(AfkDuration)

        if not MobileMode and WsApp and WsApp.sock and WsApp.sock.connected:
            SetAfk(WsApp, False)
            Log("[*]  Self -> Active", Tag="[*]", Status="online")

        ActiveDuration = random.uniform(5 * 60, 15 * 60)
        time.sleep(ActiveDuration)


def MobileSimulator():
    global MobileMode, SelfAfk, SelfAfkSince
    time.sleep(random.uniform(60 * 60, 120 * 60))
    while True:
        SelfAfk      = False
        SelfAfkSince = 0
        MobileMode   = True
        Log("[*]  Self -> Mobile", Tag="[*]", Status="online")
        if WsApp:
            try:
                WsApp.close()
            except Exception:
                pass

        Duration = random.uniform(2 * 60, 10 * 60)
        time.sleep(Duration)

        MobileMode = False
        Log("[*]  Self -> Desktop", Tag="[*]", Status="online")
        if WsApp:
            try:
                WsApp.close()
            except Exception:
                pass

        Wait = random.uniform(60 * 60, 120 * 60)
        time.sleep(Wait)


def OnMessage(Ws, Raw):
    global Backoff, HeartbeatStop
    try:
        Msg = json.loads(Raw)
    except Exception:
        return

    Op   = Msg.get("op")
    Type = Msg.get("t")
    Data = Msg.get("d") or {}

    if Op == 10:
        Interval = Data.get("heartbeat_interval", 41250)
        if HeartbeatStop:
            HeartbeatStop.set()
        HeartbeatStop = threading.Event()
        threading.Thread(target=HeartbeatLoop, args=(Ws, Interval, HeartbeatStop), daemon=True).start()
        Ws.send(BuildIdentify())
        Backoff = 5

    elif Op == 1:
        try:
            Ws.send(json.dumps({"op": 1, "d": None}))
        except Exception:
            pass

    elif Op == 7:
        Log("[*]  Discord requested reconnect", Tag="[*]", Status="offline")
        if HeartbeatStop:
            HeartbeatStop.set()
        Ws.close()

    elif Op == 9:
        Log("[!]  Invalid session", Tag="[!]", Status="offline")
        if not bool(Data):
            time.sleep(5)
            Ws.send(BuildIdentify())
        else:
            if HeartbeatStop:
                HeartbeatStop.set()
            Ws.close()

    elif Op == 0:
        if Type == "READY":
            MsgText = "Connected — waiting for presences..."
            Log(f"[*]  {MsgText}", Tag="[*]", Status="online")
            WebhookInfo(MsgText)

        elif Type == "READY_SUPPLEMENTAL":
            SeenNow = set()
            Merged  = Data.get("merged_presences") or {}

            for Blob in Merged.get("friends", []):
                Uid = Blob.get("user_id", "")
                if Uid in Targets:
                    UpdateUser(Uid, Blob)
                    SeenNow.add(Uid)
                    UserData = Blob.get("user") or {}
                    if UserData:
                        UpdateProfile(Uid, UserData)

            for GuildList in Merged.get("guilds", []):
                for Blob in GuildList:
                    Uid = Blob.get("user_id", "")
                    if Uid in Targets and Uid not in SeenNow:
                        UpdateUser(Uid, Blob)
                        SeenNow.add(Uid)

            for Uid, Name in Targets.items():
                if Uid not in SeenNow:
                    Warn = f"{Name} not visible (not a friend or not sharing status)"
                    Log(f"[!]  {Warn}", Tag="[!]", Status="offline")
                    WebhookInfo(Warn)

        elif Type == "PRESENCE_UPDATE":
            Uid = Data.get("user", {}).get("id", "")
            if Uid in Targets:
                UpdateUser(Uid, Data)
                UserData = Data.get("user") or {}
                if UserData:
                    UpdateProfile(Uid, UserData)

        elif Type == "USER_UPDATE":
            Uid = Data.get("id", "")
            if Uid in Targets:
                UpdateProfile(Uid, Data)

        elif Type == "RELATIONSHIP_UPDATE":
            UserData = Data.get("user") or {}
            Uid      = UserData.get("id", "")
            if Uid in Targets and UserData:
                UpdateProfile(Uid, UserData)


def OnError(Ws, Err):
    Log(f"[!]  WS error: {Err}", Tag="[!]", Status="offline")


def OnClose(Ws, Code, Reason):
    global HeartbeatStop
    if HeartbeatStop:
        HeartbeatStop.set()
    MsgText = f"WS closed  code={Code}"
    Log(f"[!]  {MsgText}", Tag="[!]", Status="offline")
    WebhookInfo(MsgText)


def OnOpen(Ws):
    Log("[*]  Socket open", Tag="[*]", Status="online")


def PrintHeader():
    ClearScreen()
    SafePrint(f"{Yellow()}Discord Status Logger{Reset()}\n")
    SafePrint(f"{Grey()}Token  :{Reset()} {Grey()}{BlurToken(Token)}{Reset()}")
    WebhookDisplay = WebhookUrl if WebhookUrl else f"{Grey()}(disabled){Reset()}"
    SafePrint(f"{Grey()}Webhook:{Reset()} {Grey()}{WebhookDisplay}{Reset()}\n")
    SafePrint(f"{Green()}Watching:{Reset()}")
    for Uid, Name in Targets.items():
        SafePrint(f"  {Green()}+{Reset()}  {Name}  {Grey()}({Uid}){Reset()}",
                  f"  +  {Name}  ({Uid})")
    print()


def Setup():
    global Token, WebhookUrl

    EnvToken   = os.environ.get("DISCORD_TOKEN", "").strip()
    EnvWebhook = os.environ.get("WEBHOOK_URL", "").strip()
    EnvTargets = os.environ.get("TARGETS", "").strip()

    if EnvToken:
        Token      = EnvToken
        WebhookUrl = EnvWebhook

        if not EnvTargets:
            print("DISCORD_TOKEN set but TARGETS is empty. Exiting.")
            sys.exit(1)
        for Entry in EnvTargets.split(","):
            Entry = Entry.strip()
            if not Entry:
                continue
            if ":" in Entry:
                Uid, Name = Entry.split(":", 1)
            else:
                Uid, Name = Entry, Entry
            Uid  = Uid.strip()
            Name = Name.strip()
            Targets[Uid]  = Name
            LastSeen[Uid] = {"status": None, "clientstatus": {}, "profile": {}}
            SafePrint(f"  {Green()}+{Reset()}  {Name}  {Grey()}({Uid}){Reset()}",
                      f"  +  {Name}  ({Uid})")
        if not Targets:
            print("No valid targets parsed from TARGETS env. Exiting.")
            sys.exit(1)
        return

    ClearScreen()
    SafePrint(f"{Yellow()}Discord Status Logger{Reset()}\n")

    sys.stdout.write(f"{Grey()}Token  :{Reset()} ")
    sys.stdout.flush()
    Token = input().strip()
    if not Token:
        print("No token. Exiting.")
        sys.exit(1)

    sys.stdout.write(f"{Grey()}Webhook:{Reset()} {Grey()}(leave blank to disable){Reset()} ")
    sys.stdout.flush()
    WebhookUrl = input().strip()

    ClearScreen()
    SafePrint(f"{Yellow()}Discord Status Logger{Reset()}\n")
    SafePrint(f"{Grey()}Token  :{Reset()} {Grey()}{BlurToken(Token)}{Reset()}")
    WebhookDisplay = WebhookUrl if WebhookUrl else f"{Grey()}(disabled){Reset()}"
    SafePrint(f"{Grey()}Webhook:{Reset()} {Grey()}{WebhookDisplay}{Reset()}\n")

    SafePrint(f"\n{Yellow()}Add targets to watch{Reset()}")
    SafePrint(f"{Grey()}Enter one per line:  <user_id> <display_name>{Reset()}")
    SafePrint(f"{Grey()}Empty line when done.{Reset()}\n")

    while True:
        try:
            sys.stdout.write(f"{Grey()}>{Reset()} ")
            sys.stdout.flush()
            Line = input().strip()
        except EOFError:
            break
        if not Line:
            break
        Parts = Line.split(None, 1)
        Uid   = Parts[0]
        Name  = Parts[1] if len(Parts) > 1 else Uid
        Targets[Uid]  = Name
        LastSeen[Uid] = {"status": None, "clientstatus": {}, "profile": {}}
        SafePrint(f"  {Green()}+{Reset()}  {Name}  {Grey()}({Uid}){Reset()}",
                  f"  +  {Name}  ({Uid})")

    if not Targets:
        SafePrint(f"{Red()}Nothing added. Exiting.{Reset()}")
        sys.exit(1)
    ClearScreen()


def Shutdown(Sig, Frame):
    global HeartbeatStop
    Log("[*]  Shutting down", Tag="[*]", Status="offline")
    WebhookInfo("Logger shutting down.")
    if HeartbeatStop:
        HeartbeatStop.set()
    if WsApp:
        WsApp.close()
    sys.exit(0)


def Main():
    global WsApp, Backoff

    Setup()
    signal.signal(signal.SIGINT, Shutdown)
    signal.signal(signal.SIGTERM, Shutdown)
    PrintHeader()

    Log(f"[*]  Watching: {', '.join(Targets.values())}", Tag="[*]", Status="online")

    if WebhookUrl:
        WebhookInfo(f"Logger started — watching: {', '.join(Targets.values())}")

    threading.Thread(target=PresenceSimulator, daemon=True).start()
    threading.Thread(target=MobileSimulator, daemon=True).start()

    while True:
        WsApp = websocket.WebSocketApp(
            GATEWAY,
            on_open=OnOpen,
            on_message=OnMessage,
            on_error=OnError,
            on_close=OnClose,
        )
        WsApp.run_forever(ping_interval=0)
        Delay   = min(Backoff, 60) * random.uniform(0.8, 1.2)
        Backoff = min(Backoff * 2, 60)
        Log(f"[*]  Reconnecting in {Delay:.1f}s...", Tag="[*]", Status="offline")
        time.sleep(Delay)


if __name__ == "__main__":
    Main()
