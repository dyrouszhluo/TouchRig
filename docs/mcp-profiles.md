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

The selected profile also filters `apploop_describe` and rejects calls to tools outside the profile. Use `--profile` with setup only for the `mcp` target; setup prints the configuration without installing it.
