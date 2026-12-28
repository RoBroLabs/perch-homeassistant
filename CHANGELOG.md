# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.2.0] - 2026-12-28

Restart Home Assistant after updating. Paired TVs, rooms and options are kept. Needs a Perch app version that supports the new features.

### Added
- Unlock the door: after a ring, a parent can unlock one door from an allowed TV. The admin adds the lock; with no lock added, Perch cannot unlock anything itself. Checks, in order: unlocking on, TV allowed (none by default), no lockout, a ring in the last 2 minutes not used yet, the door PIN. The PIN (6 to 12 digits, kept only as a salted scrypt hash) is on by default and can be turned off; the app's Admin PIN is then the only check on who is asking. The parents-only rule and the Admin PIN are in the Perch app. Locks that need a code in Home Assistant are not supported, and no lock codes are stored. Home network only. One ring unlocks once; a restart forgets the ring. Perch only unlocks, it never locks the door again. Three wrong PINs lock it for 15 minutes, then 1 hour, then switch it off until the admin switches it on again; lockouts survive a restart. Every request is a logbook entry naming the TV, and each time Perch asks the lock to unlock, and each lockout, tells the phones the admin picked. If no phone is picked, unlocks and lockouts send no phone message. Every request is still in the logbook. The TV seals the PIN to the connection, so it is safe over plain http. It all runs inside the integration, with no script or automation outside it.
- Tell my phone: the TV can ask Perch to tell the household's phones that a request is ready to watch. The admin picks the phones; the wording is fixed; the title's name is included only if the admin allows it. Once per title, 10 an hour per TV and 30 an hour in all.
- Protocol: new `perch/unlock` command, its seal, door MAC and reply MAC (`protocol/README.md`, `protocol/vectors/unlock.json`), `doors` in the manifest and `ring_id` on the doorbell event. New `perch/notify` command and `notify_available` in the manifest. The protocol number stays 1, and a 0.1.x app keeps working.

### Removed
- The script let-in, before it was ever released: the let-in script option, its PIN and `perch/let_in`. `perch/let_in` answers `not_supported_yet`, as in 0.1.2, and `let_in_available` in the manifest is always false.

### Fixed
- A slow or hung light integration no longer holds up every TV: the mood engine gives up on a light or scene call after 10 seconds. A restore that did not finish keeps its saved state and is tried again at the next stop.
- Light changes are sent to the TV in one push, gathered over 0.2 seconds, and the TV's scope is no longer rebuilt for every push.
- Two rooms that share a light used by a Movie night or Paused scene no longer overwrite each other's saved light state.
- Damaged entries in the saved room data are ignored, with one log line.

### Changed
- Documentation: the developer notes now say how the code is laid out.
- Documentation: manual install uses the latest release, HACS wording reflects the default list, a release checklist was added, internal notes were trimmed, and the safety wording now says what Perch can do with a lock and what an allowed scene can do.
- Documentation: the release policy allows a one-off documents-only security correction straight to `main`.
- Protocol copy brought up to date with the Perch app: example `invalid_format` and `unavailable` errors for `perch/unlock`, and the `perch/let_in` note now says the script let-in has been removed.
- Documentation: update, door lock and downgrade steps were added. Going back to 0.1.2 keeps TVs paired, but saving **Configure** there removes the door and **Tell my phone** settings.
- Code tidy-up: an unused credential check and unused imports were removed. No change in behaviour.

## [0.1.2] - 2026-11-17

### Removed
- Camera events from Frigate, and the picture and clip links that went with them. They relied on the Frigate integration's private data rather than anything it exposes publicly, so they could break on any Frigate update. The TV is now told events are unavailable. Live views, snapshots and the doorbell are unchanged.

## [0.1.1] - 2026-11-16

### Changed
- The HACS page is now a short guide for users, with the Perch logo, status badges and an Open in HACS button. The full guide moved to `docs/guide.md`.

## [0.1.0] - 2026-11-16

First early release.

### Added
- Pairing a TV with a 6-digit code shown on the screen, plus a four-word check. No Home Assistant token is stored on the TV. Pairing works only on the home network and is refused through Home Assistant Cloud.
- A private endpoint for the TV, with a credential per TV that Home Assistant stores only as a hash. The credential works for Perch only, and removing a TV's device revokes it at once.
- Options for cameras, a doorbell trigger and camera, scenes, the Movie night and Paused scenes, the restore timeout (5 to 60 minutes, default 15), pairing attempts (3 to 10, default 5) and an opt-in switch for Home Assistant Cloud.
- Per-TV scope: each TV has a room and optional extra rooms, and sees only the lights, scenes and cameras you allowed for it.
- Light and scene control from the TV, limited to that TV's scope.
- Moods: dimming for films (10 %) and episodes (35 %), a pause level (50 %) or scenes, only after sunset. Lights are restored at the end, a hand-changed light is left alone, two TVs in one room share the room, a restart mid-film still restores, and "skip tonight" is supported.
- Doorbell alerts from a `binary_sensor` or `event` entity, with an optional camera.
- Camera snapshots and live views for any Home Assistant camera, through short-lived links.
- Today's camera events from the official Frigate integration (version 5), with pictures and clips served through short-lived links. Frigate's address and credentials never reach the TV, and Kids profiles get no events.
- Brand icon, HACS metadata and a continuous-integration test run.

### Security
- Pairing and the TV's connection accept only local addresses by default. Pairing is always refused through Home Assistant Cloud.
- Rate limits on pairing requests, pairing status checks and TV connections, with a block that grows on repeated abuse.
- Rate limits check the overall limit before tracking a new address, count global IPv6 sources per /64 and track at most 1,024 addresses, so rotating addresses cannot grow memory without bound or slip past the per-address limit.
- Tests prove the local-only check behind a reverse proxy: with `use_x_forwarded_for` and `trusted_proxies` set, a public visitor is refused and a local one is allowed.

### Known limits
- New Frigate events are not pushed to the TV yet. The TV fetches them when asked.
- The companion does not enforce Perch profile (Kids) rules on lights, scenes, playback moods, camera snapshots, live views or the doorbell. The Perch app does. The one refusal the companion makes is camera events for a Kids profile, based on the profile the TV reports.
