#if targetEnvironment(macCatalyst)
import SwiftUI
@preconcurrency import HomeKit

/// The local agent can inspect media that is absent from HMActionSet.actions.
/// The app matches native identifiers independently before reserving its write queue.
@MainActor
enum SceneMedia {
    struct Receipt: Decodable {
        let id: UUID
        let sessionID: UUID
        let token: String
        let verified: Bool
    }
    struct Target: Codable {
        let id: UUID
        let name: String
        let room: String
        let category: Int
    }
    struct Playback: Codable, Identifiable {
        let id: UUID
        let state: String
        let targets: [Target]
        let hasVolume: Bool
        let hasArchive: Bool
    }
    struct Evidence: Codable {
        let homeID: UUID
        let nativeHomeID: UUID
        let nativeSceneID: UUID
        let scalarIDs: [String]
        let media: [Playback]
        let planToken: String?
    }
    struct Index: Decodable {
        let sessionID: UUID
        let inspectedAt: TimeInterval
        let scenes: [String: Evidence]
    }

    private static func nativeID(_ object: NSObject) -> UUID? {
        let selector = NSSelectorFromString("uuid")
        guard object.responds(to: selector) else { return nil }
        return object.perform(selector)?.takeUnretainedValue() as? UUID
    }

    static func identity(_ home: HMHome, _ scene: HMActionSet) -> [String: Any]? {
        guard let homeID = nativeID(home), let sceneID = nativeID(scene) else { return nil }
        let ids = scene.actions.compactMap { nativeID($0)?.uuidString }.sorted()
        guard ids.count == scene.actions.count, Set(ids).count == ids.count else { return nil }
        return ["home": homeID.uuidString, "scene": sceneID.uuidString, "actions": ids]
    }

    static func index() -> Index? {
        let url = URL(fileURLWithPath: NSHomeDirectory())
            .appendingPathComponent("Library/Application Support/HomeKitten/SceneMedia/index.json")
        guard let data = try? Data(contentsOf: url), data.count < 1_000_000,
              let index = try? JSONDecoder().decode(Index.self, from: data) else { return nil }
        return index
    }

    static func lookup(_ home: HMHome, _ scene: HMActionSet) -> (Index, Evidence)? {
        guard let index = index(),
              let item = index.scenes[scene.uniqueIdentifier.uuidString],
              item.homeID == home.uniqueIdentifier, item.nativeHomeID == nativeID(home),
              item.nativeSceneID == nativeID(scene) else { return nil }
        return (index, item)
    }

    static func hasMedia(_ home: HMHome, _ scene: HMActionSet) -> Bool {
        lookup(home, scene)?.1.media.isEmpty == false
    }

    static func publicState(_ scene: HMActionSet) throws -> Data {
        try JSONSerialization.data(withJSONObject: AutomationInventory.actionSet(scene), options: .sortedKeys)
    }

    static func validate(_ request: AgentRequest, home: HMHome, scene: HMActionSet) throws -> String {
        let keys = ["id", "sessionID", "operation", "homeID", "objectID", "mediaActionID", "mediaAccessoryID", "mediaPlanToken"]
        guard let fields = try JSONSerialization.jsonObject(with: request.canonicalData()) as? [String: Any],
              Set(fields.keys) == Set(keys), let token = request.mediaPlanToken, token.count == 64,
              scene.actionSetType == HMActionSetTypeUserDefined,
              !scene.actions.isEmpty, scene.actions.allSatisfy({ $0 is HMCharacteristicWriteAction<NSCopying> }),
              let (index, item) = lookup(home, scene), index.sessionID == request.sessionID,
              (-2...15).contains(Date().timeIntervalSince1970 - index.inspectedAt),
              item.planToken == token, item.media.count == 1, let action = item.media.first,
              action.id == request.mediaActionID, action.state == "pause", !action.hasVolume, !action.hasArchive,
              action.targets.count == 1, let target = action.targets.first, target.category == 24,
              target.id == request.mediaAccessoryID,
              let actionIDs = identity(home, scene)?["actions"] as? [String], actionIDs == item.scalarIDs else {
            throw NSError(domain: "HomeKitten.Media", code: 1, userInfo: [NSLocalizedDescriptionKey:
                "Expected a fresh Mac preview of one Apple TV Pause with unchanged accessory actions"])
        }
        let encoder = JSONEncoder()
        encoder.outputFormatting = .sortedKeys
        let evidence = try JSONSerialization.jsonObject(with: encoder.encode(item))
        let record = try JSONSerialization.data(withJSONObject: ["scene": AutomationInventory.actionSet(scene),
            "mediaEvidence": evidence], options: .sortedKeys)
        return String(decoding: record, as: UTF8.self)
    }
}

struct SceneMediaSection: View {
    let home: HMHome
    let scene: HMActionSet

    var body: some View {
        TimelineView(.periodic(from: .now, by: 5)) { _ in
            if let (index, item) = SceneMedia.lookup(home, scene), !item.media.isEmpty {
                Section {
                    ForEach(item.media) { action in
                        ForEach(action.targets, id: \.id) { target in
                            Label {
                                VStack(alignment: .leading) {
                                    Text(target.name)
                                    Text(action.state == "pause" ? "Pause" : action.state == "play" ? "Play" : "Media playback")
                                        .foregroundStyle(.secondary)
                                }
                            } icon: {
                                Image(systemName: target.category == 24 ? "appletv" : "speaker.wave.2")
                            }
                        }
                    }
                } header: {
                    Text("Apple Home audio")
                } footer: {
                    Text("Last inspected by the Mac agent \(Date(timeIntervalSince1970: index.inspectedAt).formatted()).")
                }
            }
        }
    }
}
#endif
