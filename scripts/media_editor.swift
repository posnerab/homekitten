// Mac client helper. Only the scene context menu can open the editor.
// No AXPress or primary mouse event is ever sent to a scene or accessory tile.
import AppKit
import ApplicationServices

struct Plan: Decodable {
    let homeID, objectID, mediaActionID, mediaAccessoryID: UUID
    let home, room, scene, deviceRoom, device: String
    let apply: Bool
    let checkOnly: Bool?
    let transaction: Transaction?
}

struct Transaction: Decodable {
    let id, sessionID: UUID
    let mediaPlanToken: String
}

struct Authorization: Decodable {
    let id, sessionID: UUID
    let state, mediaPlanToken, updatedAt: String
    let mediaReady: Bool
}

// The client must not be able to substitute a different editor target for
// the one in the signed app's pre-write evidence when acknowledging a gate.
struct Reservation: Decodable {
    struct Scene: Decodable { let id: UUID; let name: String }
    struct Evidence: Decodable {
        struct Playback: Decodable {
            struct Target: Decodable { let id: UUID; let room, name: String; let category: Int }
            let id: UUID
            let state: String
            let hasVolume, hasArchive: Bool
            let targets: [Target]
        }
        let homeID: UUID
        let planToken: String
        let media: [Playback]
    }
    let scene: Scene
    let mediaEvidence: Evidence

    func matches(_ plan: Plan, _ tx: Transaction) -> Bool {
        guard scene.id == plan.objectID, scene.name == plan.scene, mediaEvidence.homeID == plan.homeID,
              mediaEvidence.planToken == tx.mediaPlanToken, mediaEvidence.media.count == 1,
              let action = mediaEvidence.media.first, action.id == plan.mediaActionID,
              !action.hasArchive, !action.hasVolume, action.state == "pause",
              action.targets.count == 1, let target = action.targets.first else { return false }
        return target.id == plan.mediaAccessoryID && target.category == 24 && target.room == plan.deviceRoom &&
            [plan.device, plan.deviceRoom + " " + plan.device].contains(target.name)
    }
}

struct Failure: Error { let reason: String }
func require(_ test: Bool, _ reason: String) throws {
    if !test { throw Failure(reason: reason) }
}

#if MEDIA_APP
struct Bridge: Decodable {
    struct Home: Decodable {
        struct Room: Decodable { let name: String }
        let id: UUID
        let name: String
        let rooms: [Room]
        let scenes: [Reservation.Scene]
    }
    let homes: [Home]
    let active, writesAllowed: Bool
    let sessionID: UUID
    let capturedAt: String

    static func validate(_ plan: Plan) throws {
        let url = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Documents/AgentBridge/inventory.json")
        guard let data = try? Data(contentsOf: url), let bridge = try? JSONDecoder().decode(Self.self, from: data) else {
            throw Failure(reason: "HomeKitten Media Editor cannot read Documents/AgentBridge/inventory.json")
        }
        guard bridge.active, let captured = ISO8601DateFormatter().date(from: bridge.capturedAt),
              (-5...15).contains(-captured.timeIntervalSinceNow),
              bridge.homes.count == 1, let home = bridge.homes.first, home.id == plan.homeID, home.name == plan.home,
              home.rooms.filter({ $0.name == plan.room }).count == 1,
              home.rooms.filter({ $0.name == plan.deviceRoom }).count == 1,
              home.scenes.filter({ $0.name == plan.scene }).map({ $0.id }) == [plan.objectID],
              (!plan.apply && plan.checkOnly != true) || bridge.writesAllowed,
              plan.transaction.map({ $0.sessionID == bridge.sessionID }) ?? true else {
            throw Failure(reason: "Media editor session or target mismatch")
        }
    }
}
#endif

