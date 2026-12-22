import Foundation
import SwiftUI
import UIKit
@preconcurrency import HomeKit
// The paired-device file service is the transport. No network listener or token.
enum AgentValue: Codable, Sendable, Equatable {
    case bool(Bool), number(Double), string(String)
    init(from decoder: Decoder) throws {
        let c = try decoder.singleValueContainer()
        if let v = try? c.decode(Bool.self) { self = .bool(v) }
        else if let v = try? c.decode(Double.self), v.isFinite { self = .number(v) }
        else { self = .string(try c.decode(String.self)) }
    }
    func encode(to encoder: Encoder) throws {
        var c = encoder.singleValueContainer()
        switch self {
        case .bool(let v): try c.encode(v)
        case .number(let v): try c.encode(v)
        case .string(let v): try c.encode(v)
        }
    }
    var value: NSCopying {
        switch self {
        case .bool(let v): NSNumber(value: v)
        case .number(let v): NSNumber(value: v)
        case .string(let v): v as NSString
        }
    }
}

struct AgentActionUpdate: Codable, Sendable {
    let actionID: UUID
    let value: AgentValue
}

struct AgentReferenceMapping: Codable, Sendable {
    let sourceID: UUID
    let targetID: UUID
}

struct AgentAction: Codable, Sendable {
    let characteristicID: UUID
    let value: AgentValue
}

// Declarative rules only: never accept executable/raw predicate expressions.
struct AgentEvent: Codable, Sendable, Equatable {
    let kind: String
    let characteristicID: UUID?
    let value: AgentValue?
    let hour: Int?
    let minute: Int?
    let significantEvent: String?
    let offsetMinutes: Int?
    let presenceEvent: String?
    let presenceUser: String?
    let durationSeconds: Double?
    var sourceAutomationID: UUID? = nil
    var sourceEventID: UUID? = nil
    var nativeSourceID: UUID? = nil
    var nativeHomeID: UUID? = nil
    var selectedMemberIDs: [UUID]? = nil
    var personIDs: [UUID]? = nil
    var minValue: Double? = nil
    var maxValue: Double? = nil
}

struct AgentCondition: Codable, Sendable {
    let kind: String
    var hour: Int?
    var minute: Int?
    var significantEvent: String?
    var offsetMinutes: Int?
    let presence: String?
    var personIDs: [UUID]? = nil
    let presenceUser: String?
    let characteristicID: UUID?
    let comparison: String?
    let value: AgentValue?
    let children: [AgentCondition]?
}

struct AgentRequest: Codable, Identifiable, Sendable {
    let id: UUID
    let sessionID: UUID
    let operation: String
    let homeID: UUID
    let objectID: UUID?
    let roomID: UUID?
    let name: String?
    var associatedServiceType: String? = nil
    let value: AgentValue?
    let actions: [AgentAction]?
    let sceneIDs: [UUID]?
    let serviceIDs: [UUID]?
    let addServiceIDs: [UUID]?
    let removeServiceIDs: [UUID]?
    let roomIDs: [UUID]?
    let addRoomIDs: [UUID]?
    let removeRoomIDs: [UUID]?
    let removeActionIDs: [UUID]?
    let actionUpdates: [AgentActionUpdate]?
    var mediaActionID: UUID? = nil
    var mediaAccessoryID: UUID? = nil
    var mediaPlanToken: String? = nil
    let referenceMappings: [AgentReferenceMapping]?
    let bridgedAccessoryIDs: [UUID]?
    let auditedOpaqueSceneIDs: [UUID]?
    let fireDate: Date?
    let recurrenceMinutes: Int?
    let enabled: Bool?
    let events: [AgentEvent]?
    let endEvents: [AgentEvent]?
    let conditions: AgentCondition?
    let additionalConditions: AgentCondition?
    let clearConditions: Bool?
    let recurrenceWeekdays: [Int]?
    let executeOnce: Bool?

    func canonicalData() throws -> Data {
        let encoder = JSONEncoder(); encoder.outputFormatting = [.sortedKeys]
        return try encoder.encode(self)
    }

    var changesEventRules: Bool {
        events != nil || endEvents != nil || conditions != nil || additionalConditions != nil || clearConditions != nil || recurrenceWeekdays != nil || executeOnce != nil
    }
}

struct AgentReadRequest: Codable, Sendable {
    let id: UUID
    let sessionID: UUID
    let homeID: UUID
    let characteristicIDs: [UUID]
}

@MainActor
private final class AgentReadCompletion {
    private var continuation: CheckedContinuation<String?, Never>?
    init(_ continuation: CheckedContinuation<String?, Never>) { self.continuation = continuation }
    func finish(error: String?) {
        guard let continuation else { return }
        self.continuation = nil
        continuation.resume(returning: error)
    }
}

@MainActor
@Observable
final class AgentBridge {
    private(set) var running = false
    private(set) var status = "Disconnected"
    private(set) var pending: AgentRequest?
    private(set) var preview = ""
    private(set) var busy = false
    private(set) var writesAllowed = false
    private var sessionID = UUID()
    private var metadataReads = Set<UUID>()
    private var metadataReadStatus = [String: String]()
    private var timer: Timer?
    #if targetEnvironment(macCatalyst)
    private let orbStream = OrbStream()
    var hasActiveOperation: Bool { busy || reading || orbStream.busy }
    #else
    var hasActiveOperation: Bool { busy || reading }
    #endif
    private var reading = false
    private var store: HomeStore?
    private var backgroundTask: UIBackgroundTaskIdentifier = .invalid
    private var wantsConnection = UserDefaults.standard.bool(forKey: "agentBridge.enabled")
    private var requestedChanges = UserDefaults.standard.bool(forKey: "agentBridge.allowChanges")
    private let directory = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
        .appendingPathComponent("AgentBridge", isDirectory: true)

    func start(_ store: HomeStore, allowChanges: Bool) {
        guard !running, store.isAuthorized, store.isReady else {
            if !store.isAuthorized { status = "Home access is required." }
            return
        }
        self.store = store
        wantsConnection = true
        requestedChanges = allowChanges
        UserDefaults.standard.set(true, forKey: "agentBridge.enabled")
        UserDefaults.standard.set(allowChanges, forKey: "agentBridge.allowChanges")
        sessionID = UUID()
        metadataReads.removeAll()
        metadataReadStatus.removeAll()
        writesAllowed = allowChanges
        do {
            for name in ["incoming", "responses", "backups", "reads", "read-responses"] {
                try FileManager.default.createDirectory(at: directory.appendingPathComponent(name), withIntermediateDirectories: true)
            }
            running = true
            status = allowChanges ? "Connected — changes allowed for this session" : "Connected — read only"
            tick()
            timer = Timer.scheduledTimer(withTimeInterval: 2, repeats: true) { [weak self] _ in
                Task { @MainActor in self?.tick() }
            }
        } catch { status = error.localizedDescription }
    }

    func stop(preserveConnection: Bool = false) {
        if !preserveConnection {
            wantsConnection = false
            UserDefaults.standard.set(false, forKey: "agentBridge.enabled")
        }
        #if targetEnvironment(macCatalyst)
        orbStream.revoke()
        #endif
        timer?.invalidate(); timer = nil
        running = false
        writesAllowed = false
        if let request = pending, !busy { respond(request, state: "rejected", message: "Session closed") }
        pending = nil
        status = "Disconnected"
        try? write(["active": false, "capturedAt": isoNow(), "sessionID": sessionID.uuidString], to: "inventory.json")
        endBackgroundTask()
    }

    func resume(_ store: HomeStore) {
        endBackgroundTask()
        if wantsConnection && !running { start(store, allowChanges: requestedChanges) }
    }

    func background() {
        #if targetEnvironment(macCatalyst)
        // A desktop process can keep serving files while its window is minimized.
        return
        #else
        guard running, backgroundTask == .invalid else { return }
        backgroundTask = UIApplication.shared.beginBackgroundTask(withName: "HomeKitten Agent Connection") { [weak self] in
            Task { @MainActor in
                self?.stop(preserveConnection: true)
                self?.status = "Paused by iOS — resumes when the app opens"
            }
        }
        if backgroundTask == .invalid { stop(preserveConnection: true) }
        #endif
    }

    private func endBackgroundTask() {
        if backgroundTask != .invalid {
            UIApplication.shared.endBackgroundTask(backgroundTask)
            backgroundTask = .invalid
        }
    }

    private func tick() {
        guard running, let store, store.isAuthorized else { stop(preserveConnection: true); return }
        do {
            refreshAccessoryMetadata(store)
            try publish(store)
            processReads()
            #if targetEnvironment(macCatalyst)
            if writesAllowed && !busy { orbStream.poll(session: sessionID, homes: store.homes) }
            #endif
            guard pending == nil, !busy else { return }
            let files = try FileManager.default.contentsOfDirectory(at: directory.appendingPathComponent("incoming"), includingPropertiesForKeys: nil)
                .filter { $0.pathExtension == "json" && !FileManager.default.fileExists(atPath: directory.appendingPathComponent("responses/\($0.lastPathComponent)").path) }
                .sorted { $0.lastPathComponent < $1.lastPathComponent }
            for url in files.prefix(100) {
                guard let data = try? Data(contentsOf: url), data.count <= 65536 else { continue }
                let decoder = JSONDecoder(); decoder.dateDecodingStrategy = .iso8601
                guard let request = try? decoder.decode(AgentRequest.self, from: data),
                      url.lastPathComponent == "\(request.id.uuidString).json" else { continue }
                if FileManager.default.fileExists(atPath: responseURL(request).path) { continue }
                guard request.sessionID == sessionID else {
                    respond(request, state: "rejected", message: "Stale session; read inventory again")
                    continue
                }
                guard writesAllowed else {
                    respond(request, state: "rejected", message: "Read-only session; reconnect with changes allowed")
                    continue
                }
                do {
                    preview = try describe(request)
                    pending = request
                    Task { await self.apply(request) }
                    break
                } catch { respond(request, state: "rejected", message: error.localizedDescription) }
            }
        } catch { status = error.localizedDescription }
    }

