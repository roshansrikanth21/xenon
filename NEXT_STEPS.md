# Xenon - development checklist

**Full history, decisions, branch index and the manual test plan live in
[`DESIGN.md`](DESIGN.md). That file is append-only: never overwrite it.**

## The original checklist

- [x] **P0 - Speech-driven system audio ducking (revised).** While the user is
      talking, lower or pause whatever other apps are playing (music, browser,
      games); track the whole utterance from first word to last, then restore
      every app's exact previous level. TTS barge-in ducking included.
- [x] **P1 - Smart form-field suggestions.** Click a text field, read what it
      is, suggest 2-3 non-sensitive variations in a pop-up. Never auto-fill;
      clicking a suggestion fills it. Secrets return nothing.
- [x] **1 - 3D Core page.** WebGL polish: load progress, click/fullscreen,
      state-driven glow and motion.
- [ ] **2 - Hand control / Holo.** Gesture engine and media pause/resume are
      implemented; **real-hand webcam test still needed (requires the user).**
- [x] **3 - Voice quality.** Whisper model/latency controls, SAPI voice
      selection, background warm-up, push-to-talk fallbacks.
- [x] **4 - Orb visuals.** Notch fold/unfold, idle "alive" breathing,
      ultrawide placement.
- [x] **5 - Music widget polish.** Lyrics/follow-the-singing were already
      present; visible-by-default overlay added. Not re-verified live.
- [x] **6 - Smarter navigation + gestures.** `xenon goto` known folders by
      voice; gesture pause/resume was already wired in Holo. Not re-verified
      live.
- [x] **7 - Custom wake word + UI rename (lowest priority).** `XENON_NAME=Rose`
      renames wake word, orb, notch, tray and 3D core.

## Added while finishing the work

- [x] **Merge all seven feature branches into `main`** and run the combined
      suite (1126 passed, 1 skipped).
- [x] **Real-hardware verifier.** `xenon verify [--speak|--mic|--duck|--all]`
      exercises the actual SAPI, microphone, pycaw and UI Automation.
- [x] **Microphone light bar.** A proximity bar in the folded notch and under
      the open orb follows live mic volume (`XENON_MIC_BAR=off` disables it).
- [x] **Voice-loop CPU fix.** One mic read, one numpy RMS per frame, plus a
      guard against broken streams spinning hot.
- [x] **Audio device settings.** `xenon audio` shows and changes the microphone
      and SAPI speaker, persists them in `%APPDATA%\xenon\audio.json`, and
      `xenon audio --settings` opens a picker with a real test. The same two
      pickers are in the Music widget settings, Audio tab.
- [x] **Packaging.** `xenon` console entry point, package data for Holo and
      the models, and `scripts\install.ps1` (venv + extras + check + optional
      start at sign-in). Voice already starts with the orb (`--no-voice` /
      `XENON_VOICE_AUTO=0` to opt out). A single-file `.exe` is not planned:
      faster-whisper and the UIA stack make it huge and fragile.
- [ ] **Noisy-room VAD / mic-in-the-loop latency.** The tools exist now:
      `xenon verify --noise` (15 s of room sound through the real endpointer,
      counts false utterances) and `xenon verify --latency` (Xenon speaks, the
      mic hears it: endpoint and speech-to-text times). **Needs a run by the
      user**: on 2026-12-03 the Realtek mic array delivered pure silence (muted
      or Windows mic access off), so nothing could be measured.
- [x] **Docs refresh.** README tray/hotkey lines corrected; the shared fixture
      layer exists (`tests/fixtures.py`) and TODO is ticked.
- [ ] **Rotate the Groq key** that was pasted into chat earlier.

## Xenon Holo (hand-gesture holograms, `/holo`)

Done: four modes (Xenon core, XR-7 reactor, Periodic Lab, Shards), the
Holo-Explorer gesture set, throw, cues, hand rings, occlusion, Bohr model,
ionic crystals, camera retry, slow-quality offer. Tested on real hand photos
through the real MediaPipe tracker. A 70-agent audit (2026-11-15) confirmed 53
open items. The top ones:

