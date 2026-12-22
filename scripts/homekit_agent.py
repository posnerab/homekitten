#!/usr/bin/env python3
"""HomeKitten paired-device and local Mac client. No dependencies, network service, or secrets.

CLI: (--device UDID | --local-bridge DIR) inventory | submit request.json | result UUID | mcp
Fresh reads: read request.json | read-result UUID
MCP uses newline-delimited JSON-RPC on stdin/stdout. Device diagnostics never
appear on protocol stdout. The app grants write access for its remembered connection.
"""
import argparse
import contextlib
import sqlite3
import datetime
import json
import math
import os
import shutil
import pathlib
import subprocess
import sys
import tempfile
import time
import uuid

# Also support importing this client by file path in tests and host launchers.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import homekit_media as media
from homekit_backup import BackupStore, plan as recovery_plan, restore as recovery_restore, recovery_scope
from homekit_migration import migration_plan, characteristics, normalize

BUNDLE = "abie.ios.homekitten"
OPERATIONS = [media.OPERATION, "rename_accessory", "set_characteristic", "create_scene", "update_scene",
              "rename_scene", "run_scene", "delete_scene", "delete_automation", "create_timer", "create_event_automation", "update_automation", "create_room", "assign_accessory", "create_group", "update_group", "create_zone", "update_zone", "rename_room", "patch_scene", "remap_automation_references", "remove_bridge", "rename_service", "set_service_type", "delete_room", "delete_group", "delete_zone", "normalize_automation_conditions"]


RULE_FIELDS = {"events", "endEvents", "conditions", "additionalConditions", "clearConditions", "recurrenceWeekdays", "executeOnce"}
TIME_CONDITIONS = ("before_time", "after_time")
COMPARISONS = ["equal", "not_equal", "less_than", "greater_than", "at_most", "at_least"]


def presence_people(home, database=None):
    """Resolve current members by native Home UUID, excluding outstanding invitations."""
    native = uuid.UUID(home["nativeHomeID"])
    try:
        with contextlib.closing(sqlite3.connect((database or media.DATABASE).as_uri() + "?mode=ro",
                                                uri=True, timeout=0.3)) as db:
            rows = db.execute("""
                SELECT u.ZMODELID, u.ZFIRSTNAME, u.Z_PK=h.ZOWNER
                FROM ZMKFHOME h JOIN ZMKFUSER u ON u.ZHOME=h.Z_PK
                WHERE h.ZMODELID=? AND u.ZINVITATION IS NULL
                """, (native.bytes,)).fetchall()
    except sqlite3.Error as error:
        raise RuntimeError("Cannot read the Mac Home member list") from error
    people = {}
    for raw, first, owner in rows:
        if not isinstance(raw, bytes) or len(raw) != 16:
            raise ValueError("Invalid member in Home store")
        member = str(uuid.UUID(bytes=raw)).upper()
        key = str(uuid.uuid5(native, "homekitten:person:" + member)).upper()
        if key in people:
            raise ValueError("Duplicate Home member")
        label = (first or "").strip()
        if not label or "@" in label:
            label = "Home owner" if owner else "Home member"
        people[key] = (label, member)
    return people


PERSON_LABELS = pathlib.Path.home() / "Library/Application Support/HomeKitten/person-labels.json"


def person_labels():
    try:
        data = json.loads(PERSON_LABELS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: label.strip() for key, label in data.items()
            if isinstance(label, str) and label.strip() and "@" not in label}


def annotate_presence(home):
    """Attach only roster-matched labels, including nested predicates and end events."""
    names = {p["id"]: p["name"] for p in home.get("presencePeople", [])}

    def visit(node):
        if isinstance(node, list):
            for child in node:
                visit(child)
        elif isinstance(node, dict):
            if node.get("kind") == "HMPresenceEvent":
                ids = node.get("personIDs", [])
                if ids and all(key in names for key in ids):
                    node["personNames"] = [names[key] for key in ids]
                else:
                    node.pop("personNames", None)
                return
            for value in node.values():
                visit(value)

    for rule in home.get("automations", []):
        for key in ("events", "endEvents", "predicate"):
            visit(rule.get(key))


def public_inventory(client):
    inventory = client.inventory()
    if inventory.get("personPresenceVersion", 0) >= 1:
        labels = person_labels()
        for home in inventory["homes"]:
            if inventory.get("signedPresenceVersion") and home.get("presencePeople"):
                for person in home["presencePeople"]:
                    person["name"] = labels.get(person["id"], person["name"])
                annotate_presence(home)
                if home.get("presencePeopleStatus") == "matchedMacHomeStore":
                    continue
            try:
                roster = presence_people(home)
                if not roster:
                    raise ValueError("No current members")
                home["presencePeople"] = [{"id": key, "name": labels.get(key, item[0])} for key, item in roster.items()]
                home["presencePeopleStatus"] = "matchedMacHomeStore"
                keys = {member: key for key, (_, member) in roster.items()}
                for rule in home.get("automations", []):
                    for event in rule.get("events") or []:
                        if event.get("presenceUserType") == "customUsers":
                            try:
                                event["personIDs"] = [keys[member] for member in selected_members(event)]
                                event["customUsersStatus"] = "matchedMacHomeStore"
                            except (RuntimeError, ValueError, KeyError, TypeError):
                                event["customUsersStatus"] = "unavailable"
            except (RuntimeError, ValueError, KeyError, TypeError):
                home.setdefault("presencePeopleStatus", "unavailable")
            annotate_presence(home)
    return inventory


def resolve_people(home, spec):
    roster = presence_people(home)
    if any(key not in roster for key in spec["personIDs"]):
        raise ValueError("Selected person is not a current member of this Home")
    return sorted(roster[key][1] for key in spec["personIDs"])


def selected_members(event, database=None):
    """Read only the exact native event. Unsupported schemas and guest lists fail closed."""
    native = uuid.UUID(event["nativeEventID"])
    direction = {"everyExit": "HMPresenceTypeUsersNotAtHome", "everyEntry": "HMPresenceTypeUsersAtHome"}
    try:
        with contextlib.closing(sqlite3.connect((database or media.DATABASE).as_uri() + "?mode=ro",
                                                uri=True, timeout=0.3)) as db:
            rows = db.execute("""
                SELECT u.ZMODELID
                FROM ZMKFEVENT e JOIN ZMKFTRIGGER t ON t.Z_PK=e.ZTRIGGER
                LEFT JOIN Z_99USERS_ r ON r.Z_99PRESENCEEVENTS_1=e.Z_PK
                LEFT JOIN ZMKFUSER u ON u.Z_PK=r.Z_146USERS_1 AND u.ZHOME=t.ZHOME
                WHERE e.ZMODELID=? AND e.ZUSER IS NULL AND e.ZACTIVATION=1 AND e.ZPRESENCETYPE=?
                AND NOT EXISTS (SELECT 1 FROM Z_102PRESENCEEVENTS_ g WHERE g.Z_99PRESENCEEVENTS_=e.Z_PK)
                """, (native.bytes, direction[event["presenceEventType"]])).fetchall()
    except sqlite3.Error as error:
        raise RuntimeError("Cannot verify selected people in the Mac Home store") from error
    if not rows or any(not isinstance(row[0], bytes) or len(row[0]) != 16 for row in rows):
        raise ValueError("Missing or unsupported presence selection")
    return sorted(str(uuid.UUID(bytes=row[0])).upper() for row in rows)


