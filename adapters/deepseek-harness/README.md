# DeepSeek Harness

For an existing Windows desktop session, start with the **[SemPU v0.2.9 desktop plugin](desktop-plugin/)**. The plugin builds from this checkout and uses the model configured in the session.

## Agent Team profiles

The [runtime](runtime/) snapshots target DSH Agent Team 0.2.1-rc.2. The [gateways](gateways/) directory contains the GLM transport and its metering helpers. The upstream host, study fixtures, task images and provider credentials are external.

Run the following from `adapters/deepseek-harness` on Linux. The first command verifies both profiles. The second materializes a complete snapshot into a new directory of your choice.

```sh
python3 -B runtime/assemble.py
python3 -B runtime/assemble.py mp-n --output /tmp/sempu-mp-n
python3 -B gateways/dsh-sp/semantic-eu2-control-recovery-glm/test_parent_gateway.py
```

Each profile has a [160-file manifest](runtime/mp-n/SHA256SUMS). The [c-ms](runtime/c-ms/) tree supplies the 154 shared files. The [mp-n](runtime/mp-n/) overlay supplies the six files specific to that profile. Use the assembled directory when running `mp-n`. To reproduce the other tree, pass `c-ms` with a different output path.

## Source map

| Component | Entry point |
| --- | --- |
| Control turns and recovery | [control-rounds.js](runtime/c-ms/m3-plugin/control-rounds.js) · [control-recovery.mjs](runtime/c-ms/m3-plugin/control-recovery.mjs) |
| Verification state | [verification-memo.mjs](runtime/c-ms/m3-plugin/verification-memo.mjs) |
| Host integration | [m3-runner](runtime/c-ms/m3-runner/) |
| GLM gateway | [parent_gateway.py](gateways/dsh-sp/semantic-eu2-control-recovery-glm/parent_gateway.py) |

To reproduce the historical GLM configuration, set `SEMPU_GLM_ENV` to a private file outside the checkout containing `HARNESS_MODEL=glm-5.3`, `HARNESS_THINKING_TYPE=enabled`, `HARNESS_REASONING_EFFORT=low` and `HARNESS_API_KEY`. The upstream model is GLM-5.3. The local Messages endpoint retains the compatibility name `deepseek-v4-pro`.

The [assembly script](runtime/assemble.py) verifies each profile against its original file manifest.