    private func apply(_ request: AgentRequest) async {
        guard pending?.id == request.id, request.sessionID == sessionID,
              !busy, running, writesAllowed, let store, store.isAuthorized else { return }
        busy = true
        // Persist consumption before the first HomeKit write: no replay after a crash.
        do {
            guard try describe(request) == preview else { throw failure("Home configuration changed; submit a fresh request") }
            try write(["id": request.id.uuidString, "state": "executing", "message": "Authorized connection session", "updatedAt": isoNow()], to: "responses/\(request.id.uuidString).json")
            let home = try resolveHome(request)
            let encoder = JSONEncoder(); encoder.dateEncodingStrategy = .iso8601
            try encoder.encode(HomeBackupService.makeBackup(home: home))
                .write(to: directory.appendingPathComponent("backups/\(request.id.uuidString).json"), options: .atomic)
            // Preserve full public rule/action evidence for every operation, including owned action sets.
            try write(["homeID": home.uniqueIdentifier.uuidString, "scenes": allActionSets(home).map { AutomationInventory.actionSet($0) },
                       "automations": home.triggers.map { AutomationInventory.trigger($0) },
                       "groups": home.serviceGroups.map { ["id": $0.uniqueIdentifier.uuidString, "serviceIDs": $0.services.map { $0.uniqueIdentifier.uuidString }] },
                       "zones": home.zones.map { ["id": $0.uniqueIdentifier.uuidString, "roomIDs": $0.rooms.map { $0.uniqueIdentifier.uuidString }] }],
                      to: "backups/\(request.id.uuidString).configuration.json")
            let result = try await execute(request, home: home)
            respond(request, state: "completed", message: result)
            if running { try publish(store) }
        } catch {
            respond(request, state: "failed", message: "\(error.localizedDescription). A multi-step operation may have partially completed; inspect Home before retrying.")
        }
        busy = false; pending = nil
    }

    private func resolveHome(_ r: AgentRequest) throws -> HMHome {
        guard let home = store?.homes.first(where: { $0.uniqueIdentifier == r.homeID }) else { throw failure("Home UUID not found") }
        return home
    }

    // Read requests have a separate queue and never enter the write/backup path.
    private func processReads() {
        guard !reading else { return }
        do {
            let files = try FileManager.default.contentsOfDirectory(at: directory.appendingPathComponent("reads"), includingPropertiesForKeys: nil)
                .filter { $0.pathExtension == "json" && !FileManager.default.fileExists(atPath: directory.appendingPathComponent("read-responses/\($0.lastPathComponent)").path) }
                .sorted { $0.lastPathComponent < $1.lastPathComponent }
            for file in files.prefix(100) {
                guard let data = try? Data(contentsOf: file), data.count <= 65536,
                      let request = try? JSONDecoder().decode(AgentReadRequest.self, from: data),
                      file.lastPathComponent == "\(request.id.uuidString).json" else { continue }
                reading = true
                Task { await performRead(request) }
                break
            }
        } catch { status = "Could not read live-read queue: \(error.localizedDescription)" }
    }

    private func performRead(_ request: AgentReadRequest) async {
        defer { reading = false }
        let path = "read-responses/\(request.id.uuidString).json"
        do {
            guard running, request.sessionID == sessionID, let store, store.isAuthorized else { throw failure("Stale or disconnected session; read inventory again") }
            guard (1...10).contains(request.characteristicIDs.count), Set(request.characteristicIDs).count == request.characteristicIDs.count else { throw failure("Provide 1–10 unique characteristic UUIDs") }
            guard let home = store.homes.first(where: { $0.uniqueIdentifier == request.homeID }) else { throw failure("Home UUID not found") }
            try write(["id": request.id.uuidString, "state": "executing", "updatedAt": isoNow()], to: path)
            var results = [[String: Any]]()
            for id in request.characteristicIDs {
                guard running, request.sessionID == sessionID else { throw failure("Session closed during live read") }
                guard let c = home.accessories.flatMap(\.services).flatMap(\.characteristics).first(where: { $0.uniqueIdentifier == id }),
                      c.properties.contains(HMCharacteristicPropertyReadable) else {
                    results.append(["characteristicID": id.uuidString, "state": "failed", "error": "Readable characteristic UUID not found in this Home"])
                    continue
                }
                results.append(await readCurrentValue(c))
            }
            guard running, request.sessionID == sessionID else { throw failure("Session closed during live read") }
            try write(["id": request.id.uuidString, "state": "completed", "homeID": home.uniqueIdentifier.uuidString,
                       "source": "homekit_read", "results": results, "updatedAt": isoNow()], to: path)
            try publish(store)
        } catch {
            try? write(["id": request.id.uuidString, "state": "failed", "error": error.localizedDescription, "updatedAt": isoNow()], to: path)
        }
    }

    private func readCurrentValue(_ characteristic: HMCharacteristic) async -> [String: Any] {
        let error: String? = await withCheckedContinuation { continuation in
            let completion = AgentReadCompletion(continuation)
            Task { @MainActor in
                try? await Task.sleep(for: .seconds(3))
                completion.finish(error: "HomeKit read timed out after 3 seconds")
            }
            characteristic.readValue { error in
                Task { @MainActor in
                    completion.finish(error: error?.localizedDescription)
                }
            }
        }
        if let error {
            return ["characteristicID": characteristic.uniqueIdentifier.uuidString, "state": "failed", "error": error]
        }
        return ["characteristicID": characteristic.uniqueIdentifier.uuidString, "state": "read",
                "value": jsonValue(characteristic.value), "readAt": isoNow()]
    }
    private func characteristic(_ id: UUID?, in home: HMHome) throws -> HMCharacteristic {
        guard let id, let c = home.accessories.flatMap(\.services).flatMap(\.characteristics).first(where: { $0.uniqueIdentifier == id }),
              c.properties.contains(HMCharacteristicPropertyWritable) else { throw failure("Writable characteristic UUID not found") }
        return c
    }
    private func scene(_ id: UUID?, in home: HMHome) throws -> HMActionSet {
        guard let id, let scene = allActionSets(home).first(where: { $0.uniqueIdentifier == id }) else { throw failure("Scene UUID not found") }
        return scene
    }
    private func trigger(_ id: UUID?, in home: HMHome) throws -> HMTrigger {
        guard let id, let trigger = home.triggers.first(where: { $0.uniqueIdentifier == id }) else { throw failure("Automation UUID not found") }
        return trigger
    }
    private func newName(_ r: AgentRequest) throws -> String {
        guard let name = r.name?.trimmingCharacters(in: .whitespacesAndNewlines), !name.isEmpty, name.count <= 128 else { throw failure("Name must contain 1–128 characters") }
        return name
    }
    private func validate(_ value: AgentValue, for c: HMCharacteristic) throws {
        let format = c.metadata?.format
        switch AgentScalar.normalized(value, format: format) {
        case .bool: guard format == HMCharacteristicMetadataFormatBool else { throw failure("Expected numeric or string value") }
        case .string: guard format == HMCharacteristicMetadataFormatString else { throw failure("String unsupported for this characteristic") }
        case .number(let number):
            let numeric = [HMCharacteristicMetadataFormatInt, HMCharacteristicMetadataFormatFloat, HMCharacteristicMetadataFormatUInt8, HMCharacteristicMetadataFormatUInt16, HMCharacteristicMetadataFormatUInt32, HMCharacteristicMetadataFormatUInt64]
            guard let format, numeric.contains(format), number.isFinite else { throw failure("Numeric value unsupported") }
            if format != HMCharacteristicMetadataFormatFloat && number.rounded() != number { throw failure("Integer required") }
            if let min = c.metadata?.minimumValue, number < min.doubleValue { throw failure("Value below minimum") }
            if let max = c.metadata?.maximumValue, number > max.doubleValue { throw failure("Value above maximum") }
            if let step = c.metadata?.stepValue?.doubleValue, step > 0 {
                let steps = (number - (c.metadata?.minimumValue?.doubleValue ?? 0)) / step
                guard abs(steps - steps.rounded()) < 0.00001 else { throw failure("Value does not match characteristic step size") }
            }
            if let valid = c.metadata?.validValues, !valid.isEmpty, !valid.contains(where: { $0.doubleValue == number }) { throw failure("Value outside valid choices") }
        }
    }
    private func readableCharacteristic(_ id: UUID?, in home: HMHome, notifying: Bool = false, allowInputEvent: Bool = false) throws -> HMCharacteristic {
        guard let id, let c = home.accessories.flatMap(\.services).flatMap(\.characteristics).first(where: { $0.uniqueIdentifier == id }),
              c.properties.contains(HMCharacteristicPropertyReadable) || (allowInputEvent && notifying && c.characteristicType == HMCharacteristicTypeInputEvent),
              !notifying || c.properties.contains(HMCharacteristicPropertySupportsEventNotification) else {
            throw failure("Readable\(notifying ? " notifying" : "") characteristic UUID not found in this Home")
        }
        return c
    }