def verify_presence_copy(inventory, request, message):
    spec = request["events"][0]
    saved_id = str(uuid.UUID(message.split("Event automation saved: ")[-1])).upper()
    home, = [h for h in inventory["homes"] if h["id"] == request["homeID"]]
    rules = {a["id"]: a for a in home["automations"]}
    saved = rules[saved_id]
    copy, = saved["events"]
    signed = inventory.get("signedPresenceVersion", 0) >= 1
    condition = request.get("conditions", {})
    if condition.get("kind") == "person_presence":
        predicate = saved["predicate"]
        target = predicate["right"]["value"]
        direction = "firstEntryOrAtHome" if condition["presence"] == "at_home" else "lastExitOrNotAtHome"
        if (not signed or saved["enabled"] is not False or set(saved["sceneIDs"]) != set(request["sceneIDs"])
                or predicate["operator"] != "equal" or predicate["left"]["keyPath"] != "presence"
                or target["presenceUserType"] != "customUsers" or target["presenceEventType"] != direction
                or target.get("personIDs") != condition["personIDs"] or copy["characteristicID"] != spec["characteristicID"]
                or copy["triggerValue"] != spec["value"]):
            raise ValueError("Saved presence condition does not match request")
        return
    expected = {"every_exit": "everyExit", "every_entry": "everyEntry"}[spec["presenceEvent"]]
    if spec["kind"] == "person_presence":
        if signed and set(spec["personIDs"]) <= {p["id"] for p in home.get("presencePeople", [])}:
            if (saved["enabled"] is not False or set(saved["sceneIDs"]) != set(request["sceneIDs"])
                    or copy["presenceUserType"] != "customUsers" or copy["presenceEventType"] != expected
                    or sorted(copy.get("personIDs", [])) != sorted(spec["personIDs"])):
                raise ValueError("Saved presence selection does not match request")
            return
        members = resolve_people(home, spec)
    else:
        original, = [e for e in rules[spec["sourceAutomationID"]]["events"] if e["id"] == spec["sourceEventID"]]
        if (original["nativeEventID"] == copy["nativeEventID"] or original["presenceUserType"] != "customUsers"
                or original["presenceEventType"] != expected):
            raise ValueError("Invalid source for presence clone")
        members = selected_members(original)
    if (saved["enabled"] is not False or set(saved["sceneIDs"]) != set(request["sceneIDs"])
            or copy["presenceUserType"] != "customUsers" or copy["presenceEventType"] != expected
            or members != selected_members(copy)):
        raise ValueError("Saved presence selection does not match request")


def validate_automation_rules(request):
    """Reject malformed rule writes before queueing; the app also validates Home objects/types."""
    if not any(key in request for key in RULE_FIELDS) and request["operation"] != "create_event_automation":
        return
    if request["operation"] not in ("create_event_automation", "update_automation"):
        raise ValueError("Event rules require an event automation operation")
    if sum(("conditions" in request, "additionalConditions" in request, request.get("clearConditions") is True)) > 1:
        raise ValueError("conditions, additionalConditions and clearConditions are mutually exclusive")
    if "additionalConditions" in request and request["operation"] != "update_automation":
        raise ValueError("additionalConditions requires update_automation")
    if request["operation"] == "create_event_automation" and ("events" not in request or not request.get("sceneIDs") or not request.get("name")):
        raise ValueError("Event creation requires name, events, and sceneIDs")
    for field in ("clearConditions", "executeOnce"):
        if field in request and type(request[field]) is not bool:
            raise ValueError(field + " must be boolean")
    if "recurrenceWeekdays" in request:
        days = request["recurrenceWeekdays"]
        if not isinstance(days, list) or len(days) > 7 or any(type(d) is not int or not 1 <= d <= 7 for d in days) or len(set(days)) != len(days):
            raise ValueError("Use unique weekdays 1–7, or [] for every day")
    for field in ("events", "endEvents"):
        if field not in request:
            continue
        events = request[field]
        if not isinstance(events, list) or len(events) > 32 or (field == "events" and not events):
            raise ValueError("Provide 1–32 events (0–32 end events)")
        encoded = []
        for event in events:
            if not isinstance(event, dict):
                raise ValueError("Event must be an object")
            kind = event.get("kind")
            allowed = {"threshold": {"kind", "characteristicID", "minValue", "maxValue"}, "characteristic": {"kind", "characteristicID", "value"}, "calendar": {"kind", "hour", "minute"},
                       "significant_time": {"kind", "significantEvent", "offsetMinutes"}, "presence": {"kind", "presenceEvent", "presenceUser"},
                       "person_presence": {"kind", "personIDs", "presenceEvent"},
                       "clone_presence": {"kind", "sourceAutomationID", "sourceEventID", "presenceEvent"},
                       "duration": {"kind", "durationSeconds"}}.get(kind)
            if allowed is None or not set(event) <= allowed:
                raise ValueError("Unsupported event kind/fields")
            if kind == "characteristic":
                event["characteristicID"] = str(uuid.UUID(event["characteristicID"])).upper()
                if type(event.get("value")) not in (bool, int, float, str):
                    raise ValueError("Characteristic event requires a scalar value")
            elif kind == "threshold":
                event["characteristicID"] = str(uuid.UUID(event["characteristicID"])).upper()
                bounds = [event[k] for k in ("minValue", "maxValue") if k in event]
                if not bounds or any(type(v) not in (int, float) or not math.isfinite(v) for v in bounds) or (len(bounds) == 2 and bounds[0] > bounds[1]):
                    raise ValueError("Threshold requires finite ordered numeric bounds")
            elif kind == "calendar":
                if type(event.get("hour")) is not int or not 0 <= event["hour"] <= 23 or type(event.get("minute")) is not int or not 0 <= event["minute"] <= 59:
                    raise ValueError("Calendar event requires valid hour/minute")
            elif kind == "significant_time":
                if event.get("significantEvent") not in ("sunrise", "sunset") or type(event.get("offsetMinutes", 0)) is not int or not -720 <= event.get("offsetMinutes", 0) <= 720:
                    raise ValueError("Invalid significant time event")
            elif kind in ("clone_presence", "person_presence"):
                if (request["operation"] != "create_event_automation" or field != "events" or len(events) != 1
                        or request.get("enabled", False) is not False or event.get("presenceEvent") not in ("every_exit", "every_entry")):
                    raise ValueError("Use one selected-person event in a new disabled automation only")
                if kind == "person_presence":
                    ids = event.get("personIDs")
                    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
                        raise ValueError("Provide personIDs from this Home's presencePeople")
                    event["personIDs"] = [str(uuid.UUID(i)).upper() for i in ids]
                    if len(set(event["personIDs"])) != len(ids):
                        raise ValueError("Duplicate personIDs")
                else:
                    for key in ("sourceAutomationID", "sourceEventID"):
                        event[key] = str(uuid.UUID(str(event.get(key)))).upper()
            elif kind == "presence":
                if event.get("presenceEvent") not in ("first_entry", "last_exit", "every_entry") or event.get("presenceUser", "home_users") not in ("home_users", "current_user"):
                    raise ValueError("Invalid presence event")
            elif field != "endEvents" or type(event.get("durationSeconds")) not in (int, float) or not 0 < event["durationSeconds"] <= 86400:
                raise ValueError("Duration must be an end event between 0 and 86400 seconds")
            encoded.append(json.dumps(event, sort_keys=True, allow_nan=False))
        if len(set(encoded)) != len(encoded):
            raise ValueError("Duplicate events")
    def condition(node, depth=0):
        if not isinstance(node, dict) or depth >= 8:
            raise ValueError("Invalid or overly deep condition tree")
        if node.get("kind") in TIME_CONDITIONS:
            if "significantEvent" in node:
                offset = node.get("offsetMinutes", 0)
                if (set(node) - {"kind", "significantEvent", "offsetMinutes"}
                        or node["significantEvent"] not in ("sunrise", "sunset")
                        or type(offset) is not int or not -720 <= offset <= 720):
                    raise ValueError("Invalid solar condition")
            else:
                hour, minute = node.get("hour"), node.get("minute")
                if (set(node) != {"kind", "hour", "minute"}
                        or type(hour) is not int or not 0 <= hour < 24
                        or type(minute) is not int or not 0 <= minute < 60):
                    raise ValueError("Invalid clock condition")
        elif node.get("kind") == "person_presence":
            ids = node.get("personIDs")
            if (set(node) != {"kind", "presence", "personIDs"} or depth or field != "conditions"
                    or request["operation"] != "create_event_automation" or request.get("enabled", False) is not False
                    or len(request.get("events", [])) != 1 or request["events"][0].get("kind") != "characteristic"
                    or node.get("presence") not in ("at_home", "not_home") or not isinstance(ids, list) or len(ids) != 1):
                raise ValueError("Use one person on a new disabled characteristic automation")
            node["personIDs"] = [str(uuid.UUID(str(ids[0]))).upper()]
        elif node.get("kind") == "presence":
            if not set(node) <= {"kind", "presence", "presenceUser"} or node.get("presence") not in ("at_home", "not_home") or node.get("presenceUser", "home_users") not in ("home_users", "current_user"):
                raise ValueError("Invalid presence condition")
        elif node.get("kind") == "characteristic":
            if not set(node) <= {"kind", "characteristicID", "comparison", "value"} or node.get("comparison", "equal") not in COMPARISONS or type(node.get("value")) not in (bool, int, float, str):
                raise ValueError("Invalid characteristic condition")
            node["characteristicID"] = str(uuid.UUID(node["characteristicID"])).upper()
            if node.get("comparison", "equal") not in ("equal", "not_equal") and type(node["value"]) not in (int, float):
                raise ValueError("Ordering requires a numeric value")
        else:
            children = node.get("children")
            if node.get("kind") not in ("all", "any", "not") or not set(node) <= {"kind", "children"} or not isinstance(children, list) or not 1 <= len(children) <= 32 or (node["kind"] == "not" and len(children) != 1):
                raise ValueError("Use all/any with children, or not with exactly one child")
            for child in children:
                condition(child, depth + 1)
    for field in ("conditions", "additionalConditions"):
        if field in request:
            condition(request[field])


