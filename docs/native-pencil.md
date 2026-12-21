# AppLoop Pencil Pad for iPad

The native companion captures Apple Pencil input on iPad and sends it to an existing AppLoop Studio session. The iPad is the native input source. The simulator receives a **PencilKit document** command through AppLoop’s application-layer adapter. A receipt reports that layer as `pencilkit-document` and `nativePencil: false`.

## Build and pair

1. Open `examples/pencil-companion/AppLoopPencilPad.xcodeproj` in Xcode on your Mac. Select the `AppLoopPencilPad` target. Under **Signing & Capabilities**, leave automatic signing enabled, choose your team, and replace the example bundle identifier with a unique identifier in your namespace.
2. Choose your own iPad running iPadOS 17 or later, enable Developer Mode if prompted, and run the app. Connect Apple Pencil to the iPad. Hover requires iPad and Pencil hardware that supports it.
3. In Studio, start or select a running simulator session with an AppLoop-compatible, foreground PencilKit canvas. Open the Pencil Pad pairing controls, select LAN mode, and generate a short-lived pairing link using the Mac’s private IPv4 address. The Mac and iPad must be able to reach one another on the same trusted network.
4. Paste the complete link into **Studio pairing link** on the iPad, tap **Connect**, and allow Local Network access when prompted. The link field clears when you tap **Connect**. If the companion reports the canvas is unavailable, bring the PencilKit canvas to the foreground and paste the pairing link again. **Refresh canvas** checks readiness while paired.
5. Draw with Apple Pencil and lift it to send the stroke. Check **Simulator receipt** for the canvas stroke count, latest stroke sample and SDK post counts, and hover and cancellation counts. **Undo** and **Clear** act on the simulator canvas. Use **Disconnect** on iPad to clear its pairing and preview. Use the revoke control in Studio to invalidate the link on the host.

The pairing protocol uses unencrypted HTTP on the local network. The companion accepts the exact Studio pairing link format with a numeric private IPv4 or loopback address and port 1024–65535. Loopback refers to the device running the companion. iPadOS 17 supports App Transport Security exceptions scoped to the four permitted IPv4 ranges. [Apple’s ATS exception domain documentation](https://developer.apple.com/documentation/bundleresources/information-property-list/nsapptransportsecurity/nsexceptiondomains)

The URL fragment supplies the pairing token for the `X-AppLoop-Token` header, and `Origin` matches the URL’s scheme, IP address, and port. Requests go only to `/api/pencil`. Pairing and the current stroke preview are in memory, with no companion-managed clipboard history, logs, or persistence. Expiry, backgrounding, and disconnect cancel pending work and clear the local state. A command already accepted by the simulator may still have taken effect.

## Input and receipts

The drawing view accepts `UITouch.TouchType.pencil`, including coalesced move samples, normalized coordinates and pressure, altitude and azimuth in radians, and monotonic relative times. A contact sends one stroke with `down`, optional `move`, and `up` or `cancel`. Long contacts are sampled to fit the 2,048-point protocol limit. On supported hardware, a Pencil-filtered hover recognizer sends throttled `hover` and a closing `hoverEnd`; finger and pointer input can operate the controls. The companion sends geometry and action JSON.

Commands are serialized. The queue holds at most eight commands including the command in flight, with space reserved for contact completion. One retry reuses the request ID and payload on an interrupted connection, timeout, or explicitly busy pad. Hover updates may be coalesced under load. An unconfirmed command stops the queue and returns to the pairing screen so the simulator state can be checked before reconnecting.

## Local verification

The host tests run without a device or network. The two Xcode builds compile and assemble the app without running a simulator or signing for a device.

```sh
swift test --package-path examples/pencil-companion
xcodebuild -project examples/pencil-companion/AppLoopPencilPad.xcodeproj \
  -scheme AppLoopPencilPad -destination 'generic/platform=iOS Simulator' \
  -derivedDataPath /tmp/apploop-pencil-sim CODE_SIGNING_ALLOWED=NO clean build
xcodebuild -project examples/pencil-companion/AppLoopPencilPad.xcodeproj \
  -scheme AppLoopPencilPad -destination 'generic/platform=iOS' \
  -derivedDataPath /tmp/apploop-pencil-ios CODE_SIGNING_ALLOWED=NO clean build
```

For a live check on your signed iPad, try a finger drag, then two Pencil strokes with different pressure. Only the Pencil strokes should increment the canvas stroke count. On hover-capable hardware, move the Pencil above the drawing surface and out of range, and check the hover count. Then verify undo, clear, and loss of drawing access after link expiry or disconnect. Localization follows the iPad app language with English and Simplified Chinese strings.
