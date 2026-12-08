# Meeting effectiveness from badges, wristband, and video

## Intent

Each meeting is recorded by the speaker badges, an Empatica E4 wristband on one
participant, and a phone video. Every participant then fills out a short survey.
The goal is a model that predicts the meeting's effectiveness, and each person's
engagement, from features of those recordings, trained on the survey answers.

## Constraints

- About 10 to 15 meetings of roughly four people are expected over the next few
  months. That supports a small, regularized model on hand-built features, not a
  model that learns from raw streams.
- The phone videos have no audio track. Video features are visual only.
- Only the meeting's main person wears the E4, on purpose. Their badge is
  required in `meeting.json` and adds main-person speaking features.
- The E4 EDA channel was empty in every session so far; BVP comes from a
  community decoder and is not clinically validated.
- Clocks: legacy badge CSVs use naive PC-local receipt time; v2 raw CSVs use UTC
  from a device clock anchor; E4 and video events use Unix milliseconds from the
  phone. Phone and PC agreed within about 1 s on October 30, 2026.
- All recordings, surveys, and features are personal data and stay under
  git-ignored folders. Survey rows are keyed by badge ID, never by name.

## Approaches considered

- **A. Hand-built features into a small model (chosen).** Align streams in UTC,
  compute per-meeting and per-person features, fit a regularized linear model,
  evaluate leave-one-meeting-out. Works at this sample size and shows which
  signals matter.
- **B. A plus pretrained face and mouth features (MediaPipe).** Richer video
  signal, but a large dependency and a fixed camera framing. Deferred; it can be
  added later as extra feature columns.
- **End-to-end learning on raw streams.** Rejected: needs far more meetings.

## Design

A meeting is a folder with `meeting.json` listing its sources (badge CSV and its
timezone if naive, E4 folder, video, which badge wears the E4, optional video
regions per badge). Commands, all under `run.bat`:

- `meeting-init`: write `meeting.json` and `alignment.json` (UTC span of each
  stream, overlap, video start check, wrist-to-badge motion correlation).
- `meeting-video`: compute per-second motion energy for the whole frame and any
  configured regions into `video_motion.csv` (OpenCV, sampled at 5 fps).
- `survey`: a one-person-at-a-time form; each participant picks their badge and
  answers four 1 to 7 items, appended to `survey.csv`.
- `meeting-features`: per-meeting and per-person feature tables from the overlap
  window: speaking features from replayed badge labels, E4 heart rate and wrist
  motion, temperature change, and video motion.
- `meeting-train`: ridge regression for the meeting score (mean of items 1 to 3
  over participants) and the person score (item 4), leave-one-meeting-out, with a
  predict-the-training-mean baseline. Refuses fewer than three labeled meetings.

## Survey items

1. The meeting reached clear decisions or next steps.
2. Everyone had a chance to contribute.
3. The meeting was a good use of my time.
4. I was engaged during this meeting.

## Left to the builder / deferred

- Video frame pane in the viewer's past-run review (deferred to a follow-up).
- A phone version of the survey on the second-observer page (follow-up).
- Feature lists may grow; the model code takes whatever numeric columns exist.
