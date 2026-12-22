import Foundation
import ObjectiveC
import CoreLocation
@preconcurrency import HomeKit

#if targetEnvironment(macCatalyst)
import CryptoKit
import SQLite3

// A per-inventory, actor-isolated snapshot. Native user IDs never enter the
// serialized inventory. Keep the same Home-scoped UUIDv5 as the Python client.
@MainActor
struct PresenceDirectory {
    let native: UUID
    var names: [UUID: String] = [:]
    var current: UUID?
    var fromStore = false
    static private(set) var storeReadable = false
    var scoped: [UUID: UUID] {
        var result: [UUID: UUID] = [:]
        for id in names.keys { result[key(id)] = id }
        return result
    }
    func key(_ id: UUID) -> UUID {
        var value = native.uuid
        var data = withUnsafeBytes(of: &value) { Data($0) }
        data.append(contentsOf: ("homekitten:person:" + id.uuidString).utf8)
        var b = Array(Insecure.SHA1.hash(data: data).prefix(16))
        b[6] = (b[6] & 15) | 80
        b[8] = (b[8] & 63) | 128
        return UUID(uuid: (b[0],b[1],b[2],b[3],b[4],b[5],b[6],b[7],b[8],b[9],b[10],b[11],b[12],b[13],b[14],b[15]))
    }

    static func rows(_ sql: String, id: UUID) -> [(UUID, String)] {
        let url = URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent("Library/HomeKit/core.sqlite")
        var db: OpaquePointer?
        defer { sqlite3_close(db) }
        storeReadable = sqlite3_open_v2(url.path, &db, SQLITE_OPEN_READONLY, nil) == SQLITE_OK
        guard storeReadable else { return [] }
        var stmt: OpaquePointer?
        defer { sqlite3_finalize(stmt) }
        guard sqlite3_prepare_v2(db, sql, -1, &stmt, nil) == SQLITE_OK else { return [] }
        var bytes = id.uuid
        return withUnsafeBytes(of: &bytes) { buffer in
            guard sqlite3_bind_blob(stmt, 1, buffer.baseAddress, 16, nil) == SQLITE_OK else { return [] }
            defer { sqlite3_clear_bindings(stmt) }
            var values: [(UUID, String)] = []
            while true {
                let status = sqlite3_step(stmt)
                if status == SQLITE_DONE { return values }
                guard status == SQLITE_ROW, sqlite3_column_bytes(stmt, 0) == 16,
                      let ptr = sqlite3_column_blob(stmt, 0) else { return [] }
                let label = sqlite3_column_text(stmt, 1).map { String(cString: $0) } ?? ""
                values.append((UUID(uuid: ptr.loadUnaligned(as: uuid_t.self)), label))
            }
        }
    }
    init?(_ home: HMHome) {
        guard let raw = AutomationInventory.nativePresenceID(home), let id = UUID(uuidString: raw) else { return nil }
        native = id
        current = AutomationInventory.nativePresenceID(home.currentUser).flatMap(UUID.init(uuidString:))
        let rows = Self.rows("""
          SELECT u.ZMODELID, u.ZFIRSTNAME FROM ZMKFHOME h JOIN ZMKFUSER u ON u.ZHOME=h.Z_PK
          WHERE h.ZMODELID=? AND u.ZINVITATION IS NULL
          """, id: id)
        if !rows.isEmpty {
            for (user, label) in rows {
                guard names[user] == nil else { return nil }
                names[user] = label
            }
            fromStore = true
        } else {
            for user in HKHomePeople(home) {
                if let raw = AutomationInventory.nativePresenceID(user), let id = UUID(uuidString: raw) {
                    names[id] = user.name
                }
            }
        }
    }

