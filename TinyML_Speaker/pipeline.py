"""Paper-derived local detection, hybrid tree export, and PC collection."""
import argparse
import asyncio
import csv
from collections import Counter, deque
from datetime import datetime, timezone
import hashlib
import json
import math
import re
from pathlib import Path
import time
from typing import Callable, Optional
from threading import Event

import numpy as np
import pandas as pd
from sklearn.tree import DecisionTreeClassifier

ROOT = Path(__file__).resolve().parent
SERVICE = 'e8310001-65d2-4b11-91e0-87f64f931c82'
CHARACTERISTIC = 'e8310002-65d2-4b11-91e0-87f64f931c82'
CONNECT_ATTEMPTS = 3
DEFAULT_BADGE_NAME = 'SCI Speaker v2'
RETRY_SECONDS = 2.0
LOUDNESS_FLOOR = 8.0
SPEAKING_FRACTION = .5
MIN_SPEAKING_BINS = 2
FEATURES = ['norm_sound', 'norm_accel', 'presence_margin', 'Gyro_Magnitude',
            'Mag_Magnitude', 'Temperature', 'Humidity', 'Pressure', 'Proximity']
FIELDS = ['seq', 'device_ms', 'Sound_Level', 'Acceleration', 'norm_sound',
          'norm_accel', 'presence_margin', 'speech_score', 'model_score',
          'ready', 'paper_candidate', 'candidate', 'Gyro_Magnitude', 'Mag_Magnitude',
          'Temperature', 'Humidity', 'Pressure', 'Proximity', 'late_samples']


class Detector:
    """10 Hz causal reference of the firmware's paper-derived local rule."""
    def __init__(self) -> None:
        self.sound: deque[float] = deque(maxlen=600)
        self.accel: deque[float] = deque(maxlen=600)

    def update(self, sound: float, accel: float) -> Optional[dict[str, float]]:
        if not math.isfinite(sound) or not math.isfinite(accel) or min(sound, accel) < 0:
            self.sound.clear()
            self.accel.clear()
            raise ValueError('Sound and acceleration must be finite and nonnegative')
        self.sound.append(sound)
        self.accel.append(accel)
        if len(self.sound) < 10:
            return None
        s25, s45, s75 = np.quantile(self.sound, [.25, .45, .75])
        a25, a75 = np.quantile(self.accel, [.25, .75])
        spread = max(s75 - s25, 1)
        ns = (sound - s25) / spread
        na = (accel - a25) / max(a75 - a25, 1)
        margin = (np.mean(list(self.sound)[-10:]) - s45) / spread
        score = ns + 1.2 * np.clip(na, 0, 2.5)
        return {'norm_sound': float(ns), 'norm_accel': float(na),
                'presence_margin': float(margin), 'score': float(score),
                'candidate': bool(sound >= LOUDNESS_FLOOR * max(s25, 1) and score >= .75
                                  and (margin > 0 or score >= 3.5))}


def vote_winner(winners: list[Optional[str]]) -> Optional[str]:
    counts = Counter(w for w in winners if w is not None)
    if not counts:
        return None
    winner, count = counts.most_common(1)[0]
    return winner if count >= 3 else None


def decode_line(line: str) -> dict:
    parts = line.strip().split(',')
    if len(parts) != len(FIELDS) + 1 or parts[0] != 'S':
        raise ValueError('Invalid v1 sensor row')
    numbers = [float(p) for p in parts[1:]]
    return validate_row(dict(zip(FIELDS, numbers)))


def validate_row(row: dict) -> dict:
    if not all(math.isfinite(v) for v in row.values()):
        raise ValueError('Nonfinite sensor data')
    for field in ['seq', 'device_ms', 'late_samples']:
        if row[field] < 0 or int(row[field]) != row[field]:
            raise ValueError('Invalid counter')
        row[field] = int(row[field])
    if row['Sound_Level'] < 0 or row['Acceleration'] < 0:
        raise ValueError('Negative sensor reading')
    for field in ['ready', 'paper_candidate', 'candidate']:
        if row[field] not in (0, 1):
            raise ValueError('Invalid flag')
        row[field] = bool(row[field])
    if not (row['model_score'] == -1 or 0 <= row['model_score'] <= 1):
        raise ValueError('Invalid model score')
    if not row['ready'] and row['candidate']:
        raise ValueError('Candidate during warmup')
    return row


