"""Mac-only inspection of Home scene playback and guarded Apple TV Pause removal.

The signed app supplies the authorized Home, scene and action UUIDs. The local
store is only a read-only cross-check. Never fetch the audio archive itself.
"""
import collections
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
import uuid

from homekit_backup import encoded, find

DATABASE = Path.home() / "Library/HomeKit/core.sqlite"
INDEX = Path.home() / "Library/Application Support/HomeKitten/SceneMedia/index.json"
BRIDGE = Path.home() / "Documents/AgentBridge"
EDITOR_APP = Path.home() / "Applications/HomeKitten Media Editor.app"
EDITOR_ID = "live.abie.homekitten.media-editor"
OPERATION = "remove_media_pause"
FIELDS = {"mediaActionID", "mediaAccessoryID", "mediaPlanToken"}


def identity(blob):
    if not isinstance(blob, bytes) or len(blob) != 16:
        raise ValueError("Missing native Home identifier")
    return str(uuid.UUID(bytes=blob)).upper()


def media_rows(database, home_id):
    """Use a short WAL-aware read transaction. Core Data entity numbers can change."""
    result = {}
    with contextlib.closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.3)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        entities = dict(db.execute("SELECT Z_NAME, Z_ENT FROM Z_PRIMARYKEY"))
        media = int(entities["MKFMediaPlaybackAction"])
        accessory = int(entities["MKFAccessory"])
        # Use only integer entity numbers in the generated relationship identifiers.
        join = f"Z_{accessory}ACTIONMEDIAPLAYBACKS_"
        # A UI label cannot disambiguate two Apple TVs in the same room.
        tv_count = dict(db.execute("""
            SELECT x.ZROOM, COUNT(*) FROM ZMKFACCESSORY x JOIN ZMKFHOME h ON h.Z_PK=x.ZHOME
            WHERE h.ZMODELID=? AND x.ZACCESSORYCATEGORY=24 GROUP BY x.ZROOM
        """, (uuid.UUID(home_id).bytes,)))
        rows = db.execute(f"""
            SELECT s.ZMODELID, s.ZNAME, s.ZTYPE, a.ZMODELID, a.Z_ENT,
                   a.ZSTATE, a.ZVOLUME IS NOT NULL, a.ZENCODEDPLAYBACKARCHIVE IS NOT NULL,
                   x.ZMODELID, x.ZCONFIGUREDNAME, x.ZPROVIDEDNAME, r.ZNAME, x.ZACCESSORYCATEGORY, x.ZROOM
            FROM ZMKFHOME h JOIN ZMKFACTIONSET s ON s.ZHOME=h.Z_PK
            LEFT JOIN ZMKFACTION a ON a.ZACTIONSET=s.Z_PK
            LEFT JOIN {join} m ON m.Z_{media}ACTIONMEDIAPLAYBACKS_=a.Z_PK
            LEFT JOIN ZMKFACCESSORY x ON x.Z_PK=m.Z_{accessory}ACCESSORIES_ AND x.ZHOME=h.Z_PK
            LEFT JOIN ZMKFROOM r ON r.Z_PK=x.ZROOM AND r.ZHOME=h.Z_PK
            WHERE h.ZMODELID=? ORDER BY s.ZMODELID, a.ZMODELID, x.ZMODELID
        """, (uuid.UUID(home_id).bytes,))
        for sid, name, kind, aid, entity, state, volume, archive, xid, configured, provided, room, category, room_key in rows:
            scene = result.setdefault(identity(sid), {"name": name, "type": kind, "scalarIDs": [], "media": {}, "other": []})
            if aid is None:
                if entity is not None:
                    raise ValueError("Missing action identifier")
                continue
            action_id = identity(aid)
            if entity == entities["MKFCharacteristicWriteAction"]:
                scene["scalarIDs"].append(action_id)
            elif entity == media:
                action = scene["media"].setdefault(action_id, {
                    "id": action_id, "state": {1: "play", 2: "pause"}.get(state, "unknown"),
                    "hasVolume": bool(volume), "hasArchive": bool(archive), "targets": []})
                if not xid or not room or not (configured or provided) or type(category) is not int:
                    scene["other"].append(action_id)
                    continue
                if category == 24 and tv_count.get(room_key) != 1:
                    scene["other"].append(action_id)
                action["targets"].append({"id": identity(xid), "name": configured or provided,
                                          "room": room, "category": category})
            else:
                scene["other"].append(action_id)
    return result


