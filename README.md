# ovos-media-output-plugin-snapcast

A [Snapcast](https://github.com/badaix/snapcast) server's groups as the
house's speakers, for
[ovos-PHAL-plugin-media-output](https://github.com/emkay-voice/ovos-PHAL-plugin-media-output):
"play Kim Larsen in the kitchen" on the Snapcast clients there – a Pi with a
speaker, an old phone – in sync.

```
pip install ovos-media-output-plugin-snapcast
```

**Alpha.** Needs `ffmpeg`.

Each group with clients is an output, in the room its name says (name the
group "Stue" in Snapcast, or give it a room on the control panel's page
"Speakers"). To play, ffmpeg fetches the address and sends it, decoded, to a
tcp source on the server, and the group is switched to that source; stop
switches it back to what it played before. Pause holds ffmpeg.

## The server

Add a tcp source to `snapserver.conf`:

```ini
[stream]
source = tcp://0.0.0.0:4953?name=OVOS&mode=server
```

and set the server's address on the page "Speakers", or in the manager's
`plugins`:

```json
"plugins": {"snapcast": {"host": "192.168.1.20", "port": 1780, "stream_port": 4953, "stream": "OVOS"}}
```

One source, one thing playing: playing in a second group sends the new music
to both.

## Part of Emkay

Built for [Emkay](https://github.com/emkay-voice/emkay) Home, as plain OVOS.