def group_split(y: np.ndarray, groups: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    from sklearn.model_selection import GroupShuffleSplit
    if len(set(groups)) < 2 or set(y) != {0, 1}:
        raise ValueError('Need at least two recording groups and both labels')
    for train, test in GroupShuffleSplit(n_splits=100, test_size=.25, random_state=17).split(y, y, groups):
        if set(y[train]) == {0, 1} and set(y[test]) == {0, 1}:
            return train, test
    raise ValueError('Both labels must occur in training and held-out recordings')


def export_tree(model: DecisionTreeClassifier, path: Path, model_id: str) -> None:
    tree = model.tree_
    lines = ['#pragma once', f'#define SPEAKER_MODEL_ID "{model_id}"',
             'inline float wearerModel(const float *x) {']

    def emit(node: int, indent: str) -> None:
        if tree.children_left[node] == -1:
            values = tree.value[node][0]
            probability = float(values[1] / values.sum())
            lines.append(f'{indent}return {probability:.9f}f;')
            return
        lines.append(f'{indent}if (x[{tree.feature[node]}] <= {tree.threshold[node]:.9f}f) {{')
        emit(int(tree.children_left[node]), indent + '  ')
        lines.append(f'{indent}}} else {{')
        emit(int(tree.children_right[node]), indent + '  ')
        lines.append(f'{indent}}}')

    emit(0, '  ')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('\n'.join(lines + ['}', '']), encoding='utf-8')


def train(args: argparse.Namespace) -> None:
    import pandas as pd
    from sklearn.metrics import classification_report, confusion_matrix
    from sklearn.tree import DecisionTreeClassifier
    if args.label == 'auto_activity_label' and not args.allow_pseudo_labels:
        raise ValueError('Auto labels require --allow-pseudo-labels; this measures agreement only')
    frames = []
    hashes = []
    for source in args.csv:
        frame = pd.read_csv(source)
        missing = set(FEATURES + [args.label, 'Recording_ID']) - set(frame.columns)
        if missing:
            raise ValueError(f'Missing columns: {sorted(missing)}. Use new firmware recordings and labels.')
        hashes.append(hashlib.sha256(Path(source).read_bytes()).hexdigest())
        frames.append(frame)
    data = pd.concat(frames, ignore_index=True)
    known = data[args.label].isin(['active', 'not_active'])
    skipped = int((~known).sum())
    data = data[known].copy()
    if data['Recording_ID'].isna().any() or data['Recording_ID'].astype(str).str.strip().eq('').any():
        raise ValueError('Recording_ID cannot be blank')
    if 'ready' in data:
        data = data[data['ready'].isin([1, True])]
    x = data[FEATURES].to_numpy(dtype=np.float32)
    if not np.isfinite(x).all():
        raise ValueError('Missing/nonfinite features; do not impute unavailable sensors silently')
    if (data[['Gyro_Magnitude', 'Mag_Magnitude', 'Humidity', 'Pressure', 'Proximity']] < 0).any().any():
        raise ValueError('Unavailable sensor features (-1); collect readings from functioning sensors')
    y = (data[args.label] == 'active').to_numpy(dtype=int)
    groups = data['Recording_ID'].astype(str).to_numpy()
    fit, test = group_split(y, groups)
    model = DecisionTreeClassifier(max_depth=4, min_samples_leaf=10, class_weight='balanced', random_state=17)
    model.fit(x[fit], y[fit])
    prediction = (model.predict_proba(x[test])[:, 1] >= .6).astype(int)
    sound_only_model = DecisionTreeClassifier(max_depth=4, min_samples_leaf=10, class_weight='balanced', random_state=17)
    sound_only_model.fit(x[fit, :3], y[fit])
    local_prediction = (sound_only_model.predict_proba(x[test, :3])[:, 1] >= .6).astype(int)
    paper_scores = x[test, 0] + 1.2 * np.clip(x[test, 1], 0, 2.5)
    paper_prediction = ((paper_scores >= .75) & ((x[test, 2] > 0) | (paper_scores >= 3.5))).astype(int)
    identity = hashlib.sha256((''.join(hashes) + args.label + json.dumps(FEATURES)
                               + model.tree_.threshold.tobytes().hex()
                               + model.tree_.value.tobytes().hex()).encode()).hexdigest()[:16]
    report = {'model_id': identity, 'features': FEATURES, 'source_sha256': hashes,
              'label': args.label, 'pseudo_labels': args.label == 'auto_activity_label',
              'unknown_rows_skipped': skipped, 'train_rows': len(fit), 'test_rows': len(test),
              'train_group_count': len(set(groups[fit])), 'test_group_count': len(set(groups[test])),
              'confusion_matrix': confusion_matrix(y[test], prediction).tolist(),
              'classification_report': classification_report(y[test], prediction, output_dict=True, zero_division=0),
              'decision_threshold': .6,
              'paper_rule_report': classification_report(y[test], paper_prediction, output_dict=True, zero_division=0),
              'paper_features_ml_report': classification_report(y[test], local_prediction, output_dict=True, zero_division=0),
              'note': 'Recording-held-out evaluation; participant independence is not established. Exported model uses training groups only.'}
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    export_tree(model, ROOT / 'firmware/SpeakerBadge/model.h', identity)
    (output / 'evaluation.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps(report, indent=2))
    print('Exported model.h. Rebuild and upload firmware to activate hybrid detection.')


def label_frame(frame: pd.DataFrame, *, speaking_fraction: float = SPEAKING_FRACTION,
                min_speaking_bins: int = MIN_SPEAKING_BINS, centered_vote: bool = True) -> pd.DataFrame:
    """Pick a speaker per 500 ms bin, optionally applying the paper's centered vote.

    A badge must meet the flagged sample fraction and minimum run length.
    The eligible badge with the highest flagged score wins the bin.
    """
    import pandas as pd
    frame = frame.copy()
    frame['Timestamp'] = pd.to_datetime(frame['Timestamp'], utc=True, format='ISO8601')
    frame['time_bin'] = frame['Timestamp'].dt.floor('500ms')
    flagged = frame['candidate'].isin([1, True])
    per_bin = frame.assign(flagged=flagged, score=frame['speech_score'].where(flagged)).groupby(
        ['Badge_Name', 'time_bin']).agg(flagged=('flagged', 'mean'), score=('score', 'max'))
    bins = sorted(frame['time_bin'].unique())
    speaking = (per_bin['flagged'] >= speaking_fraction).unstack(0, fill_value=False).reindex(bins, fill_value=False)
    runs = (speaking != speaking.shift()).cumsum()
    lengths = speaking.apply(lambda column: column.groupby(runs[column.name]).transform('size'))
    speaking &= lengths >= min_speaking_bins
    scores = per_bin['score'].unstack(0).reindex(bins).where(speaking)
    winners = {tick: row.idxmax() for tick, row in scores.iterrows() if row.notna().any()}
    if centered_vote:
        winners = {tick: vote_winner([winners.get(t) for t in bins[max(0, i - 2):i + 3]])
                   for i, tick in enumerate(bins)}
    frame['auto_speaker'] = frame['time_bin'].map(winners).fillna('no_speaker')
    frame['auto_activity_label'] = np.where(frame['Badge_Name'] == frame['auto_speaker'], 'active', 'not_active')
    return frame


def replay(args: argparse.Namespace, *, speaking_fraction: float = SPEAKING_FRACTION,
           min_speaking_bins: int = MIN_SPEAKING_BINS, centered_vote: bool = True) -> None:
    import pandas as pd
    frame = pd.read_csv(args.csv)
    required = {'Timestamp', 'Badge_Name', 'Sound_Level', 'Acceleration'}
    if not required <= set(frame):
        raise ValueError(f'Required columns: {sorted(required)}')
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    timing = dict(speaking_fraction=speaking_fraction, min_speaking_bins=min_speaking_bins,
                  centered_vote=centered_vote)
    stored = set(FIELDS) <= set(frame)
    replay_frame(frame, **timing).to_csv(output, index=False, mode='x')
    if stored:
        print(f'Wrote {output} from stored badge candidates.')
    else:
        print(f'Wrote {output}; causal adaptation, not an exact historical reproduction.')


def replay_frame(frame: pd.DataFrame, **timing) -> pd.DataFrame:
    """Label speakers, using stored badge candidates when present, otherwise the causal detector."""
    if set(FIELDS) <= set(frame):
        return label_frame(frame, **timing)
    frame = frame.copy()
    frame['Timestamp'] = pd.to_datetime(frame['Timestamp'], utc=True, format='ISO8601')
    result = []
    for _, group in frame.groupby('Badge_Name'):
        detector = Detector()
        last = None
        for _, row in group.sort_values('Timestamp').iterrows():
            tick = row['Timestamp']
            if last is not None and (tick - last).total_seconds() < .1:
                continue
            if last is not None and (tick - last).total_seconds() > .25:
                detector = Detector()
            last = tick
            values = detector.update(float(row['Sound_Level']), float(row['Acceleration']))
            row = row.to_dict()
            row.update(values or {'norm_sound': 0, 'norm_accel': 0, 'presence_margin': 0, 'score': 0, 'candidate': False})
            row['speech_score'] = row.pop('score')
            row['ready'] = values is not None
            result.append(row)
    if not result:
        raise ValueError('No readings to replay')
    return label_frame(pd.DataFrame(result), **timing)


def badge_ids(names: list[Optional[str]]) -> list[str]:
    """Use names flashed onto badges as IDs; number unnamed or duplicate badges by position."""
    ids: list[str] = []
    for index, name in enumerate(names, 1):
        flashed = name and name != DEFAULT_BADGE_NAME and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', name)
        if flashed and names.count(name) > 1:
            print(f'Several badges advertise {name}; flash each with a unique -Name')
        candidate = name if flashed and names.count(name) == 1 else f'badge_{index:02d}'
        while candidate in ids:
            candidate += '_x'
        ids.append(candidate)
    return ids


class CaptureHealth:
    """Track sequence gaps in saved rows independently of the plot queue."""

    def __init__(self) -> None:
        self.received = self.missing = 0
        self.window_received = self.window_missing = 0
        self.window_start: Optional[int] = None
        self.recent_loss: Optional[float] = None

    @property
    def session_loss(self) -> Optional[float]:
        total = self.received + self.missing
        return self.missing / total if total else None

    def add(self, rows: list[dict]) -> None:
        for row in rows:
            tick, gap = row['device_ms'], row['seq_gap']
            self.received += 1
            self.missing += gap
            self.window_received += 1
            self.window_missing += gap
            if self.window_start is None:
                self.window_start = tick
            if (tick - self.window_start) & 0xFFFFFFFF >= 15000:
                self.recent_loss = self.window_missing / (self.window_received + self.window_missing)
                self.window_start = tick
                self.window_received = self.window_missing = 0


async def receive(args: argparse.Namespace, on_event: Optional[Callable[[str, dict], None]] = None,
                  stop_event: Optional[Event] = None) -> None:
    from bleak import BleakClient, BleakScanner
    from transport import BulkSession, CONTROL
    import pandas as pd
    discovered = await BleakScanner.discover(timeout=8, service_uuids=[SERVICE])
    if args.scan:
        for device in discovered:
            print(device.address, device.name)
        return
    devices = sorted((d for d in discovered if not args.address or d.address in args.address),
                     key=lambda d: (d.name or '', d.address))
    if not devices:
        raise ValueError('No matching badges advertising the new service')
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    raw_path = output / f'{stamp}_raw.csv'
    sessions: dict[str, BulkSession] = {}
    health: dict[str, CaptureHealth] = {}
    controlled: dict[str, BleakClient] = {}
    errors: list[str] = []
    clients: dict[str, BleakClient] = {}
    reconnecting: dict[str, asyncio.Task] = {}
    sample_count = 0
    device_map = {}
    def emit(kind: str, payload: dict) -> None:
        if on_event:
            on_event(kind, payload)
    with raw_path.open('x', newline='', encoding='utf-8') as handle:
        columns = ['Timestamp', 'Arrival_Timestamp', 'Clock_Source', 'Badge_Name', 'Person_Name',
                   'Recording_ID', 'model_id', 'RSSI', 'seq_gap'] + FIELDS
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        emit('session', {'raw_path': str(raw_path), 'recording_id': args.recording_id})

        def on_data(badge: str, data: bytearray) -> None:
            nonlocal sample_count
            if errors:
                return
            try:
                received = sessions[badge].feed(bytes(data), datetime.now(timezone.utc))
                for row in received:
                    row.update(Badge_Name=badge, Person_Name='', Recording_ID=args.recording_id, RSSI='')
                    writer.writerow(row)
                    sample_count += 1
                handle.flush()
                if received:
                    if badge not in health:
                        health[badge] = CaptureHealth()
                    tracker = health[badge]
                    previous_loss = tracker.recent_loss
                    tracker.add(received)
                    if tracker.recent_loss != previous_loss:
                        emit('capture_health', {'badge': badge, 'loss': tracker.recent_loss})
                    emit('samples', {'badge': badge, 'rows': received})
            except (ValueError, OSError) as error:
                errors.append(f'{badge}: {error}')

        async def configure(badge: str, client: BleakClient, first: bool) -> None:
            await client.start_notify(CHARACTERISTIC, lambda _, data, badge=badge: on_data(badge, data))
            if not client.services.get_characteristic(CONTROL):
                print(f'{badge}: legacy firmware; timestamps are BLE arrival times, rate settings unavailable')
                return
            controlled[badge] = client
            # A reconnecting badge keeps sampling at its configured rate; only refresh its clock anchor.
            commands = [f'RATE {args.rate}\n', f'SEND {round(args.send_seconds * 1000)}\n'] if first else []
            for command in commands:
                await client.write_gatt_char(CONTROL, command.encode('ascii'), response=True)
            sessions[badge].clock = None
            sessions[badge].text = ''
            command = f'CLOCK {time.time_ns() // 1000000}\n'
            await client.write_gatt_char(CONTROL, command.encode('ascii'), response=True)
            deadline = time.monotonic() + 5
            while sessions[badge].clock is None and time.monotonic() < deadline:
                if errors:
                    raise ValueError(errors[0])
                await asyncio.sleep(.02)
            if sessions[badge].clock is None:
                raise ConnectionError(f'{badge}: clock handshake timed out')

        async def connect(badge: str, device, first: bool) -> bool:
            for attempt in range(1, CONNECT_ATTEMPTS + 1):
                client = BleakClient(device)
                try:
                    print(f'{badge}: connecting to {device.address} (attempt {attempt}/{CONNECT_ATTEMPTS})')
                    await client.connect()
                    await configure(badge, client, first)
                    clients[badge] = client
                    return True
                except Exception as error:
                    if errors:
                        raise
                    print(f'{badge}: connection attempt failed: {type(error).__name__}: {error}')
                    if client.is_connected:
                        await client.disconnect()
                    if attempt < CONNECT_ATTEMPTS:
                        await asyncio.sleep(RETRY_SECONDS)
            return False

        async def reconnect(badge: str, device) -> None:
            while not (stop_event and stop_event.is_set()):
                if await connect(badge, device, first=False):
                    emit('link', {'badge': badge, 'state': 'connected'})
                    return
                await asyncio.sleep(RETRY_SECONDS)

        try:
            failed = []
            for badge, device in zip(badge_ids([d.name for d in devices]), devices):
                device_map[badge] = device.address
                sessions[badge] = BulkSession()
                if not await connect(badge, device, first=True):
                    failed.append(badge)
                    del sessions[badge]
                    controlled.pop(badge, None)
            if not sessions:
                raise ConnectionError('Could not connect to any selected badge')
            if failed:
                print(f'Not connected after {CONNECT_ATTEMPTS} attempts: {", ".join(failed)}')
            print(f'Recording scalar readings to {raw_path} for {args.seconds:g} seconds')
            emit('connected', {'badges': list(sessions), 'devices': device_map, 'failed': failed})
            addresses = {badge: device for badge, device in zip(device_map, devices)}
            started = time.monotonic()
            while time.monotonic() - started < args.seconds and not (stop_event and stop_event.is_set()):
                if errors:
                    raise ValueError(errors[0])
                for badge, client in clients.items():
                    task = reconnecting.get(badge)
                    if task and task.done():
                        task.result()
                        del reconnecting[badge]
                    elif not client.is_connected and not task:
                        print(f'{badge}: disconnected; reconnecting while other badges keep recording')
                        emit('link', {'badge': badge, 'state': 'reconnecting'})
                        reconnecting[badge] = asyncio.create_task(reconnect(badge, addresses[badge]))
                await asyncio.sleep(.2)
        finally:
            for task in reconnecting.values():
                task.cancel()
            await asyncio.gather(*reconnecting.values(), return_exceptions=True)
            try:
                live = {badge: client for badge, client in controlled.items() if client.is_connected}
                if not errors:
                    for badge in set(controlled) - set(live):
                        print(f'{badge}: disconnected at stop; its buffered samples were not drained')
                    for client in live.values():
                        await client.write_gatt_char(CONTROL, b'STOP\n', response=True)
                    deadline = time.monotonic() + 15
                    while any(not sessions[badge].complete for badge in live):
                        if errors:
                            raise ValueError(errors[0])
                        if time.monotonic() >= deadline or any(not client.is_connected for client in live.values()):
                            raise ConnectionError('Final bulk drain failed; received raw rows preserved')
                        await asyncio.sleep(.05)
            finally:
                await asyncio.gather(*(client.disconnect() for client in clients.values() if client.is_connected),
                                     return_exceptions=True)
                if sample_count and not args.raw_only:
                    labeled = raw_path.with_name(f'{stamp}_labeled.csv')
                    label_frame(pd.read_csv(raw_path)).to_csv(labeled, index=False)
                    print(f'Labeled CSV: {labeled}')
                print(f'Saved {sample_count} samples')
                emit('finished', {'raw_path': str(raw_path), 'samples': sample_count,
                                  'loss': {badge: tracker.session_loss for badge, tracker in health.items()}})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    replay_parser = commands.add_parser('replay', help='Replay paper-derived causal rules on an existing CSV')
    replay_parser.add_argument('csv')
    replay_parser.add_argument('--output', default=str(ROOT / 'outputs/replay.csv'))
    replay_parser.add_argument('--speaking-fraction', type=float, default=SPEAKING_FRACTION,
                               help='Minimum flagged fraction in a 500 ms bin (default: %(default)s)')
    replay_parser.add_argument('--min-speaking-bins', type=int, default=MIN_SPEAKING_BINS,
                               help='Minimum number of speaking bins in a run (default: %(default)s)')
    replay_parser.add_argument('--no-centered-vote', action='store_true',
                               help='Use the per-bin winner without the centered five-bin vote')
    train_parser = commands.add_parser('train', help='Train and export hybrid sensor tree')
    train_parser.add_argument('csv', nargs='+')
    train_parser.add_argument('--label', choices=['activity_label', 'auto_activity_label'], default='activity_label')
    train_parser.add_argument('--allow-pseudo-labels', action='store_true')
    train_parser.add_argument('--output', default=str(ROOT / 'outputs/model'))
    receiver = commands.add_parser('receive', help='Receive new badge firmware via BLE')
    receiver.add_argument('--scan', action='store_true')
    receiver.add_argument('--address', action='append')
    receiver.add_argument('--seconds', type=float, default=60)
    receiver.add_argument('--recording-id', default='session_01')
    receiver.add_argument('--output', default=str(ROOT / 'outputs'))
    receiver.add_argument('--rate', type=int, choices=[10, 50, 100, 200], default=200)
    receiver.add_argument('--send-seconds', type=float, default=5)
    receiver.add_argument('--raw-only', action='store_true', help='Skip final in-memory speaker labeling for long captures')
    observer = commands.add_parser('annotate', help='Open independent human observer panel')
    observer.add_argument('--badges', nargs='+', required=True)
    observer.add_argument('--recording-id', required=True)
    observer.add_argument('--output', default=None)
    merger = commands.add_parser('merge', help='Align observer intervals with badge CSV for training')
    merger.add_argument('csv')
    merger.add_argument('intervals')
    merger.add_argument('--output', required=True)
    merger.add_argument('--boundary-ms', type=float, default=200)
    merger.add_argument('--offset-ms', type=float, default=0)
    merger.add_argument('--onset-ms', type=float, default=0,
                        help='Mark this much time before each speaking start as unknown')
    combiner = commands.add_parser('combine', help='Keep only labels two observers agree on, and report agreement')
    combiner.add_argument('first')
    combiner.add_argument('second')
    combiner.add_argument('--output', required=True)
    combiner.add_argument('--report', help='Also write observer agreement as JSON')
    evaluation = commands.add_parser('evaluate', help='Compare predictions against human reference only')
    evaluation.add_argument('csv')
    evaluation.add_argument('--prediction', choices=['candidate', 'paper_candidate', 'auto_activity_label'],
                            default='candidate')
    evaluation.add_argument('--output', required=True)
    viewer = commands.add_parser('viewer', help='Open the live BLE dashboard and independent observer tab')
    viewer.add_argument('--demo', action='store_true', help='Show explicitly labeled synthetic data without BLE')
    init = commands.add_parser('meeting-init', help='Create a meeting folder linking badge, E4, and video recordings')
    init.add_argument('folder')
    init.add_argument('--badges', required=True, help='Badge CSV (legacy collector or v2 raw)')
    init.add_argument('--badge-timezone', help='Timezone of the recording PC for CSVs without one, e.g. America/New_York')
    init.add_argument('--e4', help='E4 recorder session folder')
    init.add_argument('--e4-badge', help='Badge worn by the E4 wearer')
    init.add_argument('--video', help='Video file (default: video.mp4 in the E4 folder)')
    init.add_argument('--meeting-id')
    video_parser = commands.add_parser('meeting-video', help='Compute per-second video motion for a meeting')
    video_parser.add_argument('folder')
    features_parser = commands.add_parser('meeting-features', help='Write meeting and per-person feature tables')
    features_parser.add_argument('folders', nargs='+')
    features_parser.add_argument('--output', required=True, help='Folder for meeting_features.csv and person_features.csv')
    effectiveness = commands.add_parser('meeting-train', help='Evaluate the meeting effectiveness model, leaving one meeting out')
    effectiveness.add_argument('folders', nargs='+')
    effectiveness.add_argument('--output', required=True, help='JSON report path')
    survey_parser = commands.add_parser('survey', help='Open the post-meeting survey for a meeting folder')
    survey_parser.add_argument('folder')
    survey_parser.add_argument('--phone', action='store_true',
                               help='Also serve the survey to phones on the local network, with a QR code')
    survey_parser.add_argument('--port', type=int, default=None, help='Port for --phone (default 8766)')
    args = parser.parse_args()
    if args.command == 'survey' and args.port is not None and not 1 <= args.port <= 65535:
        survey_parser.error('--port must be between 1 and 65535')
    if args.command == 'replay':
        if not 0 < args.speaking_fraction <= 1:
            replay_parser.error('--speaking-fraction must be greater than 0 and at most 1')
        if args.min_speaking_bins < 1:
            replay_parser.error('--min-speaking-bins must be at least 1')
    if args.command == 'receive' and (not math.isfinite(args.seconds) or args.seconds <= 0):
        parser.error('--seconds must be positive and finite')
    if args.command == 'receive' and (not math.isfinite(args.send_seconds) or not 0 <= args.send_seconds <= 600):
        parser.error('--send-seconds must be finite and between 0 and 600')
    try:
        if args.command == 'train':
            train(args)
        elif args.command == 'replay':
            replay(args, speaking_fraction=args.speaking_fraction, min_speaking_bins=args.min_speaking_bins,
                   centered_vote=not args.no_centered_vote)
        elif args.command == 'annotate':
            from observer import launch
            stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
            launch(Path(args.output) if args.output else ROOT / f'outputs/{stamp}_reference.csv', args.recording_id, args.badges)
        elif args.command == 'merge':
            from ground_truth import merge_annotations
            merged = merge_annotations(pd.read_csv(args.csv), pd.read_csv(args.intervals), args.boundary_ms, args.offset_ms,
                                       args.onset_ms)
            target = Path(args.output)
            target.parent.mkdir(parents=True, exist_ok=True)
            merged.to_csv(target, mode='x', index=False)
            print(f'Wrote {target}: {merged.activity_label.value_counts().to_dict()}')
        elif args.command == 'combine':
            from ground_truth import combine_references, observer_agreement
            first, second = pd.read_csv(args.first), pd.read_csv(args.second)
            combined = combine_references(first, second)
            target = Path(args.output)
            target.parent.mkdir(parents=True, exist_ok=True)
            combined.to_csv(target, mode='x', index=False)
            agreement = observer_agreement(first, second)
            if args.report:
                with Path(args.report).open('x', encoding='utf-8') as handle:
                    json.dump(agreement, handle, indent=2)
            print(f'Wrote {target}. Observer agreement: {json.dumps(agreement, indent=2)}')
        elif args.command == 'evaluate':
            from ground_truth import evaluate_reference
            frame = pd.read_csv(args.csv)
            report = evaluate_reference(frame, args.prediction)
            if args.prediction == 'auto_activity_label':
                if 'Badge_Name' not in frame or frame.Badge_Name.isna().any():
                    raise ValueError('Replay evaluation needs a Badge_Name on every row')
                report['by_badge'] = {
                    badge: evaluate_reference(rows, args.prediction)
                    for badge, rows in frame.groupby('Badge_Name')
                }
            target = Path(args.output)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open('x', encoding='utf-8') as handle:
                json.dump(report, handle, indent=2)
            print(f'Wrote reference evaluation to {target}')
        elif args.command == 'viewer':
            from viewer import launch
            launch(demo=args.demo)
        elif args.command == 'meeting-init':
            from meeting import init_meeting
            report = init_meeting(Path(args.folder), Path(args.badges), args.badge_timezone,
                                  Path(args.e4) if args.e4 else None, args.e4_badge,
                                  Path(args.video) if args.video else None, args.meeting_id)
            print(json.dumps({key: report[key] for key in ('spans_utc', 'overlap_utc', 'overlap_s')}, indent=2))
            if report.get('wrist_correlation') and not args.e4_badge:
                best = max(report['wrist_correlation'].items(), key=lambda item: item[1]['best_r'])
                print(f'Wrist motion matches {best[0]} best (r={best[1]["best_r"]}). Confirm the main person wore the E4 and set '
                      'e4.badge in meeting.json.')
            print(f'Wrote {Path(args.folder) / "meeting.json"} and alignment.json')
        elif args.command == 'meeting-video':
            from meeting import compute_video_motion
            print(f'Wrote {compute_video_motion(Path(args.folder))}')
        elif args.command in ('meeting-features', 'meeting-train'):
            from meeting import feature_tables, train_effectiveness
            meetings, people = feature_tables([Path(folder) for folder in args.folders])
            if args.command == 'meeting-features':
                target = Path(args.output)
                target.mkdir(parents=True, exist_ok=True)
                meetings.to_csv(target / 'meeting_features.csv', index=False, mode='x')
                people.to_csv(target / 'person_features.csv', index=False, mode='x')
                print(f'Wrote features for {len(meetings)} meetings and {len(people)} participants to {target}')
            else:
                report = train_effectiveness(meetings, people)
                target = Path(args.output)
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open('x', encoding='utf-8') as handle:
                    json.dump(report, handle, indent=2)
                for level, result in report.items():
                    print(level, result.get('error') or f'MAE {result["mae_model"]:.2f} vs '
                                                        f'{result["mae_baseline_training_mean"]:.2f} baseline')
                print(f'Wrote {target}')
        elif args.command == 'survey':
            from meeting import meeting_sources, read_meeting
            from survey import launch
            folder = Path(args.folder)
            names = pd.read_csv(meeting_sources(read_meeting(folder))['badges_csv'], usecols=['Badge_Name'])
            launch(folder, sorted(names['Badge_Name'].dropna().astype(str).unique()), phone=args.phone, port=args.port)
        else:
            asyncio.run(receive(args))
    except (ValueError, OSError, ConnectionError) as error:
        parser.exit(1, f'Error: {error}\n')


if __name__ == '__main__':
    main()