typealias AX = AXUIElement
func attr(_ e: AX, _ key: String) -> AnyObject? {
    var result: CFTypeRef?
    guard AXUIElementCopyAttributeValue(e, key as CFString, &result) == .success else { return nil }
    return result
}
func string(_ e: AX, _ key: String) -> String { attr(e,key) as? String ?? "" }
func role(_ e: AX) -> String { string(e, "AXRole") }
func identifier(_ e: AX) -> String { string(e, "AXIdentifier") }
func label(_ e: AX) -> String {
    let description = string(e, "AXDescription")
    return description.isEmpty ? string(e, "AXTitle") : description
}
func compact(_ s: String) -> String { s.filter { !$0.isWhitespace } }
func actions(_ e: AX) -> [String] {
    var names: CFArray?
    AXUIElementCopyActionNames(e, &names)
    return names as? [String] ?? []
}
func tree(_ e: AX) -> [AX] {
    var nodes = [AX]()
    func visit(_ element: AX, _ depth: Int) {
        if depth > 18 || nodes.count >= 600 { return }
        nodes.append(element)
        for child in attr(element,"AXChildren") as? [AX] ?? [] { visit(child, depth + 1) }
    }
    visit(e, 0)
    return nodes
}
func one(_ nodes: [AX], _ test: (AX) -> Bool) -> AX? {
    let found = nodes.filter(test)
    return found.count == 1 ? found[0] : nil
}
func wait<T>(_ reason: String, _ fetch: () -> T?) throws -> T {
    let deadline = ProcessInfo.processInfo.systemUptime + 2.5
    repeat {
        if let result = fetch() { return result }
        Thread.sleep(forTimeInterval: 0.09)
    } while ProcessInfo.processInfo.systemUptime < deadline
    throw Failure(reason: reason)
}
func press(_ e: AX, _ purpose: String) throws {
    try require(!identifier(e).hasSuffix("-TileCell") && actions(e).contains("AXPress") &&
                AXUIElementPerformAction(e,"AXPress" as CFString) == .success, purpose)
}
func notify(_ word: String) {
    FileHandle.standardOutput.write(Data((word + "\n").utf8))
}

final class Editor {
    let plan: Plan
    let app: AX
    private let initialWindow: AX
    var window: AX {
        one(attr(app, "AXWindows") as? [AX] ?? []) { identifier($0) == "SceneWindow" } ?? initialWindow
    }
    let picker = "Home.Scene.AddAccessories."
    let sceneName = "Home.NewScene.SceneName"
    let done = "Home.NewScene.Done"
    var opened = false
    var navigated = false
    var saving = false
    var menuOpen = false

    init(_ plan: Plan) throws {
        self.plan = plan
        try require(plan.device == "Apple TV" && plan.apply == (plan.transaction != nil) &&
                    !(plan.apply && plan.checkOnly == true),
                    "Only the single Apple TV Pause workflow is supported")
        #if MEDIA_APP
        try require(AXIsProcessTrusted(), "Allow HomeKitten Media Editor in Mac Privacy & Security > Accessibility")
        try Bridge.validate(plan)
        #else
        try require(AXIsProcessTrusted(), "Mac agent has no Accessibility access")
        #endif
        let apps = NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.Home")
        guard apps.count == 1, let home = apps.first, home.bundleURL?.path == "/System/Applications/Home.app" else {
            throw Failure(reason: "Open the Apple Home app on the Mac")
        }
        app = AXUIElementCreateApplication(home.processIdentifier)
        AXUIElementSetMessagingTimeout(app, 1)
        guard let windows = attr(app,"AXWindows") as? [AX],
              let win = one(windows, { identifier($0) == "SceneWindow" }) else {
            throw Failure(reason: "Expected one Apple Home window")
        }
        initialWindow = win
    }
    func sheet() -> AX? {
        if let focus = attr(app,"AXFocusedWindow"), CFGetTypeID(focus) == AXUIElementGetTypeID(),
           role(focus as! AX) == "AXSheet" { return (focus as! AX) }
        let windows = attr(app,"AXWindows") as? [AX] ?? []
        let candidates = windows.filter { role($0) == "AXSheet" }
        if let sheet = candidates.first { return sheet }
        if let sheets = attr(window,"AXSheets") as? [AX], let first = sheets.first {
            return tree(first).last(where: { role($0) == "AXSheet" })
        }
        return tree(window).last { role($0) == "AXSheet" }
    }
    func byID(_ nodes: [AX], _ id: String) -> AX? { one(nodes) { identifier($0) == id } }
    func controls(_ id: String) -> [AX]? {
        guard let s = sheet() else { return nil }
        let nodes = tree(s)
        return byID(nodes,id) == nil ? nil : nodes
    }
    func editor() -> [AX]? {
        guard let nodes = controls(done), byID(nodes,picker+"Done") == nil,
              one(nodes, { role($0) == "AXHeading" && label($0) == plan.scene }) != nil else { return nil }
        if let field = byID(nodes,sceneName), string(field,"AXValue") != plan.scene { return nil }
        return nodes
    }
    func checkWindow() -> Bool { string(window,"AXTitle") == plan.room && identifier(window) == "SceneWindow" }
    func homeTab() -> AX? {
        one(tree(window)) { identifier($0) == "Home.Tab.Home" && label($0) == "Home" }
    }
    func cleanup() {
        if saving { return }
        if menuOpen {
            for node in tree(window) where role(node) == "AXMenu" {
                AXUIElementPerformAction(node,"AXCancel" as CFString)
            }
        }
        if opened {
            if let nodes = controls(picker+"Cancel"), let cancel = byID(nodes,picker+"Cancel") {
                try? press(cancel,"Cancel picker")
            }
            if let nodes = try? wait("Editor unavailable",editor),
               let cancel = one(nodes,{ role($0) == "AXButton" && label($0) == "Cancel" }) {
                try? press(cancel,"Cancel editor")
            }
        }
        if navigated { Thread.sleep(forTimeInterval: 0.55) }
        if navigated, (try? wait("Scene editor still open", { self.sheet() == nil ? true : nil })) == true,
           let tab = try? wait("Sidebar unavailable", { self.checkWindow() && self.sheet() == nil ? self.homeTab() : nil }) {
            Thread.sleep(forTimeInterval: 0.4)
            try? press(tab,"Restore Home tab")
            _ = try? wait("Dashboard unavailable", { string(self.window,"AXTitle") == self.plan.home ? true : nil })
        }
    }