EXTENSION_CAPABILITIES = {**{op: "membershipWritesVersion" for op in ("create_group", "update_group", "create_zone", "update_zone", "rename_room")},
                          "patch_scene": "incrementalSceneWritesVersion", "remap_automation_references": "nativeReferenceWritesVersion",
                          "normalize_automation_conditions": "conditionNormalizationVersion", "remove_bridge": "bridgeRemovalVersion", **{op: "structuralWritesVersion" for op in ("rename_service", "set_service_type", "delete_room", "delete_group", "delete_zone")}}


def validate_extension(request):
    operation = request["operation"]
    if operation not in EXTENSION_CAPABILITIES:
        return
    allowed = {"operation", "homeID"}
    allowed |= {
        "create_group": {"name", "serviceIDs"}, "update_group": {"objectID", "name", "serviceIDs", "addServiceIDs", "removeServiceIDs"},
        "create_zone": {"name", "roomIDs"}, "update_zone": {"objectID", "name", "roomIDs", "addRoomIDs", "removeRoomIDs"},
        "rename_room": {"objectID", "name"}, "rename_service": {"objectID", "name"}, "set_service_type": {"objectID", "associatedServiceType"},
        "normalize_automation_conditions": {"objectID"}, "delete_room": {"objectID"}, "delete_group": {"objectID"}, "delete_zone": {"objectID"}, "patch_scene": {"objectID", "actions", "removeActionIDs", "actionUpdates"},
        "remap_automation_references": {"objectID", "referenceMappings"},
        "remove_bridge": {"objectID", "bridgedAccessoryIDs", "auditedOpaqueSceneIDs"}}[operation]
    if set(request) - allowed: raise ValueError("Unrelated fields rejected for " + operation)
    if operation.startswith("create_") or operation in ("rename_room", "rename_service"):
        if not isinstance(request.get("name"), str) or not request["name"].strip() or len(request["name"].strip()) > 128: raise ValueError("Name must contain 1–128 characters")
    if not operation.startswith("create_") and not request.get("objectID"): raise ValueError("Exact target objectID required")
    if operation == "set_service_type" and request.get("associatedServiceType") not in ("", "00000040-0000-1000-8000-0026BB765291", "00000043-0000-1000-8000-0026BB765291", "00000047-0000-1000-8000-0026BB765291"):
        raise ValueError("Associated service type must be fan, lightbulb, outlet or empty string")
    for field in ("serviceIDs", "addServiceIDs", "removeServiceIDs", "roomIDs", "addRoomIDs", "removeRoomIDs", "removeActionIDs", "bridgedAccessoryIDs", "auditedOpaqueSceneIDs"):
        if field in request:
            values = request[field]
            if not isinstance(values, list) or len(values) > 512: raise ValueError("Membership/action list must contain at most 512 UUIDs")
            request[field] = [str(uuid.UUID(v)).upper() for v in values]
            if len(set(request[field])) != len(values): raise ValueError("Duplicate membership/action UUID")
    if operation == "remove_bridge":
        if not request.get("bridgedAccessoryIDs") or "auditedOpaqueSceneIDs" not in request:
            raise ValueError("Bridge removal requires its complete child list and audited opaque scene list")
    for replacement, add, remove in (("serviceIDs", "addServiceIDs", "removeServiceIDs"), ("roomIDs", "addRoomIDs", "removeRoomIDs")):
        if replacement in request and (add in request or remove in request): raise ValueError("Replacement and incremental membership are mutually exclusive")
        if set(request.get(add, [])) & set(request.get(remove, [])): raise ValueError("Membership additions and removals overlap")
    for field, key in (("actions", "characteristicID"), ("actionUpdates", "actionID")):
        if field in request:
            items = request[field]
            if not isinstance(items, list) or len(items) > 512: raise ValueError("Action patch too large")
            for item in items:
                if not isinstance(item, dict) or set(item) != {key, "value"} or type(item.get("value")) not in (bool, int, float, str): raise ValueError("Scalar action fields required")
                item[key] = str(uuid.UUID(item[key])).upper()
            if len({item[key] for item in items}) != len(items): raise ValueError("Duplicate patch action target")
    if set(request.get("removeActionIDs", [])) & {i["actionID"] for i in request.get("actionUpdates", [])}: raise ValueError("Action updates and removals overlap")
    if operation == "patch_scene" and not any(request.get(k) for k in ("actions", "actionUpdates", "removeActionIDs")): raise ValueError("Action changes required")
    if operation in ("update_group", "update_zone") and len(request) <= 3: raise ValueError("Membership or name change required")
    if operation == "remap_automation_references":
        pairs = request.get("referenceMappings")
        if not isinstance(pairs, list) or not 1 <= len(pairs) <= 64: raise ValueError("Provide 1–64 reference pairs")
        for pair in pairs:
            if set(pair) != {"sourceID", "targetID"}: raise ValueError("Exact reference mapping fields required")
            for key in pair: pair[key] = str(uuid.UUID(pair[key])).upper()
        source = {p["sourceID"] for p in pairs}; target = {p["targetID"] for p in pairs}
        if len(source) != len(pairs) or len(target) != len(pairs) or source & target: raise ValueError("Duplicate/overlapping/chained reference mapping")