- [x] **Security: no-key polling.** Holo opened without a key polls `/api/status`
      with an empty key and trips the global auth limiter for every client.
- [x] **Stable hand identity.** `hands.js` keys state by MediaPipe array index, so
      when one hand leaves, the other inherits its pinch or fist and a held
      object drops. Key by handedness, as the original does.
- [x] **Per-hand pinch target.** `main.js` shares one `pinchTarget`/`dragging`,
      so a second hand can steal a drag.
- [x] **Table drops 1.25 units** every time it is shown again (`table.js`).
      Fixed (from the stash), plus per-tile count badges for atoms in the tray.
- [x] **Palm flip:** add a neutral band, a 100 ms hold and a 0.8 s quick-flip
      window, and ignore a hand that has just appeared.
- [x] **Twist** also rotates the reactor you are holding. Explode should follow
      the hands continuously (fist accordion, twist dial).
- [x] **Shards:** fist-move is 2.6x too fast (scaled parent). Cards are
      double-escaped. The live refresh overwrites other cards.
- [x] **Shell:** settings don't persist; dim is a toggle, not a slider; changing
      quality doesn't reopen the camera; restartTracking can die silently;
      inference runs even without a new video frame. (Also: paintSettings no
      longer relabels card buttons; quality shows `AUTO (HIGH)`.)
- [x] **Parity extras:** reactor stats panel, slot tether and snap flash,
      two-hand grip (move with the midpoint, turn with the angle, scale with
      the spread; the reactor keeps two fists for its explode accordion).
- [ ] **Forearm/elbow panel** (MediaPipe pose tracking at HIGH quality). Not
      started: a second model on a laptop already at ~95% RAM needs measuring.
- [ ] **Live webcam session** by the user, including the palm-up flip, the
      twist dial and fist accordion on the reactor, and two-hand pinch/resize.
      These were checked in simulation and in the browser without a camera.

The full list with evidence is in the audit output. The fix workflow script
`holo-fix-audit` groups the items by file. Rerun it to apply them.

## Agentic upgrade (2026-11-09 plan)

Done before: safety core (`gate.py`, approval cards, untrusted wrapping),
model routing (`router.py`), desktop bridge (`desktop.py`), OCR/vision fallback.

- [x] **Speech quality pass 2:**
  - Whisper vocabulary prompt (apps, contacts, top artists, `vocabulary.txt`),
    loop and non-speech guards, and quiet-audio lift.
  - `xenon verify --stt-bench`: WER 7.3% to 1.9% clean and 9.9% to 6.3% noisy.
  - Kokoro neural voice with sentence streaming, live volume and fast stop.
  - Speech text cleanup before speaking.
- [ ] **Speech, needs you:**
  - Fix the mic (it records pure zeros), then try the real voice loop and
    `verify --noise/--latency`.
  - Add names to `%APPDATA%\xenon\vocabulary.txt`.
  - Optional: Whisper `small.en` and the CUDA libraries for the GPU (both were
    declined for now).
- [x] **Gmail** (official API, personal account): read by voice/CLI, send
      from the orb through a card and `gate.commit_email`.
- [ ] **Gmail live setup by the user:** create the Desktop OAuth client, then
      `xenon gmail login --client-file <json>` and try "check my email".
- [ ] **WhatsApp** via UI Automation behind the same card + gate.
- [x] **Claude duet**: `claude -p` delegation with session resume; a usage limit
      parks the job and Xenon says continue after the reset (headless), or asks on a
      card before typing continue into Claude Desktop (window read by UIA/OCR).
- [ ] **Claude duet live check of a real limit**: wait for an actual limit message and
      confirm the reset parse on both paths; "Open in Claude" for new prompts is still open.
- [ ] **Desktop agent loop**, **tutor / guide mode**, **outer agent**.

