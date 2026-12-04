// Reads a (masked) screen recording with text recognition and fails if the account address,
// its local part or its domain can be read in any frame, or any "@" at all, for
// `.github/workflows/ios-health-recording.yml`. It does not trust the sampler that planned the
// masks: it compares what it reads with salted SHA-256 hashes written by phase A.
//
//   ocr_check <video.mp4> <account-hashes.json>
//
// Prints only counts; never the recognized text, the salt or a hash.
import AVFoundation
import CryptoKit
import Foundation
import Vision

struct Hashes: Decodable {
    let salt: String
    let hashes: [String]
}

func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data("ocr_check: \(message)\n".utf8))
    exit(1)
}

let arguments = CommandLine.arguments
guard arguments.count == 3 else { fail("usage: ocr_check <video.mp4> <account-hashes.json>") }
let secrets: Hashes
do {
    secrets = try JSONDecoder().decode(Hashes.self, from: Data(contentsOf: URL(fileURLWithPath: arguments[2])))
} catch {
    fail("cannot read the hash file")
}
guard !secrets.salt.isEmpty, !secrets.hashes.isEmpty else { fail("the hash file is empty") }
let known = Set(secrets.hashes)

func hashed(_ value: String) -> String {
    SHA256.hash(data: Data((secrets.salt + value).utf8)).map { String(format: "%02x", $0) }.joined()
}

/// The line, each whitespace token, each token trimmed of punctuation, and its pieces split at
/// "@" and at dots, all lowercased.
func candidates(_ line: String) -> Set<String> {
    let lower = line.lowercased()
    var out: Set<String> = [lower]
    let edges = CharacterSet.punctuationCharacters.union(.symbols).subtracting(CharacterSet(charactersIn: "@"))
    for raw in lower.split(whereSeparator: { $0.isWhitespace }).map(String.init) {
        for token in [raw, raw.trimmingCharacters(in: edges)] where !token.isEmpty {
            out.insert(token)
            let around = token.split(separator: "@").map(String.init)
            out.formUnion(around)
            for piece in around {
                out.formUnion(piece.split(separator: ".").map(String.init))
            }
        }
    }
    return out
}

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

var frames = 0, linesRead = 0, atSigns = 0, matches = 0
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
    for observation in request.results ?? [] {
        // Every candidate reading, not only the best, so a near-miss is still compared.
        for text in observation.topCandidates(3).map(\.string) {
            linesRead += 1
            if text.contains("@") || text.contains("＠") { atSigns += 1 }
            if candidates(text).contains(where: { known.contains(hashed($0)) }) { matches += 1 }
        }
    }
    frames += 1
    t += 0.25
}
print("ocr_check: \(frames) frames, \(linesRead) readings, \(atSigns) with an @, \(matches) matching the account")
if frames == 0 || linesRead == 0 { fail("no text was read at all; the check cannot be trusted") }
if atSigns > 0 || matches > 0 { fail("the account address, or part of it, is readable in the video") }
