# Meeting effectiveness model

Combines the speaker badges, an Empatica E4 wristband on one participant, and a
phone video of each meeting, and trains a small model to predict how effective
participants rated the meeting. This is experimental: no meeting has survey
answers yet, so no prediction accuracy has been established. See the
[design notes](../docs/superpowers/specs/2026-12-08-meeting-effectiveness-design.md).

## 1. Link the recordings

Create one folder per meeting under the ignored `outputs/`:

```powershell
.\run.bat meeting-init outputs/meetings/2026-10-30 --badges "path\to\AllBadges_data_20261030_144447.csv" --badge-timezone America/New_York --e4 outputs/Productive_Discussion/20261031_034556
```

This writes `meeting.json`, listing the sources, and `alignment.json`, which
gives each source's UTC span, the window they share, and video header checks.
Legacy collector CSVs record PC local time without a timezone, so pass
`--badge-timezone`; v2 raw CSVs are already UTC. The video defaults to
`video.mp4` in the E4 folder.

The E4 recorder's folder names do not match local time; the files' Unix
timestamps are used instead. A video that was never finalized (no stop event)
is reported and skipped.

Only the meeting's main person wears the E4. Pass their badge with `--e4-badge`,
or set `e4.badge` in `meeting.json`; features refuse to run on a meeting with an
E4 folder and no main person. To help confirm it, wrist motion is correlated
with each badge's motion, and the wearer's badge usually stands out (on October
30, 2026, Badge01 at r = 0.39, the others below 0.18, best lag 0.4 s).

## 2. Video motion

```powershell
.\run.bat meeting-video outputs/meetings/2026-10-30
```

Writes `video_motion.csv`: per-second mean change between grayscale frames
sampled at 5 fps, from 0 to 1. The first frame's UTC time comes from the
recorder's video start callback, checked against the file's end time minus its
duration. To measure each person separately, add their area of the frame to
`video.regions` in `meeting.json` as `[x, y, width, height]` fractions, for
example `"Badge01": [0.0, 0.2, 0.3, 0.6]`, and rerun. The phone videos have no
audio track.

## 3. Post-meeting survey

```powershell
.\run.bat survey outputs/meetings/2026-10-30
```

Each participant picks the badge they wore and rates four statements from 1
(disagree) to 7 (agree). One person answers at a time; the form clears after
each submission and lists only badges that have not answered. Answers go to
`survey.csv`, keyed by badge, never by name.

To let everyone answer on their own phone right after the meeting, add `--phone`:

```powershell
.\run.bat survey outputs/meetings/2026-10-30 --phone
```

The laptop form opens as usual, with a QR code and link beside it. Phones on
the same network scan the code and fill in the same four statements. Anyone
whose phone can't connect answers on the laptop instead. Both write to the same
`survey.csv`, and a badge that has answered disappears from both lists within a
few seconds. A second submission for the same badge is rejected, not
overwritten. Closing the window stops the phone page.

The page uses port 8766 (change it with `--port`) and is plain HTTP. The link
includes a six-digit code that changes each run, which is the only access
check, so only use it on a network you trust. Windows Firewall must allow
inbound connections to Python on that port; on a managed PC, IT may need to add
the rule. Some campus Wi-Fi networks stop phones from reaching other devices.
If phones can't load the page, use the laptop form.

1. The meeting reached clear decisions or next steps.
2. Everyone had a chance to contribute.
3. The meeting was a good use of my time.
4. I was engaged during this meeting.

The meeting score is the mean of items 1 to 3 over participants; the person
score is item 4.

## 4. Features and model

```powershell
.\run.bat meeting-features outputs/meetings --output outputs/meeting_features
.\run.bat meeting-train outputs/meetings --output outputs/meeting_model.json
```

Pass one meeting folder or the parent folder holding them. Features cover the
time all sources share:

- **Badges**, from replayed 500 ms speaker labels: speaking fraction, turns and
  speaker switches per minute, mean turn length, Gini and entropy of speaking
  time, and per person speaking share, turns, mean sound, and badge motion.
  Wear badges pinned to shirts. The detector expects the wearer's speech to be
  several times louder than the room. On November 20, 2026, the badges were left
  on the table, and speech barely rose above silence, so a speaker was detected in
  0.6% of the meeting. `meeting-features` warns when a meeting falls below 10%;
  treat that meeting's speaking features as unreliable.
- **Main person**: their speaking share, turns per minute, and speaking share
  relative to the other participants' average.
- **E4**, for the main person: heart rate mean and spread and RMSSD from BVP peaks,
  wrist motion, and temperature change. BVP comes from a community decoder and
  is not clinically validated. EDA has been empty in every session so far.
- **Video**: motion mean, spread, and 90th percentile, plus per-person motion
  when regions are set.

`meeting-train` fits ridge regression on standardized features, with missing
values filled by the training median, and scores each meeting while it is held
out. It reports the mean absolute error next to a baseline that predicts the
training mean, and refuses to run with survey answers from fewer than three
meetings. With 10 to 15 meetings, trust the held-out error over the weights.

Validation performed: synthetic tests cover timezone conversion, E4 clock
anchoring, MP4 header parsing, unfinished videos, speaking features, heart rate,
the survey form, video motion per region, and the leave-one-meeting-out model.
The October 30, 2026 recording was linked, video motion computed (1,029 s of
video in about 45 s), and features extracted. No survey answers exist yet.
