// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "PencilCompanion",
    products: [.library(name: "PencilPadCore", targets: ["PencilPadCore"])],
    targets: [
        .target(name: "PencilPadCore", path: "Core"),
        .testTarget(name: "PencilPadCoreTests", dependencies: ["PencilPadCore"], path: "Tests")
    ]
)
