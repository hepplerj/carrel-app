// Apple Vision text recognition for Carrel (issue #40): free, local, good on typed pages, poor on
// handwriting. Usage: carrel-ocr IMAGE...  Prints one JSON object per image, {"path", "text"} or
// {"path", "error"}, in the order given. carrel/ocr.py compiles this with swiftc on first use.
import Foundation
import Vision

for path in CommandLine.arguments.dropFirst() {
    var out: [String: String] = ["path": path]
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = true
    do {
        try VNImageRequestHandler(url: URL(fileURLWithPath: path)).perform([request])
        out["text"] = (request.results ?? []).compactMap { $0.topCandidates(1).first?.string }
            .joined(separator: "\n")
    } catch {
        out["error"] = error.localizedDescription
    }
    let line = try! JSONSerialization.data(withJSONObject: out)
    FileHandle.standardOutput.write(line + Data("\n".utf8))
}