    var people: [[String: Any]] {
        names.map { id, label in
            let first = label.split(separator: " ").first.map(String.init) ?? ""
            let safe = !label.contains("@") && !first.isEmpty && label != "Current User" ? first : (id == current ? "Current user" : "Home member")
            var person: [String: Any] = ["id": key(id).uuidString, "name": safe]
            if let current, names[current] != nil { person["currentUser"] = id == current }
            return person
        }.sorted { ($0["id"] as? String ?? "") < ($1["id"] as? String ?? "") }
    }

    // Read only a single trigger's condition for one unambiguous presence
    // comparison. No archive object is instantiated and raw data stays local.
    func enrich(_ trigger: HMEventTrigger, _ result: inout [String: Any]) {
        guard fromStore, let raw = AutomationInventory.nativePresenceID(trigger),
              let id = UUID(uuidString: raw) else { return }
        let events = result["events"] as? [[String: Any]] ?? []
        let ends = result["endEvents"] as? [[String: Any]] ?? []
        let predicate = result["predicate"] as? [String: Any]
        let target = (predicate?["right"] as? [String: Any])?["value"] as? [String: Any]
        guard (events + ends).contains(where: { $0["presenceUserType"] as? String == "currentUser" }) ||
              target?["presenceUserType"] != nil else { return }
        let owners = Self.rows("""
          SELECT u.ZMODELID, NULL FROM ZMKFTRIGGER t JOIN ZMKFUSER u ON u.Z_PK=t.ZOWNER AND u.ZHOME=t.ZHOME
          WHERE t.ZMODELID=? AND u.ZINVITATION IS NULL
          """, id: id)
        func named(_ event: [String: Any]) -> [String: Any] {
            var output = event
            if event["presenceUserType"] as? String == "currentUser", owners.count == 1, names[owners[0].0] != nil {
                output["personIDs"] = [key(owners[0].0).uuidString]
                output["selectionSource"] = "triggerOwner"
            }
            return output
        }
        result["events"] = events.map(named)
        result["endEvents"] = ends.map(named)
        guard var tree = predicate, tree["operator"] as? String == "equal",
              (tree["left"] as? [String: Any])?["keyPath"] as? String == "presence",
              var right = tree["right"] as? [String: Any], let target else { return }
        var value = named(target)
        if value["presenceUserType"] as? String == "customUsers" {
            let rows = Self.rows("""
              SELECT ZMODELID, hex(ZEVALUATIONCONDITION) FROM ZMKFTRIGGER
              WHERE ZMODELID=? AND length(ZEVALUATIONCONDITION) BETWEEN 1 AND 65536
              """, id: id)
            if let hex = rows.first?.1 {
                let bytes = Array(hex.utf8)
                let data = Data(stride(from: 0, to: bytes.count, by: 2).compactMap {
                    UInt8(String(decoding: bytes[$0...($0 + 1)], as: UTF8.self), radix: 16)
                })
                if let ids = conditionUsers(data, atHome: value["presenceEventType"] as? String == "firstEntryOrAtHome") {
                    value["personIDs"] = ids
                    value["customUsersStatus"] = "matchedMacHomeStore"
                }
            }
        }
        right["value"] = value
        tree["right"] = right
        result["predicate"] = tree
    }
    // Treat NSKeyedArchiver as a property list, never as executable objects.
    // Convert UID nodes to ordinary references for bounds-checked traversal.
    func conditionUsers(_ data: Data, atHome: Bool) -> [String]? {
        guard let archive = try? PropertyListSerialization.propertyList(from: data, format: nil),
              let xml = try? PropertyListSerialization.data(fromPropertyList: archive, format: .xml, options: 0),
              var text = String(data: xml, encoding: .utf8), !text.contains("<key>HKIndex</key>") else { return nil }
        text = text.replacingOccurrences(of: "<key>CF$UID</key>", with: "<key>HKIndex</key>")
        guard let decoded = try? PropertyListSerialization.propertyList(from: Data(text.utf8), format: nil) as? [String: Any],
              decoded["$archiver"] as? String == "NSKeyedArchiver",
              let objects = decoded["$objects"] as? [Any] else { return nil }
        func resolve(_ ref: Any?) -> Any? {
            guard let map = ref as? [String: Any], map.count == 1, let index = map["HKIndex"] as? Int,
                  index > 0, objects.indices.contains(index) else { return nil }
            return objects[index]
        }
        var found: [String]?
        for case let entry as [String: Any] in objects {
            guard let keys = entry["NS.keys"] as? [Any],
                  let values = entry["NS.objects"] as? [Any], keys.count == values.count else { continue }
            let names = keys.map { resolve($0) as? String }
            guard let index = names.firstIndex(of: "kPresenceEventUsers") else { continue }
            guard found == nil, !names.contains("kPresenceEventGuests"),
                  let kind = names.firstIndex(of: "kPresenceEventPresence"),
                  resolve(values[kind]) as? String == (atHome ? "HMPresenceTypeUsersAtHome" : "HMPresenceTypeUsersNotAtHome"),
                  let users = resolve(values[index]) as? [String: Any],
                  let ids = users["NS.objects"] as? [Any], !ids.isEmpty else { return nil }
            var selected: [String] = []
            for ref in ids {
                guard let string = resolve(ref) as? String, let id = UUID(uuidString: string),
                      self.names[id] != nil else { return nil }
                selected.append(key(id).uuidString)
            }
            guard Set(selected).count == selected.count else { return nil }
            found = selected.sorted()
        }
        return found
    }
    func selection(_ event: HMPresenceEvent) -> [String]? {
        if event.presenceUserType == .currentUser, let current, names[current] != nil { return [key(current).uuidString] }
        guard event.presenceUserType == .customUsers else { return nil }
        var ids: [UUID] = []
        if let encoded = HKPresenceMembers(event) {
            ids = encoded.compactMap(UUID.init(uuidString:))
            guard ids.count == encoded.count else { return nil }
        }
        if fromStore, let raw = AutomationInventory.nativePresenceID(event), let eid = UUID(uuidString: raw) {
            let saved = Self.rows("""
              SELECT u.ZMODELID, NULL FROM ZMKFEVENT e JOIN ZMKFTRIGGER t ON t.Z_PK=e.ZTRIGGER
              LEFT JOIN Z_99USERS_ r ON r.Z_99PRESENCEEVENTS_1=e.Z_PK
              LEFT JOIN ZMKFUSER u ON u.Z_PK=r.Z_146USERS_1 AND u.ZHOME=t.ZHOME
              WHERE e.ZMODELID=? AND e.ZUSER IS NULL AND u.ZINVITATION IS NULL
              AND NOT EXISTS (SELECT 1 FROM Z_102PRESENCEEVENTS_ g WHERE g.Z_99PRESENCEEVENTS_=e.Z_PK)
              """, id: eid).map { $0.0 }
            if !saved.isEmpty {
                guard ids.isEmpty || Set(ids) == Set(saved) else { return nil }
                ids = saved
            }
        }
        guard !ids.isEmpty, ids.count == Set(ids).count, ids.allSatisfy({ names[$0] != nil }) else { return nil }
        return ids.map { key($0).uuidString }.sorted()
    }
}
#endif