    private func makeEvents(_ specs: [AgentEvent], home: HMHome, end: Bool = false) throws -> [HMEvent] {
        guard specs.count <= 32, end || !specs.isEmpty else { throw failure("Provide 1–32 trigger events (0–32 end events)") }
        guard specs.enumerated().allSatisfy({ index, item in !specs.prefix(index).contains(item) }) else { throw failure("Duplicate events") }
        return try specs.map { spec in
            switch spec.kind {
            case "clone_presence", "person_presence":
                #if targetEnvironment(macCatalyst)
                guard !end, spec.presenceUser == nil,
                      let expected = ["every_exit": HMPresenceEventType.everyExit, "every_entry": .everyEntry][spec.presenceEvent ?? ""],
                      spec.selectedMemberIDs == nil || spec.personIDs == nil else {
                    throw failure("Invalid selected-person event")
                }
                let users: [UUID]
                if let ids = spec.personIDs {
                    guard spec.kind == "person_presence", let directory = PresenceDirectory(home) else {
                        throw failure("Missing Home member directory")
                    }
                    users = ids.compactMap { directory.scoped[$0] }
                    guard users.count == ids.count else { throw failure("Unknown member of this Home") }
                } else { users = spec.selectedMemberIDs ?? [] }
                guard !users.isEmpty, Set(users).count == users.count else { throw failure("Invalid member list") }
                if spec.kind == "clone_presence" {
                    guard let source = try trigger(spec.sourceAutomationID, in: home) as? HMEventTrigger,
                          let original = source.events.first(where: { $0.uniqueIdentifier == spec.sourceEventID }) as? HMPresenceEvent,
                          original.presenceUserType == .customUsers, original.presenceEventType == expected,
                          let nativeID = spec.nativeSourceID,
                          AutomationInventory.nativePresenceID(original) == nativeID.uuidString else {
                        throw failure("Custom presence source changed")
                    }
                } else {
                    guard spec.sourceAutomationID == nil, spec.sourceEventID == nil, spec.nativeSourceID == nil,
                          let native = spec.nativeHomeID,
                          AutomationInventory.nativePresenceID(home) == native.uuidString else {
                        throw failure("Invalid Home for selected people")
                    }
                }
                guard let event = HKSelectedPresence(expected, users),
                      event.presenceUserType == .customUsers, event.presenceEventType == expected else {
                    throw failure("Cannot construct selected-person event")
                }
                return event
                #else
                throw failure("Selected-person events require the Mac bridge")
                #endif
            case "threshold":
                let c = try readableCharacteristic(spec.characteristicID, in: home, notifying: true)
                guard spec.minValue != nil || spec.maxValue != nil else { throw failure("Threshold requires a lower and/or upper bound") }
                let numeric = [HMCharacteristicMetadataFormatInt, HMCharacteristicMetadataFormatFloat, HMCharacteristicMetadataFormatUInt8, HMCharacteristicMetadataFormatUInt16, HMCharacteristicMetadataFormatUInt32, HMCharacteristicMetadataFormatUInt64]
                guard let format = c.metadata?.format, numeric.contains(format) else { throw failure("Threshold requires a numeric characteristic") }
                for value in [spec.minValue, spec.maxValue].compactMap({ $0 }) { try validate(.number(value), for: c) }
                if let min = spec.minValue, let max = spec.maxValue, min > max { throw failure("Threshold minimum exceeds maximum") }
                let range: HMNumberRange
                if let min = spec.minValue, let max = spec.maxValue { range = HMNumberRange(minValue: NSNumber(value: min), maxValue: NSNumber(value: max)) }
                else if let min = spec.minValue { range = HMNumberRange(minValue: NSNumber(value: min)) }
                else { range = HMNumberRange(maxValue: NSNumber(value: spec.maxValue!)) }
                return HMCharacteristicThresholdRangeEvent(characteristic: c, thresholdRange: range)
            case "characteristic":
                // Stateless button events may notify without exposing a readable value.
                let c = try readableCharacteristic(spec.characteristicID, in: home, notifying: true, allowInputEvent: true)
                guard let value = spec.value else { throw failure("Characteristic event requires value") }
                try validate(value, for: c)
                return HMCharacteristicEvent<NSCopying>(characteristic: c, triggerValue: AgentScalar.normalized(value, format: c.metadata?.format).value)
            case "calendar":
                guard let hour = spec.hour, (0...23).contains(hour), let minute = spec.minute, (0...59).contains(minute) else { throw failure("Calendar event requires hour 0–23 and minute 0–59") }
                return HMCalendarEvent(fire: DateComponents(hour: hour, minute: minute))
            case "significant_time":
                guard let name = spec.significantEvent, ["sunrise", "sunset"].contains(name), (-720...720).contains(spec.offsetMinutes ?? 0) else { throw failure("Use sunrise/sunset and offsetMinutes -720–720") }
                return HMSignificantTimeEvent(significantEvent: name == "sunrise" ? .sunrise : .sunset, offset: DateComponents(minute: spec.offsetMinutes ?? 0))
            case "presence":
                let types: [String: HMPresenceEventType] = ["first_entry": .firstEntry, "last_exit": .lastExit, "every_entry": .everyEntry]
                guard let name = spec.presenceEvent, let type = types[name], ["home_users", "current_user"].contains(spec.presenceUser ?? "home_users") else { throw failure("Unsupported presence event/user scope") }
                return HMPresenceEvent(presenceEventType: type, presenceUserType: spec.presenceUser == "current_user" ? .currentUser : .homeUsers)
            case "duration":
                guard end, let seconds = spec.durationSeconds, seconds.isFinite, seconds > 0, seconds <= 86400 else { throw failure("Duration is an end event with 0 < durationSeconds <= 86400") }
                return HMDurationEvent(duration: seconds)
            default: throw failure("Unsupported event kind")
            }
        }
    }

    private func makeCondition(_ spec: AgentCondition, home: HMHome, depth: Int = 0) throws -> NSPredicate {
        guard depth < 8 else { throw failure("Condition tree is too deep") }
        if let ids = spec.personIDs {
            #if targetEnvironment(macCatalyst)
            guard spec.kind == "person_presence", depth == 0, ids.count == 1, let id = ids.first,
                  spec.presenceUser == nil, spec.children == nil, spec.characteristicID == nil,
                  spec.value == nil, spec.comparison == nil, spec.hour == nil, spec.minute == nil,
                  spec.significantEvent == nil, spec.offsetMinutes == nil,
                  let type = ["at_home": HMPresenceEventType.firstEntry, "not_home": .lastExit][spec.presence ?? ""],
                  let directory = PresenceDirectory(home), let user = directory.scoped[id],
                  let event = HKSelectedPresence(type, [user]), event.presenceUserType == .customUsers,
                  event.presenceEventType == type, directory.selection(event) == [id.uuidString] else {
                throw failure("Invalid selected-person presence condition")
            }
            return HMEventTrigger.predicateForEvaluatingTrigger(withPresence: event)
            #else
            throw failure("Selected-person conditions require the Mac bridge")
            #endif
        }
        if ["before_time", "after_time"].contains(spec.kind) {
            guard spec.children == nil, spec.value == nil, spec.characteristicID == nil,
                  spec.presence == nil, spec.presenceUser == nil, spec.comparison == nil else { throw failure("Invalid time condition") }
            if let name = spec.significantEvent {
                guard ["sunrise", "sunset"].contains(name), spec.hour == nil, spec.minute == nil,
                      (-720...720).contains(spec.offsetMinutes ?? 0) else { throw failure("Invalid solar condition") }
                let event = HMSignificantTimeEvent(significantEvent: name == "sunrise" ? .sunrise : .sunset,
                                                   offset: DateComponents(minute: spec.offsetMinutes ?? 0))
                return spec.kind == "before_time" ? HMEventTrigger.predicateForEvaluatingTriggerOccurring(beforeSignificantEvent: event)
                    : HMEventTrigger.predicateForEvaluatingTriggerOccurring(afterSignificantEvent: event)
            }
            guard let hour = spec.hour, let minute = spec.minute, (0...23).contains(hour), (0...59).contains(minute),
                  spec.offsetMinutes == nil else { throw failure("Invalid clock condition") }
            let clock = DateComponents(hour: hour, minute: minute)
            return spec.kind == "before_time" ? HMEventTrigger.predicateForEvaluatingTrigger(occurringBefore: clock)
                : HMEventTrigger.predicateForEvaluatingTrigger(occurringAfter: clock)
        }
        guard spec.hour == nil, spec.minute == nil, spec.significantEvent == nil, spec.offsetMinutes == nil else {
            throw failure("Clock and solar fields require before_time or after_time")
        }
        if spec.kind == "presence" {
            guard ["at_home", "not_home"].contains(spec.presence ?? ""),
                  ["home_users", "current_user"].contains(spec.presenceUser ?? "home_users"),
                  spec.children == nil, spec.characteristicID == nil, spec.value == nil, spec.comparison == nil else {
                throw failure("Presence condition requires at_home/not_home and home_users/current_user")
            }
            let event = HMPresenceEvent(presenceEventType: spec.presence == "at_home" ? .firstEntry : .lastExit,
                                        presenceUserType: spec.presenceUser == "current_user" ? .currentUser : .homeUsers)
            return HMEventTrigger.predicateForEvaluatingTrigger(withPresence: event)
        }
        guard spec.presence == nil, spec.presenceUser == nil else { throw failure("Presence fields require a presence condition") }
        if spec.kind == "characteristic" {
            guard spec.children == nil else { throw failure("Characteristic conditions cannot have children") }
            let c = try readableCharacteristic(spec.characteristicID, in: home)
            guard let value = spec.value else { throw failure("Condition requires value") }
            try validate(value, for: c)
            let operators: [String: NSComparisonPredicate.Operator] = ["equal": .equalTo, "not_equal": .notEqualTo, "less_than": .lessThan, "greater_than": .greaterThan, "at_most": .lessThanOrEqualTo, "at_least": .greaterThanOrEqualTo]
            guard let comparison = operators[spec.comparison ?? "equal"] else { throw failure("Unsupported condition comparison") }
            if case .number = AgentScalar.normalized(value, format: c.metadata?.format) {} else if !["equal", "not_equal"].contains(spec.comparison ?? "equal") { throw failure("Ordering requires a numeric characteristic") }
            return HMEventTrigger.predicateForEvaluatingTrigger(c, relatedBy: comparison, toValue: AgentScalar.normalized(value, format: c.metadata?.format).value)
        }
        guard ["all", "any", "not"].contains(spec.kind), spec.characteristicID == nil, spec.value == nil, spec.comparison == nil,
              let children = spec.children, !children.isEmpty, children.count <= 32, spec.kind != "not" || children.count == 1 else { throw failure("Use all/any with 1–32 children or not with one child") }
        let predicates = try children.map { try makeCondition($0, home: home, depth: depth + 1) }
        switch spec.kind {
        case "all": return try NativePredicateReference.flattenConjunctions(NSCompoundPredicate(andPredicateWithSubpredicates: predicates)).predicate
        case "any": return NSCompoundPredicate(orPredicateWithSubpredicates: predicates)
        default: return NSCompoundPredicate(notPredicateWithSubpredicate: predicates[0])
        }
    }

