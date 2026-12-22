# HomeKitten paired-device bridge

The installed iPhone app provides configuration reads and automatic HomeKit
changes to a paired Mac through Xcode's device file service. On **Agent Access**,
enable **Allow changes for this session** and tap **Connect & Allow Changes**.
This authorization is remembered across app launches until **Disconnect** is
tapped. **Connect Read Only** provides inventory access without accepting writes.
No paid Apple Developer membership or additional utility is required.

The bridge is owned by the app, not the Agent Access screen: navigation does not
disconnect it. When backgrounded, the app requests finite background execution
time from iOS. When that expires, it publishes a disconnected snapshot and
pauses. It resumes automatically on foreground return with a new session UUID
and the remembered access mode. There is no promise of persistent background
availability. The phone must be connected through the paired device service;
USB is verified, wireless Xcode pairing is not yet verified. Locked-device
restrictions can prevent Mac transfers even during background execution.

## Mac client

Find your phone with `xcrun devicectl list devices`, then:

```sh
python3 scripts/homekit_agent.py --device <phone-UDID> inventory
python3 scripts/homekit_agent.py --device <phone-UDID> submit request.json
python3 scripts/homekit_agent.py --device <phone-UDID> result <transaction-UUID>
```

The client can also run as a standard stdio MCP server:

```sh
python3 /path/to/homekitten/scripts/homekit_agent.py --device <phone-UDID> mcp
```

Start with `home_inventory`, `home_change_execute`, and `home_change_result`.
Use `tools/list` for the current catalog, including reads, recovery, migration
and the Mac-only `home_media_pause_preview`.
The older `home_change_propose` call name remains accepted as an alias; it now
executes automatically when the connection has write access.
Use the returned UUIDs rather than names to target objects. Inventory values
are explicitly marked as cached; a successful writable-characteristic operation
attempts read-back if supported. A HomeKit completion callback is not proof of
physical accessory behavior.

## Live characteristic reads

`home_read_characteristics` requests fresh HomeKit reads for 1–10 unique
`characteristicIDs` in a specified `homeID`, using UUIDs from inventory.
`home_inventory` remains a fast cached snapshot. Successful entries return
`state: "read"`, `value`, and `readAt`. Failed entries return an error and no
value, including when the three-second per-characteristic timeout expires.
Mixed success and failure preserve each individual outcome; there is no cached
fallback. Responses identify their source as `homekit_read`.

The tool waits up to 40 seconds. If a request remains `queued` or `executing`,
retrieve it with `home_read_result` and the returned `id` rather than submitting
another read. Queued requests can wait behind another read. App interruption
can leave an executing result; a new read cannot change an accessory.

Reads work in active read-only sessions and sessions with changes allowed.
They use separate `reads/` and `read-responses/` queues, validate the current
session and Home/characteristic UUIDs, and never enter the write executor or
create configuration backups. The signed Mac app must be running, or the
paired iOS app must be available. Homebridge freshness depends on the plugin's
read implementation; a HomeKit read is not independent physical confirmation.

The CLI accepts a local request JSON containing `homeID` and
`characteristicIDs`:

```sh
python3 scripts/homekit_agent.py --local-bridge ~/Documents/AgentBridge read request.json
python3 scripts/homekit_agent.py --local-bridge ~/Documents/AgentBridge read-result <request-UUID>
```

Keep requests and outcomes local. Reconnect existing MCP clients after updating
the Python client so they discover the new tools.

## Supported requests