def normalize_request(request, inventory):
    homes = [h for h in inventory.get("homes", []) if h["id"].upper() == request["homeID"]]
    if not homes: return  # Older unit fixtures; the app always resolves the exact Home UUID.
    home = homes[0]; chars = characteristics(home)
    if request["operation"] == "update_scene" and inventory.get("macSceneMediaVersion"):
        scene = media.find(home["scenes"], request["objectID"])
        if scene.get("mediaStatus") != "matched" or scene.get("nativeMediaActions") != []:
            raise ValueError("Scene media present or unverified. Use patch_scene to preserve hidden actions.")
    if request["operation"] == "remove_bridge":
        if not any(a["id"] == request["objectID"] for a in home["accessories"]):
            raise ValueError("Bridge UUID not found in this Home")
        children = {a["id"] for a in home["accessories"] if a.get("bridgeID") == request["objectID"]}
        if not children or children != set(request["bridgedAccessoryIDs"]):
            raise ValueError("Bridged accessory list changed; inspect before removal")
        opaque = {s["id"] for s in home["scenes"] if not s.get("actions") or any(a.get("kind") != "characteristicWrite" or a.get("supported") is False for a in s["actions"])}
        if opaque != set(request["auditedOpaqueSceneIDs"]):
            raise ValueError("Opaque scene audit list changed; inspect before removal")
    elif "bridgedAccessoryIDs" in request or "auditedOpaqueSceneIDs" in request:
        raise ValueError("Bridge audit fields require remove_bridge")
    def value(identifier, scalar):
        if identifier not in chars: raise ValueError("Characteristic UUID not found in current Home")
        return normalize(scalar, chars[identifier])
    if request["operation"] == "set_characteristic": request["value"] = value(request["objectID"], request["value"])
    for item in request.get("actions", []): item["value"] = value(item["characteristicID"], item["value"])
    if request.get("actionUpdates"):
        scene = next((s for s in home["scenes"] if s["id"] == request["objectID"]), None)
        if not scene: raise ValueError("Scene UUID not found")
        for item in request["actionUpdates"]:
            action = next((a for a in scene["actions"] if a.get("id") == item["actionID"]), None)
            if not action or action.get("kind") != "characteristicWrite": raise ValueError("Supported action UUID not found")
            item["value"] = value(action["characteristicID"], item["value"])
    for field in ("events", "endEvents"):
        for item in request.get(field, []):
            if item["kind"] == "characteristic": item["value"] = value(item["characteristicID"], item["value"])
    def condition(node):
        if node.get("kind") == "characteristic": node["value"] = value(node["characteristicID"], node["value"])
        for child in node.get("children", []): condition(child)
    for field in ("conditions", "additionalConditions"):
        if field in request: condition(request[field])