    private func validateEventRules(_ r: AgentRequest, home: HMHome) throws -> String {
        guard [r.conditions != nil, r.additionalConditions != nil, r.clearConditions == true].filter({ $0 }).count <= 1 else {
            throw failure("conditions, additionalConditions and clearConditions are mutually exclusive")
        }
        if r.additionalConditions != nil && r.operation != "update_automation" { throw failure("additionalConditions requires update_automation") }
        if r.conditions?.personIDs != nil || r.additionalConditions?.personIDs != nil {
            guard r.operation == "create_event_automation", r.enabled != true, r.additionalConditions == nil else {
                throw failure("Create a disabled automation to verify its selected-person condition first")
            }
        }
        if r.events?.contains(where: { $0.kind == "clone_presence" || $0.kind == "person_presence" }) == true {
            guard r.operation == "create_event_automation", r.events?.count == 1, r.enabled != true else {
                throw failure("Use a single selected-person event in a new disabled automation only")
            }
        }
        if let events = r.events { _ = try makeEvents(events, home: home) }
        if let events = r.endEvents { _ = try makeEvents(events, home: home, end: true) }
        if let conditions = r.conditions { _ = try makeCondition(conditions, home: home) }
        if let conditions = r.additionalConditions { _ = try makeCondition(conditions, home: home) }
        if let days = r.recurrenceWeekdays {
            guard days.count <= 7, Set(days).count == days.count, days.allSatisfy({ (1...7).contains($0) }) else { throw failure("recurrenceWeekdays must be unique weekdays 1–7; [] means every day") }
        }
        let encoder = JSONEncoder(); encoder.outputFormatting = [.sortedKeys]
        var lines: [String] = []
        if let events = r.events { lines.append("Replace trigger events: " + String(decoding: try encoder.encode(events), as: UTF8.self)) }
        if let events = r.endEvents { lines.append("Replace end events: " + String(decoding: try encoder.encode(events), as: UTF8.self)) }
        if let condition = r.conditions { lines.append("Replace conditions: " + String(decoding: try encoder.encode(condition), as: UTF8.self)) }
        if let condition = r.additionalConditions { lines.append("AND additional conditions with the existing native predicate: " + String(decoding: try encoder.encode(condition), as: UTF8.self)) }
        if r.clearConditions == true { lines.append("Remove conditions") }
        if let days = r.recurrenceWeekdays { lines.append("Weekdays: \(days)") }
        if let once = r.executeOnce { lines.append("Execute once: \(once)") }
        return lines.joined(separator: "\n")
    }

    private func describe(_ r: AgentRequest) throws -> String {
        let home = try resolveHome(r)
        #if targetEnvironment(macCatalyst)
        if r.operation == "remove_media_pause" {
            return try SceneMedia.validate(r, home: home, scene: scene(r.objectID, in: home))
        }
        #endif
        guard r.mediaActionID == nil, r.mediaAccessoryID == nil, r.mediaPlanToken == nil else {
            throw failure("Media fields require remove_media_pause")
        }
        if ["normalize_automation_conditions", "rename_service", "set_service_type", "delete_room", "delete_group", "delete_zone"].contains(r.operation) {
            return try describeStructure(r, home: home)
        }
        if r.operation == "remove_bridge" {
            guard r.objectID != nil, r.roomID == nil, r.name == nil, r.value == nil, r.actions == nil,
                  r.sceneIDs == nil, r.serviceIDs == nil, r.addServiceIDs == nil, r.removeServiceIDs == nil,
                  r.roomIDs == nil, r.addRoomIDs == nil, r.removeRoomIDs == nil, r.removeActionIDs == nil,
                  r.actionUpdates == nil, r.referenceMappings == nil, r.fireDate == nil,
                  r.recurrenceMinutes == nil, r.enabled == nil, !r.changesEventRules else {
                throw failure("Bridge removal accepts only its target and audit UUID lists")
            }
            let bridge = try HomeBridgeRemoval.validate(r, home: home)
            return "Permanently remove bridge \(bridge.name) [\(bridge.uniqueIdentifier)] and \(bridge.bridgedAccessories.count) children. Pairing has no automatic inverse; unrelated objects are retained."
        }
        guard r.associatedServiceType == nil else { throw failure("Service type requires set_service_type") }
        guard r.bridgedAccessoryIDs == nil, r.auditedOpaqueSceneIDs == nil else { throw failure("Bridge audit fields require remove_bridge") }
        let extensions = ["create_group", "update_group", "create_zone", "update_zone", "rename_room", "patch_scene", "remap_automation_references"]
        if extensions.contains(r.operation) { return try describeExtension(r, home: home) }
        guard r.serviceIDs == nil, r.addServiceIDs == nil, r.removeServiceIDs == nil, r.roomIDs == nil,
              r.addRoomIDs == nil, r.removeRoomIDs == nil, r.removeActionIDs == nil, r.actionUpdates == nil,
              r.referenceMappings == nil else { throw failure("Extension fields require the matching operation") }
        if r.operation == "delete_scene" || r.operation == "delete_automation" {
            guard r.objectID != nil, r.roomID == nil, r.name == nil, r.value == nil,
                  r.actions == nil, r.sceneIDs == nil, r.fireDate == nil, r.recurrenceMinutes == nil,
                  r.enabled == nil, !r.changesEventRules else {
                throw failure("Deletion requires objectID and no other change fields")
            }
        }
        var text = "\(r.operation) in \(home.name)\nHome: \(r.homeID)\n"
        switch r.operation {
        case "delete_scene":
            let target = try scene(r.objectID, in: home)
            if let reason = HomeDeletion.sceneBlockReason(target, in: home) { throw failure(reason) }
            text += "Permanently delete scene \(target.name) with \(target.actions.count) actions"
        case "delete_automation":
            let target = try trigger(r.objectID, in: home)
            text += "Permanently delete automation \(target.name); enabled: \(target.isEnabled); attached scenes: \(target.actionSets.map { $0.uniqueIdentifier.uuidString }.sorted().joined(separator: ", "))"
        case "create_room":
            let name = try newName(r)
            guard !home.rooms.contains(where: { $0.name.caseInsensitiveCompare(name) == .orderedSame }) else { throw failure("Room name already exists") }
            text += "Create room \(name)"
        case "assign_accessory":
            guard let accessory = home.accessories.first(where: { $0.uniqueIdentifier == r.objectID }) else { throw failure("Accessory UUID not found") }
            guard let room = home.rooms.first(where: { $0.uniqueIdentifier == r.roomID }) else { throw failure("Room UUID not found in this Home") }
            text += "Move \(accessory.name) from \(accessory.room?.name ?? "Default Room") to \(room.name) [\(room.uniqueIdentifier)]"
        case "rename_accessory":
            guard let a = home.accessories.first(where: { $0.uniqueIdentifier == r.objectID }) else { throw failure("Accessory UUID not found") }
            text += "Rename \(a.name) to \(try newName(r))"
        case "set_characteristic":
            let c = try characteristic(r.objectID, in: home)
            guard let value = r.value else { throw failure("Value required") }
            try validate(value, for: c)
            text += "\(c.service?.accessory?.name ?? "Accessory") / \(c.localizedDescription)\nCached value: \(String(describing: c.value ?? "unknown"))\nNew value: \(value.value)"
        case "create_scene", "update_scene":
            if r.operation == "update_scene" {
                let scene = try scene(r.objectID, in: home)
                #if targetEnvironment(macCatalyst)
                guard !SceneMedia.hasMedia(home, scene) else { throw failure("Native media present. Use patch_scene to preserve it") }
                #endif
                guard scene.actionSetType == HMActionSetTypeUserDefined else { throw failure("Built-in/owned action sets require incremental patch_scene") }
                text += "Replace all \(scene.actions.count) actions in \(scene.name)\n"
                text += "Current actions:\n"
                for action in scene.actions {
                    guard let write = action as? HMCharacteristicWriteAction<NSCopying> else { throw failure("Scene contains unsupported actions; use the app UI") }
                    text += "\(write.characteristic.uniqueIdentifier) → \(write.targetValue)\n"
                }
            } else {
                let name = try newName(r)
                guard !home.actionSets.contains(where: { $0.name == name }) else { throw failure("Scene name already exists") }
                text += "Create scene \(name)\n"
            }
            guard let actions = r.actions, !actions.isEmpty, actions.count <= 100 else { throw failure("Provide 1–100 actions") }
            guard Set(actions.map(\.characteristicID)).count == actions.count else { throw failure("Duplicate characteristics") }
            for action in actions {
                let c = try characteristic(action.characteristicID, in: home)
                try validate(action.value, for: c)
                text += "\(c.service?.accessory?.name ?? "Accessory") / \(c.localizedDescription) [\(c.uniqueIdentifier)] → \(action.value.value)\n"
            }
            if r.name != nil { _ = try newName(r) }
        case "rename_scene", "run_scene":
            let target = try scene(r.objectID, in: home)
            guard target.actionSetType != HMActionSetTypeTriggerOwned else { throw failure("Owned action sets cannot be renamed or executed") }
            text += "Scene: \(target.name)"
            if r.operation == "rename_scene" { text += " → \(try newName(r))" }
        case "create_timer":
            let name = try newName(r)
            guard !home.triggers.contains(where: { $0.name == name }) else { throw failure("Automation name already exists") }
            text += "Create timer \(name)\n"
            guard let date = r.fireDate, date > Date() else { throw failure("Future ISO 8601 fireDate required") }
            if let minutes = r.recurrenceMinutes, !(1...525600).contains(minutes) { throw failure("Invalid recurrenceMinutes") }
            guard let ids = r.sceneIDs, !ids.isEmpty, Set(ids).count == ids.count else { throw failure("Unique sceneIDs required") }
            for id in ids { text += "Scene: \(try scene(id, in: home).name) [\(id)]\n" }
            text += "Fire: \(ISO8601DateFormatter().string(from: date)); repeat minutes: \(r.recurrenceMinutes ?? 0); enabled: \(r.enabled ?? false)"
        case "create_event_automation":
            let name = try newName(r)
            guard !home.triggers.contains(where: { $0.name.caseInsensitiveCompare(name) == .orderedSame }) else { throw failure("Automation name already exists") }
            guard r.events != nil else { throw failure("Trigger events required") }
            guard let ids = r.sceneIDs, !ids.isEmpty, Set(ids).count == ids.count else { throw failure("Unique nonempty sceneIDs required") }
            for id in ids { _ = try scene(id, in: home) }
            text += "Create event automation \(name); enabled: \(r.enabled ?? false)\n"
            text += try validateEventRules(r, home: home)
        case "update_automation":
            let trigger = try trigger(r.objectID, in: home)
            text += "Automation: \(trigger.name)\n"
            text += "Currently enabled: \(trigger.isEnabled); current scenes: \(trigger.actionSets.map { $0.uniqueIdentifier.uuidString }.sorted().joined(separator: ", "))\n"
            guard r.name != nil || r.enabled != nil || r.sceneIDs != nil || r.changesEventRules else { throw failure("Provide name, enabled, sceneIDs, or event rules") }
            if r.changesEventRules {
                guard let event = trigger as? HMEventTrigger else { throw failure("Event rules require an event automation") }
                text += "Current event rules: " + String(decoding: try JSONSerialization.data(withJSONObject: AutomationInventory.trigger(event), options: [.sortedKeys]), as: UTF8.self) + "\n"
                text += try validateEventRules(r, home: home)
            }
            if r.name != nil { text += "Name → \(try newName(r))\n" }
            if let enabled = r.enabled { text += "Enabled → \(enabled)\n" }
            if let ids = r.sceneIDs {
                guard !ids.isEmpty, Set(ids).count == ids.count else { throw failure("Unique nonempty sceneIDs required") }
                text += "Replace attached scenes:\n"
                for id in ids { text += "\(try scene(id, in: home).name) [\(id)]\n" }
            }
        default: throw failure("Unsupported operation")
        }
        if let id = r.objectID { text += "\nTarget UUID: \(id)" }
        return text
    }

