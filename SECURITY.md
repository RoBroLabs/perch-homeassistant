# Security policy

## Supported versions

Only the latest release of Perch for Home Assistant gets security fixes.

## Reporting a problem

Please report security problems privately through
[Report a vulnerability](https://github.com/RoBroLabs/perch-homeassistant/security/advisories/new)
on the Security tab. Do not open a public issue.

Include what you found, how to reproduce it, and the versions of Perch for Home Assistant
and Home Assistant you used. You will get a reply within a few days, and a fix or a plan
before any details are made public.

Perch never uses a lock itself, but a scene or script you allow can open a door. A scene you choose does whatever
it contains, so keep locks and door openers out of the scenes your TVs may run. A scene set as Movie night or Paused also runs by itself, with no PIN, when a film starts or resumes, or playback pauses.

Let-in is coming in 0.2.0 and is not in the current release. From 0.2.0, let-in runs only
the script the admin chose, only on TVs the admin allowed, only within 2 minutes of a ring
and with the let-in PIN. Wrong PINs lock it.

How Perch keeps pairing and the TV connection local, and the reverse-proxy caveat, are
described in the [security notes](docs/guide.md#security-notes).