class Client:
    def __init__(self, device):
        self.device = device

    def transfer(self, direction, source, destination):
        command = ["xcrun", "devicectl", "device", "copy", direction, "--quiet",
                   "--device", self.device, "--domain-type", "appDataContainer",
                   "--domain-identifier", BUNDLE, "--source", str(source),
                   "--destination", str(destination)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
        if result.returncode:
            raise RuntimeError("Device file transfer failed. Keep the paired phone unlocked and HomeKitten's Agent Access screen open.")

    def read(self, relative):
        with tempfile.TemporaryDirectory(prefix="homekitten-agent-") as temp:
            output = pathlib.Path(temp) / "response.json"
            self.transfer("from", "Documents/AgentBridge/" + relative, output)
            return json.loads(output.read_text())

    def inventory(self):
        result = self.read("inventory.json")
        captured = datetime.datetime.fromisoformat(result["capturedAt"].replace("Z", "+00:00"))
        age = (datetime.datetime.now(datetime.timezone.utc) - captured).total_seconds()
        if not result.get("active") or age > 15 or age < -5:
            raise RuntimeError("Bridge is disconnected or inventory is stale. Connect on HomeKitten's Agent Access screen.")
        return result

    def submit(self, arguments):
        if arguments.get("operation") not in OPERATIONS:
            raise ValueError("Unsupported operation")
        request = json.loads(json.dumps(arguments, allow_nan=False))
        for key in ("id", "sessionID"):
            request.pop(key, None)
        request["homeID"] = str(uuid.UUID(request["homeID"])).upper()
        for key in ("objectID", "roomID"):
            if request.get(key):
                request[key] = str(uuid.UUID(request[key])).upper()
        if request["operation"] in ("delete_scene", "delete_automation"):
            if not request.get("objectID"):
                raise ValueError("Deletion requires objectID")
            if set(request) - {"operation", "homeID", "objectID"}:
                raise ValueError("Deletion accepts only operation, homeID, and objectID")
        for item in request.get("actions", []):
            item["characteristicID"] = str(uuid.UUID(item["characteristicID"])).upper()
        if "sceneIDs" in request:
            request["sceneIDs"] = [str(uuid.UUID(value)).upper() for value in request["sceneIDs"]]
        media.validate_fields(request)
        validate_automation_rules(request)
        validate_extension(request)
        request["id"] = str(uuid.uuid4()).upper()
        inventory = self.inventory()
        if not inventory.get("writesAllowed"):
            raise RuntimeError("Read-only session. Reconnect in HomeKitten with changes allowed.")
        wire = None
        condition = request.get("conditions", {})
        if condition.get("kind") == "person_presence":
            home, = [h for h in inventory["homes"] if h["id"] == request["homeID"]]
            if not inventory.get("signedPresenceVersion") or condition["personIDs"][0] not in {
                    p["id"] for p in home.get("presencePeople", [])}:
                raise ValueError("Selected person not available from signed Mac bridge")
        for event in request.get("events", []):
            if event["kind"] == "person_presence":
                if inventory.get("personPresenceVersion", 0) < 1:
                    raise RuntimeError("Install the Mac bridge with personPresenceVersion support")
                home, = [h for h in inventory["homes"] if h["id"] == request["homeID"]]
                if inventory.get("signedPresenceVersion") and set(event["personIDs"]) <= {
                        p["id"] for p in home.get("presencePeople", [])}:
                    wire = dict(event, nativeHomeID=home["nativeHomeID"])
                    continue
                wire = dict(kind=event["kind"], presenceEvent=event["presenceEvent"],
                            nativeHomeID=home["nativeHomeID"], selectedMemberIDs=resolve_people(home, event))
            elif event["kind"] == "clone_presence":
                if inventory.get("presenceCloneVersion", 0) < 1:
                    raise RuntimeError("Install HomeKitten with presenceCloneVersion support")
                expected = {"every_exit": "everyExit", "every_entry": "everyEntry"}[event["presenceEvent"]]
                source, = [e for h in inventory["homes"] if h["id"] == request["homeID"]
                           for a in h["automations"] if a["id"] == event["sourceAutomationID"]
                           for e in a.get("events") or [] if e.get("id") == event["sourceEventID"]
                           and e.get("presenceUserType") == "customUsers" and e.get("presenceEventType") == expected
                           and e.get("nativeEventID")]
                wire = dict(event, nativeSourceID=source["nativeEventID"], selectedMemberIDs=selected_members(source))
        if (request["operation"] == "create_event_automation" or any(key in request for key in RULE_FIELDS)) and inventory.get("automationWritesVersion", 0) < 1:
            raise RuntimeError("This app build does not support event automation writes; install the updated HomeKitten app.")
        if request["operation"] in ("delete_scene", "delete_automation") and inventory.get("deletionWritesVersion", 0) < 1:
            raise RuntimeError("This app build does not support deletion; install the updated HomeKitten app.")
        def contains_kind(node, kinds):
            return isinstance(node, dict) and (node.get("kind") in kinds or any(contains_kind(child, kinds) for child in node.get("children", [])))
        if ("additionalConditions" in request or contains_kind(request.get("conditions"), {"presence"})) and inventory.get("conditionCompositionVersion", 0) < 1:
            raise RuntimeError("This app build does not support condition composition; install the updated HomeKitten app.")
        if inventory.get("timeConditionWritesVersion", 0) < 1 and any(
                contains_kind(request.get(field), TIME_CONDITIONS)
                for field in ("conditions", "additionalConditions")):
            raise RuntimeError("Install the HomeKitten app with timeConditionWritesVersion support")
        if any(e.get("presenceEvent") == "every_entry" for key in ("events", "endEvents") for e in request.get(key, [])) and inventory.get("automationWritesVersion", 0) < 2:
            raise RuntimeError("Install the signed app with every-entry event support")
        if any(e.get("kind") == "threshold" for key in ("events", "endEvents") for e in request.get(key, [])) and inventory.get("thresholdWritesVersion", 0) < 1:
            raise RuntimeError("Install the signed app with thresholdWritesVersion")
        capability = EXTENSION_CAPABILITIES.get(request["operation"])
        if capability and inventory.get(capability, 0) < 1:
            raise RuntimeError("Install the signed HomeKitten app with " + capability)
        if request["operation"] == media.OPERATION:
            if not isinstance(self, LocalClient) or self.directory != media.BRIDGE.resolve():
                raise ValueError("Media removal requires the installed signed local Mac bridge")
            media.preflight(inventory, request)
        normalize_request(request, inventory)
        request["sessionID"] = inventory["sessionID"]
        # Keep native member references in the local bridge envelope only.
        envelope = dict(request, events=[wire]) if wire else request
        encoded = json.dumps(envelope, allow_nan=False).encode()
        if len(encoded) > 65536:
            raise ValueError("Request too large")
        store = BackupStore()
        backup = store.capture(inventory, label="before:" + request["operation"], request=request, identifier=request["id"])
        record = store.load(backup["id"])
        if request["operation"] == "set_characteristic":
            # Cached state is not a reliable rollback value for a physical write.
            read = self.live_read({"homeID": request["homeID"], "characteristicIDs": [request["objectID"]]})
            record["beforeRead"] = read
        recovery = recovery_scope(request, backup["id"], inventory)
        record["recoveryScope"] = recovery
        store.write(record)
        if "kind" in recovery:
            try:
                preview = recovery_plan(store, self, **recovery)
                recovery_status = {"state": preview["state"], "blocked": preview["blocked"], "scope": recovery}
            except (ValueError, KeyError, TypeError, RuntimeError) as error:
                recovery_status = {"state": "blocked", "reason": str(error), "scope": recovery}
        else:
            recovery_status = recovery
        record["recoveryAssessment"] = recovery_status
        record["status"] = "submission_indeterminate"
        store.write(record)  # Write-ahead receipt: never replay after an uncertain transfer.
        with tempfile.TemporaryDirectory(prefix="homekitten-agent-") as temp:
            incoming = pathlib.Path(temp) / (request["id"] + ".json")
            incoming.write_bytes(encoded)
            try:
                self.transfer("to", incoming, "Documents/AgentBridge/incoming/" + incoming.name)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                raise RuntimeError("Submission uncertain; retrieve transaction " + request["id"] +
                                   "; backupID is the same UUID. Inspect Home before retrying.") from error
        record["status"] = "submitted"
        try:
            store.write(record)
        except (OSError, RuntimeError) as error:
            raise RuntimeError("Request transferred but receipt update failed; retrieve transaction " + request["id"] +
                               "; backupID is the same UUID. Do not replay.") from error
        if request["operation"] == media.OPERATION:
            try:
                media.run_transaction(self, request, inventory)
            except (ValueError, KeyError, TypeError, RuntimeError, OSError, subprocess.TimeoutExpired) as error:
                raise RuntimeError(f"Media transaction {request['id']}. {error} Retrieve the existing result. Do not replay.") from error
        return {"id": request["id"], "state": "submitted", "backupID": backup["id"],
                "backupPath": backup["path"], "recovery": recovery_status, "message": "Queued for automatic execution in the authorized session; use home_change_result to retrieve the outcome."}

    def result(self, transaction):
        transaction = str(uuid.UUID(transaction)).upper()
        try:
            result = self.read("responses/" + transaction + ".json")
            store = BackupStore()
            if store.path(transaction).exists():
                record = store.load(transaction)
                request = record.get("request") or {}
                if (result.get("state") == "completed" and request.get("events")
                        and (request["events"][0].get("kind") in ("clone_presence", "person_presence")
                             or request.get("conditions", {}).get("kind") == "person_presence")):
                    if (record.get("outcome") or {}).get("selectionVerified"):
                        return record["outcome"]
                    for attempt in range(5):
                        try:
                            verify_presence_copy(self.inventory(), request, result["message"])
                            result["selectionVerified"] = True
                            break
                        except (ValueError, KeyError, TypeError, RuntimeError):
                            if attempt == 4:
                                result.update(state="unverified", selectionVerified=False,
                                              message=result["message"] + ". Selection unverified. Inspect before enabling. Do not replay.")
                            else:
                                time.sleep(0.5)
                record["status"] = result.get("state", "unknown")
                record["outcome"] = result
                store.write(record)
            return result
        except RuntimeError:
            raise RuntimeError("Request is queued or device is unavailable; retry result retrieval")

    def read_result(self, transaction):
        transaction = str(uuid.UUID(transaction)).upper()
        try:
            return self.read("read-responses/" + transaction + ".json")
        except RuntimeError:
            return {"id": transaction, "state": "queued", "message": "Retry home_read_result with this id; the app has not returned an outcome."}

    def live_read(self, arguments):
        home = str(uuid.UUID(arguments["homeID"])).upper()
        ids = arguments["characteristicIDs"]
        if not isinstance(ids, list) or not 1 <= len(ids) <= 10:
            raise ValueError("Provide 1–10 characteristic UUIDs")
        ids = [str(uuid.UUID(item)).upper() for item in ids]
        if len(set(ids)) != len(ids):
            raise ValueError("Duplicate characteristic UUIDs")
        inventory = self.inventory()
        if not inventory.get("liveReadsSupported"):
            raise RuntimeError("This app build does not support live reads; install the updated HomeKitten app.")
        request = {"id": str(uuid.uuid4()).upper(), "sessionID": inventory["sessionID"],
                   "homeID": home, "characteristicIDs": ids}
        with tempfile.TemporaryDirectory(prefix="homekitten-read-") as temp:
            incoming = pathlib.Path(temp) / (request["id"] + ".json")
            incoming.write_text(json.dumps(request))
            self.transfer("to", incoming, "Documents/AgentBridge/reads/" + incoming.name)
        deadline = time.monotonic() + 40
        while True:
            result = self.read_result(request["id"])
            if result.get("state") not in ("queued", "executing") or time.monotonic() >= deadline:
                return result
            time.sleep(0.5)


class LocalClient(Client):
    """Use the running signed Mac app's private bridge directory."""
    def __init__(self, directory):
        self.directory = pathlib.Path(directory).expanduser().resolve()

    def inventory(self):
        inventory = super().inventory()
        if sys.platform == "darwin" and self.directory == media.BRIDGE.resolve():
            media.enrich(inventory)
        return inventory

    def transfer(self, direction, source, destination):
        relative = str(source if direction == "from" else destination)
        prefix = "Documents/AgentBridge/"
        if not relative.startswith(prefix):
            raise ValueError("Invalid bridge path")
        target = (self.directory / relative[len(prefix):]).resolve()
        if not target.is_relative_to(self.directory):
            raise ValueError("Path escapes the bridge directory")
        try:
            if direction == "from":
                shutil.copyfile(target, destination)
            elif direction == "to":
                # Publish complete requests atomically so the app never sees partial JSON.
                with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".request-", delete=False) as output:
                    temporary = pathlib.Path(output.name)
                    try:
                        output.write(pathlib.Path(source).read_bytes())
                        output.flush()
                        os.replace(temporary, target)
                    finally:
                        temporary.unlink(missing_ok=True)
            else:
                raise ValueError("Invalid transfer direction")
        except OSError as error:
            raise RuntimeError("Local bridge file access failed. Keep the signed Mac app running with Agent Access connected.") from error


