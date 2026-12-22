// Read a bounded sequence of upright grayscale samples. Emit only face rectangles.
import Foundation
import CoreGraphics
import Vision

guard CommandLine.arguments.count == 3,
      let width = Int(CommandLine.arguments[1]), let height = Int(CommandLine.arguments[2]),
      (1...960).contains(width), (1...960).contains(height) else { exit(2) }
let bytes = FileHandle.standardInput.readDataToEndOfFile()
let count = width * height
guard bytes.count % count == 0, bytes.count / count <= 128 else { exit(2) }
var output: [[Int]?] = []
for position in stride(from: 0, to: bytes.count, by: count) {
    try autoreleasepool {
        let data = bytes.subdata(in: position..<(position + count))
        guard let provider = CGDataProvider(data: data as CFData),
              let image = CGImage(width: width, height: height, bitsPerComponent: 8,
                  bitsPerPixel: 8, bytesPerRow: width, space: CGColorSpaceCreateDeviceGray(),
                  bitmapInfo: CGBitmapInfo(rawValue: CGImageAlphaInfo.none.rawValue),
                  provider: provider, decode: nil, shouldInterpolate: false, intent: .defaultIntent)
        else { exit(2) }
        let request = VNDetectFaceRectanglesRequest()
        try VNImageRequestHandler(cgImage: image).perform([request])
        let largest = request.results?.max {
            $0.boundingBox.width * $0.boundingBox.height < $1.boundingBox.width * $1.boundingBox.height
        }
        output.append(largest.map {
            let r = $0.boundingBox
            return [Int(r.minX * CGFloat(width)), Int((1 - r.maxY) * CGFloat(height)),
                    Int(r.maxX * CGFloat(width)), Int((1 - r.minY) * CGFloat(height))]
        })
    }
}
FileHandle.standardOutput.write(try JSONEncoder().encode(output))
