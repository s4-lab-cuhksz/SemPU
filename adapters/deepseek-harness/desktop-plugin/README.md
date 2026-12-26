# SemPU for DeepSeek Harness Desktop

Version **0.2.9** runs inside a desktop project. It discovers items using a separate control turn, builds an H3A view of the evidence and can generate a speculative next action while the report is pending. The session model must plan the selected items when it receives an Offer. The desktop profile uses no external value predictor.

## Build and check

From `adapters/deepseek-harness/desktop-plugin`, use Node.js 24. The build reads the shared [control modules](../runtime/c-ms/m3-plugin/) and [desktop sources](src/). Keep these directories together.

```sh
node build.mjs
node --test test/*.test.mjs
```

The output directory is `dist/SemPU-Desktop`. The package test compares all 33 files against the [manifest](package-manifest.json) from the [recorded desktop runs](https://github.com/s4-lab-cuhksz/SemPU-Traces/tree/main/comparisons/dsh-desktop-v0.2.9). These checks use no provider credentials.

## Install on Windows

1. In DeepSeek Harness Desktop, open **Plugins → Add plugin → Install third-party plugin**.
2. Select the absolute path of `dist/SemPU-Desktop`. Keep this directory in place. It contains both `package.json` and `cordis.patch.yml`.
3. Open a dedicated project using the standard agent preset and start a new root session. Keep the host's private storage outside the project.
4. Ask the agent to read the project task and run its tests. Use `sp_status` to inspect the wave state. Model requests use the active session provider and may incur charges.

The [bundled Chinese guide](src/README.md) includes a sample task and describes the original distribution. For this checkout, use the build path above. The [default configuration](src/cordis.patch.yml) permits up to eight items per wave, one active wave and two expansions.

## Test against the installed host

These Windows checks use temporary profiles and local fixture responses. Set `SEMPU_APP` to the installation directory if the application is outside its default location.

```powershell
node test/host.cjs
node test/host.cjs --discovery-only --require-plan
node test/host.cjs --discovery-only --require-plan --scope-repair
```