@MainActor
enum AutomationInventory {
    #if targetEnvironment(macCatalyst)
    private static var directory: PresenceDirectory?
    #endif
    static func configuration(_ home: HMHome, metadataReadStatus: [String: String] = [:]) -> [String: Any] {
        let bridges = Dictionary(uniqueKeysWithValues: home.accessories.flatMap { bridge in
            bridge.bridgedAccessories.map { ($0.uniqueIdentifier, bridge) }
        })
        let accessories: [[String: Any]] = home.accessories.map { accessory in
            let services: [[String: Any]] = accessory.services.map { service in
                let characteristics: [[String: Any]] = service.characteristics.map { c in
                    ["id": c.uniqueIdentifier.uuidString, "name": c.localizedDescription,
                     "type": c.characteristicType, "properties": c.properties,
                     "cachedValue": AutomationRules.value(c.value), "metadataReadStatus": metadataReadStatus[c.uniqueIdentifier.uuidString] ?? "not_requested", "format": c.metadata?.format ?? "",
                     "min": AutomationRules.value(c.metadata?.minimumValue), "max": AutomationRules.value(c.metadata?.maximumValue),
                     "step": AutomationRules.value(c.metadata?.stepValue), "validValues": c.metadata?.validValues ?? [],
                     "unit": c.metadata?.units ?? "", "maxLength": AutomationRules.value(c.metadata?.maxLength), "manufacturerDescription": c.metadata?.manufacturerDescription ?? ""]
                }
                return ["id": service.uniqueIdentifier.uuidString, "name": service.name, "type": service.serviceType, "associatedServiceType": service.associatedServiceType ?? "", "isPrimary": service.isPrimaryService, "isUserInteractive": service.isUserInteractive, "linkedServiceIDs": (service.linkedServices ?? []).map { $0.uniqueIdentifier.uuidString }, "characteristics": characteristics]
            }
            return ["id": accessory.uniqueIdentifier.uuidString, "name": accessory.name, "reachable": accessory.isReachable,
                    "roomID": accessory.room?.uniqueIdentifier.uuidString ?? "", "services": services,
                    "manufacturer": accessory.manufacturer ?? "", "model": accessory.model ?? "",
                    "firmwareVersion": accessory.firmwareVersion ?? "",
                    "categoryType": accessory.category.categoryType,
                    "bridgeID": bridges[accessory.uniqueIdentifier]?.uniqueIdentifier.uuidString ?? "",
                    "bridgeName": bridges[accessory.uniqueIdentifier]?.name ?? "", "isBlocked": accessory.isBlocked, "supportsIdentify": accessory.supportsIdentify]
        }
        // Trigger-owned action sets are not necessarily listed in home.actionSets.
        var actionSets = home.actionSets
        var actionSetIDs = Set(actionSets.map(\.uniqueIdentifier))
        for scene in home.triggers.flatMap(\.actionSets) where actionSetIDs.insert(scene.uniqueIdentifier).inserted {
            actionSets.append(scene)
        }
        #if targetEnvironment(macCatalyst)
        let index = SceneMedia.index()
        #endif
        let scenes = actionSets.map { scene in
            #if targetEnvironment(macCatalyst)
            var result = actionSet(scene)
            let identity = SceneMedia.identity(home, scene)
            result["nativeIdentity"] = identity
            // Preserve the last observation in native backups and older inventory readers.
            // The local client always obtains new evidence before any media operation.
            if let index, let item = index.scenes[scene.uniqueIdentifier.uuidString],
               item.homeID == home.uniqueIdentifier, item.nativeHomeID.uuidString == identity?["home"] as? String,
               item.nativeSceneID.uuidString == identity?["scene"] as? String,
               let data = try? JSONEncoder().encode(item.media),
               let playback = try? JSONSerialization.jsonObject(with: data) {
                result["lastMediaInspection"] = ["inspectedAt": index.inspectedAt, "actions": playback, "cached": true]
            }
            return result
            #else
            return actionSet(scene)
            #endif
        }
        #if targetEnvironment(macCatalyst)
        directory = PresenceDirectory(home)
        defer { directory = nil }
        #endif
        let automations = home.triggers.map { AutomationInventory.trigger($0) }
        var allRooms = home.rooms
        let defaultRoom = home.roomForEntireHome()
        if !allRooms.contains(where: { $0.uniqueIdentifier == defaultRoom.uniqueIdentifier }) { allRooms.append(defaultRoom) }
        let rooms: [[String: Any]] = allRooms.map { ["id": $0.uniqueIdentifier.uuidString, "name": $0.name, "isDefaultRoom": $0.uniqueIdentifier == defaultRoom.uniqueIdentifier] }
        let zones: [[String: Any]] = home.zones.map {
            ["id": $0.uniqueIdentifier.uuidString, "name": $0.name,
             "roomIDs": $0.rooms.map { $0.uniqueIdentifier.uuidString }]
        }
        let groups: [[String: Any]] = home.serviceGroups.map { ["id": $0.uniqueIdentifier.uuidString, "name": $0.name, "serviceIDs": $0.services.map { $0.uniqueIdentifier.uuidString }] }
        var result: [String: Any] = ["id": home.uniqueIdentifier.uuidString, "name": home.name, "isPrimary": home.isPrimary, "valuesAreCached": true, "source": "HomeKit public API", "rooms": rooms, "entireHomeRoomID": home.roomForEntireHome().uniqueIdentifier.uuidString, "groups": groups,
                "zones": zones, "accessories": accessories, "scenes": scenes, "automations": automations,
                "shortcutSceneReferences": shortcutSceneReferences(home)]
        #if targetEnvironment(macCatalyst)
        result["nativeHomeID"] = nativePresenceID(home)
        result["presencePeople"] = directory?.people ?? []
        result["presencePeopleStatus"] = directory?.fromStore == true ? "matchedMacHomeStore" : "visibleHomeKitUsers"
        #endif
        return result
    }

