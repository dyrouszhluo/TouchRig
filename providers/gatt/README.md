# AppLoop Virtual GATT Provider (iOS Simulator Debug SDK)

In-process virtual Bluetooth LE GATT simulator for opted-in iOS Simulator debug builds (`#if DEBUG && targetEnvironment(simulator)`), using `Foundation` only.

> **Scope & Limitations**: This provider simulates a virtual BLE GATT peripheral in-process for deterministic simulator testing. It does **not** use `CoreBluetooth`, private APIs, or native Bluetooth hardware, and does not emulate real radio/OS BLE stacks.

## Opt-in App Integration

1. Add `AppLoopGATT.swift` to your app target.
2. Call `AppLoopGATT.start()` on the main thread during app launch (no-op in Release / non-simulator builds, and no-op unless launched with `APPLOOP_GATT=1`).
3. Optionally observe virtual peripheral updates in your app:

```swift
AppLoopGATT.start()

let token = AppLoopGATT.addObserver { snapshot, event in
    // React to state transitions, characteristic writes, or notifications.
}
```

## Activation & File IPC Contract

When the app launches with environment variable `APPLOOP_GATT=1`:

- **Handshake**: SDK creates `Documents/AppLoopGATT/` and atomically writes `Documents/AppLoopGATT/ready.json`:
  ```json
  {"version":1}
  ```
- **Request**: Host atomically writes `Documents/AppLoopGATT/request.json`, polled on the main thread:
  ```json
  {
    "id": "00000000000000000000000000000001",
    "action": "write",
    "params": {
      "characteristic": "FFF1",
      "value": 42
    }
  }
  ```
  - `id`: required 32-character lowercase hex string (`[0-9a-f]{32}`). Duplicate `id`s are never executed twice.
  - `action`: one of `inspect`, `advertise`, `scan`, `connect`, `read`, `write`, `subscribe`, `notify`, `disconnect`, `reset`.
  - `params`: optional or `{}`; subset of `{"characteristic": "2A37"|"FFF1", "value": <int 0..255>}`.
- **Response**: SDK atomically writes `Documents/AppLoopGATT/response.json`:
  - Success:
    ```json
    {
      "id": "00000000000000000000000000000001",
      "ok": true,
      "snapshot": {
        "state": "connected",
        "characteristics": {
          "2A37": {"name": "heart_rate", "properties": ["read", "notify"], "subscribed": false, "value": 72},
          "FFF1": {"name": "echo", "properties": ["read", "write", "notify"], "subscribed": false, "value": 42}
        },
        "events": [
          {"seq": 1, "action": "write", "state": "connected", "characteristic": "FFF1", "value": 42}
        ]
      }
    }
    ```
  - Error (no absolute paths or raw app logs):
    ```json
    {
      "id": "00000000000000000000000000000001",
      "ok": false,
      "error": {"code": "invalid_state"}
    }
    ```
  - Error codes: `invalid_request`, `invalid_action`, `invalid_params`, `invalid_state`, `not_writable`, `not_subscribed`, `unknown_characteristic`.

## State Machine & Built-in Characteristics

- States: `idle` -> `advertise` -> `advertising` -> `scan` -> `scanned` -> `connect` -> `connected` -> `disconnect` -> `idle`.
- `inspect` and `reset` are valid in any state. Invalid transitions are denied with `invalid_state`.
- Built-in characteristics (values bounded to `0...255`, event log bounded to last 32 events):
  - `2A37` (`heart_rate`): `read`, `notify` (default `72`; `write` returns `not_writable`).
  - `FFF1` (`echo`): `read`, `write`, `notify` (default `0`).

## Verification

```bash
chmod +x providers/gatt/test.sh
./providers/gatt/test.sh
```
