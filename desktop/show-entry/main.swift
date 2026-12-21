// A fixed program embedded in the signed Avibe binary. A generated entry is
// sealed only after its local name, icon and nonsecret launch receipt exist.
import AppKit
import CryptoKit
import Darwin
import Foundation

struct Install: Decodable {
    let key: String
    let title: String
    let hostApplication: String
    let destination: String
    let icon: String?
    let failureTitle: String
    let failureBody: String
    let acknowledge: String
    /// Avibe's startup refresh of an entry it recorded: never create one.
    let refreshOnly: Bool?
}

enum Failure: Error {
    case invalidRequest, conflictingEntry, signingFailed, hostUnavailable
}

func validKey(_ key: String) -> Bool {
    key.count == 64 && key.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
}

func run(_ executable: String, _ arguments: [String]) throws {
    let task = Process()
    task.executableURL = URL(fileURLWithPath: executable)
    task.arguments = arguments
    // Keep tool diagnostics off the JSON stdout protocol.
    task.standardOutput = FileHandle.standardError
    try task.run()
    task.waitUntilExit()
    guard task.terminationStatus == 0 else { throw Failure.signingFailed }
}

func iconPNG(_ supplied: String?, title: String) -> Data? {
    let size = NSSize(width: 512, height: 512)
    let image = NSImage(size: size)
    image.lockFocus()
    if let supplied, let bytes = Data(base64Encoded: supplied),
       bytes.count <= 2 * 1024 * 1024, let source = NSImage(data: bytes) {
        source.draw(in: NSRect(origin: .zero, size: size))
    } else {
        NSColor(calibratedRed: 0.12, green: 0.33, blue: 0.39, alpha: 1).setFill()
        NSBezierPath(roundedRect: NSRect(x: 20, y: 20, width: 472, height: 472),
                     xRadius: 104, yRadius: 104).fill()
        let first = String(title.prefix(1)).uppercased() as NSString
        let attributes: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 230, weight: .medium),
            .foregroundColor: NSColor.white
        ]
        let extent = first.size(withAttributes: attributes)
        first.draw(at: NSPoint(x: (512 - extent.width) / 2, y: (512 - extent.height) / 2),
                   withAttributes: attributes)
    }
    image.unlockFocus()
    return image.tiffRepresentation.flatMap(NSBitmapImageRep.init(data:))?
        .representation(using: .png, properties: [:])
}

func iconFile(_ png: Data) -> Data {
    func be(_ number: Int) -> Data {
        var value = UInt32(number).bigEndian
        return Data(bytes: &value, count: 4)
    }
    // ic09 is a 512-pixel PNG representation, accepted by AppKit and Finder.
    return Data("icns".utf8) + be(png.count + 16)
        + Data("ic09".utf8) + be(png.count + 8) + png
}

/// Sealing rewrites the copied program, so an entry records which launcher
/// build it carries by that build's digest before sealing.
func launcherDigest() throws -> String {
    let executable = URL(fileURLWithPath: CommandLine.arguments[0]).standardizedFileURL
    return SHA256.hash(data: try Data(contentsOf: executable)).map { String(format: "%02x", $0) }.joined()
}

struct DirectoryIdentity: Equatable {
    let device: dev_t
    let inode: ino_t
}

func directoryIdentity(_ name: String, relativeTo directory: Int32 = AT_FDCWD) throws -> DirectoryIdentity {
    var info = stat()
    guard fstatat(directory, name, &info, AT_SYMLINK_NOFOLLOW) == 0 else {
        throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
    }
    guard info.st_mode & S_IFMT == S_IFDIR else { throw Failure.conflictingEntry }
    return DirectoryIdentity(device: info.st_dev, inode: info.st_ino)
}