    // Shortcuts uses HomeKit's native scene references, not the public API UUIDs.
    // Export the framework-produced reference without reconstructing opaque data
    // or granting Shortcutery HomeKit access. This does not execute a scene.
    private static func shortcutSceneReferences(_ home: HMHome) -> [String: Any] {
        #if targetEnvironment(macCatalyst)
        let uuidSelector = NSSelectorFromString("uuid")
        let serializationSelector = NSSelectorFromString("encodeAsProtoBuf")
        let dataSelector = NSSelectorFromString("data")
        guard home.responds(to: uuidSelector),
              let nativeHome = home.perform(uuidSelector)?.takeUnretainedValue() as? NSUUID else {
            return ["supported": false, "reason": "Native Home reference unavailable"]
        }
        var references: [[String: Any]] = []
        for scene in home.actionSets where scene.actionSetType != HMActionSetTypeTriggerOwned {
            guard scene.responds(to: serializationSelector),
                  let encoded = scene.perform(serializationSelector)?.takeUnretainedValue() as? NSObject,
                  encoded.responds(to: dataSelector),
                  let data = encoded.perform(dataSelector)?.takeUnretainedValue() as? Data,
                  !data.isEmpty else { continue }
            let reference: [String: Any] = [
                "HMActionSetSerializedData": ["$shortcutery": "data", "value": data.base64EncodedString()],
                "HMActionSetSerializedDictionaryVersion": "1.0",
                "HMActionSetSerializedDictionaryProtocol": "ProtoBuf"
            ]
            references.append(["sceneID": scene.uniqueIdentifier.uuidString,
                "action": ["WFWorkflowActionIdentifier": "is.workflow.actions.homeaccessory",
                    "WFWorkflowActionParameters": ["WFHomeTriggerActionSets": [
                        "WFHFTriggerActionSetsBuilderParameterStateHome": nativeHome.uuidString,
                        "WFHFTriggerActionSetsBuilderParameterStateActionSets": [reference]]]]])
        }
        return ["supported": !references.isEmpty, "source": "Private HomeKit native serialization", "references": references]
        #else
        return ["supported": false, "reason": "Available through the Mac bridge only"]
        #endif
    }