def tool_definitions():
    scalar = {"type": ["boolean", "number", "string"]}
    event = {"oneOf": [
        {"type": "object", "additionalProperties": False, "required": ["kind", "characteristicID"], "anyOf": [{"required": ["minValue"]}, {"required": ["maxValue"]}], "properties": {
            "kind": {"const": "threshold"}, "characteristicID": {"type": "string", "format": "uuid"}, "minValue": {"type": "number"}, "maxValue": {"type": "number"}}},
        {"type": "object", "additionalProperties": False, "required": ["kind", "characteristicID", "value"], "properties": {
            "kind": {"const": "characteristic"}, "characteristicID": {"type": "string", "format": "uuid"}, "value": scalar}},
        {"type": "object", "additionalProperties": False, "required": ["kind", "hour", "minute"], "properties": {
            "kind": {"const": "calendar"}, "hour": {"type": "integer", "minimum": 0, "maximum": 23}, "minute": {"type": "integer", "minimum": 0, "maximum": 59}}},
        {"type": "object", "additionalProperties": False, "required": ["kind", "significantEvent"], "properties": {
            "kind": {"const": "significant_time"}, "significantEvent": {"enum": ["sunrise", "sunset"]}, "offsetMinutes": {"type": "integer", "minimum": -720, "maximum": 720}}},
        {"type": "object", "additionalProperties": False, "required": ["kind", "presenceEvent"], "properties": {
            "kind": {"const": "presence"}, "presenceEvent": {"enum": ["first_entry", "last_exit", "every_entry"]}, "presenceUser": {"enum": ["home_users", "current_user"]}}},
        {"type": "object", "additionalProperties": False, "required": ["kind", "personIDs", "presenceEvent"],
         "description": "New disabled automation only. Choose one or more IDs from this Home's presencePeople. Require selectionVerified before enabling.",
         "properties": {"kind": {"const": "person_presence"}, "presenceEvent": {"enum": ["every_exit", "every_entry"]},
                        "personIDs": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"type": "string", "format": "uuid"}}}},
        {"type": "object", "additionalProperties": False, "required": ["kind", "sourceAutomationID", "sourceEventID", "presenceEvent"],
         "description": "Copy one custom-user start event into a new disabled automation. Verify selected people before enabling.",
         "properties": {"kind": {"const": "clone_presence"}, "sourceAutomationID": {"type": "string", "format": "uuid"},
                        "sourceEventID": {"type": "string", "format": "uuid"}, "presenceEvent": {"enum": ["every_exit", "every_entry"]}}},
        {"type": "object", "additionalProperties": False, "required": ["kind", "durationSeconds"], "properties": {
            "kind": {"const": "duration"}, "durationSeconds": {"type": "number", "exclusiveMinimum": 0, "maximum": 86400}}}
    ]}
    condition = {"oneOf": [
        {"type": "object", "additionalProperties": False, "required": ["kind", "hour", "minute"], "properties": {
            "kind": {"enum": list(TIME_CONDITIONS)}, "hour": {"type": "integer", "minimum": 0, "maximum": 23},
            "minute": {"type": "integer", "minimum": 0, "maximum": 59}}},
        {"type": "object", "additionalProperties": False, "required": ["kind", "significantEvent"], "properties": {
            "kind": {"enum": list(TIME_CONDITIONS)}, "significantEvent": {"enum": ["sunrise", "sunset"]},
            "offsetMinutes": {"type": "integer", "minimum": -720, "maximum": 720}}},
        {"type": "object", "additionalProperties": False, "required": ["kind", "presence", "personIDs"],
         "description": "New disabled characteristic rule only. Verify selectionVerified before enabling.",
         "properties": {"kind": {"const": "person_presence"}, "presence": {"enum": ["at_home", "not_home"]},
                        "personIDs": {"type": "array", "minItems": 1, "maxItems": 1, "items": {"type": "string", "format": "uuid"}}}},
        {"type": "object", "additionalProperties": False, "required": ["kind", "presence"], "properties": {
            "kind": {"const": "presence"}, "presence": {"enum": ["at_home", "not_home"]}, "presenceUser": {"enum": ["home_users", "current_user"]}}},
        {"type": "object", "additionalProperties": False, "required": ["kind", "characteristicID", "value"], "properties": {
            "kind": {"const": "characteristic"}, "characteristicID": {"type": "string", "format": "uuid"}, "comparison": {"enum": COMPARISONS}, "value": scalar}},
        {"type": "object", "additionalProperties": False, "required": ["kind", "children"], "properties": {
            "kind": {"enum": ["all", "any", "not"]}, "children": {"type": "array", "minItems": 1, "maxItems": 32, "items": {"$ref": "#/$defs/condition"}}}}
    ]}
    definitions = [
        {"name": "home_inventory", "description": "Read current HomeKit configuration with UUIDs, Mac presencePeople and matched personNames on events and predicates, automation events, predicate conditions, timing/recurrence rules, and attached actions. Mac nativeMediaActions are separate from scalar actions. Check mediaStatus before assuming coverage. Characteristic values are cached, not fresh sensor reads.",
         "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
        {"name": "home_change_execute", "description": "Execute one HomeKit change automatically in a app-authorized connection session. A durable checksum-verified inventory backup and write-ahead receipt are required before submission; returns backupID and recovery assessment. update_scene replaces scalar actions and blocks known Mac media. remove_media_pause requires the exact request from home_media_pause_preview. Never use scalar removal for media. create_timer and create_event_automation default to disabled. Event/condition arrays replace existing rules; conditions are declarative all/any/not/characteristic/presence/before_time/after_time trees. additionalConditions ANDs with the existing native predicate without reconstructing or dropping any clause. Updates disable the automation while editing; failures may leave it disabled. delete_scene and delete_automation require objectID and accept no other change fields. Deletion is permanent and backed up first. Automation deletion keeps shared scenes; its HomeKit-owned actions belong to the deleted rule. Scenes referenced by any automation or owned by HomeKit cannot be deleted. normalize_automation_conditions flattens redundant native AND groups while preserving characteristic identity/value pairs, OR/NOT and all native clauses; accepts only target UUID. rename_service changes one exact service name; set_service_type changes switch/outlet presentation. delete_room, delete_group and delete_zone require an empty unreferenced object and never cascade. remove_bridge requires complete bridgedAccessoryIDs and auditedOpaqueSceneIDs lists, rejects remaining scene/group/native-rule references, and permanently removes the bridge pairing and children without an automatic inverse.",
         "inputSchema": {"type": "object", "required": ["operation", "homeID"],
                         "additionalProperties": False, "$defs": {"condition": condition}, "properties": {
                             "operation": {"type": "string", "enum": OPERATIONS},
                             "mediaActionID": {"type": "string", "format": "uuid"},
                             "mediaAccessoryID": {"type": "string", "format": "uuid"},
                             "mediaPlanToken": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                             "associatedServiceType": {"type": "string", "description": "set_service_type only: fan/lightbulb/outlet service type UUID, or empty string to clear"},
                             "homeID": {"type": "string", "format": "uuid"},
                             "objectID": {"type": "string", "format": "uuid"},
                             "roomID": {"type": "string", "format": "uuid", "description": "Destination room UUID for assign_accessory; must belong to the selected Home."},
                             "name": {"type": "string"},
                             "value": {"type": ["boolean", "number", "string"]},
                             "actions": {"type": "array", "items": {"type": "object", "required": ["characteristicID", "value"], "properties": {
                                 "characteristicID": {"type": "string", "format": "uuid"},
                                 "value": {"type": ["boolean", "number", "string"]}}}},
                             "sceneIDs": {"type": "array", "items": {"type": "string", "format": "uuid"}},
                             **{field: {"type": "array", "maxItems": 512, "uniqueItems": True, "items": {"type": "string", "format": "uuid"}} for field in ("serviceIDs", "addServiceIDs", "removeServiceIDs", "roomIDs", "addRoomIDs", "removeRoomIDs", "removeActionIDs", "bridgedAccessoryIDs", "auditedOpaqueSceneIDs")},
                             "actionUpdates": {"type": "array", "maxItems": 512, "items": {"type": "object", "additionalProperties": False, "required": ["actionID", "value"], "properties": {"actionID": {"type": "string", "format": "uuid"}, "value": scalar}}},
                             "referenceMappings": {"type": "array", "minItems": 1, "maxItems": 64, "items": {"type": "object", "additionalProperties": False, "required": ["sourceID", "targetID"], "properties": {"sourceID": {"type": "string", "format": "uuid"}, "targetID": {"type": "string", "format": "uuid"}}}},
                             "fireDate": {"type": "string", "description": "Future ISO 8601 UTC date, e.g. 2026-10-07T12:00:00Z"},
                             "recurrenceMinutes": {"type": "integer", "minimum": 1, "maximum": 525600},
                             "enabled": {"type": "boolean"},
                             "events": {"type": "array", "minItems": 1, "maxItems": 32, "items": event, "description": "Replace all start events; duration is supported only in endEvents."},
                             "endEvents": {"type": "array", "maxItems": 32, "items": event},
                             "conditions": {"$ref": "#/$defs/condition"},
                             "additionalConditions": {"$ref": "#/$defs/condition", "description": "update_automation only: AND with the native existing predicate, preserving all presence/time/OR/custom-user clauses. Mutually exclusive with conditions/clearConditions."},
                             "clearConditions": {"type": "boolean", "description": "true removes the predicate; omit to preserve it. Mutually exclusive with conditions."},
                             "recurrenceWeekdays": {"type": "array", "maxItems": 7, "uniqueItems": True, "items": {"type": "integer", "minimum": 1, "maximum": 7}, "description": "Foundation weekday: Sunday=1. [] means every day."},
                             "executeOnce": {"type": "boolean"}}}},
        {"name": "home_change_result", "description": "Read execution outcome by transaction UUID.",
         "inputSchema": {"type": "object", "required": ["id"], "properties": {"id": {"type": "string", "format": "uuid"}}, "additionalProperties": False}},
        {"name": "home_read_characteristics", "description": "Request fresh HomeKit reads for 1–10 characteristic UUIDs in one Home. Works in read-only sessions. Returns per-characteristic values and readAt timestamps, or explicit errors/timeouts without cached fallback. Homebridge plugin/device freshness can vary. A queued/executing response can be retrieved with home_read_result.",
         "annotations": {"readOnlyHint": True},
         "inputSchema": {"type": "object", "required": ["homeID", "characteristicIDs"], "additionalProperties": False,
                         "properties": {"homeID": {"type": "string", "format": "uuid"},
                                        "characteristicIDs": {"type": "array", "minItems": 1, "maxItems": 10, "uniqueItems": True,
                                                              "items": {"type": "string", "format": "uuid"}}}}},
        {"name": "home_read_result", "description": "Retrieve a queued or executing live-read request by id without submitting another request.",
         "annotations": {"readOnlyHint": True},
         "inputSchema": {"type": "object", "required": ["id"], "additionalProperties": False,
                         "properties": {"id": {"type": "string", "format": "uuid"}}}}
    ]
    recovery_properties = {"identifier": {"type": "string", "format": "uuid"},
                           "home_id": {"type": "string", "format": "uuid"},
                           "kind": {"enum": ["accessory", "scene", "automation", "characteristic", "group", "zone", "room", "scene_patch", "service"]},
                           "object_id": {"type": "string", "format": "uuid"},
                           "characteristic_ids": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"type": "string", "format": "uuid"}},
                           "fields": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"enum": [
                               "name", "roomID", "actions", "value", "enabled", "sceneIDs", "events", "endEvents", "conditions",
                               "additionalConditions", "clearConditions", "recurrenceWeekdays", "executeOnce", "serviceIDs", "roomIDs", "associatedServiceType"]}}}
    for name, description, properties, required, readonly in [
        ("home_backup_create", "Save and checksum-verify a durable private inventory backup. Values are cached; public API limitations are recorded.", {"label": {"type": "string"}}, [], True),
        ("home_backup_list", "List private agent backups and integrity status without dumping Home metadata.", {}, [], True),
        ("home_restore_preview", "Preview recovery of one existing object by exact UUID; unsupported rules block recovery. Omit fields for all supported settings. No Home writes.", recovery_properties, ["identifier", "home_id", "kind", "object_id"], True),
        ("home_restore_apply", "Apply a preview using its planToken, back up before each write, stop on failure/uncertain transaction, verify configuration. Never runs scenes or recreates missing objects.", dict(recovery_properties, planToken={"type": "string"}), ["identifier", "home_id", "kind", "object_id", "planToken"], False)
    ]:
        definitions.append({"name": name, "description": description, "annotations": {"readOnlyHint": readonly},
                            "inputSchema": {"type": "object", "additionalProperties": False, "properties": properties, "required": required}})
    definitions.append({"name": "home_migration_plan", "description": "Read-only hardware-identity and service/characteristic compatibility audit with add-first requests for rooms, groups and scalar scene patches. Audits native rule and hidden references; never authorizes retirement or physical parity.", "annotations": {"readOnlyHint": True},
                        "inputSchema": {"type": "object", "additionalProperties": False, "required": ["homeID", "pairs"], "properties": {"homeID": {"type": "string", "format": "uuid"},
                            "pairs": {"type": "array", "minItems": 1, "maxItems": 128, "items": {"type": "object", "additionalProperties": False, "required": ["sourceID", "targetID"], "properties": {"sourceID": {"type": "string", "format": "uuid"}, "targetID": {"type": "string", "format": "uuid"}}}}}}})
    definitions.append({"name": "home_media_pause_preview",
                        "description": "Inspect one Apple TV Pause in the Mac Home editor and cancel without saving. Local or SSH via the signed HomeKitten Media Editor. Start on the matching Home dashboard. Returns the exact guarded removal request.",
                        "annotations": {"readOnlyHint": True},
                        "inputSchema": {"type": "object", "additionalProperties": False, "required": ["homeID", "objectID"],
                                        "properties": {k: {"type": "string", "format": "uuid"} for k in ("homeID", "objectID")}}})
    return definitions