func openDirectory(_ url: URL) throws -> Int32 {
    let directory = open(url.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
    guard directory >= 0 else { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
    return directory
}

func entryInfo(_ bundle: URL, request: Install, host: URL) throws -> [String: Any] {
    let plist = bundle.appendingPathComponent("Contents/Info.plist")
    guard let info = NSDictionary(contentsOf: plist) as? [String: Any],
          info["AvibeShowEntryKey"] as? String == request.key,
          info["AvibeHostApplication"] as? String == host.path,
          info["CFBundleIdentifier"] as? String == "bot.avibe.show.\(request.key)"
    else { throw Failure.conflictingEntry }
    return info
}

/// An entry installed by an earlier Avibe keeps its own launcher program.
/// Replace only that program, then reseal the entry the same way a new one is
/// sealed; key, name, icon, receipt and bundle identity stay as they are.
func refreshLauncher(_ destination: URL, request: Install, host: URL) throws {
    let fm = FileManager.default
    let bundleIdentifier = "bot.avibe.show.\(request.key)"
    let directory = try openDirectory(destination)
    defer { close(directory) }
    let bundle = try directoryIdentity(".", relativeTo: directory)
    let original = try directoryIdentity("Contents", relativeTo: directory)
    var info = try entryInfo(destination, request: request, host: host)
    try run("/usr/bin/codesign", ["--verify", "--strict", destination.path])
    let digest = try launcherDigest()
    if info["AvibeLauncherDigest"] as? String == digest { return }
    guard NSRunningApplication.runningApplications(withBundleIdentifier: bundleIdentifier).isEmpty else { return }
    let stage = destination.deletingLastPathComponent().appendingPathComponent(".show-\(UUID().uuidString).app")
    try fm.createDirectory(at: stage, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    let stageIdentity = try directoryIdentity(stage.path)
    var canDiscardStage = true
    var disposableContents: DirectoryIdentity?
    defer {
        if canDiscardStage, (try? directoryIdentity(stage.path)) == stageIdentity,
           disposableContents == nil
               || (try? directoryIdentity(stage.appendingPathComponent("Contents").path)) == disposableContents {
            try? fm.removeItem(at: stage)
        }
    }
    let stageDirectory = try openDirectory(stage)
    defer { close(stageDirectory) }
    guard try directoryIdentity(".", relativeTo: stageDirectory) == stageIdentity else {
        throw Failure.conflictingEntry
    }
    try fm.copyItem(at: destination.appendingPathComponent("Contents"), to: stage.appendingPathComponent("Contents"))
    disposableContents = try directoryIdentity("Contents", relativeTo: stageDirectory)
    _ = try entryInfo(stage, request: request, host: host)
    try run("/usr/bin/codesign", ["--verify", "--strict", stage.path])
    let staged = stage.appendingPathComponent("Contents/MacOS/show-entry")
    try fm.removeItem(at: staged)
    try fm.copyItem(at: URL(fileURLWithPath: CommandLine.arguments[0]).standardizedFileURL, to: staged)
    info["AvibeLauncherDigest"] = digest
    try PropertyListSerialization.data(fromPropertyList: info, format: .xml, options: 0)
        .write(to: stage.appendingPathComponent("Contents/Info.plist"), options: .atomic)
    try run("/usr/bin/codesign", ["--force", "--sign", "-", "--options", "runtime", stage.path])
    try run("/usr/bin/codesign", ["--verify", "--strict", stage.path])
    // Keep the app directory's file identity so existing Dock bookmarks
    // continue to resolve across a launcher refresh and a subsequent rename.
    guard NSRunningApplication.runningApplications(withBundleIdentifier: bundleIdentifier).isEmpty else { return }
    let replacement = try directoryIdentity("Contents", relativeTo: stageDirectory)
    disposableContents = replacement
    guard try directoryIdentity(destination.path) == bundle,
          try directoryIdentity("Contents", relativeTo: directory) == original,
          try directoryIdentity(stage.path) == stageIdentity
    else { throw Failure.conflictingEntry }
    guard renameatx_np(directory, "Contents", stageDirectory, "Contents", UInt32(RENAME_SWAP)) == 0 else {
        throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
    }
    // Only discard contents we inspected. A replacement during the swap
    // must be restored, or retained in staging if restoration is blocked.
    guard (try? directoryIdentity("Contents", relativeTo: stageDirectory)) == original,
          (try? directoryIdentity(destination.path)) == bundle else {
        canDiscardStage = (try? directoryIdentity("Contents", relativeTo: directory)) == replacement
            && renameatx_np(directory, "Contents", stageDirectory, "Contents", UInt32(RENAME_SWAP)) == 0
            && (try? directoryIdentity("Contents", relativeTo: stageDirectory)) == replacement
        throw Failure.conflictingEntry
    }
    disposableContents = original
}

func install(_ request: Install) throws -> URL {
    guard validKey(request.key), !request.title.trimmingCharacters(in: .whitespaces).isEmpty,
          request.title.utf8.count <= 512,
          !request.title.unicodeScalars.contains(where: CharacterSet.controlCharacters.contains),
          request.hostApplication.hasSuffix(".app"), request.destination.hasSuffix(".app")
    else { throw Failure.invalidRequest }
    let fm = FileManager.default
    let destination = URL(fileURLWithPath: request.destination, isDirectory: true)
    let host = URL(fileURLWithPath: request.hostApplication, isDirectory: true)
    guard fm.fileExists(atPath: host.appendingPathComponent("Contents/Info.plist").path)
    else { throw Failure.hostUnavailable }
    if fm.fileExists(atPath: destination.path) {
        try refreshLauncher(destination, request: request, host: host)
        return destination
    }
    guard request.refreshOnly != true else { throw Failure.invalidRequest }
    try fm.createDirectory(at: destination.deletingLastPathComponent(), withIntermediateDirectories: true)
    let stage = destination.deletingLastPathComponent().appendingPathComponent(".show-\(UUID().uuidString).app")
    defer { try? fm.removeItem(at: stage) }
    let contents = stage.appendingPathComponent("Contents")
    let macOS = contents.appendingPathComponent("MacOS")
    let resources = contents.appendingPathComponent("Resources")
    try fm.createDirectory(at: macOS, withIntermediateDirectories: true)
    try fm.createDirectory(at: resources, withIntermediateDirectories: true)
    let executable = URL(fileURLWithPath: CommandLine.arguments[0]).standardizedFileURL
    try fm.copyItem(at: executable, to: macOS.appendingPathComponent("show-entry"))
    let info: [String: Any] = [
        "CFBundleIdentifier": "bot.avibe.show.\(request.key)",
        "CFBundleName": request.title,
        "CFBundleDisplayName": request.title,
        "CFBundleExecutable": "show-entry",
        "CFBundlePackageType": "APPL",
        "CFBundleVersion": "1",
        "CFBundleShortVersionString": "1.0",
        "CFBundleIconFile": "Show",
        "LSMinimumSystemVersion": "12.0",
        "NSHighResolutionCapable": true,
        "AvibeShowEntryKey": request.key,
        "AvibeHostApplication": host.path,
        "AvibeOpenFailureTitle": request.failureTitle,
        "AvibeOpenFailureBody": request.failureBody,
        "AvibeAcknowledge": request.acknowledge,
        "AvibeLauncherDigest": try launcherDigest()
    ]
    try PropertyListSerialization.data(fromPropertyList: info, format: .xml, options: 0)
        .write(to: contents.appendingPathComponent("Info.plist"), options: .atomic)
    guard let png = iconPNG(request.icon, title: request.title) else { throw Failure.invalidRequest }
    try iconFile(png).write(to: resources.appendingPathComponent("Show.icns"), options: .atomic)
    // This is a fresh locally generated app, not a mutation of the signed Avibe
    // distribution and not a Developer ID or notarization claim.
    try run("/usr/bin/codesign", ["--force", "--sign", "-", "--options", "runtime", stage.path])
    try run("/usr/bin/codesign", ["--verify", "--strict", stage.path])
    guard renamex_np(stage.path, destination.path, UInt32(RENAME_EXCL)) == 0 else {
        throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
    }
    return destination
}

/// Stays running while Avibe shows this entry's window, so the Dock and ⌘Tab
/// show the Show as a running app. Avibe ends it when the last such window
/// closes or the open fails; it ends itself when the Avibe process exits.
final class Launcher: NSObject, NSApplicationDelegate {
    private var link: URL?
    private var host: URL?
    private var hostProcess: NSRunningApplication?
    private var watch: HostWatch?
    private var handOff = HandOff()

    func applicationDidFinishLaunching(_ notification: Notification) {
        let info = Bundle.main.infoDictionary ?? [:]
        guard let key = info["AvibeShowEntryKey"] as? String, validKey(key),
              let path = info["AvibeHostApplication"] as? String,
              FileManager.default.fileExists(atPath: path + "/Contents/Info.plist"),
              let link = URL(string: "avibe://show-entry/\(key)") else {
            fail()
            return
        }
        self.link = link
        host = URL(fileURLWithPath: path)
        open(activating: true) { running, error in
            if error != nil { return self.fail() }
            // Without a host process to watch, a running launcher could outlive
            // Avibe; keep the previous open-and-quit behavior.
            guard let running, !running.isTerminated else { return NSApp.terminate(nil) }
            self.hostProcess = running
            self.watch = HostWatch(pid: running.processIdentifier) { NSApp.terminate(nil) }
            self.handOff.attach(active: NSApp.isActive)
        }
    }

    /// The exact creating Avibe application receives the key. Never resolve an
    /// arbitrary scheme handler or a second installation with the same ID.
    private func open(activating: Bool, completion: @escaping (NSRunningApplication?, Error?) -> Void) {
        guard let link, let host else { return }
        let config = NSWorkspace.OpenConfiguration()
        config.activates = activating
        config.allowsRunningApplicationSubstitution = false
        NSWorkspace.shared.open([link], withApplicationAt: host, configuration: config) { running, error in
            DispatchQueue.main.async { completion(running, error) }
        }
    }

    func applicationDidResignActive(_ notification: Notification) {
        handOff.resigned()
    }

    func applicationDidBecomeActive(_ notification: Notification) {
        if handOff.activated(at: ProcessInfo.processInfo.systemUptime) { focusWindow() }
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if handOff.reopened(at: ProcessInfo.processInfo.systemUptime) { focusWindow() }
        return false
    }

    /// Re-sends the same key. Avibe brings the entry's existing window to the
    /// front (it never opens a second one for it) and activates itself; the
    /// launcher yields activation first so that request is honored.
    private func focusWindow() {
        guard let hostProcess, !hostProcess.isTerminated else { return NSApp.terminate(nil) }
        if #available(macOS 14.0, *) {
            NSApp.yieldActivation(to: hostProcess)
        }
        open(activating: false) { running, error in
            if error != nil || running == nil { NSApp.terminate(nil) }
        }
    }

    func fail() {
        let info = Bundle.main.infoDictionary ?? [:]
        let alert = NSAlert()
        alert.messageText = info["AvibeOpenFailureTitle"] as? String ?? "Avibe"
        alert.informativeText = info["AvibeOpenFailureBody"] as? String ?? ""
        alert.addButton(withTitle: info["AvibeAcknowledge"] as? String ?? "OK")
        NSApp.activate(ignoringOtherApps: true)
        alert.runModal()
        NSApp.terminate(nil)
    }
}

if CommandLine.arguments.dropFirst().first == "--install" {
    do {
        let bytes = FileHandle.standardInput.readDataToEndOfFile()
        guard bytes.count <= 3 * 1024 * 1024 else { throw Failure.invalidRequest }
        let request = try JSONDecoder().decode(Install.self, from: bytes)
        let destination = try install(request)
        let answer = try JSONSerialization.data(withJSONObject: ["path": destination.path])
        FileHandle.standardOutput.write(answer)
    } catch {
        FileHandle.standardError.write(Data("show entry installation failed: \(error)\n".utf8))
        exit(1)
    }
} else {
    let app = NSApplication.shared
    let delegate = Launcher()
    app.delegate = delegate
    app.setActivationPolicy(.regular)
    app.run()
}
