# Source and third-party attribution

- Nanobot is installed as `nanobot-ai==0.3.5`. Its upstream copyright and MIT license are in [Nanobot-MIT.txt](LICENSES/Nanobot-MIT.txt). The package uses Nanobot's public distribution as a dependency.
- `sp/agent_runtime_demo` comes from the Capstone SemanticParallel project at `109a65444b3d4884fe92ec9e1c543b85df34e95d`, under `experiments/handshake_speculation_v1_report_gate_v1/runtime/src`. The source tree did not supply a separate license notice for those files. [SemanticParallel](https://github.com/xi474/SemanticParallel/tree/109a65444b3d4884fe92ec9e1c543b85df34e95d/experiments/handshake_speculation_v1_report_gate_v1/runtime/src)
- `runtime/` is the Capstone Nanobot SP `codex-offer-component-readiness-v3` solver. `host/` and `run_cell.py` provide the portable metering and isolated launch path. Exact solver and controller file hashes are in [SOURCE-PROVENANCE.json](SOURCE-PROVENANCE.json).
