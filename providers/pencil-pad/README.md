# Pencil Pad

Pencil Pad pairs iPad Safari with one running AppLoop simulator session. The pad accepts pen pointer events and sends each complete stroke to the session's foreground `PKCanvasView`. AppLoop also posts the samples in order as `AppLoopPencilPoint` notifications for app or SDK observers. The delivery panel reports the canvas stroke count, the last stroke's sample count, and the number of notifications posted. See the [Pencil provider](../pencil/README.md) for the observer contract.

## Pair an iPad

1. Start a session from your project. The bundled Input Lab is available with `apploop session start --demo --model ipad`.
2. Wait for `apploop session status SESSION_ID` to report `running`, then open the drawing canvas in the simulator.
3. On the Mac, run `apploop pad SESSION_ID --bind 192.168.1.20 --allow-lan`, substituting the Mac's private IPv4 address.
4. Open the entire printed URL in iPad Safari, including the token fragment. Wait for **Paired** and draw with Apple Pencil. Lift to deliver the stroke. On iPad and Pencil combinations that expose hover in Safari, moving above the pad shows the simulator cursor and leaving the pad clears it.

The preview shows the most recent stroke as you draw. **Undo** and **Clear** act on Pencil Pad and other AppLoop-injected strokes in the simulator drawing. **Check connection** queries the paired canvas again after a delivery error.

Coordinates are normalized to the pad. Samples carry pressure, altitude, azimuth, time relative to contact, and phase. Safari's coalesced contact samples are included when available. Long strokes are downsampled to stay within 2,048 points and retain the initial and terminal events. Cancellation delivers a cancel phase and discards the stroke. Finger and mouse input are ignored. The adapter updates the PencilKit document and posts SDK notifications with `nativePencil: false`.

## Link lifetime and access

The pad defaults to an ephemeral port on `127.0.0.1`. The optional LAN bind requires a specific RFC 1918 IPv4 address and `--allow-lan`. LAN connections use plain HTTP. Use a trusted network and share the URL only with the person drawing. The token stays in the browser's memory after the fragment is removed from the address bar. Reopening the original link is required after a reload.

The default lifetime is 600 seconds, bounded by the session's expiration. Use `--seconds` to set a different lifetime or press Ctrl-C in the serving terminal to close the link. The server checks the request origin and token for every command and keeps no request log or sample archive.