    private func execute(_ r: AgentRequest, home: HMHome) async throws -> String {
        if ["normalize_automation_conditions", "rename_service", "set_service_type", "delete_room", "delete_group", "delete_zone"].contains(r.operation) {
            return try await executeStructure(r, home: home)
        }
        if ["create_group", "update_group", "create_zone", "update_zone", "rename_room", "patch_scene", "remap_automation_references"].contains(r.operation) {
            return try await executeExtension(r, home: home)
        }
        switch r.operation {
        #if targetEnvironment(macCatalyst)
        case "remove_media_pause":
            let target = try scene(r.objectID, in: home)
            let original = try SceneMedia.publicState(target)
            let before = try SceneMedia.validate(r, home: home, scene: target)
            guard let token = r.mediaPlanToken, before == preview else { throw failure("Changed scene before media edit") }
            try Data(before.utf8).write(to: directory.appendingPathComponent("backups/\(r.id.uuidString).media.json"), options: .atomic)
            // The Mac client edits the Home sheet while this transaction owns the write queue.
            try write(["id": r.id.uuidString, "state": "executing", "mediaReady": true,
                       "sessionID": sessionID.uuidString, "mediaPlanToken": token, "updatedAt": isoNow()],
                      to: "responses/\(r.id.uuidString).json")
            let outcome = directory.appendingPathComponent("incoming/\(r.id.uuidString).media")
            for _ in 0..<180 {
                try await Task.sleep(for: .milliseconds(250))
                guard running, writesAllowed, r.sessionID == sessionID, store?.isAuthorized == true else {
                    throw failure("Media edit session closed")
                }
                guard let data = try? Data(contentsOf: outcome), data.count < 4096,
                      let receipt = try? JSONDecoder().decode(SceneMedia.Receipt.self, from: data),
                      receipt.id == r.id, receipt.sessionID == r.sessionID, receipt.token == r.mediaPlanToken else { continue }
                guard receipt.verified, try SceneMedia.publicState(scene(r.objectID, in: resolveHome(r))) == original
                    else { throw failure("Media removal unverified. Inspect Apple Home and the transaction before retrying") }
                return "Apple TV Pause removed. Mac client verified the native action and retained scene actions."
            }
            throw failure("Media edit outcome unknown. Inspect Apple Home and the transaction before retrying")
        #endif
        case "remove_bridge":
            return try await HomeBridgeRemoval.remove(r, home: home, currentHome: { [weak self] in
                self?.store?.homes.first { $0.uniqueIdentifier == r.homeID }
            })
        case "delete_scene":
            let target = try scene(r.objectID, in: home)
            try await HomeDeletion.deleteScene(target, in: home)
            return "Scene deleted: \(target.uniqueIdentifier)"
        case "delete_automation":
            let target = try trigger(r.objectID, in: home)
            try await HomeDeletion.deleteAutomation(target, in: home)
            return "Automation deleted: \(target.uniqueIdentifier); shared scenes retained"
        case "create_room":
            let name = try newName(r)
            let room: HMRoom = try await withCheckedThrowingContinuation { continuation in
                home.addRoom(withName: name) { room, error in
                    if let error { continuation.resume(throwing: error) }
                    else if let room { continuation.resume(returning: room) }
                    else { continuation.resume(throwing: self.failure("Room creation returned no room")) }
                }
            }
            return "Room saved: \(room.uniqueIdentifier)"
        case "assign_accessory":
            guard let accessory = home.accessories.first(where: { $0.uniqueIdentifier == r.objectID }),
                  let room = home.rooms.first(where: { $0.uniqueIdentifier == r.roomID }) else { throw failure("Accessory or room UUID not found in this Home") }
            if accessory.room?.uniqueIdentifier != room.uniqueIdentifier { try await home.assignAccessory(accessory, to: room) }
            guard accessory.room?.uniqueIdentifier == room.uniqueIdentifier else { throw failure("Room assignment read-back did not confirm the target") }
            return "Accessory assigned to room: \(room.uniqueIdentifier)"
        case "rename_accessory":
            let a = home.accessories.first { $0.uniqueIdentifier == r.objectID }!
            try await a.updateName(newName(r))
        case "set_characteristic":
            let c = try characteristic(r.objectID, in: home)
            try await c.writeValue(AgentScalar.normalized(r.value!, format: c.metadata?.format).value)
            if c.properties.contains(HMCharacteristicPropertyReadable) {
                try await c.readValue()
                return "Write completed; read-back: \(String(describing: c.value ?? "unknown"))"
            }
            return "Write completed; characteristic does not support read-back"
        case "create_scene", "update_scene":
            let target: HMActionSet
            if r.operation == "create_scene" { target = try await home.addActionSet(named: newName(r)) }
            else { target = try scene(r.objectID, in: home) }
            if r.operation == "update_scene" {
                for action in target.actions { try await target.removeAction(action) }
                if r.name != nil { try await target.updateName(newName(r)) }
            }
            for action in r.actions! {
                let c = try characteristic(action.characteristicID, in: home)
                try await target.addAction(HMCharacteristicWriteAction<NSCopying>(characteristic: c, targetValue: AgentScalar.normalized(action.value, format: c.metadata?.format).value))
            }
            return "Scene saved: \(target.uniqueIdentifier)"
        case "rename_scene": try await scene(r.objectID, in: home).updateName(newName(r))
        case "run_scene": try await home.executeActionSet(scene(r.objectID, in: home))
        case "create_timer":
            let timer = HMTimerTrigger(name: try newName(r), fireDate: r.fireDate!, recurrence: r.recurrenceMinutes.map { DateComponents(minute: $0) })
            try await home.addTrigger(timer)
            for id in r.sceneIDs! { try await timer.addActionSet(scene(id, in: home)) }
            if r.enabled == true { try await timer.enable(true) }
            return "Timer saved: \(timer.uniqueIdentifier)"
        case "create_event_automation":
            let target = HMEventTrigger(name: try newName(r), events: try makeEvents(r.events!, home: home), predicate: try r.conditions.map { try makeCondition($0, home: home) })
            try await home.addTrigger(target)
            if let events = r.endEvents { try await target.updateEndEvents(makeEvents(events, home: home, end: true)) }
            if let days = r.recurrenceWeekdays { try await target.updateRecurrences(days.isEmpty ? nil : days.map { DateComponents(weekday: $0) }) }
            if let once = r.executeOnce { try await target.updateExecuteOnce(once) }
            for id in r.sceneIDs! { try await target.addActionSet(scene(id, in: home)) }
            if r.enabled == true { try await target.enable(true) }
            return "Event automation saved: \(target.uniqueIdentifier)"
        case "update_automation":
            let target = try trigger(r.objectID, in: home)
            let wasEnabled = target.isEnabled
            if (r.sceneIDs != nil || r.changesEventRules) && wasEnabled { try await target.enable(false) }
            if r.changesEventRules, let event = target as? HMEventTrigger {
                if let events = r.events { try await event.updateEvents(makeEvents(events, home: home)) }
                if let events = r.endEvents { try await event.updateEndEvents(makeEvents(events, home: home, end: true)) }
                if let condition = r.conditions { try await event.updatePredicate(makeCondition(condition, home: home)) }
                else if let condition = r.additionalConditions {
                    let added = try makeCondition(condition, home: home)
                    let combined = event.predicate.map { NSCompoundPredicate(andPredicateWithSubpredicates: [$0, added]) } ?? added
                    let predicate = try NativePredicateReference.flattenConjunctions(combined).predicate
                    try await event.updatePredicate(predicate)
                }
                else if r.clearConditions == true { try await event.updatePredicate(nil) }
                if let days = r.recurrenceWeekdays { try await event.updateRecurrences(days.isEmpty ? nil : days.map { DateComponents(weekday: $0) }) }
                if let once = r.executeOnce { try await event.updateExecuteOnce(once) }
            }
            if r.name != nil { try await target.updateName(newName(r)) }
            if let ids = r.sceneIDs {
                for current in target.actionSets where !ids.contains(current.uniqueIdentifier) { try await target.removeActionSet(current) }
                for id in ids where !target.actionSets.contains(where: { $0.uniqueIdentifier == id }) { try await target.addActionSet(scene(id, in: home)) }
            }
            if r.enabled != nil || r.sceneIDs != nil || r.changesEventRules { try await target.enable(r.enabled ?? wasEnabled) }
        default: throw failure("Unsupported operation")
        }
        return "HomeKit operation completed"
    }