def atomic_json(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(encoded(value))
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def eligible(home, scene, row):
    media = list(row["media"].values())
    if (scene["type"] != "HMActionSetTypeUserDefined" or not scene["actions"] or row["other"]
            or len(media) != 1 or any(a["kind"] != "characteristicWrite" for a in scene["actions"])
            or sum(s["name"] == scene["name"] for s in home["scenes"]) != 1):
        return False
    action = media[0]
    return (action["state"] == "pause" and not action["hasArchive"] and not action["hasVolume"]
            and len(action["targets"]) == 1 and action["targets"][0]["category"] == 24)


def enrich(inventory, database=DATABASE, index=INDEX):
    """Keep the original scalar action list intact. Missing evidence never means no media."""
    if inventory.get("macSceneMediaVersion") != 1:
        return
    inventory["macMediaIndexAvailable"] = False
    snapshot = {"sessionID": inventory["sessionID"], "inspectedAt": time.time(), "scenes": {}}
    for home in inventory["homes"]:
        home["mediaInspection"] = "unavailable"
        for scene in home["scenes"]:
            for key in ("mediaStatus", "nativeMediaActions", "pauseRemovalPreviewAvailable"):
                scene.pop(key, None)
        ids = {s["nativeIdentity"]["home"] for s in home["scenes"] if s.get("nativeIdentity")}
        if len(ids) != 1:
            continue
        native_home = ids.pop()
        try:
            rows = media_rows(database, native_home)
        except (sqlite3.Error, OSError, KeyError, ValueError, TypeError):
            continue
        if not rows:
            continue
        home["mediaInspection"] = "localReadOnly"
        for scene in home["scenes"]:
            native = scene.get("nativeIdentity", {})
            row = rows.get(native.get("scene"))
            if not row or (row["name"], row["type"]) != (scene["name"], scene["type"]):
                scene["mediaStatus"] = "unmatched"
                continue
            matched = row["scalarIDs"] == native["actions"] and not row["other"]
            scene["mediaStatus"] = "matched" if matched else "incomplete"
            scene["nativeMediaActions"] = list(row["media"].values())
            if not scene["nativeMediaActions"]:
                continue
            item = {"homeID": home["id"], "nativeHomeID": native_home, "nativeSceneID": native["scene"],
                    "media": scene["nativeMediaActions"], "scalarIDs": row["scalarIDs"]}
            if matched and eligible(home, scene, row):
                item["planToken"] = token(inventory, home, scene)
                scene["pauseRemovalPreviewAvailable"] = True
            snapshot["scenes"][scene["id"]] = item
        scenes = {s["id"]: s for s in home["scenes"]}
        for trigger in home.get("automations", []):
            for attached in trigger.get("actionSets", []):
                source = scenes.get(attached["id"], {})
                if "nativeMediaActions" in source:
                    attached["nativeMediaActions"] = source["nativeMediaActions"]
                    attached["mediaStatus"] = source["mediaStatus"]
    if inventory["homes"] and all(h["mediaInspection"] == "localReadOnly" for h in inventory["homes"]):
        try:
            atomic_json(index, snapshot)
            inventory["macMediaIndexAvailable"] = True
        except OSError:
            inventory["macMediaIndexAvailable"] = False


def protected(home, scene):
    return [home["id"], home["name"], scene["id"], scene["name"], scene["type"],
            scene["nativeIdentity"], scene["actions"],
            sorted(t["id"] for t in home.get("automations", []) if scene["id"] in t["sceneIDs"])]


def token(inventory, home, scene):
    return hashlib.sha256(encoded([inventory["sessionID"], protected(home, scene), scene["nativeMediaActions"]])).hexdigest()


def target(inventory, home_id, scene_id):
    if not inventory.get("macMediaIndexAvailable") or inventory.get("macSceneMediaVersion") != 1:
        raise ValueError("Mac media inspection unavailable. Check the local Home store and signed app.")
    home = find(inventory["homes"], home_id)
    scene = find(home["scenes"], scene_id)
    if (scene.get("mediaStatus") != "matched" or not scene.get("pauseRemovalPreviewAvailable")
            or len(inventory["homes"]) != 1):
        raise ValueError("Requires a fully matched scene, one Home and one ungrouped Apple TV Pause without volume or content")
    action, = scene["nativeMediaActions"]
    device, = action["targets"]
    request = {"operation": OPERATION, "homeID": home["id"], "objectID": scene["id"],
               "mediaActionID": action["id"], "mediaAccessoryID": device["id"], "mediaPlanToken": token(inventory, home, scene)}
    return home, scene, device, request


def validate(inventory, request):
    home, scene, device, expected = target(inventory, request["homeID"], request["objectID"])
    supplied = {k: v for k, v in request.items() if k not in ("id", "sessionID")}
    if not inventory.get("active") or not inventory.get("writesAllowed") or supplied != expected:
        raise ValueError("Media plan or session changed. Inspect the scene again.")
    return home, scene, device


def validate_fields(request):
    if request["operation"] != OPERATION:
        if FIELDS.intersection(request):
            raise ValueError("Unexpected media identifiers")
        return
    if set(request) != FIELDS | {"operation", "homeID", "objectID"}:
        raise ValueError("Use exactly the fields returned by the Mac media preview")
    for key in ("mediaActionID", "mediaAccessoryID"):
        request[key] = str(uuid.UUID(request[key])).upper()
    if not isinstance(request["mediaPlanToken"], str) or not re.fullmatch("[a-f0-9]{64}", request["mediaPlanToken"]):
        raise ValueError("Invalid media preview token")


def editor_plan(home, scene, device, apply):
    # Prefer a room with few scenes so the exact tile is on screen.
    rooms = {r["id"]: r["name"] for r in home["rooms"] if not r.get("isDefaultRoom")}
    sources = {c["id"]: rooms.get(a["roomID"]) for a in home["accessories"]
               for service in a["services"] for c in service["characteristics"]}
    def locations(s):
        return {sources.get(a.get("characteristicID")) for a in s["actions"]} - {None}
    counts = collections.Counter(room for s in home["scenes"] for room in locations(s))
    candidates = locations(scene)
    if not candidates:
        raise ValueError("No unambiguous room to open the scene")
    room = min(candidates, key=lambda r: (counts[r], r))
    name = device["name"].removeprefix(device["room"] + " ")
    if (name != "Apple TV" or list(rooms.values()).count(device["room"]) != 1
            or list(rooms.values()).count(room) != 1):
        raise ValueError("Unrecognized or ambiguous Apple TV room or label")
    return {"homeID": home["id"], "objectID": scene["id"], "mediaAccessoryID": device["id"],
            "mediaActionID": scene["nativeMediaActions"][0]["id"],
            "home": home["name"], "room": room, "scene": scene["name"], "deviceRoom": device["room"],
            "device": name, "apply": apply}


def preflight(inventory, request):
    """Fail before a network write enters the bridge queue if the GUI is unavailable."""
    home, scene, device = validate(inventory, request)
    if os.environ.get("SSH_CONNECTION"):
        edit(dict(editor_plan(home, scene, device, False), checkOnly=True))


def edit(plan, authorize=None):
    """Staging and the single save have separate, freshly checked client gates."""
    import fcntl
    directory = INDEX.parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "editor.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("Another HomeKitten editor is active") from error
        _run_editor(plan, authorize)


def verify_editor(app=EDITOR_APP):
    """Pin the helper's bundle and signing identity before sending any plan."""
    if not app.is_dir() or app.is_symlink():
        raise RuntimeError("Install HomeKitten Media Editor on the Mac before using media over SSH")
    policy = json.loads((Path(__file__).resolve().parents[2] / "apple_apps.json").read_bytes())
    fingerprint = policy["certificate_sha1"]
    if not re.fullmatch(r"[A-F0-9]{40}", fingerprint):
        raise RuntimeError("Invalid media editor signing policy")
    requirement = f'anchor apple generic and identifier "{EDITOR_ID}" and certificate leaf = H"{fingerprint}"'
    check = subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "-R=" + requirement, app],
                           capture_output=True, timeout=4)
    if check.returncode:
        raise RuntimeError("HomeKitten Media Editor signature or identity mismatch")


