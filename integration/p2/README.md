# iOS media and RuntimeKit regression

On a Mac with Xcode and an available iPad simulator runtime, run this from the
checkout or the skill's packaged `runtime` directory.

```sh
python3 integration/p2/check_media_runtime.py
```

To exercise an installed skill entry point, pass its absolute launcher path.

```sh
python3 integration/p2/check_media_runtime.py \
  --apploop "$HOME/.codex/skills/apploop/scripts/apploop"
```

The gate builds the bundled Input Lab and starts one disposable iPad session
with synthetic camera and microphone sources. It checks both AVFoundation
delegate callbacks, switches the registered route from home to settings
through RuntimeKit, and requires a fresh update from the same process with no
stream gap. Both relay and app counters must continue to advance after the
route change. The gate then switches both sources off and confirms session
cleanup. It reports bounded counters and route sequences on standard output
and exits nonzero if any check fails.