    // Read only identifying metadata once per connection; leave sensor values cached.
    private func refreshAccessoryMetadata(_ store: HomeStore) {
        let types = Set([HMCharacteristicTypeManufacturer, HMCharacteristicTypeModel,
                         HMCharacteristicTypeSerialNumber, HMCharacteristicTypeFirmwareVersion,
                         HMCharacteristicTypeHardwareVersion])
        for home in store.homes {
            for accessory in home.accessories {
                for c in accessory.services.flatMap(\.characteristics)
                    where types.contains(c.characteristicType) && c.properties.contains(HMCharacteristicPropertyReadable) {
                    guard metadataReads.insert(c.uniqueIdentifier).inserted else { continue }
                    let key = c.uniqueIdentifier.uuidString
                    metadataReadStatus[key] = "pending"
                    c.readValue { [weak self] error in
                        Task { @MainActor in
                            self?.metadataReadStatus[key] = error == nil ? "read" : "failed"
                        }
                    }
                }
            }
        }
    }

    private func allActionSets(_ home: HMHome) -> [HMActionSet] {
        Array(Dictionary(grouping: home.actionSets + home.triggers.flatMap(\.actionSets), by: \.uniqueIdentifier).values.compactMap(\.first))
    }
    private func service(_ id: UUID, home: HMHome) throws -> HMService {
        guard let value = home.accessories.flatMap(\.services).first(where: { $0.uniqueIdentifier == id }) else { throw failure("Service UUID not found in this Home") }
        return value
    }
    private func membership(_ existing: [UUID], replacement: [UUID]?, additions: [UUID]?, removals: [UUID]?) throws -> Set<UUID> {
        try AgentMembership.desired(existing, replacement: replacement, additions: additions, removals: removals)
    }