    static func trigger(_ trigger: HMTrigger) -> [String: Any] {
        var result: [String: Any] = ["id": trigger.uniqueIdentifier.uuidString, "name": trigger.name,
                                    "enabled": trigger.isEnabled, "kind": String(describing: type(of: trigger)),
                                    "sceneIDs": trigger.actionSets.map { $0.uniqueIdentifier.uuidString },
                                    "actionSets": trigger.actionSets.map { actionSet($0) }]
        if let event = trigger as? HMEventTrigger {
            result["rulesStatus"] = "publicAPI"
            result["events"] = event.events.map { self.event($0) }
            result["endEvents"] = event.endEvents.map { self.event($0) }
            let tree = event.predicate.map { AutomationRules.predicate($0, object: object) }
            result["predicate"] = tree ?? (NSNull() as Any)
            #if targetEnvironment(macCatalyst)
            directory?.enrich(event, &result)
            #endif
            result["conditionSummary"] = tree.map { AutomationRules.conditionSummary($0) } ?? "No conditions"
            result["conditionIssues"] = tree.map { AutomationRules.conditionIssues($0) } ?? []
            if let predicate = event.predicate {
                do {
                    result["conditionGroupingStatus"] = try NativePredicateReference.flattenConjunctions(predicate).changed ? "nestedConjunctions" : "canonical"
                } catch { result["conditionGroupingStatus"] = "unsupportedNormalization" }
            } else { result["conditionGroupingStatus"] = "noPredicate" }
            result["recurrences"] = event.recurrences.map { $0.map { AutomationRules.components($0) } } ?? (NSNull() as Any)
            result["executeOnce"] = event.executeOnce
            result["activationStateRawValue"] = event.triggerActivationState.rawValue
            result["activationState"] = activationState(event.triggerActivationState)
        } else if let timer = trigger as? HMTimerTrigger {
            result["rulesStatus"] = "publicAPI"
            result["fireDate"] = ISO8601DateFormatter().string(from: timer.fireDate)
            result["timeZone"] = timer.timeZone?.identifier ?? (NSNull() as Any)
            result["recurrence"] = timer.recurrence.map { AutomationRules.components($0) } ?? (NSNull() as Any)
        } else {
            result["rulesStatus"] = "unsupportedTrigger"
        }
        return result
    }

