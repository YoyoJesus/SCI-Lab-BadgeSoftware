# Live speaker badge viewer

This native desktop viewer adapts the control and plotting approach from
`Nano33SenseRev2_SerialRealtime/realtime_viewer.py` to the new speaker firmware.
The old viewer is unchanged. This viewer uses BLE and the shared capture code;
it does not add a USB data stream to the speaker firmware.

## Run

From `TinyML_Speaker`:

```powershell
.\run.bat setup
.\run_viewer.bat
```

Matplotlib is the added plotting dependency. For a preview without a badge:

```powershell
.\run_viewer.bat --demo
```

The demo is explicitly labeled synthetic. It does not connect to BLE and cannot
validate sensor performance. The screenshots below use this mode.

## Record and monitor

1. Click **Scan BLE**, select the desired speaker badges, and verify their device
   identities against the physical wearers. Select up to nine badges (Ctrl or
   Shift for several). Windows Bluetooth adapters cap how many badges can be
   connected at once; the exact limit depends on the adapter.
2. Set an anonymous **Recording ID**, **Sample rate**, and **Send every** interval.
   These settings apply at recording start. Use the same ID for chunks of one
   session; use different IDs for independent sessions.
3. Click **Start recording**. Every received sample is saved into a new session
   folder under ignored `outputs/`. **Open session folder** locates the files.
   The **Link** column shows each badge as connected, reconnecting, or not
   connected. A badge that fails three connection attempts is skipped and named
   in the status line; the rest keep recording. A badge that drops reconnects on
   its own. Mark it Unknown in the observer panel while it is reconnecting.
4. Pick sensor charts from the **Charts** menu and adjust plot refresh or visible history as needed.
   Those controls affect drawing, not acquisition or CSV recording.
5. Click **Stop and save** to stop the badge, drain its buffer, and disconnect.
   Closing during a capture requests this same drain before the window exits.

The monitor shows measured rate from acquisition timestamps, preview row counts,
and new device drops relative to the first displayed row. Sample loss comes from
sequence gaps in the recorded stream. It updates after each completed 15-second
acquisition window and shows `High` at 10% loss or more. When recording stops,
`Total loss` shows the percentage over the full recording for each badge. Gaps
can only be counted when a later sample arrives.

Plot history is bounded to 12,000 rows per badge and thinned to about 2,000 points
per trace. If the display queue falls behind, a footer message reports skipped
preview batches; CSV recording happens before plot delivery. Sensor traces from different
badges share their estimated UTC acquisition timeline, rather than aligning
unrelated device uptimes.

While a recording runs, the speech score, local candidate, and hybrid model
charts and table columns are hidden, so neither the observer nor anyone glancing
at the screen sees what the badges detect. They appear once you stop, and in
past-run review. The candidate is the badge's estimate, not a reference annotation. `paper-rule` means no trained hybrid model is active. The optional
model-score chart has no valid score while the firmware reports -1.

## Make independent observer labels

The observer panel sits beside the live plots, so raw sensor data stays visible
while you annotate. The layout fits a normal window, so full screen is not required. Drag the divider to resize either side. While the panel is
open, the prediction charts and columns stay hidden, so labels stay independent
of the predictions they will be used to evaluate.

Start observing explicitly, then mark speaking, quiet (not speaking), or unknown for each
wearer. Multiple speakers are supported. The keyboard shortcuts are the same as
the standalone panel: 1–9 toggle speakers, 0 marks observed silence, and Space
pauses. Leaving the window pauses annotation and keeps that time unknown.
Finishing annotations does not stop badge capture.

Above the observer controls, type who is wearing each badge. The names are
saved only to `participants.md` in the session folder, as a badge, device, and
person table, and are rewritten on every edit. They never go into the raw CSV,
`reference.csv`, or `training.csv`, whose `Person_Name` column stays empty.
Names carry over to the next recording in the same viewer window. Keep
`participants.md` with the session folder; like the rest of `outputs/`, git
ignores it.

Labels are saved to `reference.csv` in the same session folder. Each change is
written immediately, and the current interval is checkpointed every 0.2 seconds.
A failed annotation save stops the observer panel without closing the live viewer.

After stopping the recording, click **Merge observer labels** to create
`training.csv`. The merge preserves unobserved time as unknown and excludes
200 ms around state boundaries. It refuses to overwrite an existing training
file. Train from multiple independently labeled sessions using the existing
`run.bat train` command. See [ground-truth timing and labeling guidance](GROUND_TRUTH.md).

![Live plots beside the observer panel with synthetic badge identities](docs/screenshots/viewer-annotating.png)

### Second observer

While the panel is open, the viewer also serves a page for a second observer,
who labels every badge independently in a browser on a phone or another
computer on the same network. On a computer the page uses the same keys as the
panel (1–9, 0, Space, Enter); on a phone, tap the buttons.
The link appears above the observer controls and includes a six-digit code
that changes every recording. Windows Firewall may ask to allow Python on
private networks the first time. Only use this on a network you trust; the
page is plain HTTP and the code is the only access check.

The PC timestamps each key press or click when it arrives, so both observers share one clock.
If that browser window loses focus (another window, tab, or app, or a locked
screen), or the page loses contact with the PC for 3 s, the second observer's
labels become unknown until they start again. The
session ends when the local panel finishes or the recording stops. Labels are
saved to `reference_observer2.csv`.

When the second observer labeled anything, **Merge observer labels** keeps only
the labels both observers agree on. Disagreements and time either observer
paused become unknown. It also writes `reference_consensus.csv` and
`observer_agreement.json`, and shows the agreement in the status line. If the
second observer never started, the merge uses `reference.csv` alone.

![Second observer page in a laptop browser with synthetic badge names](docs/screenshots/second-observer-page.png)

![Second observer page at phone width with synthetic badge names](docs/screenshots/second-observer-phone.png)

![Second observer link in the viewer's observer pane](docs/screenshots/viewer-second-observer.png)

## Review past runs

Click **Open past run** and pick a `*_raw.csv` file, either from a viewer session
folder or from the command-line receiver. Drag the slider to move through the
recording; **Visible seconds** sets the window width. If a `reference.csv` sits
in the same folder and contains Speaking or Quiet labels, an **Observer label**
chart appears and the side panel compares each badge's detections with those
labels. That comparison uses no boundary margin, so it can differ slightly from
`run.bat evaluate` on `training.csv`. Click **Back to live** or start a new
recording to leave review.

![Past run review on a single-badge bench recording](docs/screenshots/viewer-review.png)

## Validation and limits

A single-board GUI check scanned, connected, drew all four default plots, and
saved 6,118 samples over 30.585 seconds of acquisition time at 200 Hz. The raw
CSV and plot receiver contained the same number of rows, with zero sequence
gaps and zero new device drops. Stop/drain and a merge with no observed labels
completed; all merged rows correctly remained unknown.

Synthetic UI tests cover the demo, embedded observer lifecycle, prediction hiding during annotation, sub-second checkpoints,
reference-save failure, empty connection-error reporting, cross-badge plot
alignment, prediction hiding during recording, and past-run review with and without labels. This does not establish multi-board reliability, speaker accuracy,
or independent human annotation quality. Matplotlib on the current Python 3.9
environment emits third-party Pyparsing deprecation warnings; the checks pass.
