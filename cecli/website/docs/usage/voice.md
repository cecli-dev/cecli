---
parent: Usage
nav_order: 100
description: Use your voice, not your hands
---

# Voice Mode

`/voice` records your microphone and transcribes your speech locally (on-device with [Moonshine AI's lightweight STT models](https://github.com/moonshine-ai/moonshine)), placing the transcript in the input field where you can edit it before submitting.

## How to use voice-to-code

Type `/voice` and press Enter to start recording. Speak, then press Enter again (or your configured submit key) to stop and transcribe.


## Auto-submit on end of speech

By default `/voice` waits for your stop key and places the transcript in the input field so you can edit it before submitting. To stop recording automatically after trailing silence and submit the final transcript, enable `voice_auto_submit` in your `agent-config`:

```yaml
agent-config:
  voice_auto_submit: true
```

Endpoint detection uses a conservative speech-onset threshold, a minimum speech duration, and a trailing-silence window. Partial transcripts are never submitted; only the finalized transcript is passed through the normal submit path. Manual stop and cancel still work, and if no endpoint is detected the transcript stays in the composer for editing as before.

In the TUI you can start a recording at any time by pressing `ctrl+r`.

## Voice in the desktop app

The desktop app has a microphone button next to **Send** and uses the same
`ctrl+r` shortcut. Press it to start recording, speak, then press it again to
stop and transcribe. Partial transcripts appear in the composer as you speak;
the final text can be edited before you send. Recording stops and inserts at the
current cursor position, so it can append to an existing draft or replace a
selection.

The shortcut follows the TUI config: set `tui-config.key_bindings.voice` in
your cecli config (the desktop mirrors it into `desktop.yml`), and both editors
use the new key. Audio is captured and transcribed inside the cecli process by
`sounddevice`/Moonshine, so the desktop app needs the same microphone setup as
the CLI described below. On macOS the app asks for microphone permission on
first use.

---

## Audio setup in WSL

If you run cecli from WSL (Windows Subsystem for Linux), `/voice` needs a little extra setup to reach your Windows microphone. WSLg bridges audio through PulseAudio, but `sounddevice` (via PortAudio) talks to ALSA, so we route ALSA through Pulse to WSLg's `RDPSource`. On a native Linux or Windows install this isn't needed.

1. **Check the Windows mic.** Verify your microphone is set as the **default input device** (Settings → System → Sound → Input) and that apps may access it (Settings → Privacy & security → Microphone).

2. **Install PortAudio and the ALSA → Pulse plugin plus the PulseAudio utilities.**

   - Fedora:

       ```bash
       sudo dnf install -y portaudio alsa-utils pulseaudio-utils alsa-plugins-pulseaudio
       ```

   - Debian / Ubuntu:

       ```bash
       sudo apt install -y libportaudio2 alsa-utils pulseaudio-utils libasound2-plugins
       ```


> **After installing PortAudio**, close and reopen your terminal (or restart WSL) so
> `sounddevice` picks up the newly installed PortAudio library — a running Python
> process keeps whichever PortAudio it loaded first. Also make sure Windows grants
> microphone access to WSLg (Settings → Privacy & security → Microphone →
> *allow desktop apps* / "Windows Subsystem for Linux").

3. **Route ALSA through PulseAudio.** Create `~/.asoundrc`:

   ```bash
   printf 'pcm.!default { type pulse }\nctl.!default { type pulse }\n' > ~/.asoundrc
   ```

4. **Verify the mic is captured** (optional). Speak while this runs for a couple of seconds; an RMS well above `0` means WSLg is forwarding your mic:

   ```bash
   PULSE_SERVER=unix:/mnt/wslg/PulseServer \
   parec -d RDPSource --format=s16le --rate=44100 --channels=1 | \
     head -c 176400 | \
     python3 -c "import sys, numpy as np; a=np.frombuffer(sys.stdin.buffer.read(), np.int16)/32768.0; print('RMS', round(float(np.sqrt(np.mean(a**2))),4))"
   ```

Once this is in place, `/voice` records from your Windows microphone and transcribes it on-device with [Moonshine AI's models](https://github.com/moonshine-ai/moonshine).
