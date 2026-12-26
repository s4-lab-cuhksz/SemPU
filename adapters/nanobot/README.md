# Nanobot

Start with the [portable runner](portable/README.md) for `nanobot-ai==0.3.5`. It runs the host agent loop with frontier reporting, private item workspaces and delivery checks. The [GLM configuration](glm/) preserves the separate readiness-v3 integration.

## Offline checks

Run from `adapters/nanobot` on Linux or WSL. These checks require no API key.

```sh
python3 -B verify.py
python3 -B portable/tests/test_chat_meter.py
(cd glm && python3 -B -m unittest test_glm_gateway)
```

The [portable guide](portable/README.md) describes how to build a solver image and run a complete offline fixture. The [source manifest](portable/SOURCE-PROVENANCE.json) and [third-party notices](portable/NOTICE.md) identify the upstream components.

## Historical GLM profile

The glm directory holds the 11 runtime files pinned by the GLM-5.3 low phase-two delivery-v3 manifest, the GLM gateway and its protocol bridge. The historical 59-task result combines retained earlier trials with the V3 continuation. It cannot be attributed to a fresh 59-task V3 run.

* See [control turns](glm/control_turns.py), [frontier discovery](glm/frontier_handshake.py) and [delivery](glm/delivery_wave.py).
* The portable release (`cf89c0a`) uses a different `pilot_inside.py`. Keep each runner with its matching controller.
* [glm.example.json](portable/examples/glm.example.json) illustrates the GLM route. Configure actual rates and limits before live use. The legacy DeepSeek helper uses `SEMPU_DEEPSEEK_ENV` for its external credential file.

Task images, provider credentials and private experiment data are external.