    private func scalarAction(_ id: UUID, scene: HMActionSet) throws -> HMCharacteristicWriteAction<NSCopying> {
        guard let action = scene.actions.first(where: { $0.uniqueIdentifier == id }) as? HMCharacteristicWriteAction<NSCopying> else { throw failure("Scalar action UUID not found; hidden actions cannot be edited") }
        return action
    }
    private func extensionFields(_ r: AgentRequest) throws {
        guard r.value == nil, r.sceneIDs == nil, r.fireDate == nil, r.recurrenceMinutes == nil,
              r.enabled == nil, !r.changesEventRules, r.roomID == nil else { throw failure("Unrelated fields are not accepted") }
        let group = r.operation.contains("group"), zone = r.operation.contains("zone"), patch = r.operation == "patch_scene", remap = r.operation == "remap_automation_references"
        guard group || (r.serviceIDs == nil && r.addServiceIDs == nil && r.removeServiceIDs == nil),
              zone || (r.roomIDs == nil && r.addRoomIDs == nil && r.removeRoomIDs == nil),
              patch || (r.actions == nil && r.actionUpdates == nil && r.removeActionIDs == nil),
              remap || r.referenceMappings == nil else { throw failure("Fields require their matching operation") }
        if patch || remap { guard r.name == nil else { throw failure("Incremental operations do not rename objects") } }
    }
    private func nativeMap(_ r: AgentRequest, home: HMHome) throws -> [UUID: HMCharacteristic] {
        guard let pairs = r.referenceMappings, !pairs.isEmpty, pairs.count <= 64,
              Set(pairs.map(\.sourceID)).count == pairs.count, Set(pairs.map(\.targetID)).count == pairs.count else { throw failure("Provide 1–64 unique source/target characteristic pairs") }
        let all = home.accessories.flatMap(\.services).flatMap(\.characteristics)
        var result: [UUID: HMCharacteristic] = [:]
        for pair in pairs {
            guard pair.sourceID != pair.targetID, !pairs.contains(where: { $0.sourceID == pair.targetID }),
                  let old = all.first(where: { $0.uniqueIdentifier == pair.sourceID }),
                  let new = all.first(where: { $0.uniqueIdentifier == pair.targetID }), old.characteristicType == new.characteristicType,
                  old.metadata?.format == new.metadata?.format,
                  new.properties.contains(HMCharacteristicPropertyReadable), new.properties.contains(HMCharacteristicPropertySupportsEventNotification) else { throw failure("Reference mapping requires same-type, same-format readable notifying characteristics; chains are rejected") }
            if let min = old.metadata?.minimumValue { guard let next = new.metadata?.minimumValue, next.doubleValue <= min.doubleValue else { throw failure("Target reference range does not cover source minimum") } }
            if let max = old.metadata?.maximumValue { guard let next = new.metadata?.maximumValue, next.doubleValue >= max.doubleValue else { throw failure("Target reference range does not cover source maximum") } }
            guard old.metadata?.units == new.metadata?.units, old.metadata?.stepValue == new.metadata?.stepValue else { throw failure("Reference units/step mismatch") }
            if let choices = old.metadata?.validValues, !choices.isEmpty {
                guard let targetChoices = new.metadata?.validValues, Set(choices).isSubset(of: Set(targetChoices)) else { throw failure("Target choices do not cover source choices") }
            }
            result[pair.sourceID] = new
        }
        return result
    }
    private func describeExtension(_ r: AgentRequest, home: HMHome) throws -> String {
        try extensionFields(r)
        var evidence: [String: Any] = ["operation": r.operation, "homeID": home.uniqueIdentifier.uuidString]
        switch r.operation {
        case "create_group", "create_zone":
            let name = try newName(r)
            guard r.objectID == nil, r.addServiceIDs == nil, r.removeServiceIDs == nil, r.addRoomIDs == nil, r.removeRoomIDs == nil else { throw failure("Creation accepts a name and optional complete membership only") }
            if r.operation == "create_group" {
                guard !home.serviceGroups.contains(where: { $0.name.caseInsensitiveCompare(name) == .orderedSame }) else { throw failure("Group name exists") }
                _ = try membership([], replacement: r.serviceIDs, additions: nil, removals: nil)
                for id in r.serviceIDs ?? [] { _ = try service(id, home: home) }
            } else {
                guard !home.zones.contains(where: { $0.name.caseInsensitiveCompare(name) == .orderedSame }) else { throw failure("Zone name exists") }
                _ = try membership([], replacement: r.roomIDs, additions: nil, removals: nil)
                for id in r.roomIDs ?? [] { guard home.rooms.contains(where: { $0.uniqueIdentifier == id }) else { throw failure("Room UUID not found") } }
            }
            evidence["name"] = name
        case "update_group":
            guard let group = home.serviceGroups.first(where: { $0.uniqueIdentifier == r.objectID }), r.name != nil || r.serviceIDs != nil || r.addServiceIDs != nil || r.removeServiceIDs != nil else { throw failure("Group UUID and change required") }
            let desired = try membership(group.services.map(\.uniqueIdentifier), replacement: r.serviceIDs, additions: r.addServiceIDs, removals: r.removeServiceIDs)
            for id in desired { _ = try service(id, home: home) }
            if r.name != nil { _ = try newName(r) }
            evidence["current"] = group.services.map { $0.uniqueIdentifier.uuidString }.sorted()
            evidence["desired"] = desired.map(\.uuidString).sorted(); evidence["name"] = group.name
        case "update_zone":
            guard let zone = home.zones.first(where: { $0.uniqueIdentifier == r.objectID }), r.name != nil || r.roomIDs != nil || r.addRoomIDs != nil || r.removeRoomIDs != nil else { throw failure("Zone UUID and change required") }
            let desired = try membership(zone.rooms.map(\.uniqueIdentifier), replacement: r.roomIDs, additions: r.addRoomIDs, removals: r.removeRoomIDs)
            for id in desired { guard home.rooms.contains(where: { $0.uniqueIdentifier == id }) else { throw failure("Room UUID not found") } }
            if r.name != nil { _ = try newName(r) }
            evidence["current"] = zone.rooms.map { $0.uniqueIdentifier.uuidString }.sorted()
            evidence["desired"] = desired.map(\.uuidString).sorted(); evidence["name"] = zone.name
        case "rename_room":
            guard let room = home.rooms.first(where: { $0.uniqueIdentifier == r.objectID }) else { throw failure("Room UUID not found") }
            evidence["currentName"] = room.name; evidence["name"] = try newName(r)
        case "patch_scene":
            let target = try scene(r.objectID, in: home)
            guard !(r.actions ?? []).isEmpty || !(r.removeActionIDs ?? []).isEmpty || !(r.actionUpdates ?? []).isEmpty else { throw failure("Patch requires additions, scalar updates or scalar removals") }
            let removed = Set(r.removeActionIDs ?? []), updated = Set((r.actionUpdates ?? []).map(\.actionID))
            guard removed.count == (r.removeActionIDs ?? []).count, updated.count == (r.actionUpdates ?? []).count, removed.isDisjoint(with: updated),
                  Set((r.actions ?? []).map(\.characteristicID)).count == (r.actions ?? []).count,
                  (r.actions ?? []).count + removed.count + updated.count <= 512 else { throw failure("Duplicate/overlapping action targets or patch too large") }
            for id in removed { _ = try scalarAction(id, scene: target) }
            for update in r.actionUpdates ?? [] { let action = try scalarAction(update.actionID, scene: target); try validate(update.value, for: characteristic(action.characteristic.uniqueIdentifier, in: home)) }
            for spec in r.actions ?? [] {
                let c = try characteristic(spec.characteristicID, in: home); try validate(spec.value, for: c)
                let existing = target.actions.compactMap { $0 as? HMCharacteristicWriteAction<NSCopying> }.filter { $0.characteristic.uniqueIdentifier == c.uniqueIdentifier }
                guard existing.isEmpty || (existing.count == 1 && !removed.contains(existing[0].uniqueIdentifier) && !updated.contains(existing[0].uniqueIdentifier) && scalarEqual(existing[0].targetValue, AgentScalar.normalized(spec.value, format: c.metadata?.format).value)) else { throw failure("Characteristic already has a different/overlapping action; use its exact actionID for update") }
            }
            evidence["current"] = AutomationInventory.actionSet(target)
        case "remap_automation_references":
            guard let target = try trigger(r.objectID, in: home) as? HMEventTrigger else { throw failure("Reference remapping requires an event automation") }
            let map = try nativeMap(r, home: home)
            _ = try NativeReferenceRemap.events(target.events, mapping: map)
            _ = try NativeReferenceRemap.events(target.endEvents, mapping: map)
            _ = try target.predicate.map { try NativeReferenceRemap.predicate($0, mapping: map) }
            evidence["current"] = AutomationInventory.trigger(target)
        default: throw failure("Unsupported operation")
        }
        evidence["request"] = String(decoding: try r.canonicalData(), as: UTF8.self)
        return String(decoding: try JSONSerialization.data(withJSONObject: evidence, options: [.sortedKeys]), as: UTF8.self)
    }
    private func scalarEqual(_ left: NSCopying, _ right: NSCopying) -> Bool {
        (left as? NSObject)?.isEqual(right) == true
    }
    private func executeExtension(_ r: AgentRequest, home: HMHome) async throws -> String {
        // describeExtension validated the entire patch before this first mutation.
        switch r.operation {
        case "rename_room":
            let room = home.rooms.first { $0.uniqueIdentifier == r.objectID }!
            let name = try newName(r); if room.name != name { try await room.updateName(name) }
            guard room.name == name else { throw failure("Room rename read-back failed") }
        case "create_group", "update_group":
            let group: HMServiceGroup
            if r.operation == "create_group" { let name = try newName(r)
                group = try await withCheckedThrowingContinuation { continuation in
                    home.addServiceGroup(withName: name) { value, error in
                        if let error { continuation.resume(throwing: error) }
                        else if let value { continuation.resume(returning: value) }
                        else { continuation.resume(throwing: self.failure("Group creation returned no object")) }
                    }
                } }
            else { group = home.serviceGroups.first { $0.uniqueIdentifier == r.objectID }! }
            let desired = try membership(group.services.map(\.uniqueIdentifier), replacement: r.serviceIDs, additions: r.addServiceIDs, removals: r.removeServiceIDs)
            for id in desired where !group.services.contains(where: { $0.uniqueIdentifier == id }) { try await group.addService(service(id, home: home)) }
            for member in group.services where !desired.contains(member.uniqueIdentifier) { try await group.removeService(member) }
            let requestedName = try r.name.map { _ in try newName(r) }
            if let requestedName, group.name != requestedName { try await group.updateName(requestedName) }
            guard Set(group.services.map(\.uniqueIdentifier)) == desired, requestedName == nil || group.name == requestedName else { throw failure("Group membership/name read-back failed") }
            return "Group verified: \(group.uniqueIdentifier)"
        case "create_zone", "update_zone":
            let zone: HMZone
            if r.operation == "create_zone" { let name = try newName(r)
                zone = try await withCheckedThrowingContinuation { continuation in
                    home.addZone(withName: name) { value, error in
                        if let error { continuation.resume(throwing: error) }
                        else if let value { continuation.resume(returning: value) }
                        else { continuation.resume(throwing: self.failure("Zone creation returned no object")) }
                    }
                } }
            else { zone = home.zones.first { $0.uniqueIdentifier == r.objectID }! }
            let desired = try membership(zone.rooms.map(\.uniqueIdentifier), replacement: r.roomIDs, additions: r.addRoomIDs, removals: r.removeRoomIDs)
            for id in desired where !zone.rooms.contains(where: { $0.uniqueIdentifier == id }) { try await zone.addRoom(home.rooms.first { $0.uniqueIdentifier == id }!) }
            for member in zone.rooms where !desired.contains(member.uniqueIdentifier) { try await zone.removeRoom(member) }
            let requestedName = try r.name.map { _ in try newName(r) }
            if let requestedName, zone.name != requestedName { try await zone.updateName(requestedName) }
            guard Set(zone.rooms.map(\.uniqueIdentifier)) == desired, requestedName == nil || zone.name == requestedName else { throw failure("Zone membership/name read-back failed") }
            return "Zone verified: \(zone.uniqueIdentifier)"
        case "patch_scene":
            let target = try scene(r.objectID, in: home)
            let original = target.actions
            let removed = Set(r.removeActionIDs ?? [])
            // Add counterparts first; never remove an unsupported action.
            for spec in r.actions ?? [] {
                let c = try characteristic(spec.characteristicID, in: home)
                if !target.actions.contains(where: { ($0 as? HMCharacteristicWriteAction<NSCopying>)?.characteristic.uniqueIdentifier == c.uniqueIdentifier }) {
                    try await target.addAction(HMCharacteristicWriteAction<NSCopying>(characteristic: c, targetValue: AgentScalar.normalized(spec.value, format: c.metadata?.format).value))
                }
            }
            for update in r.actionUpdates ?? [] {
                let action = try scalarAction(update.actionID, scene: target)
                try await action.updateTargetValue(AgentScalar.normalized(update.value, format: action.characteristic.metadata?.format).value)
            }
            for id in removed { try await target.removeAction(scalarAction(id, scene: target)) }
            for action in original where !removed.contains(action.uniqueIdentifier) {
                guard target.actions.contains(where: { $0.uniqueIdentifier == action.uniqueIdentifier }) else { throw failure("Untouched action disappeared") }
            }
            for id in removed { guard !target.actions.contains(where: { $0.uniqueIdentifier == id }) else { throw failure("Action removal read-back failed") } }
            for update in r.actionUpdates ?? [] {
                let action = try scalarAction(update.actionID, scene: target)
                guard scalarEqual(action.targetValue, AgentScalar.normalized(update.value, format: action.characteristic.metadata?.format).value) else { throw failure("Action update read-back failed") }
            }
            for spec in r.actions ?? [] {
                let matches = target.actions.compactMap { $0 as? HMCharacteristicWriteAction<NSCopying> }.filter { $0.characteristic.uniqueIdentifier == spec.characteristicID }
                guard matches.count == 1, scalarEqual(matches[0].targetValue, AgentScalar.normalized(spec.value, format: matches[0].characteristic.metadata?.format).value) else { throw failure("Action addition read-back failed") }
            }
            return "Scene patch verified: \(target.uniqueIdentifier); untouched actions preserved"
        case "remap_automation_references":
            let target = try trigger(r.objectID, in: home) as! HMEventTrigger
            let map = try nativeMap(r, home: home)
            let start = try NativeReferenceRemap.events(target.events, mapping: map)
            let end = try NativeReferenceRemap.events(target.endEvents, mapping: map)
            let condition = try target.predicate.map { try NativeReferenceRemap.predicate($0, mapping: map) }
            let before = target.isEnabled
            guard start.changed || end.changed || condition?.changed == true else { return "No mapped native references; configuration unchanged" }
            if before { try await target.enable(false) }
            if start.changed { try await target.updateEvents(start.events) }
            if end.changed { try await target.updateEndEvents(end.events) }
            if let condition, condition.changed { try await target.updatePredicate(condition.predicate) }
            guard !(try NativeReferenceRemap.events(target.events, mapping: map)).changed,
                  !(try NativeReferenceRemap.events(target.endEvents, mapping: map)).changed,
                  !(try target.predicate.map { try NativeReferenceRemap.predicate($0, mapping: map).changed } ?? false) else { throw failure("Reference remap read-back failed; automation remains disabled") }
            if before { try await target.enable(true) }
            guard target.isEnabled == before else { throw failure("Enabled state read-back failed") }
            return "Native automation references verified; unrelated clauses retained"
        default: throw failure("Unsupported operation")
        }
        return "Placement verified"
    }

