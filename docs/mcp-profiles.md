# MCP tool profiles

Select a profile to reduce the tools advertised to an MCP client:

```sh
apploop mcp serve --profile core
apploop --json describe --profile ios
apploop --json setup --target mcp --profile runner
```

The default is `all`, which exposes the full catalog. Profiles are:

| Profile | Tools |
| --- | --- |
| `core` | Doctor, describe, build, scenarios, runs and artifacts |
| `ios` | Core plus sessions, conditions, devices, physical devices and journeys |
| `android` | Doctor, describe, Android, device list and journeys |
| `runner` | Doctor, describe, runner and pool |
| `delivery` | Doctor, describe and delivery |

Every profile includes `apploop_project_state` with an empty argument object.
The server selects the profile before reading any record. A caller cannot override
it in tool arguments. The CLI equivalent is `apploop --json project state --profile core`.
Use the [handoff guide](agent-handoff.md) to distinguish an original failure,
a weaker passing test and a fresh verification.

The selected profile also filters `apploop_describe` and rejects calls to tools outside the profile. Use `--profile` with setup only for the `mcp` target; setup prints the configuration without installing it.
