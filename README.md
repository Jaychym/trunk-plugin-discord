# Discord calls for Trunk Recorder Pro

Version 0.1.1 — experimental native API v1 plugin, implemented as a Python 3.9+ executable using only the standard library. No external Python packages or separate systemd service required. Tested against simulated protocol events, not a live recorder. Designed for Trunk Recorder Pro 0.5.1 and Whisper sidecar JSON; compatibility is not yet confirmed on that release.

## Installation on Debian/Linux

1. Copy the `discord` executable to a persistent location on the recorder host, e.g. `~/trunk-plugin-discord/discord`, and run `chmod 755 ~/trunk-plugin-discord/discord`.
2. Check `~/trunk-plugin-discord/discord --describe`. It must print one manifest object. Use **Plugins → Add from a file…** to add the executable on the recorder host. If your version only offers an upload dialog, choose the local copy of the executable, not the source ZIP. Check `trunk-pro plugin --help` if the UI differs.
3. On the plugin's global settings, leave **Dry run** on and set the Discord webhook locally (never commit it). On the SYSTEM-A system's plugin settings, enable **Forward this system** and leave talkgroups empty for all. Leave SYSTEM-B disabled. Save. Leave the old forwarder and archives on during dry-run validation.
4. Watch plugin logs for `Dry run: SYSTEM-A/...; transcript=True audio=True`. Verify enough calls have both transcript and audio; adjust the Whisper wait if needed. Default 30 seconds, maximum 300. Missing transcripts are skipped by default. The dry run never sends messages or marks calls as sent.
5. Stop the old forwarder: `systemctl --user stop scanner-discord`. Turn dry run off, save, and verify live delivery in a private Discord channel. If this fails, turn dry run back on or disable the plugin and restart the old forwarder.
6. Only after live delivery works, disable Keep M4A and Keep call JSON in the recorder archive settings, verify again, and disable the old service (`systemctl --user disable scanner-discord`). Keep the existing cleanup timer initially; some Whisper versions may leave transcript sidecars, and the timer is independent of recorder acknowledgements.

## Settings

Global: default webhook (secret), dry run, transcript timeout, require nonempty transcript, audio attachment, minimum duration, and worker count (1–8). Per system: explicit opt-in, optional override webhook, talkgroup IDs or inclusive numeric ranges. Empty talkgroup list means all. Supports one webhook per system in this version. Only configured Discord HTTPS webhook hosts are accepted; redirects are refused; no mention notifications, and encrypted/decrypted calls are skipped. Use a private channel, and share only calls you are authorized to redistribute.

## How it works

The recorder launches the executable and sends `hello` and `call.concluded` over JSON lines. A bounded worker queue waits for the exact call's `.transcript.json` (not a filesystem scan), prefers M4A with WAV fallback, and posts a Discord embed with audio when available. It returns `call.result` for each accepted call, including filtered calls, allowing the recorder to clean up according to archive settings. It uses the original path key; no deletion is performed by the plugin itself. HTTP 429, network failures, 408 and 5xx receive bounded retries. The persistent plugin data directory holds a SQLite ledger of successful deliveries (seven-day pruning on startup). Discord has no reliable webhook idempotency guarantee: a lost response or crash between sending and recording success can still cause duplicates. Pending work is not persisted; stopping the plugin or exhausting the queue can lose calls. Audio larger than 8 MiB is omitted. Transcript text is truncated for Discord limits. The current implementation does not report queue metrics or implement per-talkgroup channel overrides. The host's file-retention behavior and Whisper sidecar lifecycle must be verified in a real installation before disabling archives.

## Testing

```sh
python3 -m unittest -v test_discord.py
./discord --describe
```

Tests use synthetic calls and mocked HTTP, never real webhook credentials. GitHub Actions runs them on Linux and macOS. Windows packaging, Rust SDK migration, signed/attested release artifacts and official registry submission are future work, not included in v0.1.0.

## References

- https://www.trunkrecorder.pro/developer/plugins/writing-plugins/
- https://www.trunkrecorder.pro/developer/plugins/protocol/
- https://www.trunkrecorder.pro/developer/plugins/events/
- https://github.com/connorjfarrell/trunk-plugin-whisper

## Discord pacing (v0.1.1)

A global minimum interval of 2.2 seconds between POST attempts (configurable upward to 60 seconds) limits this plugin instance to at most about 27 requests/minute. Discord's response headers can impose longer cooldowns. The first successful response for each webhook/limit and every 429 log safe numeric rate-limit headers, never the webhook URL. Rate-limit responses have a separate 20-attempt budget and a 180-second sender deadline; transient network/server errors have five attempts. This is conservative aggregate pacing, not a persistent pending queue or per-webhook scheduler. If incoming calls exceed outgoing capacity, filter calls or use a future batching implementation; the existing bounded in-memory queue can still overflow. Restarting the plugin still abandons pending calls. Stop the old forwarder before live delivery.
