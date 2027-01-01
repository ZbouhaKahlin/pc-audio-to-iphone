# Goals

Nothing here is agreed yet.

## Proposed

**The one goal:** with AirPods on, a game on the PC feels as if they were plugged into it.

| Goal | Today | Target | How it is measured |
|---|---|---|---|
| The sound reaches the ear soon | not measured on an iPhone yet; about 200 ms expected | under 120 ms, which needs Game Mode to work | `measure_ear.py`, one AirPod at the PC's microphone, phone in its usual place |
| The part before Bluetooth stays small | about 25 ms (2026-12-31, page in Chrome, recorded home WiFi) | 25 ms or less | sum of the table "Where the delay comes from" in `README.md` |
| No dropouts | 0 ms of silence per minute on the recorded WiFi (2027-01-01) | none heard in an hour of playing | `node verify_player.mjs`, then an hour of real use |
| Somebody new hears sound without help | not measured yet | 5 minutes from the download | one person who does not know the project, watched, no hints |

**May not get worse:** it stays free, the phone needs no app, sound stays full quality
unless chosen otherwise, and nothing stays behind on the PC.