    static func actionSet(_ scene: HMActionSet) -> [String: Any] {
        let actions: [[String: Any]] = scene.actions.sorted { $0.uniqueIdentifier.uuidString < $1.uniqueIdentifier.uuidString }.map { action in
            if let write = action as? HMCharacteristicWriteAction<NSCopying> {
                return ["id": action.uniqueIdentifier.uuidString, "kind": "characteristicWrite", "characteristicID": write.characteristic.uniqueIdentifier.uuidString,
                        "value": AutomationRules.value(write.targetValue, object: object)]
            }
            return ["id": action.uniqueIdentifier.uuidString, "kind": String(describing: type(of: action)), "supported": false]
        }
        return ["id": scene.uniqueIdentifier.uuidString, "name": scene.name,
                "type": scene.actionSetType, "actions": actions]
    }

    #if targetEnvironment(macCatalyst)
    static func nativePresenceID(_ event: NSObject) -> String? {
        let selector = NSSelectorFromString("uuid")
        guard event.responds(to: selector) else { return nil }
        return (event.perform(selector)?.takeUnretainedValue() as? NSUUID)?.uuidString
    }
    #endif

    static func event(_ event: HMEvent) -> [String: Any] {
        var result: [String: Any] = ["id": event.uniqueIdentifier.uuidString, "kind": String(describing: type(of: event))]
        switch event {
        case let characteristic as HMCharacteristicEvent<NSCopying>:
            result["characteristic"] = reference(characteristic.characteristic)
            result["characteristicID"] = characteristic.characteristic.uniqueIdentifier.uuidString
            result["triggerValue"] = AutomationRules.value(characteristic.triggerValue, object: object)
        case let threshold as HMCharacteristicThresholdRangeEvent:
            result["characteristic"] = reference(threshold.characteristic)
            result["characteristicID"] = threshold.characteristic.uniqueIdentifier.uuidString
            result["thresholdRange"] = ["min": AutomationRules.value(threshold.thresholdRange.minValue),
                                         "max": AutomationRules.value(threshold.thresholdRange.maxValue)]
        case let calendar as HMCalendarEvent:
            result["fireDateComponents"] = AutomationRules.components(calendar.fireDateComponents)
        case let significant as HMSignificantTimeEvent:
            result["significantEvent"] = significant.significantEvent.rawValue
            result["offset"] = significant.offset.map { AutomationRules.components($0) } ?? (NSNull() as Any)
        case let duration as HMDurationEvent:
            result["durationSeconds"] = duration.duration
        case let presence as HMPresenceEvent:
            result["presenceEventTypeRawValue"] = presence.presenceEventType.rawValue
            result["presenceUserTypeRawValue"] = presence.presenceUserType.rawValue
            result["presenceEventType"] = presenceType(presence.presenceEventType)
            result["presenceUserType"] = presenceUserType(presence.presenceUserType)
            #if targetEnvironment(macCatalyst)
            if let ids = directory?.selection(presence) { result["personIDs"] = ids }
            #endif
            if presence.presenceUserType == .customUsers {
                result["customUsersStatus"] = result["personIDs"] == nil ? "unavailable" : "matchedSignedHomeKit"
                #if targetEnvironment(macCatalyst)
                result["nativeEventID"] = nativePresenceID(presence)
                #endif
            }
        case let location as HMLocationEvent:
            if let region = location.region {
                var data: [String: Any] = ["identifier": region.identifier, "notifyOnEntry": region.notifyOnEntry,
                                          "notifyOnExit": region.notifyOnExit]
                if let circle = region as? CLCircularRegion {
                    data["latitude"] = circle.center.latitude; data["longitude"] = circle.center.longitude
                    data["radiusMeters"] = circle.radius
                } else { data["geometryStatus"] = "unsupportedRegion" }
                result["region"] = data
            } else { result["region"] = NSNull() }
        default:
            result["supported"] = false
        }
        return result
    }

