// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "FramesLab",
    platforms: [
        .macOS(.v13)
    ],
    products: [
        .library(name: "FrameKit", targets: ["FrameKit"]),
        .executable(name: "frame-cli", targets: ["frame-cli"])
    ],
    targets: [
        .target(
            name: "FrameKit",
            path: "Sources/FrameKit"
        ),
        .executableTarget(
            name: "frame-cli",
            dependencies: ["FrameKit"],
            path: "Sources/frame-cli"
        ),
        .testTarget(
            name: "FrameKitTests",
            dependencies: ["FrameKit"],
            path: "Tests/FrameKitTests"
        )
    ]
)
