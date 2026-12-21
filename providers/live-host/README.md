# macOS live media host

Build with the macOS Swift toolchain and an absolute output path.

```sh
providers/live-host/build.sh /tmp/apploop-live-host
/tmp/apploop-live-host devices
```

`devices` reports whether macOS has a default camera and microphone and returns the current authorization for each. It does not request access or start a capture session.

To request permission without starting capture, select one or both inputs:

```sh
apploop session authorize --camera --microphone --allow-device --json
```

The CLI requires explicit selection and `--allow-device` before preparing the host. Authorization waits up to 180 seconds per selected input and returns only availability and authorization. Each later physical stream still requires its own explicit `--allow-device` consent. The native equivalent is `apploop-live-host authorize --camera device --microphone device --allow-device`.

```sh
/tmp/apploop-live-host stream --camera synthetic --microphone synthetic \
  --seconds 1 --fps 15 --tone 440 --seed 42 >/dev/null
/tmp/apploop-live-host stream --camera device --microphone off \
  --seconds 3 --allow-device >/dev/null
```

Select `off`, `synthetic`, or `device` independently for each track. At least one track must be active. The track defaults are both `off`. `--seconds` is required and accepts fractional durations greater than zero and up to 300. `--fps` accepts integers from 1 to 60 and defaults to 15. `--tone` sets the synthetic microphone frequency in Hz and accepts values greater than zero and below 8000. It defaults to 440. `--seed` accepts a signed 64-bit integer and sets the synthetic camera palette. It defaults to zero.

Device mode requires `--allow-device` and uses the default macOS device for each selected track. It requests authorization only for selected device tracks when macOS has an undecided authorization state. Each authorization wait is bounded to 30 seconds, and the capture startup wait is bounded to 8 seconds. The requested stream duration starts once the selected devices produce their first samples. A denial or missing device ends the stream.

Stream stdout contains consecutive records. Each record begins with the byte `V` or `A`, then a four-byte unsigned big-endian payload length, then exactly that many payload bytes.

| Track | Payload |
| --- | --- |
| `V` | 640 × 480 BGRA, 2560 bytes per row, 1,228,800 bytes total |
| `A` | 320 signed little-endian PCM16 mono samples at 16 kHz, 640 bytes total |

The host keeps at most one pending camera frame and one second of pending microphone records. When those queues fill, newer media replaces the oldest pending media. Synthetic audio can catch up by up to one second after a delayed write. On normal completion the host has a two-second budget to flush complete microphone records accepted before the cutoff. A closed consumer ends capture, and a blocked record write times out after two seconds. SIGTERM and SIGINT stop the stream and trigger capture shutdown. Shutdown has a three-second ceiling. The host stores no media files.

Status 0 indicates normal completion or cancellation. Status 3 indicates missing device opt-in, denial, or unavailability. Status 4 indicates another failure. If the microphone queue overflows, or synthetic audio falls behind its catch-up window, a successful stream emits a single JSON object on stderr with the number of omitted packets in `audioHostDropped`. The relay counts that separately from audio lost after forwarding. Errors are JSON lines on stderr with a `code` and `message` and contain no sample data or device identifiers.

Run the focused build, probe, and synthetic tests without opening physical devices.

```sh
python3 providers/live-host/test_live_host.py -v
```
