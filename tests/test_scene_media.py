import copy
import json
import pathlib
import sqlite3
import sys
import tempfile
import unittest
import uuid
from unittest.mock import Mock, patch

sys.path.insert(0, str(pathlib.Path(__file__).parents[1] / "scripts"))
import homekit_agent as agent
import homekit_backup as backup
import homekit_media as media


def uid():
    return str(uuid.uuid4()).upper()


class SceneMediaTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = pathlib.Path(directory.name)
        self.db = self.base / "model.sqlite"
        self.index = self.base / "index.json"
        self.home, self.scene, self.accessory, self.media, self.scalar = [uid() for _ in range(5)]
        room, characteristic = uid(), uid()
        self.public = {"id": uid(), "name": "Example", "type": "HMActionSetTypeUserDefined",
                       "actions": [{"id": uid(), "kind": "characteristicWrite", "value": 0, "characteristicID": characteristic}],
                       "nativeIdentity": {"home": self.home, "scene": self.scene, "actions": [self.scalar]}}
        self.house = {"id": uid(), "name": "House", "scenes": [self.public],
                      "rooms": [{"id": room, "name": "Den"}],
                      "accessories": [{"id": uid(), "roomID": room, "services": [{"characteristics": [{"id": characteristic}]}]}],
                      "automations": [{"id": uid(), "sceneIDs": [self.public["id"]], "actionSets": [{"id": self.public["id"]}]}]}
        self.inv = {"homes": [self.house], "macSceneMediaVersion": 1, "sessionID": uid(), "writesAllowed": True,
                    "active": True, "capturedAt": "first"}
        self.ids = {"homeID": self.house["id"], "objectID": self.public["id"]}
        with sqlite3.connect(self.db) as db:
            db.executescript("""
              CREATE TABLE Z_PRIMARYKEY (Z_NAME, Z_ENT);
              INSERT INTO Z_PRIMARYKEY VALUES ('MKFAccessory', 7),('MKFCharacteristicWriteAction',10),('MKFMediaPlaybackAction',12);
              CREATE TABLE ZMKFHOME (Z_PK, ZMODELID);
              CREATE TABLE ZMKFACTIONSET (Z_PK, ZMODELID, ZHOME, ZNAME, ZTYPE);
              CREATE TABLE ZMKFACTION (Z_PK, Z_ENT, ZMODELID, ZACTIONSET, ZSTATE, ZVOLUME, ZENCODEDPLAYBACKARCHIVE);
              CREATE TABLE ZMKFACCESSORY (Z_PK, ZMODELID, ZHOME, ZROOM, ZCONFIGUREDNAME, ZPROVIDEDNAME, ZACCESSORYCATEGORY);
              CREATE TABLE ZMKFROOM (Z_PK, ZHOME, ZNAME);
              CREATE TABLE Z_7ACTIONMEDIAPLAYBACKS_ (Z_7ACCESSORIES_, Z_12ACTIONMEDIAPLAYBACKS_);
              INSERT INTO ZMKFROOM VALUES(8,1,'Den');
              INSERT INTO Z_7ACTIONMEDIAPLAYBACKS_ VALUES(5,4);
            """)
            db.execute("INSERT INTO ZMKFHOME VALUES (1,?)", (uuid.UUID(self.home).bytes,))
            db.execute("INSERT INTO ZMKFACTIONSET VALUES(2,?,1,'Example','HMActionSetTypeUserDefined')", (uuid.UUID(self.scene).bytes,))
            db.execute("INSERT INTO ZMKFACTION VALUES(3,10,?,2,NULL,NULL,NULL)", (uuid.UUID(self.scalar).bytes,))
            db.execute("INSERT INTO ZMKFACTION VALUES(4,12,?,2,2,NULL,NULL)", (uuid.UUID(self.media).bytes,))
            db.execute("INSERT INTO ZMKFACCESSORY VALUES(5,?,1,8,'Den Apple TV','TV',24)", (uuid.UUID(self.accessory).bytes,))
        db.close()

    def inspect(self):
        media.enrich(self.inv, self.db, self.index)

    def plan(self):
        self.inspect()
        return media.target(self.inv, *self.ids.values())[3]

    def test_read_only_join_keeps_scalars_and_automation_views(self):
        original = self.db.read_bytes()
        before = copy.deepcopy(self.public["actions"])
        request = self.plan()
        self.assertEqual(self.db.read_bytes(), original)
        self.assertEqual(self.public["actions"], before)
        self.assertEqual(request["mediaActionID"], self.media)
        self.assertEqual(request["mediaAccessoryID"], self.accessory)
        self.assertEqual(self.public["nativeMediaActions"], self.house["automations"][0]["actionSets"][0]["nativeMediaActions"])
        self.assertEqual(json.loads(self.index.read_text())["scenes"][self.public["id"]]["scalarIDs"], [self.scalar])
        self.assertEqual(self.index.stat().st_mode & 0o777, 0o600)

    def test_archives_grouped_targets_power_and_unresolved_members_never_qualify(self):
        for change in ("UPDATE ZMKFACTION SET ZSTATE=1,ZENCODEDPLAYBACKARCHIVE='PRIVATE_AUDIO' WHERE Z_PK=4",
                       "UPDATE ZMKFACTION SET ZVOLUME=0 WHERE Z_PK=4",
                       "INSERT INTO Z_7ACTIONMEDIAPLAYBACKS_ VALUES(5,4)",
                       "INSERT INTO ZMKFACCESSORY VALUES(99,randomblob(16),1,8,'TV','TV',24)",
                       "UPDATE ZMKFACCESSORY SET ZHOME=99",
                       "UPDATE ZMKFACCESSORY SET ZACCESSORYCATEGORY=26",
                       "UPDATE ZMKFACTION SET Z_ENT=77 WHERE Z_PK=4",
                       "DELETE FROM Z_7ACTIONMEDIAPLAYBACKS_"):
            with self.subTest(change=change):
                path = self.base / "altered.sqlite"
                path.write_bytes(self.db.read_bytes())
                with sqlite3.connect(path) as db:
                    db.execute(change)
                db.close()
                inventory = copy.deepcopy(self.inv)
                media.enrich(inventory, path, self.index)
                self.assertNotIn("PRIVATE_AUDIO", json.dumps(inventory))
                with self.assertRaises(ValueError):
                    media.target(inventory, *self.ids.values())

    def test_missing_store_schema_and_native_id_cannot_fall_back_to_name(self):
        missing = self.base / "missing"
        media.enrich(self.inv, missing, self.index)
        self.assertFalse(missing.exists())
        self.assertEqual(self.house["mediaInspection"], "unavailable")
        self.public["nativeIdentity"]["scene"] = uid()
        with self.assertRaises(ValueError):
            self.plan()
        self.assertEqual(self.public["mediaStatus"], "unmatched")

    def test_stale_token_and_extra_fields(self):
        request = self.plan()
        media.validate_fields(request)
        for field in ("value", "actions", "name", "removeActionIDs"):
            with self.assertRaises(ValueError):
                media.validate_fields(dict(request, **{field: 1}))
        with self.assertRaises(ValueError):
            media.validate_fields(dict(request, operation="patch_scene"))
        for key, value in (("mediaAccessoryID", uid()), ("mediaActionID", uid()), ("mediaPlanToken", "0"*64)):
            with self.assertRaises(ValueError):
                media.validate(self.inv, dict(request, **{key: value}))
        for inv in [dict(self.inv, sessionID=uid()), dict(self.inv, writesAllowed=False), dict(self.inv, homes=[self.house]*2)]:
            with self.assertRaises(ValueError):
                media.validate(inv, request)
        self.public["actions"][0]["value"] = 1
        with self.assertRaises(ValueError):
            media.validate(self.inv, request)

    def test_scalar_replacement_and_restore_refused(self):
        req = self.plan()
        self.assertEqual(backup.recovery_scope(req, uid())["state"], "manual")
        with self.assertRaises(ValueError):
            backup.actions(self.public)
        with self.assertRaises(ValueError):
            agent.normalize_request(dict(self.ids, operation="update_scene"), self.inv)
        agent.normalize_request(dict(self.ids, operation="patch_scene", actions=[]), self.inv)

    def test_preview_checks_again_after_cancel_and_never_submits(self):
        req = self.plan()
        client = Mock()
        client.inventory.return_value = dict(self.inv, writesAllowed=False)
        with patch.object(media, "edit") as edit:
            result = agent.dispatch(client, "tools/call", {"name": "home_media_pause_preview", "arguments": self.ids})
            self.assertEqual(json.loads(result["content"][0]["text"])["request"], req)
            self.assertFalse(edit.call_args.args[0]["apply"])
            client.inventory.side_effect = [self.inv, dict(self.inv, sessionID=uid())]
            with self.assertRaises(ValueError):
                media.preview(client, **self.ids)
            client.submit.assert_not_called()

    def test_verification_requires_only_pause_gone_and_all_actions_unchanged(self):
        req = self.plan()
        self.assertFalse(media.verified_after(self.inv, self.inv, req))
        after = copy.deepcopy(self.inv)
        scene = after["homes"][0]["scenes"][0]
        scene["nativeMediaActions"] = []
        self.assertTrue(media.verified_after(self.inv, after, req))
        scene["actions"][0]["value"] = False
        self.assertFalse(media.verified_after(self.inv, after, req))
        scene["actions"][0]["value"] = 0
        after["homes"][0]["automations"] = []
        self.assertFalse(media.verified_after(self.inv, after, req))

    def test_network_preflight_precedes_queue_and_backup(self):
        request = self.plan()
        bridge = self.base / "bridge"
        bridge.mkdir()
        client = agent.LocalClient(bridge)
        with (patch.dict(media.os.environ, SSH_CONNECTION="test"), patch.object(media, "BRIDGE", bridge),
              patch.object(client, "inventory", return_value=self.inv),
              patch.object(media, "edit", side_effect=RuntimeError("permission required")) as run,
              patch.object(agent, "BackupStore") as store, patch.object(client, "transfer") as transfer):
            with self.assertRaisesRegex(RuntimeError, "permission required"):
                client.submit(request)
            store.assert_not_called()
            transfer.assert_not_called()
            plan, = run.call_args.args
            self.assertTrue(plan["checkOnly"])
            self.assertFalse(plan["apply"])
            self.assertNotIn("transaction", plan)
            for field in ("homeID", "objectID", "mediaActionID", "mediaAccessoryID"):
                self.assertEqual(plan[field], request[field])

    def test_signed_editor_uses_system_applications(self):
        self.assertEqual(media.EDITOR_APP, pathlib.Path("/Applications/HomeKitten Media Editor.app"))

    def test_ssh_signature_failure_never_falls_back(self):
        with (patch.dict(media.os.environ, SSH_CONNECTION="test"),
              patch.object(media, "verify_editor", side_effect=RuntimeError("wrong signature")),
              patch.object(media.subprocess, "Popen") as launch):
            with self.assertRaisesRegex(RuntimeError, "wrong signature"):
                media._run_editor({"apply": False}, None)
            launch.assert_not_called()

    @unittest.skipUnless(sys.platform == "darwin", "Mac Launch Services uses private FIFOs")
    def test_ssh_channel_preview_and_both_authorization_gates(self):
        # Use real private pipes with a fixture in place of Launch Services.
        popen = media.subprocess.Popen
        paths = []
        def launch(command, **kwargs):
            self.assertEqual(command[0], "/usr/bin/open")
            self.assertEqual(command[-1], media.EDITOR_APP)
            self.assertNotIn("Example", str(command))
            pipes = [command[command.index(flag)+1] for flag in ("--stdin", "--stdout")]
            for path in pipes:
                self.assertTrue(path.is_fifo())
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            paths.extend(pipes)
            return popen([sys.executable, "-c", """
import json, sys
with open(sys.argv[1]) as read, open(sys.argv[2], 'w', buffering=1) as write:
    plan = json.loads(read.readline())
    if plan.get('checkOnly'):
        print('ready', file=write)
    elif plan['apply']:
        for gate in ('stage', 'save'):
            print(gate, file=write)
            if read.readline().strip() != gate:
                sys.exit(2)
        print('saved', file=write)
    else:
        print('previewed', file=write)
""", *pipes], **kwargs)
        request = self.plan()
        client = Mock()
        client.inventory.return_value = self.inv
        with (patch.dict(media.os.environ, SSH_CONNECTION="test"),
              patch.object(media, "verify_editor") as verify, patch.object(media, "INDEX", self.index),
              patch.object(media.subprocess, "Popen", side_effect=launch)):
            result = media.preview(client, **self.ids)
            self.assertEqual(result["editor"], "signedMacHelper")
            self.assertFalse(result["configurationChanged"])
            self.assertEqual(result["request"], request)
            media.preflight(self.inv, request)
            authorize = Mock()
            media._run_editor({"apply": True, "scene": "Example"}, authorize)
            self.assertEqual(authorize.call_count, 2)
            revoke = Mock(side_effect=[None, RuntimeError("revoked")])
            with self.assertRaisesRegex(RuntimeError, "revoked"):
                media._run_editor({"apply": True}, revoke)
            self.assertEqual(revoke.call_count, 2)
            self.assertEqual(verify.call_count, 4)
            self.assertTrue(all(not p.parent.exists() for p in paths))

    @unittest.skipUnless(sys.platform == "darwin", "Native Swift reservation checks")
    def test_editor_rejects_substituted_scene_action_target_and_token(self):
        request = self.plan()
        home, scene, device = media.validate(self.inv, request)
        plan = media.editor_plan(home, scene, device, True)
        plan["transaction"] = dict(id=uid(), sessionID=self.inv["sessionID"], mediaPlanToken=request["mediaPlanToken"])
        item = json.loads(self.index.read_text())["scenes"][scene["id"]]
        reservation = dict(scene=scene, mediaEvidence=item)
        fixture = [plan]
        for key in ("objectID", "homeID", "mediaActionID", "mediaAccessoryID", "scene", "deviceRoom"):
            fixture.append(dict(plan, **{key: uid()}))
        fixture.append(dict(plan, transaction=dict(plan["transaction"], mediaPlanToken="0"*64)))
        source = pathlib.Path(media.__file__).with_name("media_editor.swift").read_text().split("struct Failure:")[0]
        test = self.base / "test.swift"
        test.write_text(source + """
let plans = try JSONDecoder().decode([Plan].self, from: Data(readLine()!.utf8))
let evidence = try JSONDecoder().decode(Reservation.self, from: Data(readLine()!.utf8))
for (index, plan) in plans.enumerated() {
    precondition(evidence.matches(plan, plan.transaction!) == (index == 0))
}
""")
        media.subprocess.run(["/usr/bin/xcrun", "swift", test], check=True, timeout=30,
                             input=json.dumps(fixture)+"\n"+json.dumps(reservation)+"\n", text=True)

    def transaction(self):
        request = dict(self.plan(), id=uid(), sessionID=self.inv["sessionID"])
        client = Mock(directory=self.base)
        client.read.return_value = dict(id=request["id"], state="executing", sessionID=request["sessionID"],
                                        mediaReady=True, mediaPlanToken=request["mediaPlanToken"])
        client.inventory.return_value = self.inv
        return client, request, self.base / "incoming" / (request["id"] + ".media")

    def test_write_reservation_and_two_checks_no_replay(self):
        client, req, path = self.transaction()
        after = copy.deepcopy(self.inv)
        after["capturedAt"] = "new"
        after["homes"][0]["scenes"][0]["nativeMediaActions"] = []
        def editor(plan, authorize):
            self.assertTrue(plan["apply"])
            authorize()
            authorize()
            client.inventory.side_effect = [self.inv, after]
        with patch.object(media, "edit", side_effect=editor) as run, patch.object(media.time, "sleep"):
            media.run_transaction(client, req, self.inv)
            self.assertEqual(run.call_count, 1)
            self.assertTrue(json.loads(path.read_text())["verified"])

    def test_revoke_after_staging_stops_before_save(self):
        client, req, path = self.transaction()
        def editor(plan, authorize):
            authorize()
            client.inventory.return_value = dict(self.inv, writesAllowed=False)
            authorize()
            self.fail("Save must be unreachable")
        with patch.object(media, "edit", side_effect=editor), self.assertRaises(ValueError):
            media.run_transaction(client, req, self.inv)
        self.assertFalse(json.loads(path.read_text())["verified"])

    def test_wrong_signed_session_keeps_editor_closed(self):
        client, req, path = self.transaction()
        client.read.return_value["sessionID"] = uid()
        with patch.object(media, "edit") as run, self.assertRaises(RuntimeError):
            media.run_transaction(client, req, self.inv)
        run.assert_not_called()
        self.assertFalse(json.loads(path.read_text())["verified"])

    def test_submit_requires_mirrored_backup_and_persists_outcome_without_replay(self):
        request = self.plan()
        bridge = self.base / "bridge"
        (bridge / "incoming").mkdir(parents=True)
        (bridge / "responses").mkdir()
        client = agent.LocalClient(bridge)
        store = backup.BackupStore(self.base / "backups")
        store.mirror = self.base / "mirror"

        def simulate(local, queued, before):
            transaction = queued["id"]
            primary = store.load(transaction)
            self.assertEqual(primary, backup.BackupStore(store.mirror).load(transaction))
            self.assertEqual(primary["status"], "submitted")
            self.assertEqual(primary["recoveryAssessment"]["state"], "manual")
            self.assertEqual(primary["inventory"], before)
            self.assertEqual(json.loads((bridge / "incoming" / (transaction + ".json")).read_text()), queued)
            media.atomic_json(bridge / "responses" / (transaction + ".json"), {"id": transaction, "state": "completed"})

        with (patch.object(media, "BRIDGE", bridge), patch.object(agent, "BackupStore", return_value=store),
              patch.object(client, "inventory", return_value=self.inv),
              patch.object(media, "run_transaction", side_effect=simulate) as run):
            with patch.object(store, "write", side_effect=RuntimeError("Mirror failed")):
                with self.assertRaises(RuntimeError):
                    client.submit(request)
            self.assertFalse(list((bridge / "incoming").iterdir()))
            receipt = client.submit(request)
            for _ in range(2):
                self.assertEqual(client.result(receipt["id"])["state"], "completed")
            self.assertEqual(run.call_count, 1)