@contextlib.contextmanager
def editor_channel():
    """Launch a fresh GUI app for SSH. Keep local clients on their original path."""
    with contextlib.ExitStack() as stack:
        if os.environ.get("SSH_CONNECTION"):
            verify_editor()
            directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="homekitten-editor-")))
            incoming, outgoing = directory / "commands", directory / "replies"
            for path in (incoming, outgoing):
                os.mkfifo(path, 0o600)
            # Open both ends during startup so Launch Services never blocks opening a FIFO.
            commands = stack.enter_context(incoming.open("r+b", buffering=0))
            replies = stack.enter_context(outgoing.open("r+b", buffering=0))
            proc = subprocess.Popen(["/usr/bin/open", "-n", "-g", "-W", "--stdin", incoming,
                                     "--stdout", outgoing, EDITOR_APP],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            proc = subprocess.Popen(["/usr/bin/xcrun", "swift", str(Path(__file__).with_name("media_editor.swift"))],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            commands, replies = proc.stdin, proc.stdout
        try:
            yield proc, commands, replies
        finally:
            commands.close()  # Revoke any pending stage/save handshake, including on disconnect.
            replies.close()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=2)


def _run_editor(plan, authorize):
    import selectors
    expected = ["stage", "save", "saved"] if plan["apply"] else ["previewed"]
    if plan.get("checkOnly"):
        if plan["apply"] or authorize is not None:
            raise ValueError("A preflight cannot authorize changes")
        expected = ["ready"]
    with editor_channel() as (proc, commands, replies):
        payload = encoded(plan) + b"\n"
        if len(payload) > 4096 or commands.write(payload) != len(payload):
            raise RuntimeError("Invalid media editor request size")
        commands.flush()
        deadline = time.monotonic() + 28
        with selectors.DefaultSelector() as poll:
            poll.register(replies, selectors.EVENT_READ)
            for word in expected:
                while not poll.select(0.2):
                    if proc.poll() is not None:
                        raise RuntimeError("Media editor exited without a response. Check the Mac login session.")
                    if time.monotonic() > deadline:
                        raise RuntimeError("Apple Home editor timed out. Inspect its state before retrying.")
                line = replies.readline(4096).decode().strip()
                if line != word:
                    raise RuntimeError(line[8:] if line.startswith("blocked ") else "Apple Home editor unavailable")
                if word in ("stage", "save"):
                    authorize()
                    commands.write((word + "\n").encode())
                    commands.flush()
        if proc.wait(timeout=5):
            raise RuntimeError("Apple Home editor did not close normally")


def preview(client, homeID, objectID):
    inventory = client.inventory()
    home, scene, device, request = target(inventory, homeID, objectID)
    edit(editor_plan(home, scene, device, False))
    after = client.inventory()
    if target(after, homeID, objectID)[3] != request:
        raise ValueError("Scene changed during inspection")
    return {"state": "previewed", "scene": scene["name"], "target": device, "action": "pause",
            "editor": "signedMacHelper" if os.environ.get("SSH_CONNECTION") else "localMac",
            "retainedActionCount": len(scene["actions"]), "configurationChanged": False,
            "request": request, "recovery": "Manual in Apple Home. No audio archive is captured."}


def verified_after(before, after, request):
    home, scene, _ = validate(before, request)
    current_home = find(after["homes"], request["homeID"])
    current = find(current_home["scenes"], request["objectID"])
    return (after.get("sessionID") == before["sessionID"] and after.get("active") and after.get("writesAllowed")
            and after.get("macMediaIndexAvailable") and current.get("mediaStatus") == "matched"
            and current.get("nativeMediaActions") == []
            and encoded(protected(home, scene)) == encoded(protected(current_home, current)))


def run_transaction(client, request, before):
    """One invocation per newly submitted transaction. Retrieval never invokes this function."""
    transaction = request["id"]
    path = "responses/" + transaction + ".json"
    home, scene, device = validate(before, request)
    plan = editor_plan(home, scene, device, True)
    plan["transaction"] = {key: request[key] for key in ("id", "sessionID", "mediaPlanToken")}
    deadline = time.monotonic() + 9
    while True:
        try:
            response = client.read(path)
        except RuntimeError:
            response = {}
        if response.get("mediaReady") is True:
            break
        if response.get("state") in ("failed", "rejected", "completed"):
            raise RuntimeError("App did not reserve the media transaction")
        if time.monotonic() > deadline:
            raise RuntimeError("No signed app acknowledgement. No editor opened.")
        time.sleep(0.2)

    def authorize():
        ready = client.read(path)
        if (ready.get("id") != transaction or ready.get("state") != "executing" or ready.get("mediaReady") is not True
                or ready.get("sessionID") != request["sessionID"] or ready.get("mediaPlanToken") != request["mediaPlanToken"]
                or time.monotonic() > deadline):
            raise RuntimeError("Signed media authorization expired or changed")
        validate(client.inventory(), request)

    deadline = time.monotonic() + 32
    verified = False
    try:
        authorize()
        edit(plan, authorize)
        # A callback or a closed sheet alone does not prove anything. Require a new
        # signed-app inventory, as well as an independent read of native membership.
        captured = client.inventory()["capturedAt"]
        end = time.monotonic() + 8
        while time.monotonic() < end:
            time.sleep(0.4)
            fresh = client.inventory()
            if fresh["capturedAt"] != captured and verified_after(before, fresh, request):
                verified = True
                break
        if not verified:
            raise RuntimeError("Save unverified. Inspect Apple Home without replaying this request.")
    finally:
        atomic_json(client.directory / "incoming" / (transaction + ".media"),
                    {"id": transaction, "sessionID": request["sessionID"], "token": request["mediaPlanToken"],
                     "verified": verified})
