# HomeKitten

iPhone, iPad, and Mac Catalyst HomeKit manager. It reads and controls HomeKit accessories, and
manages rooms, groups, scenes, automations, backups, and reassignment.
The Mac version uses Mac Catalyst to access HomeKit.

For agent work or a fresh-session handoff, start with [AGENTS.md](AGENTS.md).
It records the current architecture, operating choices, build/install workflow,
and the distinction between verified behavior and remaining live tests.

## Prerequisites

1. Open `HomeKitten.xcodeproj` in Xcode.
2. Select the HomeKitten target, then Signing & Capabilities.
3. The workspace uses team `J8LT8K7ZG7`, automatic Apple Development signing,
   and stable App ID `abie.ios.homekitten` on every platform. Keep this ID on
   upgrades so the installed app retains its data and privacy identity.
4. Confirm the HomeKit capability remains enabled.

Build from the command line after configuring the team in Xcode:

```sh
xcodebuild -project HomeKitten.xcodeproj -scheme HomeKitten \
  -destination 'platform=macOS,variant=Mac Catalyst' build
```

HomeKit rejects an ad-hoc signature. The signing identity and App ID must belong to a developer team with HomeKit enabled.

From Projects, use the shared certificate-pinned build/verification wrapper:

```sh
.venv/bin/python local-tools/apple-delivery/delivery.py build homekitten --mac
python3 scripts/apple_apps.py build homekitten --platform ios --device <paired-device-UDID>
```

See [the shared app policy](../APPLE_APPS.md). Embedded profiles from builds
signed with revoked certificates must be regenerated.
The iOS entitlement file grants HomeKit only. The Mac Catalyst override adds
the existing Shortcuts Apple Events permissions; those Mac permissions are not
included in iPhone/iPad signatures.

### Connected iPhone

Select the connected phone as the run destination in Xcode, then build and run.
The iPhone build can be provisioned with a free Personal Team; this was verified
on a physical iPhone on October 6, 2026, with the HomeKit entitlement present in
the installed app's signature. Accept Home access on the phone before browsing
homes. Free provisioning expires periodically and requires rebuilding.

```sh
xcodebuild -project HomeKitten.xcodeproj -scheme HomeKitten \
  -destination 'platform=iOS,id=<connected-phone-UDID>' \
  -allowProvisioningUpdates -allowProvisioningDeviceRegistration build
```

The Mac version lists shortcuts through ScriptingBridge. On iPhone and iPad,
the Shortcuts panel opens Apple's Shortcuts app instead.

## Agent access from a paired Mac

On iPhone, open **Agent Access**, enable **Allow changes for this session**, and
tap **Connect & Allow Changes** once. The Mac client uses Xcode's paired-device
file service to read configuration and execute changes automatically.
Access works from every screen and reconnects when the app opens until you tap
**Disconnect**. iOS grants only limited background runtime; access pauses when
that expires and resumes when the app returns. Device transfer may require the
phone to be unlocked.
No additional app, paid membership, LAN server, or bearer token is needed.
See [USB agent usage](docs/USB_AGENT.md) for CLI and MCP setup.
The inventory exposes automation events, conditions, recurrence and timing rules,
plus trigger-owned actions, with explicit markers for unavailable details.

The original [Mac bridge proposal](docs/AGENT_BRIDGE.md) is historical. The
implemented iPhone design is documented in [USB agent usage](docs/USB_AGENT.md).

## Paid development builds and local Mac bridge

The enrolled Developer Team now provisions iPad and Mac Catalyst development
builds with HomeKit. Fresh paid profiles were verified on October 6, 2026,
expiring October 6, 2027 (Central time). Inspect the actual embedded profile
after each release; do not reuse cached seven-day Personal Team profiles.

The signed Mac app is installed under `/Applications/HomeKitten.app`. Its
Agent Access bridge can be read directly without a paired iPad:

```sh
python3 scripts/homekit_agent.py --local-bridge ~/Documents/AgentBridge inventory
python3 scripts/homekit_agent.py --local-bridge ~/Documents/AgentBridge mcp
```

The Mac app shows its transparent house-and-cat motif in the menu bar. Closing the main
window or choosing **Hide HomeKitten** removes its windows and Dock icon while
Agent Access continues. **Open HomeKitten** brings the manager back; **Disconnect
Agent** revokes the remembered connection, and **Quit HomeKitten** stops the app.
Disconnect and Quit are disabled while an agent read or write is executing.
After the initial connection, subsequent launches start in the menu bar and
resume the remembered access mode without a foreground window. Initial HomeKit
permission and Agent Access authorization still happen in the main window.

The app must remain running and the Mac awake. The menu bar mode prevents App
Nap while connected, but does not prevent system sleep or install a login item. Quit or sleep prevents access; stale snapshots are
rejected. Existing session authorization, backups and transaction safeguards
apply to both transports. Paid membership does not remove iPadOS background
suspension. TestFlight/App Store distribution remains a separate release.

### Fresh state queries through MCP

The Mac inventory also includes `shortcutSceneReferences` for scene-based Siri
shortcuts. When supported, these contain HomeKit's own serialized scene reference
and native Home identifier, wrapped as a Shortcuts `homeaccessory` action. Pass
the action unchanged to Shortcutery; public HomeKit UUIDs are not interchangeable
with these native references. Binary data retains Shortcutery's tagged encoding.
This optional private-framework read does not execute scenes, change the library,
or grant Shortcutery HomeKit access. Unsupported OS versions omit references;
the iPhone inventory explicitly reports this Mac-only capability as unsupported.
Keep exported references and workflows private. Local shortcut read-back does
not establish iCloud sync or Siri execution on another device.