    func dashboard() throws {
        guard sheet() == nil, string(window,"AXTitle") == plan.home, homeTab() != nil else {
            throw Failure(reason: "Start on the matching Home dashboard with no sheet open")
        }
    }
    func openEditor() throws {
        try dashboard()
        let sceneID = compact(plan.scene) + "-TileCell"
        let sidebars = tree(window).filter { label($0) == plan.room }
        guard let room = one(sidebars, { role($0) == "AXStaticText" && !identifier($0).hasSuffix("-TileCell") }) else {
            throw Failure(reason: "Unique room missing from the visible Home sidebar")
        }
        try press(room, "Cannot select room")
        navigated = true
        let tile = try wait("Exact scene unavailable in the selected room") { () -> AX? in
            guard self.checkWindow() else { return nil }
            return one(tree(self.window)) { identifier($0) == sceneID && label($0) == self.plan.scene && role($0) == "AXButton" }
        }
        try require(AXUIElementPerformAction(tile, "AXShowMenu" as CFString) == .success, "Scene context menu unavailable")
        menuOpen = true
        let edit = try wait("No Edit Scene context menu") { () -> AX? in
            return one(tree(self.app)) { identifier($0) == "edit_scene" && label($0) == "Edit Scene" }
        }
        try press(edit,"Cannot open Edit Scene")
        menuOpen = false
        _ = try wait("Wrong scene editor",editor)
        opened = true
    }