def dispatch(client, method, params):
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {}}, "serverInfo": {"name": "homekitten-usb", "version": "1.10.0"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": tool_definitions()}
    if method == "tools/call":
        args = params.get("arguments", {})
        try:
            name = params["name"]
            if name == "home_inventory":
                result = public_inventory(client)
            elif name in ("home_change_execute", "home_change_propose"):
                result = client.submit(args)
            elif name == "home_change_result":
                result = client.result(args["id"])
            elif name == "home_read_characteristics":
                result = client.live_read(args)
            elif name == "home_read_result":
                result = client.read_result(args["id"])
            elif name == "home_backup_create":
                result = BackupStore().capture(client.inventory(), label=args.get("label", "manual"))
            elif name == "home_backup_list":
                result = BackupStore().list()
            elif name == "home_restore_preview":
                result = recovery_plan(BackupStore(), client, **args)
            elif name == "home_restore_apply":
                result = recovery_restore(BackupStore(), client, args)
            elif name == "home_media_pause_preview":
                result = media.preview(client, **args)
            elif name == "home_migration_plan":
                result = migration_plan(client.inventory(), **args)
            else:
                raise ValueError("Unknown tool")
            return {"content": [{"type": "text", "text": json.dumps(result)}]}
        except (ValueError, KeyError, TypeError, OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            return {"content": [{"type": "text", "text": str(error)}], "isError": True}
    raise ValueError("Unknown method")


def serve(client, input_stream=sys.stdin, output_stream=sys.stdout):
    for line in input_stream:
        message = None
        try:
            message = json.loads(line)
            if "id" not in message:
                continue
            result = dispatch(client, message["method"], message.get("params", {}))
            response = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        except (ValueError, KeyError, TypeError) as error:
            response = {"jsonrpc": "2.0", "id": message.get("id") if isinstance(message, dict) else None,
                        "error": {"code": -32600, "message": str(error)}}
        print(json.dumps(response), file=output_stream, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    transport = parser.add_mutually_exclusive_group(required=True)
    transport.add_argument("--device", help="Paired iPhone or iPad UDID")
    transport.add_argument("--local-bridge", type=pathlib.Path, help="Running Mac app AgentBridge directory")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("inventory")
    commands.add_parser("mcp")
    commands.add_parser("backup").add_argument("--label", default="manual")
    commands.add_parser("backups")
    for command in ("restore-preview", "restore"):
        commands.add_parser(command).add_argument("request", type=pathlib.Path)
    commands.add_parser("submit").add_argument("request", type=pathlib.Path)
    commands.add_parser("result").add_argument("id")
    commands.add_parser("media-pause-preview").add_argument("request", type=pathlib.Path)
    commands.add_parser("migration-plan").add_argument("request", type=pathlib.Path)
    commands.add_parser("read").add_argument("request", type=pathlib.Path)
    commands.add_parser("read-result").add_argument("id")
    args = parser.parse_args()
    client = LocalClient(args.local_bridge) if args.local_bridge else Client(args.device)
    if args.command == "mcp":
        serve(client)
        return
    try:
        if args.command == "inventory":
            result = public_inventory(client)
        elif args.command == "backup":
            result = BackupStore().capture(client.inventory(), label=args.label)
        elif args.command == "backups":
            result = BackupStore().list()
        elif args.command == "restore-preview":
            result = recovery_plan(BackupStore(), client, **json.loads(args.request.read_text()))
        elif args.command == "restore":
            result = recovery_restore(BackupStore(), client, json.loads(args.request.read_text()))
        elif args.command == "submit":
            result = client.submit(json.loads(args.request.read_text()))
        elif args.command == "media-pause-preview":
            result = media.preview(client, **json.loads(args.request.read_text()))
        elif args.command == "migration-plan":
            result = migration_plan(client.inventory(), **json.loads(args.request.read_text()))
        elif args.command == "read":
            result = client.live_read(json.loads(args.request.read_text()))
        elif args.command == "read-result":
            result = client.read_result(args.id)
        else:
            result = client.result(args.id)
        print(json.dumps(result, indent=2))
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