Use `home_read_characteristics` to read selected light/switch or sensor
characteristics from HomeKit on demand, with per-value timestamps and explicit
errors/timeouts. It also works in read-only connections. `home_inventory` keeps
its fast cached behavior. See [live read usage](docs/USB_AGENT.md#live-characteristic-reads)
for limits and request-result retrieval.

### Event automation editing through MCP

Mac build 26 also resolves people on saved presence events and individual
presence checks for remote clients. Inspect `presencePeopleStatus` and
`personNames` in a fresh inventory. The signed Mac app performs the protected
read. No SSH or terminal privacy grant is needed. See the
[selection and verification contract](docs/USB_AGENT.md#select-people-directly-on-mac).

The private Mac bridge can [select people directly](docs/USB_AGENT.md#select-people-directly-on-mac)
for arrival and departure automations. Use the selected Home’s `presencePeople`
IDs. Verify the saved selection before enabling the new rule.

The private Mac bridge can also [clone a custom presence event](docs/USB_AGENT.md#clone-a-selected-person-arrival-or-departure-on-mac)
into a disabled automation with a different set of scenes. It checks the saved
people against the source without exposing native account IDs.

`home_change_execute` supports `create_event_automation` and event rule updates
through `update_automation`: accessory states, calendar/solar times, presence,
end durations, AND/OR/NOT characteristic and presence conditions, weekday recurrence and
execute-once behavior. `additionalConditions` preserves the existing native predicate
and appends an AND guard (`conditionCompositionVersion: 1`); the app condition editor
uses this by default. See [event automation writes](docs/USB_AGENT.md#event-automation-writes).
Writes retain session authorization, automatic backups and single-consumption
transactions. New automations default to disabled; updates disable during editing
and re-enable only after success. Reconnect MCP clients after installing the
updated signed app to discover the new schema.

Build 15 accepts notification-only programmable button events for single,
double and long press. Readable-state requirements remain in place for
conditions and threshold events.

Scene and automation detail screens support Delete. MCP exposes `delete_scene`
and `delete_automation` through `home_change_execute` when the app advertises
`deletionWritesVersion: 1`; reconnect MCP after updating to discover them. Both
routes back up first and check that the target disappeared. Referenced or
HomeKit-owned scenes are blocked; automation deletion keeps shared scenes and removes automation-owned actions.
Deletion is permanent; rule snapshots cannot automatically restore every event
rule. See [operation safeguards](docs/USB_AGENT.md).

## Populated bridge retirement through MCP

Signed build 9 and client 1.6.0 add `remove_bridge` to `home_change_execute`.
It requires the exact bridge, complete child UUID list, and preceding opaque-scene
audit, and refuses remaining scene/group/native-rule references. After removal it
verifies child absence and preservation of unrelated objects. Pairing deletion
has no automatic inverse. See [the retirement contract](docs/STAGED_MIGRATION.md#bridge-retirement-through-mcp).

## Durable agent backups and recovery

The agent client now saves and checksum-verifies a private configuration backup
and transaction receipt before every submitted write. Supported settings can be
previewed and restored by UUID, with backups before recovery writes and independent
configuration verification afterward. Abie-mini also keeps verified copies on
Mac-Extend. See [backup and recovery](docs/BACKUP_RECOVERY.md) for CLI/MCP tools,
storage, uncertain-result handling, and the limits of Apple Home rule recovery.
Refresh existing MCP connections to discover the new tools; the original backup client release used the existing signed app without an app
reinstall. The migration extensions below require the updated signed app.

## Staged migrations and incremental writes

The signed app and MCP client now support exact-UUID service-group and zone
membership, room rename, scalar patches to built-in/owned scenes, native automation
reference mapping that retains unrelated clauses, and a read-only hardware-matched
migration planner. Membership and scalar patches have scoped backup recovery.
See [staged migration](docs/STAGED_MIGRATION.md) for operation fields, version
flags, read-back, safety gates and hidden-data/physical-parity limits.

## Controller backup comparison and condition diagnostics

Build 13 / client 1.7.0 closes native backup omissions, exports full public
configuration JSON, displays every compound-condition branch and flags incomplete
accessory references. It adds service rename/presentation writes, guarded empty
room/group/zone deletion, numeric threshold events and service recovery.
`scripts/controller_backup.py` decodes legacy Controller `.backup` files locally
and archives the exact source plus decoded YAML in the verified primary/mirror
backup store. No HomeKit writes or name-based UUID substitution occur during
import. See [coverage and remaining boundaries](docs/CONTROLLER_BACKUPS.md).

Build 14 / client 1.7.1 additionally canonicalizes redundant native AND grouping
without reconstructing or dropping time, presence, OR or characteristic clauses.
The exact-UUID `normalize_automation_conditions` operation and
`conditionGroupingStatus` distinguish HomeKit rule validity from Controller backup
round-trip compatibility. New AND writes/appends avoid accumulating these wrappers.

On the Mac, AltRainbow can stream an expiring color sample to the Office Orb during a connected write-enabled session. The local adapter resolves the fixed Office Orb and both protected-period switches, checks power and color through HomeKit, and records the original color before writing. Each frame receives its own result. Disconnecting ends the session. The adapter cannot turn the lamp on.

## Apple TV scene audio on Mac

Build 19 and client 1.8.0 show native playback targets separately from switches
and other accessory settings. Running a local Mac inventory refreshes the dated
audio section in scene details. The agent can preview and remove a single
Apple TV Pause through Apple Home, subject to exact identity, backup and
read-back checks. Client 1.8.1 adds an on-demand, signed
[HomeKitten Media Editor for SSH](docs/USB_AGENT.md#network-media-editor)
so the SSH service itself needs no Accessibility access. Music content and
group editing remain unavailable.
See [Mac media inspection and removal](docs/USB_AGENT.md#mac-scene-media-in-build-19-and-client-180).