    var tileID: String { compact(plan.deviceRoom) + "-" + compact(plan.device) + "-TileCell" }
    // Home publishes the navigation bar before the accessory cells, including
    // when returning from the picker. Only proceed on the exact scene + tile.
    func pauseEditor() -> [AX]? {
        guard checkWindow(), let nodes = editor(), let tile = byID(nodes,tileID),
              label(tile) == plan.device + ", Pause" else { return nil }
        return nodes
    }
    func tiles(_ nodes: [AX]) -> [String] {
        nodes.filter { identifier($0).hasSuffix("-TileCell") }.map { identifier($0) + "|" + label($0) }.sorted()
    }
    func pickerTarget(selected: Bool) -> AX? {
        guard let nodes = controls(picker+"Done"), byID(nodes,picker+"Cancel") != nil,
              let tile = byID(nodes,picker+compact(plan.device)), label(tile) == plan.device + (selected ? ", selected" : ""),
              let index = nodes.firstIndex(where: { CFEqual($0,tile) }),
              let heading = nodes.prefix(index).last(where: { role($0) == "AXHeading" }),
              label(heading) == plan.deviceRoom else { return nil }
        return tile
    }
    func authorize(_ stage: String) throws {
        notify(stage)
        try require(readLine() == stage, "Client declined the edit")
        guard let tx = plan.transaction, plan.apply, plan.device == "Apple TV" else {
            throw Failure(reason: "No Mac media transaction")
        }
        let base = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Documents/AgentBridge")
        let url = base.appendingPathComponent("responses/\(tx.id.uuidString).json")
        let backup = base.appendingPathComponent("backups/\(tx.id.uuidString).media.json")
        guard let ready = try? JSONDecoder().decode(Authorization.self, from: Data(contentsOf: url)),
              let reserved = try? JSONDecoder().decode(Reservation.self, from: Data(contentsOf: backup)),
              reserved.matches(plan, tx), ready.mediaReady, ready.id == tx.id, ready.sessionID == tx.sessionID,
              ready.state == "executing", ready.mediaPlanToken == tx.mediaPlanToken,
              let issued = ISO8601DateFormatter().date(from: ready.updatedAt),
              (-2...35).contains(-issued.timeIntervalSinceNow) else {throw Failure(reason:"Expired media transaction")}
    }
    func run() throws {
        if plan.checkOnly == true {
            try dashboard()
            notify("ready")
            return
        }
        defer { cleanup() }
        try openEditor()
        var nodes = try wait("Expected one Apple TV Pause in the matching room",pauseEditor)
        func addButton() -> AX? { one(nodes) { role($0) == "AXButton" && label($0) == "Add or Remove Accessories" } }
        for _ in 0..<3 where addButton() == nil {
            guard let scroll = nodes.first(where:{ role($0) == "AXGroup" && actions($0).contains("AXScrollDownByPage") }) else {
                throw Failure(reason: "Scene editor has no accessible scroll action")
            }
            try require(AXUIElementPerformAction(scroll,"AXScrollDownByPage" as CFString) == .success, "Cannot inspect scene audio")
            Thread.sleep(forTimeInterval: 0.45)
            nodes = try wait("Scene editor moved", editor)
        }
        guard let add = addButton(), let target = byID(nodes,tileID), label(target) == plan.device + ", Pause",
              one(nodes,{ label($0) == "Audio, Pause Audio" }) != nil else {
            throw Failure(reason: "Could not verify Pause Audio and the accessory list together")
        }
        let retained = tiles(nodes).filter { !$0.hasPrefix(tileID + "|") }
        try require(!retained.isEmpty && checkWindow(), "Missing remaining scene accessories")
        try press(add,"Cannot open accessory picker")
        let selection = try wait("Cannot verify selected Apple TV under its room") { self.pickerTarget(selected:true) }
        try require(actions(selection).contains("AXPress"), "Apple TV selection is inaccessible")
        if !plan.apply {
            guard let pickerNodes = controls(picker+"Cancel"), let cancel = byID(pickerNodes,picker+"Cancel") else { throw Failure(reason:"Picker changed") }
            try press(cancel,"Cannot cancel picker")
            let unchanged = try wait("Cannot confirm unchanged editor",pauseEditor)
            guard let close = one(unchanged,{ role($0) == "AXButton" && label($0) == "Cancel" }) else {
                throw Failure(reason:"Cannot close unchanged editor")
            }
            try press(close, "Cannot close unchanged scene")
            opened = false
            _ = try wait("Editor did not close") { self.sheet() == nil ? true : nil }
            cleanup()
            navigated = false
            try require(string(window,"AXTitle") == plan.home, "Scene canceled. Return to the Home dashboard before previewing again.")
            notify("previewed")
            return
        }
        try authorize("stage")
        guard checkWindow(), let current = pickerTarget(selected:true) else { throw Failure(reason:"Selection changed") }
        try press(current, "Apple TV selection failed")
        _ = try wait("Apple TV did not become deselected") { self.pickerTarget(selected:false) }
        guard let pickerNodes = controls(picker+"Done"), let accept = byID(pickerNodes,picker+"Done") else { throw Failure(reason:"Picker changed") }
        try press(accept,"Picker did not accept the selection")
        func staged() -> AX? {
            guard checkWindow(), let list = editor(), byID(list,tileID) == nil, tiles(list) == retained,
                  !list.contains(where: {label($0) == "Audio, Pause Audio"}) else {return nil}
            return byID(list,done)
        }
        _ = try wait("Other scene controls changed or Pause remains",staged)
        try authorize("save")
        guard let save = staged() else {throw Failure(reason:"Staged selection changed")}
        saving = true
        try press(save,"Save outcome unknown")
        _ = try wait("Save outcome unknown") { self.sheet() == nil ? true : nil }
        opened = false
        saving = false
        notify("saved")
    }
}

do {
    #if MEDIA_APP
    // Launch Services starts a separate, short-lived signed process. Never
    // wait indefinitely if the SSH client disappears before connecting.
    alarm(35)
    // Only opening the app directly can ask for permission. MCP uses a FIFO.
    var inputInfo = stat()
    if fstat(STDIN_FILENO, &inputInfo) != 0 || inputInfo.st_mode & S_IFMT != S_IFIFO {
        let options = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true]
        _ = AXIsProcessTrustedWithOptions(options as CFDictionary)
        exit(0)
    }
    #endif
    guard let input = readLine(), input.utf8.count <= 4096 else {throw Failure(reason:"Missing media plan")}
    #if MEDIA_APP
    if input == "status" {
        notify(AXIsProcessTrusted() ? "authorized" : "permission required")
        exit(0)
    }
    #endif
    let plan = try JSONDecoder().decode(Plan.self, from: Data(input.utf8))
    try Editor(plan).run()
} catch let error as Failure {
    notify("blocked " + error.reason)
    exit(1)
} catch {
    notify("blocked Invalid media plan")
    exit(1)
}
