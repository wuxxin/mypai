# Local Speech-to-Text Management Guide

`local-speech-to-text.sh` manages a persistent `whisper-server` instance for speech-to-text (STT) transcription. It serves an OpenAI-compatible audio transcription endpoint, enabling local, private voice processing.

- **Source Code**: [GitHub - ggerganov/whisper.cpp](https://github.com/ggerganov/whisper.cpp)
- **Arch/AUR Package**:

  - `whisper.cpp` (AUR, standard source package)
  - `whisper.cpp-git` (AUR, latest git source build)
  - `whisper.cpp-git-ggml-hip` (private package `libggml-git-hip` in repo https://github.com/wuxxin/aur-packages )

## Usage

| Command | Description |
|---|---|
| `install [--no-start] [--new-config]` | Sets up the service, generates default configuration env file (does not start if `--no-start` is specified, force overwrites with defaults if `--new-config` is specified). |
| `uninstall` | Stops and removes the service. |
| `edit` | Edit model selection and server parameters. |
| `logs [args...]` | View the transcription server output. Pass `-f` to tail/follow. Supports any `journalctl` options. |
| `exec [--env KEY=VAL]*` | Run `whisper-server` as a transient systemd user service with identical GPU sandbox settings. |
| `run [--env KEY=VAL]* <cmd>` | Run a custom command inside the speech-to-text sandbox environment. |
| `shell [--env KEY=VAL]*` | Spawn an interactive shell in the speech sandbox (useful for manual testing). |
| `test` | Run API validation tests (downloads jfk.wav and verifies transcription). |

### In-Memory Environment Overrides

The `exec`, `run`, and `shell` subcommands support a repeatable `--env KEY=VALUE` parameter. When passed, these parameters:

1. Override the values loaded from the `.env` configuration file on disk.
2. Are exported in the local shell environment in-memory for foreground execution.
3. Are dynamically passed to `systemd-run` via `--setenv=KEY=VALUE` for transient background runs in systemd.

These overrides are kept transient, keeping the main `.env` configuration file untouched. For example, to run the server temporarily on CPU without changing your permanent configuration:
```bash
./local-speech-to-text.sh exec --env LSTT_NO_GPU=true
```

## Architecture

The service runs `whisper-server` which loads a GGML Whisper model and exposes a REST API. By default, it runs with Flash Attention and audio transcoding enabled.

### Endpoints (all on port 20090)

| Endpoint | Purpose |
|---|---|
| `/v1/audio/transcriptions` | OpenAI-compatible audio transcription API (POST multipart/form-data) |
| `/health` | Server health check endpoint |

### Configuration Files

| File | Purpose |
|---|---|
| `~/.config/systemd/user/local-speech-to-text.env` | Model path, port, host, and thread configuration |
| `~/.config/systemd/user/local-speech-to-text.service` | Auto-generated systemd unit |


## Supported Languages

The default Whisper model (`ggml-large-v3-turbo`) supports transcribing and auto-detecting the following languages (using standard ISO 639-1 codes):

| Code | Language | Code | Language | Code | Language | Code | Language |
|---|---|---|---|---|---|---|---|
| `af` | Afrikaans | `el` | Greek | `kn` | Kannada | `ro` | Romanian |
| `ar` | Arabic | `en` | English | `ko` | Korean | `ru` | Russian |
| `az` | Azerbaijani | `es` | Spanish | `lt` | Lithuanian | `sk` | Slovak |
| `be` | Belarusian | `et` | Estonian | `lv` | Latvian | `sl` | Slovenian |
| `bg` | Bulgarian | `fa` | Persian | `mk` | Macedonian | `sr` | Serbian |
| `bs` | Bosnian | `fi` | Finnish | `mr` | Marathi | `sv` | Swedish |
| `ca` | Catalan | `fr` | French | `ms` | Malay | `sw` | Swahili |
| `cs` | Czech | `gl` | Galician | `ne` | Nepali | `ta` | Tamil |
| `cy` | Welsh | `he` | Hebrew | `nl` | Dutch | `th` | Thai |
| `da` | Danish | `hi` | Hindi | `no` | Norwegian | `tl` | Tagalog |
| `de` | German | `hr` | Croatian | `pl` | Polish | `tr` | Turkish |
| `id` | Indonesian | `hu` | Hungarian | `pt` | Portuguese | `uk` | Ukrainian |
| `is` | Icelandic | `hy` | Armenian | `ur` | Urdu | `vi` | Vietnamese |
| `it` | Italian | `ja` | Japanese | `zh` | Chinese | `kk` | Kazakh |

*(Note: While other low-resource languages may also be transcribed, this list represents languages with high-to-medium transcription accuracy and reliability).*

### Default Language Detection/Selection

By default, the service uses automatic language detection. You can configure the target language using the `LSTT_LANG` environment variable. Run `./local-speech-to-text.sh edit` (or edit `~/.config/systemd/user/local-speech-to-text.env` directly) and configure the language:

```bash
# Spoken language ('auto' for auto-detect, or a language code like 'en', 'de', 'fr')
# LSTT_LANG="auto"
```


## Supported Audio Input Formats

Since the service runs `whisper-server` with the `--convert` flag enabled by default in `assistants/local-speech-to-text.sh`, it leverages system-installed `ffmpeg` to dynamically transcode incoming audio files to the format expected by the whisper inference engine (16-bit PCM WAV, 16kHz, mono/stereo).

Consequently, any audio format or container that can be demuxed and decoded by your host's `ffmpeg` installation is supported as an input format. This includes:

- **MP3** (`.mp3`)
- **AAC / MPEG-4 Audio** (`.aac`, `.m4a`, `.mp4`)
- **Ogg / Vorbis / Opus** (`.ogg`, `.opus`)
- **FLAC** (`.flac`)
- **WAV / PCM** (`.wav`) (standardized to 16kHz during transcoding if not already)
- **WebM / Matroska** (`.webm`, `.mka`, `.mkv`)
- **Other formats** (such as WMA, AIFF, AMR, and others supported by the host's `ffmpeg` decoders)

### Under the Hood: Transcoding Command

When an audio file is uploaded to the server, it is temporarily stored and converted using the following `ffmpeg` call:

```bash
ffmpeg -i "<input_file>" -y -ar 16000 -ac <channels> -c:a pcm_s16le "<output_file>.wav" 2>&1
```

> [!NOTE]
> Make sure `ffmpeg` is installed and available in the system's `PATH`. If running within the systemd sandbox, the service configures `BindPaths=%h` to ensure that any temporary files generated during transcoding can be written to the allowed directories in the home sandbox.


### Switching between GPU and CPU Inference

By default, the service runs the speech-to-text transcription engine on the GPU for maximum speed. If GPU resources are constrained, it can be run on the CPU instead.

To run the service on the CPU or GPU, run `./local-speech-to-text.sh edit` (or edit `~/.config/systemd/user/local-speech-to-text.env` directly) and change the `LSTT_NO_GPU` parameter:

```bash
# For CPU execution (uncomment to enable)
LSTT_NO_GPU=true

# For GPU execution (default, commented out)
# LSTT_NO_GPU=true
```

### Backend Device Selection (Dynamic Backend Loading)

When using a combined backend build (such as `whisper.cpp-git-ggml-hip`), the service supports dynamic loading of different acceleration backends (CPU, OpenBLAS, Vulkan, and HIP/ROCm) at runtime. 

You can configure the target device using the `LSTT_DEVICE` environment variable. Run `./local-speech-to-text.sh edit` (or edit `~/.config/systemd/user/local-speech-to-text.env` directly) and configure the device:

```bash
# GPU/CPU backend device to use (e.g. hip, vulkan, cpu, openblas)
# By default, whisper-server automatically selects the best available device.
# To force a specific backend device, uncomment one of the options below:
# LSTT_DEVICE="hip"
# LSTT_DEVICE="vulkan"
# LSTT_DEVICE="cpu"
# LSTT_DEVICE="openblas"
```


## Implementation & Security Considerations

### Centralized Sandboxing Configuration
All systemd security and namespace options are centralized in the `get_shared_options` function within the control script. This ensures that the persistent background service (`local-speech-to-text.service`) and any transient runs (`exec` / `shell` commands) run with identical sandbox profiles, preventing configuration drift.

### ROCm / GPU Access
Because `whisper-server` requires direct access to GPU device nodes:

- `PrivateDevices=no` is set in the systemd unit.
- Access to `/dev/dri` and `/dev/kfd` is mandatory.
- The user must be in the `render` and `video` groups.

### Filesystem and Data Access
- **Models**: Read-write access to `/data/public/machine-learning` is configured (required to read the GGML model).
- **Sandboxing**: Uses `ProtectSystem=strict`.
- **Audio Conversion**: The server automatically transcodes input audio files (e.g. MP3, AAC, FLAC) to the required format (16kHz WAV) using `ffmpeg`. Therefore, the script configures `BindPaths=%h` to allow the server to write transient temporary transcoded files in the home directory sandbox.
- **Isolation**: The home directory (`%h` / `$HOME`) is bind-mounted, and system paths are kept read-only.

### Configuration & Ports
- **Default Port**: `20090`
- **Configuration File**: Environment parameters are stored in `~/.config/systemd/user/local-speech-to-text.env`.

## Verification & Test Results

The speech-to-text service can be validated using the built-in test command:

```bash
./assistants/local-speech-to-text.sh test
```

This command downloads a test sample (`jfk.wav`), sends it to the running speech-to-text server, and verifies that the transcription succeeds and contains expected keywords.

### Benchmarking Mode

To benchmark transcription latency and throughput using a 45-second famous speech audio sample (President William McKinley's 1896 campaign address), run:

```bash
# Run speech-to-text benchmark (defaults to 10 runs)
./assistants/local-speech-to-text.sh test --benchmark

# Run speech-to-text benchmark for multiple repeats to compute cumulative averages (e.g. 5 runs)
./assistants/local-speech-to-text.sh test --benchmark --repeat 5
```

This will automatically locate `speech-to-text.ogg` in the models directory or download it to `/tmp/speech-to-text.ogg` if the models directory is read-only.

