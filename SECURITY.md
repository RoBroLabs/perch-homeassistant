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

Perch can unlock one door, and only if you add its lock (coming in 0.2.0, not in the current release). Perch
unlocks only that lock, only within 2 minutes of a doorbell ring that has not been used yet, only from a TV you
allowed and only over your home network. It asks for the door PIN unless you turn the PIN off, and wrong PINs lock
it. Perch never locks the door again. If you do not add a lock, Perch cannot unlock anything itself.
Locks that need a code in Home Assistant are not supported. Perch refuses them and stores no lock codes.

The Perch app offers the unlock to parent profiles only, and asks for the Admin PIN unless it was typed in the last
5 minutes. Those checks are in the app: Home Assistant cannot see who is
holding the remote and does not trust what the TV says about it. The door PIN is the check Home Assistant makes.

If you turn the door PIN off, the app's Admin PIN is the only check on who is asking before the door opens, and it is
not asked for again within 5 minutes of being typed. Home Assistant then checks only the ring, the TV and the
network, so anyone who has stolen that TV's credential and is on your home network can unlock the door after a ring
with no PIN at all. Leave the door PIN on unless you accept that.

Scenes are separate, and none of these checks apply to them. A scene can contain anything, and a TV needs no PIN to run an allowed scene, so keep locks and door openers out of scenes allowed for TVs. A scene set as Movie night or Paused also runs by itself, with no PIN, when a film starts or resumes, or playback pauses.

All of this runs inside the Perch integration. It needs no script, automation or service outside it.

How Perch keeps pairing and the TV connection local, and the reverse-proxy caveat, are
described in the [security notes](docs/guide.md#security-notes).
