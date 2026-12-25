# Handover: what the Perch app must mirror for companion 0.2.0

For unlocking the door after a doorbell ring, and telling my phone when a request is
ready. `protocol/` is a copy of the app's protocol (see
[protocol-source.md](protocol-source.md)) and is the contract. The protocol number stays `1`.
`auth_ok.companion_version` is `0.2.0` from this release.

## 1. Unlock

`protocol/README.md`, "Unlock", with `vectors/unlock.json` and the `unlock.*` fixtures.

Companion choices the app will see:

- `doors` is left out on a Home Assistant Cloud connection, when this TV is not allowed,
  when unlocking is off and while a PIN lockout runs. A `manifest` push follows a change
  to the options, the allow-list or a lockout.
- A lock that reports a `code_format` is treated as needing a code, even if Home Assistant
  holds a default code for it.
- `lock_state` is `unlocked` only when the lock reports `unlocked`.
- A lock whose name is over 64 characters is not offered.

`perch/let_in` is withdrawn: the companion answers `not_supported_yet` and
`let_in_available` is always false.

## 2. Manifest fields

- `notify_available` (bool, optional): true when a request notice would be sent. Missing
  means false.

## 3. `perch/notify`

Request `{id, type: "perch/notify", kind: "request_ready", title_id, title_name?}`.
`title_id`: 1 to 128 of `A-Z a-z 0-9 . _ : / -`, stable per title (for example `plex:<ratingKey>`
or `tmdb:movie:<id>`); used only to tell each title once. `title_name`: optional, 1 to 200
characters; the companion includes it only if the admin allows names.

Result `{sent, refusal}`: `sent: true`; or `not_set_up`, `already_sent`, `rate_limited`
(10 an hour per TV, 30 in all). Error `unavailable` means no phone took it; the app may try
the same title later. The app sends it only when `notify_available` is true, from the
household automation the parent switched on (DECISIONS.md, "Phone notice"), and never
names a service. User-facing wording says "your phone".
