import datetime
import importlib.util
import io
import json
import pathlib
import tempfile
import unittest
import uuid
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("homekit_agent", pathlib.Path(__file__).parents[1] / "scripts/homekit_agent.py")
agent = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(agent)


class AgentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        environment = patch.dict(agent.os.environ, {"HOMEKITTEN_BACKUP_DIR": directory.name})
        environment.start()
        self.addCleanup(environment.stop)

    def test_signed_inventory_annotates_conditions_and_rejects_wrong_selection(self):
        home, member, char, scene, rule = [str(uuid.uuid4()).upper() for _ in range(5)]
        event = dict(kind="HMPresenceEvent", presenceUserType="customUsers", presenceEventType="firstEntryOrAtHome",
                     personIDs=[member])
        trigger = dict(id=rule, enabled=False, sceneIDs=[scene],
                       events=[dict(characteristicID=char, triggerValue=0)],
                       predicate=dict(operator="equal", left=dict(keyPath="presence"), right=dict(value=event)))
        data = dict(homes=[dict(id=home, presencePeople=[dict(id=member, name="Sam")],
                               presencePeopleStatus="matchedMacHomeStore", automations=[trigger])],
                    signedPresenceVersion=1, personPresenceVersion=1)
        with patch.object(agent, "presence_people", side_effect=AssertionError("No additional store read")):
            agent.public_inventory(unittest.mock.Mock(inventory=lambda: data))
        self.assertEqual(event["personNames"], ["Sam"])
        request = dict(homeID=home, name="Probe", operation="create_event_automation", enabled=False, sceneIDs=[scene],
                       events=[dict(kind="characteristic", characteristicID=char, value=0)],
                       conditions=dict(kind="person_presence", personIDs=[member], presence="at_home"))
        agent.validate_automation_rules(request)
        message = "Event automation saved: " + rule
        agent.verify_presence_copy(data, request, message)
        for fields in (dict(enabled=True), dict(operation="update_automation"),
                       dict(conditions=dict(request["conditions"], personIDs=[]))):
            with self.assertRaises(ValueError):
                agent.validate_automation_rules(dict(request, **fields))
        event["personIDs"] = [str(uuid.uuid4()).upper()]
        with self.assertRaises(ValueError):
            agent.verify_presence_copy(data, request, message)
        agent.annotate_presence(data["homes"][0])
        self.assertNotIn("personNames", event)

    def test_person_presence_without_template(self):
        home, native, member, peer, outsider, scene, saved = [uuid.uuid4() for _ in range(7)]
        database = agent.BackupStore().directory / "people.sqlite"
        db = agent.sqlite3.connect(database)
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE ZMKFHOME (Z_PK, ZMODELID, ZOWNER);
            CREATE TABLE ZMKFUSER (Z_PK, ZHOME, ZMODELID, ZFIRSTNAME, ZINVITATION);
        """)
        db.execute("INSERT INTO ZMKFHOME VALUES(1,?,1)", (native.bytes,))
        db.executemany("INSERT INTO ZMKFUSER VALUES(?,?,?,?,?)", [
            (1, 1, member.bytes, None, None), (2, 1, peer.bytes, "Sam", None),
            (3, 2, outsider.bytes, "Other", None), (4, 1, outsider.bytes, "Pending", 1)])
        db.commit()
        h = {"id": str(home).upper(), "nativeHomeID": str(native).upper(), "accessories": [], "automations": []}
        inventory = {"writesAllowed": True, "sessionID": "live", "personPresenceVersion": 1,
                     "automationWritesVersion": 2, "homes": [h]}
        client = agent.LocalClient(database.parent)
        captured = []
        def transfer(direction, path, destination):
            captured.append(json.loads(pathlib.Path(path).read_text()))
        labels = database.parent / "names.json"
        with (patch.object(client, "inventory", return_value=inventory), patch.object(client, "transfer", side_effect=transfer),
              patch.object(agent.media, "DATABASE", database), patch.object(agent, "PERSON_LABELS", labels)):
            roster = agent.public_inventory(client)["homes"][0]["presencePeople"]
            self.assertEqual({p["name"] for p in roster}, {"Home owner", "Sam"})
            self.assertNotIn(str(member).upper(), json.dumps(roster))
            ids = [p["id"] for p in roster]
            labels.write_text(json.dumps({ids[0]: "Local alias"}))
            self.assertEqual(agent.public_inventory(client)["homes"][0]["presencePeople"][0]["name"], "Local alias")
            event = {"kind": "person_presence", "personIDs": ids, "presenceEvent": "every_entry"}
            request = {"operation": "create_event_automation", "homeID": h["id"], "name": "Arrival",
                       "events": [event], "sceneIDs": [str(scene).upper()]}
            for bad in ({"enabled": True}, {"operation": "update_automation", "objectID": str(saved)},
                        {"events": [event, event]}, {"endEvents": [event]},
                        *({"events": [dict(event, **fields)]} for fields in (
                            {"personIDs": []}, {"personIDs": [ids[0], ids[0].lower()]},
                            {"personIDs": [str(outsider)]}, {"personIDs": [str(member)]},
                            {"presenceEvent": "last_exit"}, {"sourceEventID": str(saved)},
                            {"selectedMemberIDs": [str(outsider)]}))):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    client.submit(dict(request, **bad))
            with patch.dict(inventory, personPresenceVersion=0), self.assertRaises(RuntimeError):
                client.submit(request)
            self.assertEqual(captured, [])
            client.submit(request)
            wire, = captured[0]["events"]
            self.assertEqual(wire["selectedMemberIDs"], sorted([str(member).upper(), str(peer).upper()]))
            self.assertEqual(wire["nativeHomeID"], h["nativeHomeID"])
            self.assertNotIn("sourceAutomationID", wire)
            saved_event = {"presenceUserType": "customUsers", "presenceEventType": "everyEntry"}
            h["automations"].append({"id": str(saved).upper(), "events": [saved_event], "enabled": False,
                                     "sceneIDs": request["sceneIDs"]})
            with patch.object(agent, "selected_members", return_value=wire["selectedMemberIDs"]):
                agent.verify_presence_copy(inventory, request, str(saved))
                agent.public_inventory(client)
                self.assertEqual(set(saved_event["personIDs"]), set(ids))
            with patch.object(agent, "selected_members", return_value=[str(member).upper()]), self.assertRaises(ValueError):
                agent.verify_presence_copy(inventory, request, str(saved))
            db.execute("DELETE FROM ZMKFUSER WHERE Z_PK=1")
            db.commit()
            with self.assertRaises(ValueError):
                client.submit(request)
            self.assertIn("person_presence", json.dumps(agent.tool_definitions()))

    def test_presence_clone_submission(self):
        home, source, event, scene = [str(uuid.uuid4()).upper() for _ in range(4)]
        native, member = [str(uuid.uuid4()).upper() for _ in range(2)]
        start = {"id": event, "nativeEventID": native, "presenceUserType": "customUsers", "presenceEventType": "everyExit"}
        inventory = {"writesAllowed": True, "sessionID": "live", "automationWritesVersion": 2,
                     "presenceCloneVersion": 1, "homes": [{"id": home, "accessories": [], "automations": [{"id": source, "events": [start]}]}]}
        spec = {"kind": "clone_presence", "sourceAutomationID": source.lower(),
                "sourceEventID": event.lower(), "presenceEvent": "every_exit"}
        request = {"operation": "create_event_automation", "homeID": home, "name": "Copy",
                   "events": [spec], "sceneIDs": [scene]}
        client = agent.Client("device")
        captured = []
        def transfer(direction, path, destination):
            captured.append(json.loads(pathlib.Path(path).read_text()))
        with patch.object(client, "inventory", return_value=inventory), patch.object(client, "transfer", side_effect=transfer), \
                patch.object(agent, "selected_members", return_value=[member]):
            for bad in ({"enabled": True}, {"operation": "update_automation", "objectID": source},
                        {"endEvents": [spec]}, {"events": [spec, spec]}, {"homeID": scene},
                        *({"events": [dict(spec, **fields)]} for fields in (
                            {"sourceEventID": source}, {"sourceAutomationID": event}, {"sourceEventID": None},
                            {"presenceEvent": "every_entry"}, {"presenceUser": "home_users"}, {"selectedMemberIDs": [scene]}))):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    client.submit(dict(request, **bad))
            with patch.dict(inventory, presenceCloneVersion=0), self.assertRaises(RuntimeError):
                client.submit(request)
            with patch.dict(start, presenceUserType="homeUsers"), self.assertRaises(ValueError):
                client.submit(request)
            self.assertEqual(captured, [])
            receipt = client.submit(request)
            self.assertEqual(receipt["state"], "submitted")
            self.assertNotIn(member, json.dumps(agent.BackupStore().load(receipt["id"])))
            self.assertEqual(captured[0]["events"], [dict(spec, sourceAutomationID=source, sourceEventID=event,
                                                       nativeSourceID=native, selectedMemberIDs=[member])])
            saved = str(uuid.uuid4()).upper()
            saved_event = dict(start, nativeEventID=str(uuid.uuid4()))
            inventory["homes"][0]["automations"].append({"id": saved, "enabled": False, "sceneIDs": [scene],
                                                       "events": [saved_event]})
            message = "Event automation saved: " + saved
            agent.verify_presence_copy(inventory, captured[0], message)
            with patch.object(agent, "selected_members", side_effect=[[member], [scene]]), self.assertRaises(ValueError):
                agent.verify_presence_copy(inventory, captured[0], message)
            with patch.object(client, "read", return_value={"state": "completed", "message": message}):
                self.assertTrue(client.result(receipt["id"])["selectionVerified"])
            with patch.dict(start, presenceEventType="everyEntry"):
                client.submit(dict(request, enabled=False, events=[dict(spec, presenceEvent="every_entry")]))
            self.assertFalse(captured[1]["enabled"])
        self.assertIn("clone_presence", json.dumps(agent.tool_definitions()))

    def test_presence_members_are_exact_and_nonempty(self):
        database = agent.BackupStore().directory / "fixture.sqlite"
        event, other, member = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        spec = {"nativeEventID": str(event), "presenceEventType": "everyExit"}
        db = agent.sqlite3.connect(database)
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE ZMKFEVENT (Z_PK, ZTRIGGER, ZMODELID, ZUSER, ZACTIVATION, ZPRESENCETYPE);
            CREATE TABLE ZMKFTRIGGER (Z_PK, ZHOME);
            CREATE TABLE ZMKFUSER (Z_PK, ZHOME, ZMODELID);
            CREATE TABLE Z_99USERS_ (Z_99PRESENCEEVENTS_1, Z_146USERS_1);
            CREATE TABLE Z_102PRESENCEEVENTS_ (Z_99PRESENCEEVENTS_);
            INSERT INTO ZMKFTRIGGER VALUES (2, 1);
            INSERT INTO Z_99USERS_ VALUES (5, 3);
        """)
        db.execute("INSERT INTO ZMKFEVENT VALUES (5,2,?,NULL,1,'HMPresenceTypeUsersNotAtHome')", (event.bytes,))
        db.execute("INSERT INTO ZMKFUSER VALUES (3,1,?)", (member.bytes,))
        db.commit()
        self.assertEqual(agent.selected_members(spec, database), [str(member).upper()])
        for invalid in (dict(spec, nativeEventID=str(other)), dict(spec, presenceEventType="everyEntry")):
            with self.assertRaises(ValueError):
                agent.selected_members(invalid, database)
        for sql in ("INSERT INTO Z_102PRESENCEEVENTS_ VALUES(5)",
                    "DELETE FROM Z_102PRESENCEEVENTS_; UPDATE ZMKFUSER SET ZHOME=4",
                    "DELETE FROM Z_99USERS_"):
            db.executescript(sql)
            with self.assertRaises(ValueError):
                agent.selected_members(spec, database)

    def test_inventory_rejects_stale_or_disconnected(self):
        client = agent.Client("device")
        for record in [
            {"active": False, "capturedAt": datetime.datetime.now(datetime.timezone.utc).isoformat()},
            {"active": True, "capturedAt": "2000-01-01T00:00:00Z"},
        ]:
            with patch.object(client, "read", return_value=record), self.assertRaises(RuntimeError):
                client.inventory()

    def test_submission_uses_live_session_and_new_uuid(self):
        client = agent.Client("device")
        captured = []
        def transfer(direction, source, destination):
            captured.append((direction, json.loads(pathlib.Path(source).read_text()), destination))
        with patch.object(client, "inventory", return_value={"sessionID": "live-session", "writesAllowed": True}), patch.object(client, "transfer", side_effect=transfer):
            result = client.submit({"operation": "rename_accessory", "homeID": str(uuid.uuid4()), "objectID": str(uuid.uuid4()), "name": "Test", "sessionID": "forged", "id": "forged"})
        request = captured[0][1]
        self.assertEqual(request["sessionID"], "live-session")
        self.assertEqual(request["id"], result["id"])
        uuid.UUID(request["id"])
        self.assertTrue(captured[0][2].endswith(request["id"] + ".json"))
        self.assertEqual(result["state"], "submitted")

    def test_deletion_requires_capability_and_write_authorization(self):
        client = agent.Client("device")
        for operation in ("delete_scene", "delete_automation"):
            request = {"operation": operation, "homeID": str(uuid.uuid4()), "objectID": str(uuid.uuid4())}
            for inventory in ({"writesAllowed": False, "deletionWritesVersion": 1}, {"writesAllowed": True}):
                with patch.object(client, "inventory", return_value=inventory), patch.object(client, "transfer") as transfer:
                    with self.assertRaises(RuntimeError):
                        client.submit(request)
                    transfer.assert_not_called()

    def test_deletion_requires_target_and_rejects_other_change_fields(self):
        client = agent.Client("device")
        for operation in ("delete_scene", "delete_automation"):
            base = {"operation": operation, "homeID": str(uuid.uuid4())}
            requests = [base, dict(base, objectID="invalid")]
            target = dict(base, objectID=str(uuid.uuid4()))
            requests += [dict(target, **{field: value}) for field, value in
                         (("name", "other"), ("sceneIDs", []), ("enabled", False), ("events", []), ("roomID", str(uuid.uuid4()))) ]
            with patch.object(client, "inventory") as inventory, patch.object(client, "transfer") as transfer:
                for request in requests:
                    with self.assertRaises(ValueError):
                        client.submit(request)
                inventory.assert_not_called()
                transfer.assert_not_called()

    def test_mcp_deletion_uses_live_session_and_unique_transactions(self):
        client = agent.Client("device")
        home, target = str(uuid.uuid4()), str(uuid.uuid4())
        messages = [{"jsonrpc": "2.0", "id": index, "method": "tools/call", "params": {
            "name": "home_change_execute", "arguments": {"operation": operation, "homeID": home,
            "objectID": target, "sessionID": "forged", "id": "forged"}}}
            for index, operation in enumerate(("delete_scene", "delete_automation"), 1)]
        output, requests = io.StringIO(), []
        with patch.object(client, "inventory", return_value={"sessionID": "actual", "writesAllowed": True, "deletionWritesVersion": 1}), patch.object(
                client, "transfer", side_effect=lambda _, source, dest: requests.append(json.loads(pathlib.Path(source).read_text()))):
            agent.serve(client, io.StringIO("\n".join(map(json.dumps, messages)) + "\n"), output)
        self.assertEqual(len(requests), 2)
        self.assertNotEqual(requests[0]["id"], requests[1]["id"])
        for request in requests:
            self.assertEqual(request["sessionID"], "actual")
            self.assertEqual(request["homeID"], home.upper())
            self.assertEqual(request["objectID"], target.upper())
        for line in output.getvalue().splitlines():
            self.assertEqual(json.loads(json.loads(line)["result"]["content"][0]["text"])["state"], "submitted")
        schema = next(t for t in agent.tool_definitions() if t["name"] == "home_change_execute")["inputSchema"]
        self.assertIn("delete_scene", schema["properties"]["operation"]["enum"])
        self.assertIn("delete_automation", schema["properties"]["operation"]["enum"])

    def test_mcp_inventory_preserves_automation_rules(self):
        record = {"automationRulesVersion": 1, "homes": [{"automations": [{
            "events": [{"kind": "HMSignificantTimeEvent", "offset": {"minute": -18}}],
            "predicate": {"kind": "compound", "operator": "and", "children": []},
            "actionSets": [{"id": "trigger-owned", "actions": [{"kind": "HMShortcutAction", "supported": False}]}],
            "recurrences": [{"weekday": 7}], "endEvents": []}]}]}
        source = io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "home_inventory", "arguments": {}}}) + "\n")
        output = io.StringIO()
        client = agent.Client("device")
        with patch.object(client, "inventory", return_value=record):
            agent.serve(client, source, output)
        response = json.loads(output.getvalue())
        self.assertEqual(json.loads(response["result"]["content"][0]["text"]), record)

    def test_no_approve_operation_exposed(self):
        client = agent.Client("device")
        with self.assertRaises(ValueError):
            client.submit({"operation": "approve"})
        self.assertEqual([t["name"] for t in agent.tool_definitions()], ["home_inventory", "home_change_execute", "home_change_result", "home_read_characteristics", "home_read_result", "home_backup_create", "home_backup_list", "home_restore_preview", "home_restore_apply", "home_migration_plan", "home_media_pause_preview"])

    def test_read_only_session_cannot_send_changes(self):
        client = agent.Client("device")
        with patch.object(client, "inventory", return_value={"sessionID": "read-only", "writesAllowed": False}), patch.object(client, "transfer") as transfer:
            with self.assertRaises(RuntimeError):
                client.submit({"operation": "rename_accessory", "homeID": str(uuid.uuid4()), "name": "Test"})
            transfer.assert_not_called()

    def test_mcp_notifications_do_not_get_responses(self):
        source = io.StringIO('\n'.join([
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
            '{malformed',
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
        ]) + '\n')
        output = io.StringIO()
        agent.serve(agent.Client("device"), source, output)
        responses = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(responses), 3)
        self.assertEqual(responses[0]["id"], 1)
        self.assertIn("error", responses[1])
        self.assertEqual(responses[2]["result"], {})

    def test_local_transport_keeps_session_and_publishes_complete_request(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "incoming").mkdir()
            (root / "responses").mkdir()
            record = {"active": True, "writesAllowed": True, "sessionID": "local-session",
                      "capturedAt": datetime.datetime.now(datetime.timezone.utc).isoformat()}
            (root / "inventory.json").write_text(json.dumps(record))
            client = agent.LocalClient(root)
            with patch.object(agent.subprocess, "run", side_effect=AssertionError("device transfer forbidden")):
                result = client.submit({"operation": "rename_accessory", "homeID": str(uuid.uuid4()), "name": "Test"})
                request = json.loads((root / "incoming" / (result["id"] + ".json")).read_text())
                self.assertEqual(request["sessionID"], "local-session")
                self.assertEqual(list(root.glob("incoming/.request-*")), [])
                response = {"state": "succeeded"}
                (root / "responses" / (result["id"] + ".json")).write_text(json.dumps(response))
                self.assertEqual(client.result(result["id"]), response)
            (root / "inventory.json").write_text(json.dumps(dict(record, writesAllowed=False)))
            with self.assertRaises(RuntimeError):
                client.submit({"operation": "rename_accessory", "homeID": str(uuid.uuid4()), "name": "Test"})

    def test_local_transport_rejects_paths_outside_bridge(self):
        with tempfile.TemporaryDirectory() as temp:
            client = agent.LocalClient(temp)
            for path in ["Documents/AgentBridge/../outside.json", "wrong-prefix/inventory.json"]:
                with self.assertRaises(ValueError):
                    client.transfer("from", path, pathlib.Path(temp) / "output.json")

    def test_room_operations_validate_uuid_and_use_authorized_session(self):
        client = agent.Client("device")
        home, accessory, room = [str(uuid.uuid4()) for _ in range(3)]
        submitted = []
        with patch.object(client, "inventory", return_value={"sessionID": "live", "writesAllowed": True}), patch.object(
                client, "transfer", side_effect=lambda _, source, dest: submitted.append(json.loads(pathlib.Path(source).read_text()))):
            client.submit({"operation": "create_room", "homeID": home, "name": "Wiz"})
            client.submit({"operation": "assign_accessory", "homeID": home, "objectID": accessory, "roomID": room})
            with self.assertRaises(ValueError):
                client.submit({"operation": "assign_accessory", "homeID": home, "objectID": accessory, "roomID": "bad-room"})
        self.assertEqual(len(submitted), 2)
        self.assertEqual(submitted[1]["roomID"], room.upper())
        self.assertEqual(submitted[1]["sessionID"], "live")
        schema = agent.tool_definitions()[1]["inputSchema"]
        self.assertIn("create_room", schema["properties"]["operation"]["enum"])
        self.assertIn("assign_accessory", schema["properties"]["operation"]["enum"])
        self.assertEqual(schema["properties"]["roomID"]["format"], "uuid")

    def event_request(self):
        ids = [str(uuid.uuid4()) for _ in range(4)]
        return {"operation": "create_event_automation", "homeID": ids[0], "name": "Sonos exit", "enabled": True,
                "events": [{"kind": "characteristic", "characteristicID": ids[1], "value": False},
                           {"kind": "characteristic", "characteristicID": ids[2], "value": False}],
                "conditions": {"kind": "all", "children": [
                    {"kind": "characteristic", "characteristicID": ids[1], "value": False},
                    {"kind": "characteristic", "characteristicID": ids[2], "value": False}]}, "sceneIDs": [ids[3]]}

    def test_mcp_event_write_keeps_two_off_events_and_both_off_condition(self):
        request = self.event_request()
        original = json.dumps(request)
        sent = []
        client = agent.Client("device")
        with patch.object(client, "inventory", return_value={"sessionID": "actual", "writesAllowed": True, "automationWritesVersion": 1}), patch.object(
                client, "transfer", side_effect=lambda _, path, dest: sent.append(json.loads(pathlib.Path(path).read_text()))):
            result = agent.dispatch(client, "tools/call", {"name": "home_change_execute", "arguments": request})
        self.assertEqual(json.loads(result["content"][0]["text"])["state"], "submitted")
        self.assertEqual(sent[0]["conditions"]["kind"], "all")
        self.assertEqual([e["value"] for e in sent[0]["events"]], [False, False])
        self.assertEqual([c["value"] for c in sent[0]["conditions"]["children"]], [False, False])
        self.assertEqual(sent[0]["sceneIDs"], [value.upper() for value in request["sceneIDs"]])
        self.assertEqual(json.dumps(request), original)

    def test_additive_conditions_require_capability_and_reject_replacement(self):
        client = agent.Client("device")
        base = {"operation": "update_automation", "homeID": str(uuid.uuid4()), "objectID": str(uuid.uuid4()),
                "additionalConditions": {"kind": "presence", "presence": "at_home"}}
        with patch.object(client, "inventory", return_value={"writesAllowed": True, "automationWritesVersion": 1}), patch.object(client, "transfer") as transfer:
            with self.assertRaisesRegex(RuntimeError, "condition composition"):
                client.submit(base)
            transfer.assert_not_called()
        for extra in ({"conditions": base["additionalConditions"]}, {"clearConditions": True},
                      {"operation": "create_event_automation"}, {"additionalConditions": {"kind": "presence", "presence": "custom_users"}},
                      {"additionalConditions": {"kind": "presence", "presence": "at_home", "rawPredicate": "TRUEPREDICATE"}}):
            with self.assertRaises(ValueError):
                client.submit(dict(base, **extra))
        sent = []
        with patch.object(client, "inventory", return_value={"sessionID": "actual", "writesAllowed": True, "automationWritesVersion": 1, "conditionCompositionVersion": 1}), patch.object(
                client, "transfer", side_effect=lambda _, path, dest: sent.append(json.loads(pathlib.Path(path).read_text()))):
            client.submit(base)
        self.assertEqual(sent[0]["additionalConditions"], base["additionalConditions"])
        self.assertNotIn("conditions", sent[0])

    def test_nested_presence_requires_composition_capability(self):
        client = agent.Client("device")
        request = {"operation": "update_automation", "homeID": str(uuid.uuid4()), "conditions": {
            "kind": "all", "children": [{"kind": "presence", "presence": "not_home", "presenceUser": "current_user"}]}}
        with patch.object(client, "inventory", return_value={"writesAllowed": True, "automationWritesVersion": 1}), patch.object(client, "transfer") as transfer:
            with self.assertRaisesRegex(RuntimeError, "condition composition"):
                client.submit(request)
            transfer.assert_not_called()

    def test_event_rules_cannot_be_silently_ignored_by_old_app(self):
        client = agent.Client("device")
        with patch.object(client, "inventory", return_value={"sessionID": "old", "writesAllowed": True}), patch.object(client, "transfer") as transfer:
            for request in [self.event_request(), {"operation": "update_automation", "homeID": str(uuid.uuid4()), "conditions": self.event_request()["conditions"]}]:
                with self.assertRaisesRegex(RuntimeError, "does not support event automation"):
                    client.submit(request)
            transfer.assert_not_called()

    def test_event_rules_reject_unsafe_or_malformed_inputs_before_queueing(self):
        import copy
        good = self.event_request()
        variants = []
        for key, value in [("events", []), ("events", good["events"] * 2), ("events", [{"kind": "duration", "durationSeconds": 30}]),
                           ("recurrenceWeekdays", [1, 1]), ("recurrenceWeekdays", [True]), ("conditions", {"kind": "raw", "format": "TRUEPREDICATE"}),
                           ("conditions", {"kind": "not", "children": good["conditions"]["children"]}), ("clearConditions", True)]:
            bad = copy.deepcopy(good); bad[key] = value; variants.append(bad)
        bad = copy.deepcopy(good); bad["events"][0]["characteristicID"] = "bad-id"; variants.append(bad)
        bad = copy.deepcopy(good); bad["conditions"]["children"][0]["comparison"] = "greater_than"; variants.append(bad)
        bad = copy.deepcopy(good); bad["events"][0]["unused"] = True; variants.append(bad)
        client = agent.Client("device")
        with patch.object(client, "transfer") as transfer:
            for request in variants:
                with self.subTest(request=request), self.assertRaises(ValueError):
                    client.submit(request)
            transfer.assert_not_called()

    def test_event_time_presence_end_duration_and_clearing_are_supported(self):
        request = {"operation": "update_automation", "homeID": str(uuid.uuid4()), "events": [
            {"kind": "calendar", "hour": 18, "minute": 0}, {"kind": "significant_time", "significantEvent": "sunset", "offsetMinutes": -18},
            {"kind": "presence", "presenceEvent": "first_entry", "presenceUser": "home_users"},
            {"kind": "presence", "presenceEvent": "every_entry", "presenceUser": "home_users"}],
            "endEvents": [{"kind": "duration", "durationSeconds": 60}], "clearConditions": True, "recurrenceWeekdays": [], "executeOnce": False}
        agent.validate_automation_rules(request)
        schema = agent.tool_definitions()[1]["inputSchema"]
        self.assertIn("create_event_automation", schema["properties"]["operation"]["enum"])
        self.assertEqual(schema["properties"]["conditions"]["$ref"], "#/$defs/condition")
        self.assertIn("endEvents", schema["properties"])

    def test_live_read_works_read_only_and_uses_separate_queue(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "reads").mkdir()
            record = {"active": True, "writesAllowed": False, "liveReadsSupported": True,
                      "sessionID": "actual-session", "capturedAt": datetime.datetime.now(datetime.timezone.utc).isoformat()}
            (root / "inventory.json").write_text(json.dumps(record))
            client = agent.LocalClient(root)
            home, characteristic = [str(uuid.uuid4()) for _ in range(2)]
            completed = {"state": "completed", "results": [{"state": "read", "value": False, "readAt": "2026-10-11T02:00:00Z"}]}
            with patch.object(client, "read_result", side_effect=[{"state": "executing"}, completed]), patch.object(agent.time, "sleep"):
                result = client.live_read({"homeID": home, "characteristicIDs": [characteristic], "id": "forged", "sessionID": "forged"})
            self.assertEqual(result, completed)
            files = list((root / "reads").glob("*.json"))
            self.assertEqual(len(files), 1)
            request = json.loads(files[0].read_text())
            self.assertEqual(request["sessionID"], "actual-session")
            self.assertEqual(request["homeID"], home.upper())
            self.assertEqual(request["characteristicIDs"], [characteristic.upper()])
            self.assertNotIn("operation", request)
            uuid.UUID(request["id"])

    def test_live_read_validation_and_older_app_do_not_submit(self):
        client = agent.Client("device")
        home, characteristic = [str(uuid.uuid4()) for _ in range(2)]
        with patch.object(client, "inventory", return_value={"liveReadsSupported": False}), patch.object(client, "transfer") as transfer:
            for ids in ([], [characteristic] * 2, [str(uuid.uuid4()) for _ in range(11)], ["bad-uuid"]):
                with self.assertRaises(ValueError):
                    client.live_read({"homeID": home, "characteristicIDs": ids})
            with self.assertRaises(RuntimeError):
                client.live_read({"homeID": home, "characteristicIDs": [characteristic]})
            transfer.assert_not_called()

    def test_live_read_wait_timeout_keeps_request_retrievable(self):
        client = agent.Client("device")
        pending = {"id": str(uuid.uuid4()), "state": "executing"}
        with patch.object(client, "inventory", return_value={"sessionID": "actual-session", "liveReadsSupported": True}), patch.object(client, "transfer"), patch.object(client, "read_result", return_value=pending), patch.object(agent.time, "monotonic", side_effect=[0, 41]):
            result = client.live_read({"homeID": str(uuid.uuid4()), "characteristicIDs": [str(uuid.uuid4())]})
        self.assertEqual(result, pending)

    def test_mcp_live_read_preserves_partial_failure_without_cached_fallback(self):
        client = agent.Client("device")
        result = {"state": "completed", "results": [{"state": "read", "value": True, "readAt": "now"},
                                                     {"state": "failed", "error": "HomeKit read timed out after 3 seconds"}]}
        with patch.object(client, "live_read", return_value=result):
            response = agent.dispatch(client, "tools/call", {"name": "home_read_characteristics", "arguments": {}})
        self.assertEqual(json.loads(response["content"][0]["text"]), result)
        self.assertNotIn("value", result["results"][1])
        with patch.object(client, "read_result", return_value=result) as read_result:
            response = agent.dispatch(client, "tools/call", {"name": "home_read_result", "arguments": {"id": "saved-request"}})
            read_result.assert_called_once_with("saved-request")
            self.assertEqual(json.loads(response["content"][0]["text"]), result)


if __name__ == "__main__":
    unittest.main()
