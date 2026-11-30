// A fixed program embedded in the signed Avibe binary. A generated entry is
// sealed only after its local name, icon and nonsecret launch receipt exist.
import AppKit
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
        let info = NSDictionary(contentsOf: destination.appendingPathComponent("Contents/Info.plist"))
        guard info?["AvibeShowEntryKey"] as? String == request.key,
              info?["AvibeHostApplication"] as? String == host.path,
              info?["CFBundleIdentifier"] as? String == "bot.avibe.show.\(request.key)"
        else { throw Failure.conflictingEntry }
        try run("/usr/bin/codesign", ["--verify", "--strict", destination.path])
        return destination
    }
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
        "AvibeAcknowledge": request.acknowledge
    ]
    try PropertyListSerialization.data(fromPropertyList: info, format: .xml, options: 0)
        .write(to: contents.appendingPathComponent("Info.plist"), options: .atomic)
    guard let png = iconPNG(request.icon, title: request.title) else { throw Failure.invalidRequest }
    try iconFile(png).write(to: resources.appendingPathComponent("Show.icns"), options: .atomic)
    // This is a fresh locally generated app, not a mutation of the signed Avibe
    // distribution and not a Developer ID or notarization claim.
    try run("/usr/bin/codesign", ["--force", "--sign", "-", "--options", "runtime", stage.path])
    try run("/usr/bin/codesign", ["--verify", "--strict", stage.path])
    try fm.moveItem(at: stage, to: destination)
    return destination
}

final class Launcher: NSObject, NSApplicationDelegate {
    func applicationDidFinishLaunching(_ notification: Notification) {
        let info = Bundle.main.infoDictionary ?? [:]
        guard let key = info["AvibeShowEntryKey"] as? String, validKey(key),
              let path = info["AvibeHostApplication"] as? String,
              FileManager.default.fileExists(atPath: path + "/Contents/Info.plist"),
              let link = URL(string: "avibe://show-entry/\(key)") else {
            fail()
            return
        }
        let config = NSWorkspace.OpenConfiguration()
        config.activates = true
        config.allowsRunningApplicationSubstitution = false
        // The exact creating Avibe application receives the key. Never resolve
        // an arbitrary scheme handler or a second installation with the same ID.
        NSWorkspace.shared.open([link], withApplicationAt: URL(fileURLWithPath: path),
                                configuration: config) { _, error in
            DispatchQueue.main.async {
                if error != nil { self.fail() }
                else { NSApp.terminate(nil) }
            }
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
