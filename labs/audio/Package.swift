// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "AudioLab",
    platforms: [
        .macOS(.v14)
    ],
    products: [
        .library(name: "AudioLab", targets: ["AudioLab"]),
        .executable(name: "audio-probe", targets: ["AudioProbe"])
    ],
    targets: [
        .target(
            name: "AudioLab",
            path: "Sources/AudioLab"
        ),
        .executableTarget(
            name: "AudioProbe",
            dependencies: ["AudioLab"],
            path: "Sources/AudioProbe"
        ),
        .testTarget(
            name: "AudioLabTests",
            dependencies: ["AudioLab"],
            path: "Tests/AudioLabTests"
        )
    ]
)