    static func predicateSnapshot(_ predicate: NSPredicate) -> [String: Any] {
        AutomationRules.predicate(predicate, object: object)
    }

    static func conditionSummary(_ predicate: NSPredicate) -> String {
        AutomationRules.conditionSummary(AutomationRules.predicate(predicate, object: object))
    }

    private static func reference(_ c: HMCharacteristic) -> [String: Any] {
        ["kind": "characteristic", "id": c.uniqueIdentifier.uuidString, "type": c.characteristicType,
         "name": c.localizedDescription, "serviceID": c.service?.uniqueIdentifier.uuidString ?? "",
         "accessoryID": c.service?.accessory?.uniqueIdentifier.uuidString ?? "",
         "accessoryName": c.service?.accessory?.name ?? ""]
    }

    private static func object(_ value: Any) -> [String: Any]? {
        if let c = value as? HMCharacteristic { return reference(c) }
        if let event = value as? HMEvent { return self.event(event) }
        if let range = value as? HMNumberRange {
            return ["kind": "numberRange", "min": AutomationRules.value(range.minValue), "max": AutomationRules.value(range.maxValue)]
        }
        return nil
    }

    private static func activationState(_ state: HMEventTriggerActivationState) -> String {
        switch state {
        case .disabled: "disabled"
        case .disabledNoHomeHub: "noHomeHub"
        case .disabledNoCompatibleHomeHub: "noCompatibleHomeHub"
        case .disabledNoLocationServicesAuthorization: "noLocationAuthorization"
        case .enabled: "enabled"
        @unknown default: "unknown"
        }
    }
    private static func presenceType(_ type: HMPresenceEventType) -> String {
        switch type {
        case .everyEntry: "everyEntry"
        case .everyExit: "everyExit"
        case .firstEntry: "firstEntryOrAtHome"
        case .lastExit: "lastExitOrNotAtHome"
        @unknown default: "unknown"
        }
    }
    private static func presenceUserType(_ type: HMPresenceEventUserType) -> String {
        switch type {
        case .currentUser: "currentUser"
        case .homeUsers: "homeUsers"
        case .customUsers: "customUsers"
        @unknown default: "unknown"
        }
    }
}
