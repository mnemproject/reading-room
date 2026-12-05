# Studio on a Meta Quest

Studio (`/studio`) has a WebGL view that can enter **WebXR `immersive-vr`**. A headset reaches it through the
room's **Set up a headset** screen (`/headset`, also linked from the home page and from Studio). Every step there
is a click you make; the room does nothing on its own.

**Status:** the VR view was checked in a desktop browser through its "walk in 3D" fallback, which draws the same
scene. The headset listener was checked end to end from a second browser tab: pairing, Studio through the listener,
removing the device, and switching it off. **None of it has been run on a Quest.**

## What a headset can reach

The room's own API reads every archive, mints identities and signs chain writes with your key, and has no login.
A headset never reaches it. It talks only to a **separate, read-only listener** (`readingroom/headset.py`):

- **Off by default, and off after every restart** unless you tick "keep on".
- **Read only, by construction.** It serves Studio's page and scripts, and forwards only the `GET` reads Studio
  makes: archives, holdings, feed, a book's listing, record, history, introduction, and media. Nothing that writes,
  stages, signs, mints or reads keys is reachable; the tests enumerate every route the room mounts to prove it.
- **Only the books you tick**, and the archive list, holdings and feed are filtered to them. Account addresses in
  anything it passes on are shortened to their first 8 characters.
- **Only paired devices.** A six-digit code (shown on the room, valid five minutes, five tries, one device each)
  gives a device a random token in an HttpOnly, SameSite=Strict cookie; the room keeps only its SHA-256. Removing a
  device revokes it on its next request.

## Recommended: a USB cable

The listener stays on `127.0.0.1`, and the headset reaches it through `adb reverse` at `http://localhost:<port>`,
which is already a secure context for WebXR. No certificate, nothing on the network.

Your steps:

1. **Developer mode on the Quest:** in the Meta Horizon phone app, *Devices › your headset › Headset settings ›
   Developer mode*. Meta asks you to create or join a developer organisation first.
2. **adb on the Mac:**

   ```bash
   brew install --cask android-platform-tools
   ```

3. Plug the Quest in, put it on, and allow USB debugging for this computer.
4. On the room: open **Set up a headset**, choose **USB cable**, tick the books to share, and press **Switch on**.
   The screen shows the forward to run, for example:

   ```bash
   adb reverse tcp:8460 tcp:8460
   ```

5. Press **Show a pairing code**. On the headset, open `http://localhost:8460/pair` and enter the code.
6. The headset's check page reports back. When the screen shows all ticks, it says **Your headset is set up**.
   Open Studio on the headset and press **enter VR**.

## Wi-Fi (only after the certificate is on the headset)

The listener binds to this computer's **private** network address (never a public one) while it is on,
and serves https for its own `<name>.local` from the room's certificate authority.

- **The authority is name-constrained.** Its certificate carries a CRITICAL `nameConstraints` extension: it can only
  vouch for `.local`, `.localhost` and loopback. If its key were stolen, it could not be used to impersonate a real
  website, provided the headset's browser enforces name constraints. Chromium does, and the Quest Browser is
  Chromium-based, but this is **not verified on a Quest**.
- **Put the certificate on over USB, never over Wi-Fi.** Anyone on a Wi-Fi network can answer for a `.local` name,
  so a certificate fetched that way proves nothing. The listener does not serve it. The setup screen shows the
  `adb push` command and the fingerprint to check on the headset before you trust it.
- **Pair only after the certificate is trusted.** If the headset's browser ever warns about the listener's
  certificate, stop: do not continue past the warning, and do not type the code.
- **Unverified on a Quest:** whether its browser resolves `.local` names over mDNS, and whether your Quest version
  offers a setting to install a CA certificate. If either fails, use the USB cable.

## Limits that remain

- In USB mode the cookie is sent to any `localhost` port the headset's browser opens; cookies are not scoped by
  port. Do not run other local web servers on the headset while it is paired.
- Removing a device, or switching the listener off, refuses every new request at once; a media stream that is
  already playing runs to its end.
- Wi-Fi mode binds a private address only, never a public one; a VPN that uses a private range can still be chosen.
  The setup screen shows the address before you switch on.
- In Wi-Fi mode nothing stops someone who continues past a certificate warning from typing the code; the steps
  say to stop there.
- Anything else running on the headset (not only its browser) can reach the listener while it is on, as anything
  on this Mac can reach the room itself.

## Not tested on a headset

Entering the immersive session; the controller rays, teleport, snap turn and thumbstick walk; the tablet on the left
controller or tracked hand; video and audio inside the session; the Wi-Fi certificate route.
