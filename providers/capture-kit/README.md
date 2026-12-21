# CaptureKit Simulator recorder

CaptureKit lets an opted-in Debug app record the synthetic microphone selected through AppLoop. Keep the app's existing capture session and feed samples from its selected `AVCaptureAudioDataOutput` into `CaptureRecorder.append(_:)`. The adapter writes a real 16 kHz mono PCM16 WAV through `AVAudioFile`. Its optional tap receives the recorded `AVAudioPCMBuffer` and the source presentation timestamp.

## Enable in your own Debug app

1. Add [CaptureRecorder.swift](Sources/CaptureRecorder.swift) to the app target and compile with the `DEBUG` Swift condition. The iOS API is compiled only for Debug Simulator builds. Use the same conditional around app call sites.
2. Launch the app with the existing [AppLoop Simulator media provider](../ios-camera/README.md) enabled for its bundle ID. Check the app's recording opt-in and confirm the selected audio device's unique ID is `dev.apploop.audio.replay` before starting a synthetic-only recording. The [integration app](../../integration/capture-kit/App.swift) uses `APPLOOP_CAPTURE_RECORDING=1` as its additional opt-in.
3. On the audio delegate's serial queue, create a recorder and call `record(to:)` with an app-owned WAV URL. Forward samples from the selected output and handle any errors. The recorder overwrites an existing file at that URL. Call `stop()` before opening or sharing the result.
4. Call `interrupt()` and `resume()` on the same queue to pause and resume writing. The delegate continues to receive samples. The file contains only frames recorded before and after the interruption, with no silence inserted. Handle app lifecycle or source interruptions in the caller.

Delivery uses `AVCaptureAudioDataOutputDelegate`. The app writes the WAV through the explicit CaptureKit adapter. System microphone routing, `AVAudioRecorder` and `AVAudioEngine.inputNode` are outside its scope.

## Verify

Run from the repository root.

```sh
bash providers/capture-kit/test.sh
python3 integration/capture-kit/check.py
```

The first command checks the Swift WAV round trip, PCM tap, interruption and build guards on macOS. It compiles the iOS Simulator probe without booting a device.

The second command uses a disposable Simulator and sends synthetic 440 Hz and 660 Hz audio from the host relay. The app switches between the tones while recording is interrupted. The verifier checks the app-created WAV header and bytes, the sample rate, duration, tone in each segment, and that the PCM tap and file excluded packets received during the pause. It reports measurements only and deletes the temporary app and WAV with the Simulator. Acceptance has no physical device mode.
