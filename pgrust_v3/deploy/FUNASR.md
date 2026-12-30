# FunASR release startup

The intended STT configuration for this release is the warm CPU FunASR service with the `worker-funasr.env` overlay. The generic `worker.env.example` stays compatible with existing deployments and is insufficient by itself for this selection. No service is enabled or started by provisioning. Existing running environments remain unchanged.

## Prepare offline dependencies

Use an installed Python environment with FunASR, PyTorch and their dependencies. Models and Python dependencies are external runtime prerequisites and are not bundled. Supply three trusted complete local snapshots for Paraformer, VAD and punctuation. Each needs `configuration.json`, `config.yaml` and `model.pt`. Startup fails on missing files or imports, with no model download, update or alternate engine.

Store models and the Python environment in paths readable by `autoreup-worker` outside `/home`, since the unit uses `ProtectHome=yes`. Keep the canonical artifact root identical in `funasr.env` and `worker.env`. The example uses `/srv/autoreup/artifacts`.

## Install the explicit profile

From `/opt/autoreup/pgrust_v3`, an operator can install the optional definitions with `sudo sh deploy/provision.sh worker-funasr`. This installs the FunASR unit and a worker drop-in. It only reloads systemd definitions. Existing env files are preserved.

Edit `/etc/autoreup/funasr.env` with the installed Python and snapshot paths, then explicitly set `PGRUST_FUNASR_ENABLED=1`. Review `/etc/autoreup/worker-funasr.env`, which clears `PGRUST_STT_BIN`, advertises `funasr_local` and uses `http://127.0.0.1:18181/stt`. Avoid explicit `--stt-bin` arguments. The overlay does not alter pools, GPU ordinals or TTS. TTS can keep port 18081. If the STT port changes, update both env files.

Activation is a separate operator action after validation. Starting `autoreup-workers.service` pulls in the warm service. Worker startup waits for ready FunASR identity, all three exact model paths, the canonical running-service artifact root and the benchmarked segmentation settings, bounded by `PGRUST_FUNASR_START_TIMEOUT` seconds. A mismatch fails immediately. This supplements the worker's own backend guard. A disabled or failed service never falls back to Sherpa.

The FunASR launcher replaces itself with the model process. Systemd owns its process group and terminates all members on stop, with a 130-second forced-stop deadline. The worker unit orders shutdown before its provider. Explicit provider stop also stops dependent workers. A provider crash can be restarted by systemd, while in-flight HTTP requests can fail. Review service health before restarting workers. Removing the opt-in requires removing the worker drop-in and reviewing the selected backend before a subsequent start.

## Resource and quality limits

One model process serves one inference at a time. Additional requests receive HTTP 429 without a server-side queue. `ncpu=2` and PyTorch interop threads of one are thread settings, without an OS CPU quota. The adapter preserves VAD, punctuation, sentence timestamps and `batch_size_s=30`. Missing sentence timestamps after recognition are errors. This backend still requires Python.

Worker cancellation cannot interrupt an already running PyTorch call. Its response is discarded if the client disconnects. Model loading has no internal cancellation deadline, while worker readiness has a bounded deadline and systemd can stop the provider. This loopback endpoint trusts local callers and only accepts WAV files inside the artifact root. It exposes STT and health only. Translation and TTS remain separate.

The fixed five-slot and six-slot example pools are separate isolated trial configurations. They are never selected by this profile. Throughput gains, multi-host artifacts and production capacity have not been established by the launcher unit tests.
