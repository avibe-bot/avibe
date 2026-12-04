// Masks rectangles of a screen recording with opaque black and cuts it, for
// `.github/workflows/ios-health-recording.yml`. macOS AVFoundation and Core Image only.
//
//   mask_recording <input.mp4> <plan.json> <output.mp4>
//
// The plan gives the screen size in points, the span of the input to keep, and the masks: a
// rectangle in points (origin top left) with the input seconds it covers. After writing the output, the script
// reads a frame from the middle of every mask back and fails unless that area is black, so a
// mask that did not land is never mistaken for one that did. Any failure exits non-zero.
import AVFoundation
import CoreImage
import Foundation

struct Mask: Decodable {
    let start: Double
    let end: Double
    let x: Double
    let y: Double
    let width: Double
    let height: Double
}

struct Plan: Decodable {
    let screenWidth: Double
    let screenHeight: Double
    let trimStart: Double
    let trimEnd: Double
    let masks: [Mask]
}

func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data("mask_recording: \(message)\n".utf8))
    exit(1)
}

let arguments = CommandLine.arguments
guard arguments.count == 4 else { fail("usage: mask_recording <input.mp4> <plan.json> <output.mp4>") }
let inputURL = URL(fileURLWithPath: arguments[1])
let outputURL = URL(fileURLWithPath: arguments[3])

let plan: Plan
do {
    plan = try JSONDecoder().decode(Plan.self, from: Data(contentsOf: URL(fileURLWithPath: arguments[2])))
} catch {
    fail("cannot read the plan: \(error)")
}
guard plan.screenWidth > 0, plan.screenHeight > 0, plan.trimStart >= 0, plan.trimEnd > plan.trimStart else {
    fail("the plan has no screen size or span")
}

let asset = AVURLAsset(url: inputURL)
let track: AVAssetTrack
let size: CGSize
do {
    guard let first = try await asset.loadTracks(withMediaType: .video).first else { fail("the input has no video track") }
    track = first
    size = try await track.load(.naturalSize)
    guard try await track.load(.preferredTransform) == .identity else { fail("the input video is rotated; masks would not line up") }
} catch {
    fail("cannot read the input: \(error)")
}

// Points to pixels. The video is the whole screen, so both axes scale alike.
let scaleX = Double(size.width) / plan.screenWidth
let scaleY = Double(size.height) / plan.screenHeight
guard scaleX > 0, abs(scaleX - scaleY) / scaleX < 0.02 else {
    fail("the video (\(size.width)x\(size.height)) does not match the screen (\(plan.screenWidth)x\(plan.screenHeight) points)")
}

/// A mask in pixels with the origin at the top left, as in the screen.
func pixelRect(_ mask: Mask) -> CGRect {
    CGRect(x: mask.x * scaleX, y: mask.y * scaleY, width: mask.width * scaleX, height: mask.height * scaleY)
        .intersection(CGRect(origin: .zero, size: size))
}

let masks = plan.masks
let composition: AVVideoComposition
do {
    composition = try await AVVideoComposition.videoComposition(with: asset) { request in
        let seconds = request.compositionTime.seconds
        let source = request.sourceImage
        let extent = source.extent
        var image = source
        for mask in masks where mask.start <= seconds && seconds <= mask.end {
            let rect = pixelRect(mask)
            if rect.isNull || rect.isEmpty { continue }
            // Core Image puts the origin at the bottom left.
            let flipped = CGRect(x: extent.minX + rect.minX, y: extent.maxY - rect.maxY, width: rect.width, height: rect.height)
            image = CIImage(color: .black).cropped(to: flipped).composited(over: image)
        }
        request.finish(with: image.cropped(to: extent), context: nil)
    }
} catch {
    fail("cannot build the video composition: \(error)")
}

try? FileManager.default.removeItem(at: outputURL)
guard let export = AVAssetExportSession(asset: asset, presetName: AVAssetExportPresetHighestQuality) else {
    fail("cannot create the export session")
}
export.videoComposition = composition
export.timeRange = CMTimeRange(
    start: CMTime(seconds: plan.trimStart, preferredTimescale: 600),
    end: CMTime(seconds: plan.trimEnd, preferredTimescale: 600)
)
do {
    try await export.export(to: outputURL, as: .mp4)
} catch {
    try? FileManager.default.removeItem(at: outputURL)
    fail("export failed: \(error)")
}

// Read every mask back from the written file.
func failAfterWrite(_ message: String) -> Never {
    try? FileManager.default.removeItem(at: outputURL)
    fail(message)
}

let output = AVURLAsset(url: outputURL)
let outputSeconds: Double
do {
    outputSeconds = try await output.load(.duration).seconds
} catch {
    failAfterWrite("cannot read the output: \(error)")
}
let keptSeconds = plan.trimEnd - plan.trimStart
guard abs(outputSeconds - keptSeconds) <= 1.0 else {
    failAfterWrite("the output lasts \(outputSeconds)s; expected \(keptSeconds)s")
}

let generator = AVAssetImageGenerator(asset: output)
generator.appliesPreferredTrackTransform = false
generator.requestedTimeToleranceBefore = .zero
generator.requestedTimeToleranceAfter = .zero

/// Whether the middle of `rect` (pixels, origin top left) is black in `image`.
func isBlack(_ image: CGImage, _ rect: CGRect) -> Bool {
    let width = image.width
    let height = image.height
    var pixels = [UInt8](repeating: 0, count: width * height * 4)
    let drawn = pixels.withUnsafeMutableBytes { buffer -> Bool in
        guard let context = CGContext(
            data: buffer.baseAddress, width: width, height: height, bitsPerComponent: 8, bytesPerRow: width * 4,
            space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else { return false }
        context.draw(image, in: CGRect(x: 0, y: 0, width: width, height: height))
        return true
    }
    guard drawn else { return false }
    let sx = Double(width) / Double(size.width)
    let sy = Double(height) / Double(size.height)
    // The inner part only: compression softens the edges of the block.
    let inner = rect.insetBy(dx: rect.width * 0.2, dy: rect.height * 0.2)
    let x0 = max(0, Int(inner.minX * sx)), x1 = min(width, Int(inner.maxX * sx))
    let y0 = max(0, Int(inner.minY * sy)), y1 = min(height, Int(inner.maxY * sy))
    guard x1 > x0, y1 > y0 else { return true }
    // The bitmap's first row is the top of the image.
    for y in y0..<y1 {
        for x in x0..<x1 {
            let i = (y * width + x) * 4
            if pixels[i] > 48 || pixels[i + 1] > 48 || pixels[i + 2] > 48 { return false }
        }
    }
    return true
}

var checked = 0
for mask in masks {
    let rect = pixelRect(mask)
    if rect.isNull || rect.width < 4 || rect.height < 4 { continue }
    // Mask times are input seconds; the output starts at trimStart.
    let middle = min((mask.start + mask.end) / 2, plan.trimStart + outputSeconds - 0.05)
    if middle < mask.start || middle < plan.trimStart { continue }
    let image: CGImage
    do {
        image = try await generator.image(at: CMTime(seconds: middle - plan.trimStart, preferredTimescale: 600)).image
    } catch {
        failAfterWrite("cannot read the frame at \(middle)s back: \(error)")
    }
    guard isBlack(image, rect) else {
        failAfterWrite("the mask at \(middle)s (\(Int(rect.minX)),\(Int(rect.minY)) \(Int(rect.width))x\(Int(rect.height)) px) is not black in the output")
    }
    checked += 1
}
print("mask_recording: \(masks.count) masks, \(checked) read back black, kept \(plan.trimStart)-\(plan.trimEnd)s")