| operation | Required fields beyond operation and homeID |
| --- | --- |
| rename_accessory | objectID (accessory UUID), name |
| create_room | name (must be unique in the selected Home) |
| assign_accessory | objectID (accessory UUID), roomID (destination room UUID in the same Home) |
| set_characteristic | objectID (characteristic UUID), value (bool, number, string) |
| create_scene | name, actions (characteristicID/value pairs) |
| update_scene | objectID (scene UUID), actions; optional name |
| rename_scene | objectID (scene UUID), name |
| run_scene | objectID (scene UUID) |
| delete_scene | objectID (unreferenced, user-defined scene UUID); no other change fields |
| delete_automation | objectID (trigger UUID); no other change fields; shared scenes retained |
| create_timer | name, future fireDate (ISO 8601 UTC), sceneIDs; optional recurrenceMinutes and enabled |
| create_event_automation | name, events, sceneIDs; optional enabled, endEvents, conditions, recurrenceWeekdays, executeOnce |
| update_automation | objectID (trigger UUID); name, sceneIDs, enabled, or event rule fields |
| remove_bridge | objectID (populated bridge UUID), complete bridgedAccessoryIDs and auditedOpaqueSceneIDs; no other fields |

`update_scene` replaces all existing scene actions. `update_automation` can
rename, replace attached scenes, enable/disable, and edit event automation rules.
`create_timer` and `create_event_automation` default to disabled. Creation validates
all referenced characteristics/scenes before adding the disabled trigger; enabling
is the last step. Rule updates disable an enabled trigger first, then restore its
prior enabled state (or the requested `enabled`) after all edits succeed. A partial
failure can leave the trigger disabled; inspect its transaction and inventory
before retrying. Rules on timer/unsupported trigger types are rejected.
Bridge retirement requires `bridgeRemovalVersion: 1` and a preceding audit of
private/opaque scene content. It rejects remaining scene/group/native-rule
references and stale child/audit lists. Pairing deletion is permanent; see
[the MCP retirement safeguards](STAGED_MIGRATION.md#bridge-retirement-through-mcp).
Scene and automation deletion require `deletionWritesVersion: 1`. Deletion is
permanent: a scene referenced by any automation (even disabled) or owned by
HomeKit is rejected. Automation deletion retains shared user-defined scenes;
HomeKit-owned actions belong to the deleted automation and may be removed by HomeKit. Remove references explicitly first. The app's
scene and automation detail screens expose Delete with a confirmation; MCP uses
the existing authorized session without another approval. Both routes save a Home
backup and public-API automation-rule snapshot before deletion and verify absence
after the callback. Rule snapshots are evidence, not automatic event-rule recovery.
A failed or interrupted deletion must be inspected before retrying. Existing MCP
connections must reconnect to discover the new operation enum. Pairing and
standalone accessory/Home/user deletion remain unavailable; guarded empty room/group/zone deletion is documented below.

### Select people directly on Mac

Build 26 exposes `signedPresenceVersion: 1` on Mac Catalyst. The signed app
reads only Home membership and selected trigger references from the local
Home store in read-only mode. If macOS denies access it reports only visible
HomeKit users. The Mac runtime file includes `memberStoreReadable` and the
system's `accessorySetupSupported` flag. Preserve the installed app's identity
and privacy grants. SSH clients need no independent Home database permission.
The local CLI and MCP resolve private display labels and expose `personIDs`
and matched `personNames` on presence events and supported conditions.
Current-user triggers use the saved trigger owner when available. Household
scope stays household-wide. Unmatched or unsupported selections are unknown.
This metadata describes the selected people, not whether they are home.

For an individual check, create a disabled event automation with one
characteristic trigger and this top-level condition.

```json
{"kind":"person_presence","personIDs":["<Home-scoped person UUID>"],"presence":"at_home"}
```

Use `not_home` for the complementary rule. Use only a verified person from
the same Home. Require `selectionVerified: true`, compare the saved event,
condition and scenes, then enable separately. The signed app inspects the
stored predicate as a property list without instantiating archived objects.
Unsupported schemas or unresolved selections require inspection. Never
infer a person's selection from a rule name or replace it with everyone.

Build 22 and client 1.10 support direct selection with `personPresenceVersion: 1`.
Reconnect existing MCP sessions to refresh the schema. Read `home_inventory`
and match the desired Home and its `presencePeople` entries. Use each exact
`id` only in that Home. Names are display hints and can be duplicated. If a
name is missing or ambiguous, confirm the identity before creating the rule.
The optional private Mac file
`~/Library/Application Support/HomeKitten/person-labels.json` maps these IDs
to local display names without changing Apple Home accounts.

Use `create_event_automation` with a new name, explicit sceneIDs, enabled false,
and one start event. No source automation is needed.

```json
{"kind":"person_presence","personIDs":["<person UUID>"],"presenceEvent":"every_exit"}
```

Use `every_entry` for arrivals. Multiple IDs mean each selected person's
arrival or departure can trigger the rule. The local client resolves current
membership in the selected Home at submission, excludes pending invitations,
and rejects duplicate or unknown IDs. Only the local bridge envelope gets the
native member references. The Mac app checks the native Home and serialized
selection. The client then independently compares the saved event, selected
members, direction, disabled state and scene IDs on result retrieval. Require
`selectionVerified: true` before enabling with a separate update. Retrieve
the same transaction again if unverified. Never replay the creation.

Mac CLI and MCP inventories include `personIDs` on supported custom start
events when the read-only Home store lookup succeeds. Missing person details
mean unknown membership. Neither the account identifiers nor presence
location history are returned. Private selectors and the current Mac Home
store schema are required. This feature does not change location-sharing
permissions, support guests or implement presence predicates.

### Clone a selected-person arrival or departure on Mac

Build 21 and client 1.9 expose `presenceCloneVersion: 1` on the Mac bridge.
Use `create_event_automation` with a new name, explicit sceneIDs, enabled false,
and exactly one start event. Supply the original automation ID and its start
event ID from a fresh inventory of the same Home.

```json
{"kind":"clone_presence","sourceAutomationID":"<automation UUID>","sourceEventID":"<event UUID>","presenceEvent":"every_exit"}
```

The source must use `customUsers` and match the requested direction
(`every_exit` or `every_entry`). The event follows the selection currently on
the source. Editing people in Apple Home can retain the original event UUID.
Conditions, scenes, end events and schedule are separate inputs. No source
automation is edited. A successful creation remains disabled. Inspect the saved
rule, then use a separate enabled-state update when appropriate.

Public HomeKit copies can silently lose the people while retaining the custom
scope. The private Catalyst build reads the event relationship by native Home
and event UUID from the local Home store in read-only mode. It checks the
serialized selection. The local client supplies member UUIDs only in the
private bridge request and compares the saved relationship with the source on
result retrieval. Require `selectionVerified: true` before enabling. An
`unverified` result can be checked again with the same transaction ID.
Cloning accepts only source references. Native member UUIDs stay out of inventory. This depends on private selectors and a known Core Data
schema. Missing access, empty selections, guest relationships or incompatible
OS versions can block cloning. On failure after creation inspect the reported
UUID for a disabled partial automation before any cleanup. Never replay a
submission or substitute a household trigger. The paired iOS bridge and backup
restore do not implement this extension.

### Event automation writes

Inventory advertises `automationWritesVersion: 1`; clients reject rule writes to
older apps rather than silently ignoring fields. Existing MCP clients must
reconnect to discover the extended `home_change_execute` schema.

`events` replaces all start events (1–32); `endEvents` replaces all end events
(0–32). Multiple start events are alternative triggers. Supported event objects:

- `{"kind":"characteristic","characteristicID":"<UUID>","value":false}`:
  exact state; characteristic must be readable and notify changes. Programmable
  switch input events may be notification-only (0 single, 1 double, 2 long press).
  Conditions and threshold events still require readable characteristics.
- `{"kind":"calendar","hour":18,"minute":0}`: local time of day.
- `{"kind":"significant_time","significantEvent":"sunset","offsetMinutes":-18}`:
  sunrise/sunset, with signed offset from -720 to 720 minutes.
- `{"kind":"presence","presenceEvent":"first_entry","presenceUser":"home_users"}`:
  first_entry/last_exit and home_users/current_user. With automationWritesVersion 2,
  every_entry fires for each arrival, including when another person is already home.
- `{"kind":"duration","durationSeconds":60}`: end events only; at most 86400 seconds.

`conditions` replaces the entire predicate using a declarative tree. A leaf has
`kind: characteristic`, an exact `characteristicID`, `value`, and optional
`comparison` (equal by default; also not_equal, less_than, greater_than, at_most,
at_least). Ordering requires a numeric characteristic. Compound nodes have
`kind: all` (AND), `any` (OR), or `not` plus `children`. NOT requires one child;
AND/OR accept 1–32. Nesting is bounded to eight levels. UUIDs are resolved within
the selected Home; conditions require readable characteristics and compatible
scalar values. Raw predicate strings/code are never accepted. Conditions are
created with HomeKit's characteristic predicate factory and evaluated by the Home
hub, never against cached inventory values.

`additionalConditions` appends a declarative condition with AND to the original
native predicate, preserving existing presence, time, OR and custom-user clauses.
It requires `conditionCompositionVersion: 1` and cannot be combined with
`conditions` or `clearConditions`. A presence leaf is
`{"kind":"presence","presence":"at_home","presenceUser":"home_users"}`;
`not_home` and `current_user` are also supported. Presence leaves require that
same capability. The app editor defaults to append and offers explicit replacement.
Some legacy accessory references cannot be edited by HomeKit: retain the original
rule and inspect the failed transaction rather than replacing unknown conditions.
Updates disable the rule while editing; after a failed update inspect its enabled
state and restore its previous flag if necessary.

Omit `conditions` to preserve an existing predicate. `clearConditions: true`
explicitly removes it and cannot be combined with `conditions`. An empty
`endEvents` clears end events. `recurrenceWeekdays` replaces weekly recurrence
with unique Foundation weekday numbers (Sunday=1 through Saturday=7); `[]` means
every day. `executeOnce` controls repeat behavior. Omitted update fields remain
unchanged. Event and scene replacement requires the complete desired lists.

For example, trigger on either protection switch turning off, but unlock only
when both are off:

```json
{
  "operation": "create_event_automation",
  "homeID": "<Home UUID>",
  "name": "Sonos Unlock After Shabbos or Yom Tov",
  "events": [
    {"kind":"characteristic","characteristicID":"<Shabbos On UUID>","value":false},
    {"kind":"characteristic","characteristicID":"<Yom Tov On UUID>","value":false}
  ],
  "conditions": {"kind":"all","children":[
    {"kind":"characteristic","characteristicID":"<Shabbos On UUID>","value":false},
    {"kind":"characteristic","characteristicID":"<Yom Tov On UUID>","value":false}
  ]},
  "sceneIDs": ["<Sonos Unlocked scene UUID>"],
  "enabled": true
}
```

Example request file, using UUIDs from inventory:

```json
{
  "operation": "set_characteristic",
  "homeID": "00000000-0000-0000-0000-000000000001",
  "objectID": "00000000-0000-0000-0000-000000000002",
  "value": true
}
```

## Connection authorization and persistence

The Mac submits a request containing a unique transaction UUID and the current
session UUID. HomeKitten validates object identity, writable permissions, scalar
types, and numeric limits before executing automatically in a connection with
write access. No per-change approval is shown. Read-only and stale-session
requests are rejected by the phone. The Mac client also refuses to submit a
write if the current inventory reports `writesAllowed: false`. The phone shows
the current or last request so the operation remains visible.

Before applying a change, HomeKitten records that the transaction has been
consumed, then saves a configuration backup. Replaying the same transaction
does not apply it again. A disconnected/background-expired session cannot start
another operation; an already executing operation may finish. Multi-step HomeKit operations are not atomic; failures
are reported as potentially partial, and existing backup/restore UI remains
available. An interrupted `executing` result is indeterminate: inspect Home
before submitting a new request.

The private app container holds `Documents/AgentBridge/inventory.json`,
`incoming/`, `responses/`, and `backups/`. These contain private Home metadata
and, for backups, scene values. They stay on the device and are not source
artifacts. The Mac client uses temporary directories and does not log or persist
copies automatically. Only trusted paired Macs should access the device.

## Verified and outstanding

On October 6, 2026, signed iPhone and unsigned Catalyst builds passed, along with
client protocol, freshness rejection, read-only rejection, and request identity tests. Installation,
launch, live inventory retrieval over the paired device file service, and
rejection of a nonexistent accessory UUID were verified on a physical iPhone.
That initial deployment made no Home configuration changes.

On October 10, 2026, the signed Mac Catalyst update was installed with the
registered Apple Development certificate; signed iOS and unsigned Catalyst
builds and all 18 client/serializer tests passed. A fresh stdio MCP session
verified `automationWritesVersion: 1`, created the requested Sonos scenes and
guarded exit automation, and updated the existing entry automation. Independent
inventory confirmed both triggers were enabled and active, all scene actions,
and the both-modes-off predicate. Full physical mode transitions were not
performed because the existing entry rule also operates appliances and lights.

## Accessory metadata

Inventory includes HomeKit manufacturer, model, firmware version, category and
bridge identity. Manufacturer/model/serial/firmware/hardware characteristics are
read once per connection, with `metadataReadStatus` (`pending`, `read`, `failed`,
or `not_requested`) per characteristic. Other values remain cached. Unsupported
or unavailable metadata stays empty; accessory firmware is also exposed directly
from HomeKit, since its characteristic value may remain unavailable.

Inventory also exports HomeKit zones with room UUID membership. Service groups
retain their service UUIDs; clients can resolve accessory membership without
matching display names.

## Signed Mac local transport

A paid-team signed Mac Catalyst build is now verified with live Home access.
Use `--local-bridge ~/Documents/AgentBridge` instead of `--device <UDID>`
for the installed Mac app. This provides the same inventory, submit, result
and optional stdio MCP interface with no network listener. Local request
files are published atomically; the client rejects traversal outside the
bridge directory. The Mac app stays connected while minimized, provided
it remains running and the Mac stays awake. iPadOS still uses finite
background execution. Do not mix object UUIDs from different source clients.

## Automation rules inventory

Inventory version 2 now includes `automationRulesVersion: 1` and
`automationRulesSource: "HomeKit public API"`. Existing keys and write operations
are retained. Event/predicate writes are described above and independently
advertised by `automationWritesVersion`.

Each event automation exposes `events`, `endEvents`, `predicate`, `recurrences`,
`executeOnce`, and activation state (including missing hub/location permission).
Characteristic and threshold events include stable characteristic/service/accessory
references and trigger values or ranges. Calendar events expose date components;
sunrise/sunset events include signed offset components. Duration events use seconds.
Presence events expose event/user scope. Mac builds can additionally match
custom members as described above. Location events
include the exposed region and entry/exit flags. Timer triggers include their fire
date, time zone, and recurrence components. Unspecified components remain absent;
weekday numbers follow Foundation (Sunday 1, Saturday 7).

Predicates retain their original `format` and a structured tree: AND/OR/NOT,
comparison operator/modifier/options, and expressions. Characteristic constants
resolve to UUIDs; date components, significant-time and presence constants retain
structured details. Unknown predicates, expressions, events, or values include
`supported: false`; unknown triggers report `rulesStatus: "unsupportedTrigger"`.
A null predicate means HomeKit returned no predicate, not that hidden app/shortcut
logic has been inspected. Predicates are never evaluated against cached values.

Each automation also embeds its `actionSets`, and `scenes` includes the union of
home scenes and trigger-owned action sets, deduplicated by UUID. This closes
previous missing scene references. Actions unavailable through the public API are
marked unsupported rather than silently omitted. Exported trigger-owned actions
are for inspection; scene write resolution still follows the existing supported
HomeKit scene scope. Apple Home shortcut internals and third-party runtime rules
are not exposed by this inventory. All rules and location data remain private
bridge-container data and must not be committed.

Run `python3 -m unittest discover -s tests -v` to validate the client and the
production Swift predicate serializer (Swift checks run on macOS). Validate event
exports against a fresh signed-app inventory after installation.

## Network access from Mini-Sefarim

A trusted network client can run the same stdio MCP server over SSH to the Mac.
`scripts/homekit_remote.py` forwards stdin/stdout without copying bridge files,
creating an HTTP service, or changing HomeKit permissions. The existing Mac SSH
account/key and known-host identity must already work. Password prompting and
accepting unknown or changed host keys are disabled. Interrupted writes are not
replayed; retrieve their transaction outcome and inspect state before retrying.

Mini-Sefarim uses its existing `abie-mini` SSH alias and registers this launcher
as `homekitten_network`. The workspace `.mcp.registry.json` holds its non-secret
arguments. Let SSH resolve the alias and retain `--host-key-alias abie-mini.local`
for the existing trusted identity. A stale `--hostname` override takes precedence
over the alias. Check the registered arguments if the Mac's LAN lease changes.

From Projects on Windows:

```powershell
smarthome/.venv/Scripts/python.exe smarthome/scripts/mcp/registry.py --server homekitten_network --apply
```

Verify MCP initialize, tools/list, and a fresh `home_inventory` call from the
Windows host. Registration alone does not establish live access. Refresh MCP
servers or restart Codex to load the connection in an existing chat. HomeKitten
must stay running with Agent Access connected, and the Mac must stay awake.
This path uses the installed signed Mac app; the phone/iPad is not needed.

## Durable client backups and recovery

Every current client write additionally saves a checksum-verified inventory backup
and write-ahead receipt outside the app container. `home_backup_create`,
`home_backup_list`, `home_restore_preview` and `home_restore_apply` expose scoped
recovery through MCP; the CLI exposes `backup`, `backups`, `restore-preview` and
`restore`. See [backup and recovery](BACKUP_RECOVERY.md) for the procedure and
public API limits. `home_change_execute` returns its backup ID and recovery
assessment. Refresh existing MCP clients for the new schema. Client-only releases
do not need the signed app reinstalled.

## Migration extensions (client 1.5.0 / signed app build 7)

Read [STAGED_MIGRATION.md](STAGED_MIGRATION.md) for the precise fields and gates.
New operations: `create_group`, `update_group`, `create_zone`, `update_zone`,
`rename_room`, `patch_scene`, `remap_automation_references`. New read-only tool:
`home_migration_plan`. Inventory advertises membership/incremental/native-reference
write versions and exports exact action IDs plus characteristic step/choice/unit
metadata. Bool targets accept numeric 0/1 only on bool formats. Every write retains
mirrored backups, write-ahead receipts, app/session validation and no-replay rules.
Migration planning/staging is not bridge retirement or physical command proof.

## Mac menu bar lifecycle

The signed Catalyst app embeds a small native AppKit bundle for its status item
and window controls. The HomeKit manager and bridge remain in the signed host,
with the same bundle ID, entitlement, files, authorization and transaction rules.
Closing the manager hides it; use the HomeKitten menu icon to reopen it, disconnect
Agent Access, or quit. Existing connections resume on launch even without an
active scene. No new connection or write authorization is granted automatically.
The app must remain running and the Mac awake. iPhone/iPad background limits
are unchanged. Build the app normally; its Mac-only build phase compiles and
signs the embedded bundle using the host's selected identity.

For local lifecycle diagnostics, `AgentBridge/mac-runtime.json` reports the
menu bar creation and actual visibility, visible-window count, Dock policy, bridge state and timestamp without
Home data. The file is local runtime state, not a connection authorization.

Validate the native window/menu behavior on Mac alongside the Python tests:

```sh
xcrun --sdk macosx clang -fobjc-arc -fmodules -framework AppKit \
  tests/menu_bar_test.m -o /tmp/homekitten-menu-bar-test
/tmp/homekitten-menu-bar-test
```

The isolated harness checks close-to-hide, reopening, delegate forwarding and
busy controls without accessing HomeKit or changing any Home objects.

## Controller comparison extensions

Build 13 / client 1.7.0 advertises `backupConfigurationVersion: 3`,
`conditionDiagnosticsVersion: 1`, `structuralWritesVersion: 1` and
`thresholdWritesVersion: 1`. Reconnect MCP clients after installation.

| Operation | Fields beyond `operation`, `homeID` |
| --- | --- |
| `rename_service` | `objectID` (service UUID), `name` |
| `set_service_type` | `objectID` (switch/outlet service UUID), `associatedServiceType` (fan/lightbulb/outlet type UUID, or `""` to clear) |
| `delete_room` | `objectID` (empty ordinary room, no zone membership) |
| `delete_group` | `objectID` (empty service group) |
| `delete_zone` | `objectID` (empty zone) |

Deletion accepts no collateral fields, rejects native automation references,
creates the existing durable/app backups and verifies absence. Explicitly remove
memberships first. It has no automatic recreation/inverse.

A threshold start/end event has `kind: "threshold"`, `characteristicID` and
`minValue` and/or `maxValue`. Bounds must be finite, numeric, ordered and match the
characteristic's range, choices and step. The characteristic must be readable,
numeric and support notifications. For example:

```json
{"kind":"threshold","characteristicID":"<numeric characteristic UUID>","maxValue":55}
```

Scoped recovery `kind: "service"` supports `fields: ["name"]` and/or
`["associatedServiceType"]`; old backups lacking a selected field block recovery.
Numeric threshold event recovery requires the updated app capability. Native UI
backups now embed the full public configuration tree and can export JSON.
See [Controller backup interoperability](CONTROLLER_BACKUPS.md) for the local
legacy decoder, private source archive and unresolved API boundaries.

### Canonical native condition grouping

Build 14 / client 1.7.1 adds `conditionNormalizationVersion: 1` and
`normalize_automation_conditions`, accepting only `operation`, `homeID` and the
exact automation `objectID`. It flattens redundant AND groups in an existing
native predicate while keeping characteristic identity/value pairs, OR/NOT,
solar/time and presence clauses intact. Backups, authorization, transaction
consumption, disable-edit-verify-enable and no-replay safeguards remain in effect.
Inventory's separate `conditionGroupingStatus` distinguishes grouping from missing
reference diagnostics. AND condition writes/appends use the same normalization.
See [Controller round trips](CONTROLLER_BACKUPS.md#controller-grouped-condition-round-trips-build-14--client-171).

## Mac scene media in build 19 and client 1.8.0

The Mac client can inspect native playback separately from public HomeKit
actions. It matches the signed app’s native Home and scene UUIDs and every
visible action UUID against a short, query-only read of the local Apple Home
store. It never writes the store or reads playback archives. Inventory does
not request permissions. The signed app alone could not enumerate the
media actions on macOS 27.2.1, even using the private manager configuration.

Use the current local client with the installed app and active Agent Access.
Reconnect an existing MCP client to discover the new operation and preview.
An SSH client still needs read access to the Mac store.
`pauseRemovalPreviewAvailable` describes scene eligibility. It cannot establish
that the editor has Accessibility access. See [network media editor](#network-media-editor).

- Check `macSceneMediaVersion: 1`, `macMediaIndexAvailable: true` and the
  selected scene's `mediaStatus: matched`. The original `actions` array still
  contains public actions. `nativeMediaActions` contains native IDs, playback
  state, target names, rooms and IDs, and flags for volume or content.
- Missing fields, an unavailable store, an unmatched UUID or an incomplete
  action list cannot establish that media is absent. A schema or OS change
  can make inspection unavailable. Unknown states remain unknown.
- Each successful local inventory refreshes the private media index in
  `~/Library/Application Support/HomeKitten/SceneMedia`. Mac scene details,
  native backups and `lastMediaInspection` can show that dated observation.
  It may be stale. Never submit a media edit from cached data alone.

### Removing a single Apple TV Pause

1. Use `home_inventory` to identify the exact Home and user-defined scene.
   Start Apple Home on the matching Home dashboard with no sheet open. Leave
   it undisturbed during the operation. The editor requires macOS Accessibility
   and the English Home UI. Local clients use Xcode's Swift command.
2. Call `home_media_pause_preview` with `homeID` and `objectID` (the scene
   UUID). The CLI equivalent is `media-pause-preview request.json`. The helper
   opens Edit Scene through the tile's context menu, verifies Pause Audio and
   the selected Apple TV under its room, then cancels both sheets. No action
   is toggled. A successful result contains the exact proposed `request`.
3. Only for an explicitly requested removal, pass that request unchanged
   to `home_change_execute` or `submit`. It contains `remove_media_pause`,
   the two public IDs, native `mediaActionID` and `mediaAccessoryID`, and a
   `mediaPlanToken` bound to the session, scene, media, actions and attached
   automation IDs. The normal write-enabled session and verified backups
   apply. No other change fields are accepted.
4. Retrieve the original transaction with `home_change_result` or `result`.
   Reinspect the scene independently. An interrupted or unverified save must
   never be retried automatically. The transaction UUID is the backup ID.

Removal supports one Home, one Apple TV in the target room with the standard
Apple TV tile name, one Pause without volume or content, and at least one
remaining scalar action. The scene tile, room and picker must be accessible.
Grouped destinations, playback content, ambiguous targets, hidden additional
actions and unsupported layouts are rejected. The signed app holds its write
queue and saves the original evidence. The local agent rechecks authorization
and native membership before deselecting the TV and again before saving. It
compares the remaining editor tiles and requires fresh public and native
read-back including retained action IDs, values and scene links. No scene
is run. This operation cannot create media or edit playback content.

### Network media editor

Client 1.8.1 uses a signed, on-demand Mac app for SSH sessions. It runs in the
logged-in user's graphical session and exits after one request. The Python
client checks the signature against the workspace certificate and bundle ID
before opening two private, temporary named pipes. No credentials, Home data
or authorization tokens are passed as command arguments. There is no network
listener or login item. The signed HomeKitten app still owns all transactions.

To install or update the helper on the Mac, run these from Projects with the
signed Mac HomeKitten app already installed.

```sh
python3 scripts/apple_apps.py doctor
python3 homekitten/scripts/install_media_editor.py
```

On initial setup, open `/Applications/HomeKitten Media Editor.app` in Finder once. In **System
Settings → Privacy & Security → Device Control and Data Access** (Accessibility
on earlier systems), enable **HomeKitten Media Editor** only. macOS may require
local authentication. This is a powerful system permission. Avoid granting it
to SSH, Python or a shell. The helper reads the signed app's current inventory,
transaction receipt and pre-write evidence under `~/Documents/AgentBridge`.
The installer verifies the host and helper signatures, preserves an existing
verified helper under `~/Library/Application Support/AppleDelivery/backups`, and
never changes privacy settings. After updates check the signed helper over
the SSH FIFO with the read-only `status` command before requesting any grant.
An `authorized` response confirms Accessibility. Documents access and a
particular scene edit require separate evidence. No iOS or Catalyst app rebuild is needed.

Verify from the Windows client with fresh inventory and the preview above.
Expect `editor: signedMacHelper`, `state: previewed` and
`configurationChanged: false`. Check the scene UUID, actions, media and
automation links again. A separate preflight checks the helper and dashboard
before queuing a network removal. The helper independently matches the reserved
scene, action, target and token before staging and again before saving.
An unavailable helper or permission stops the request. No alternate process
gets control. Use the original transaction ID to investigate an interrupted
write. To revoke access, disable the helper in the same settings pane.
