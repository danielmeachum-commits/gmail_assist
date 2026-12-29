// swift-tools-version:5.9
// Only for testing Shared/ without Xcode, on Linux too: `swift test`.
// The apps are built from GmailAssist.xcodeproj.
import PackageDescription

let package = Package(
    name: "GmailAssistShared",
    platforms: [.macOS(.v13)],
    targets: [
        .target(name: "Shared", path: "Shared"),
        .testTarget(name: "SharedTests", dependencies: ["Shared"], path: "Tests"),
    ]
)
