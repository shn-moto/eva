# Renderer profiles

DLNA can start a film on a TV and stop it, and nothing more: there is no "close your player". Some TVs
stay on their black player screen after Stop until their own remote's Back is pressed. How to press it
is different on every platform, so it is not in the code: a profile here says how to recognise a device
by what it publishes about itself, and how to drive its own remote.

A renderer no profile matches gets plain DLNA (play, our pause, seek by restart, volume, stop) and
nothing else. To support another TV, add a profile; no code change.

Where: `services/music/renderers/*.json` (shipped, universal), and the hub's settings dir
`~/eva-data/media/renderers/*.json` (`/settings/renderers` in the container). A file there replaces the
shipped file with the same name. The first profile, by file name, whose `match` fits wins.

Check what a TV says and which profile it got: `GET :8904/dlna/profile` (`?renderer=<description url>`
for another one). Press a key by hand: `GET :8904/dlna/key?name=back`.

## Format

```json
{
  "name": "shown in logs",
  "about": "free text: which devices, where the protocol comes from",
  "match": {"<fact>": "<regex>", ...},
  "remote": {
    "base": "dial",                        // the URL starts at the device's DIAL Application-URL
    "path": "vr/remote",                   //   ... plus this
    "url": "http://{host}:1925/key",       // or a fixed URL instead of base/path ({host} filled in)
    "method": "POST",
    "content_type": "application/xml",
    "body": "<remote><key code=\"{code}\"/></remote>"   // {code}: the key's code, {key}: its name
  },
  "keys": {"back": 1010, "home": 1048, ...},
  "after_stop": ["back"],                  // pressed a second after our Stop and after a film's end
  "after_play": ["volume_up", "dlna:unmute"], // once the film has played 2 s after each start (10 s at most)
  "after_app_exit": ["exit"]               // when the TV's YouTube app closes (DIAL state watched): back to an input
}
```

`after_stop` / `after_play` list steps: a key name from `keys`, or a plain DLNA action that needs no
remote - `dlna:unmute` (SetMute 0, harmless when not muted), `dlna:volume_nudge` (unmute, volume +1
and back: a TV that starts a stream silent until its volume is touched).

`match`: every listed fact must match its regex (case-insensitive). Facts, all read from the device:

| fact | from |
|---|---|
| `host` | the renderer's address |
| `dmr` | its whole DLNA description (dmr.xml) |
| `friendlyName`, `manufacturer`, `modelName`, `modelNumber`, `modelDescription` | fields of that description |
| `dial_dd` | its DIAL device description, if it answers an SSDP search for DIAL |
| `dial_apps` | the DIAL `Application-URL` header |
| `dial_model` | `modelName` of the DIAL description |

Match on what identifies the platform (a namespace, a manufacturer string), not on one model, so a
profile keeps working for its siblings. Ports are never written in a profile when the device names
them itself (DIAL): they change across reboots.
