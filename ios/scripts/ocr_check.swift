// Reads a (masked) screen recording with text recognition, a frame every 0.25 s, for the
// second, sampler-independent layer of `.github/workflows/ios-health-recording.yml`.
//
//   ocr_check <video.mp4> <readings.jsonl>
//
// Writes what it reads, one JSON array of readings per frame, to a new mode-600 file that the
// workflow's matcher reads and deletes; prints only counts, never the text.
import AVFoundation
import Foundation
import Vision

func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data("ocr_check: \(message)\n".utf8))
    exit(1)
}

let arguments = CommandLine.arguments
guard arguments.count == 3 else { fail("usage: ocr_check <video.mp4> <readings.jsonl>") }

let descriptor = open(arguments[2], O_WRONLY | O_CREAT | O_EXCL, 0o600)
guard descriptor >= 0 else { fail("cannot create the readings file") }
let output = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)

let asset = AVURLAsset(url: URL(fileURLWithPath: arguments[1]))
let seconds: Double
do {
    seconds = try await asset.load(.duration).seconds
} catch {
    fail("cannot read the video")
}
guard seconds > 0 else { fail("the video is empty") }

let generator = AVAssetImageGenerator(asset: asset)
generator.appliesPreferredTrackTransform = true
generator.requestedTimeToleranceBefore = .zero
generator.requestedTimeToleranceAfter = .zero

var frames = 0, readings = 0
var t = 0.0
while t < seconds {
    let image: CGImage
    do {
        image = try await generator.image(at: CMTime(seconds: t, preferredTimescale: 600)).image
    } catch {
        fail("cannot read the frame at \(t)s")
    }
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    // Correction would turn an address into words.
    request.usesLanguageCorrection = false
    do {
        try VNImageRequestHandler(cgImage: image).perform([request])
    } catch {
        fail("text recognition failed at \(t)s")
    }
    // Every candidate reading, not only the best, so a near-miss is still compared.
    let texts = (request.results ?? []).flatMap { $0.topCandidates(3).map(\.string) }
    guard let line = try? JSONSerialization.data(withJSONObject: texts) else { fail("cannot encode the readings") }
    output.write(line + Data("\n".utf8))
    readings += texts.count
    frames += 1
    t += 0.25
}
print("ocr_check: \(frames) frames, \(readings) readings")