    private func describeStructure(_ r: AgentRequest, home: HMHome) throws -> String {
        guard let id = r.objectID else { throw failure("Exact objectID required") }
        let fields = try JSONSerialization.jsonObject(with: r.canonicalData()) as! [String: Any]
        let allowed: Set<String> = r.operation == "rename_service" ? ["id", "sessionID", "operation", "homeID", "objectID", "name"] : ["id", "sessionID", "operation", "homeID", "objectID"]
        let permitted = r.operation == "set_service_type" ? Set(["id", "sessionID", "operation", "homeID", "objectID", "associatedServiceType"]) : allowed
        guard Set(fields.keys).isSubset(of: permitted) else { throw failure("Unrelated structural change fields") }
        switch r.operation {
        case "normalize_automation_conditions":
            guard let target = try trigger(id, in: home) as? HMEventTrigger, let predicate = target.predicate else { throw failure("An event automation with conditions is required") }
            _ = try NativePredicateReference.flattenConjunctions(predicate)
            return String(decoding: try JSONSerialization.data(withJSONObject: AutomationInventory.trigger(target), options: [.sortedKeys]), as: UTF8.self)
        case "rename_service":
            let target = try service(id, home: home)
            _ = try newName(r)
            return "Rename service \(target.name) [\(id)]"
        case "set_service_type":
            let target = try service(id, home: home)
            guard target.serviceType == HMServiceTypeOutlet || target.serviceType == HMServiceTypeSwitch,
                  let type = r.associatedServiceType,
                  ["", HMServiceTypeFan, HMServiceTypeLightbulb, HMServiceTypeOutlet].contains(type) else { throw failure("Associated type requires a switch/outlet and fan, lightbulb, outlet or empty string") }
            return "Change associated service type [\(id)]"
        case "delete_room":
            guard let room = home.rooms.first(where: { $0.uniqueIdentifier == id }), id != home.roomForEntireHome().uniqueIdentifier,
                  !home.accessories.contains(where: { $0.room?.uniqueIdentifier == id }), room.accessories.isEmpty,
                  !home.zones.contains(where: { $0.rooms.contains(where: { $0.uniqueIdentifier == id }) }) else { throw failure("Delete room requires an empty ordinary room with no zone membership; move accessories/remove memberships first") }
        case "delete_group":
            guard let group = home.serviceGroups.first(where: { $0.uniqueIdentifier == id }), group.services.isEmpty else { throw failure("Delete group requires an existing empty group; remove memberships explicitly first") }
        case "delete_zone":
            guard let zone = home.zones.first(where: { $0.uniqueIdentifier == id }), zone.rooms.isEmpty else { throw failure("Delete zone requires an existing empty zone; remove memberships explicitly first") }
        default: throw failure("Unsupported structural operation")
        }
        // Retain native references; no cascade or automatic membership removal.
        for trigger in home.triggers {
            let data = try JSONSerialization.data(withJSONObject: AutomationInventory.trigger(trigger), options: [.sortedKeys])
            guard !String(decoding: data, as: UTF8.self).localizedCaseInsensitiveContains(id.uuidString) else { throw failure("Automation references this object; remove the reference explicitly first") }
        }
        return "Permanently delete empty object [\(id)]; no automatic recreation"
    }

    private func executeStructure(_ r: AgentRequest, home: HMHome) async throws -> String {
        _ = try describeStructure(r, home: home)
        let id = r.objectID!
        switch r.operation {
        case "normalize_automation_conditions":
            guard let target = try trigger(id, in: home) as? HMEventTrigger, let predicate = target.predicate else { throw failure("Event automation conditions unavailable") }
            let normalized = try NativePredicateReference.flattenConjunctions(predicate)
            guard normalized.changed else { return "Condition grouping already canonical; unchanged" }
            let expected = try JSONSerialization.data(withJSONObject: AutomationInventory.predicateSnapshot(normalized.predicate), options: [.sortedKeys])
            let enabled = target.isEnabled
            if enabled { try await target.enable(false) }
            try await target.updatePredicate(normalized.predicate)
            guard let read = target.predicate,
                  try JSONSerialization.data(withJSONObject: AutomationInventory.predicateSnapshot(read), options: [.sortedKeys]) == expected,
                  !(try NativePredicateReference.flattenConjunctions(read)).changed else { throw failure("Canonical native predicate read-back failed; automation remains disabled") }
            if enabled { try await target.enable(true) }
            guard target.isEnabled == enabled else { throw failure("Enabled state read-back failed") }
            return "Redundant AND groups flattened; every native clause retained and read back"
        case "rename_service":
            let target = try service(id, home: home), name = try newName(r)
            if target.name != name { try await target.updateName(name) }
            guard target.name == name else { throw failure("Service rename read-back failed") }
            return "Service name verified"
        case "set_service_type":
            let target = try service(id, home: home), type = r.associatedServiceType!
            try await target.updateAssociatedServiceType(type.isEmpty ? nil : type)
            guard (target.associatedServiceType ?? "") == type else { throw failure("Associated service type read-back failed") }
            return "Associated service type verified"
        case "delete_room": try await home.removeRoom(home.rooms.first { $0.uniqueIdentifier == id }!)
        case "delete_group": try await home.removeServiceGroup(home.serviceGroups.first { $0.uniqueIdentifier == id }!)
        case "delete_zone": try await home.removeZone(home.zones.first { $0.uniqueIdentifier == id }!)
        default: throw failure("Unsupported structural operation")
        }
        guard !home.rooms.contains(where: { $0.uniqueIdentifier == id }),
              !home.serviceGroups.contains(where: { $0.uniqueIdentifier == id }),
              !home.zones.contains(where: { $0.uniqueIdentifier == id }) else { throw failure("Deletion callback returned but object remains; inspect transaction before retrying") }
        return "Empty object deletion verified"
    }

    private func publish(_ store: HomeStore) throws {
        let homes = store.homes.map { AutomationInventory.configuration($0, metadataReadStatus: metadataReadStatus) }
        #if targetEnvironment(macCatalyst)
        let mediaVersion = 1, cloneVersion = 1
        #else
        let mediaVersion = 0, cloneVersion = 0
        #endif
        try write(["version": 2, "macSceneMediaVersion": mediaVersion, "active": true, "writesAllowed": writesAllowed, "capturedAt": isoNow(), "sessionID": sessionID.uuidString,
                   "liveReadsSupported": true, "membershipWritesVersion": 1, "incrementalSceneWritesVersion": 1,
                   "nativeReferenceWritesVersion": 1, "booleanNormalizationVersion": 1, "migrationPlanVersion": 1,
                   "conditionNormalizationVersion": 1, "thresholdWritesVersion": 1, "structuralWritesVersion": 1, "backupConfigurationVersion": 3, "conditionDiagnosticsVersion": 1, "bridgeRemovalVersion": 1,
                   "signedPresenceVersion": cloneVersion, "personPresenceVersion": cloneVersion, "presenceCloneVersion": cloneVersion, "automationRulesVersion": 1, "automationWritesVersion": 2, "deletionWritesVersion": 1, "conditionCompositionVersion": 1, "timeConditionWritesVersion": 1, "automationRulesSource": "HomeKit public API",
                   "valuesAreCached": true, "homes": homes], to: "inventory.json")
    }
    private func jsonValue(_ value: Any?) -> Any {
        if let v = value as? NSNumber { return v }
        if let v = value as? String { return v }
        return NSNull()
    }
    private func write(_ object: [String: Any], to name: String) throws {
        try JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
            .write(to: directory.appendingPathComponent(name), options: .atomic)
    }
    private func responseURL(_ r: AgentRequest) -> URL { directory.appendingPathComponent("responses/\(r.id.uuidString).json") }
    private func respond(_ r: AgentRequest, state: String, message: String) {
        do {
            try write(["id": r.id.uuidString, "state": state, "message": message, "updatedAt": isoNow()], to: "responses/\(r.id.uuidString).json")
            status = message
        } catch { status = "Could not record outcome: \(error.localizedDescription)" }
    }
    private func isoNow() -> String { ISO8601DateFormatter().string(from: Date()) }
    private func failure(_ message: String) -> NSError { NSError(domain: "HomeKitten.AgentBridge", code: 1, userInfo: [NSLocalizedDescriptionKey: message]) }
}

struct AgentAccessView: View {
    @Environment(HomeStore.self) private var store
    @Environment(AgentBridge.self) private var bridge
    @State private var allowChanges = true

    var body: some View {
        Form {
            Section("Mac Connection") {
                #if targetEnvironment(macCatalyst)
                Text("The local Mac client can work with your Home while this app runs, including with its window minimized. Access pauses when the Mac sleeps or the app quits.")
                #else
                Text("Your paired Mac can work with your Home from any screen. iOS may pause the connection in the background; opening the app resumes it.")
                #endif
                Text(bridge.status).font(.caption)
                if bridge.running { Button("Disconnect") { bridge.stop() }.disabled(bridge.busy) }
                else {
                    Toggle("Allow changes for this session", isOn: $allowChanges)
                    Text("Requests run automatically while connected. This setting is remembered until you disconnect.").font(.caption)
                    Button(allowChanges ? "Connect & Allow Changes" : "Connect Read Only") { bridge.start(store, allowChanges: allowChanges) }
                }
            }
            if bridge.pending != nil {
                Section("Applying Change") {
                    Text(bridge.preview).font(.callout).textSelection(.enabled)
                    Text("A configuration backup is saved before this change. Scenes can control physical accessories.").font(.caption)
                    if bridge.busy { ProgressView("Applying…") }
                }
            }
            else if !bridge.preview.isEmpty {
                Section("Last Request") { Text(bridge.preview).font(.callout).textSelection(.enabled) }
            }
        }
        .navigationTitle("Agent Access")
    }
}
