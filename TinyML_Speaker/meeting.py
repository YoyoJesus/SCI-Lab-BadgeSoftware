"""Align badge, E4 wristband, and video recordings of a meeting, and model meeting effectiveness."""
from __future__ import annotations

import csv
import json
import os
import struct
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

SURVEY_ITEMS = (
    'The meeting reached clear decisions or next steps.',
    'Everyone had a chance to contribute.',
    'The meeting was a good use of my time.',
    'I was engaged during this meeting.',
)
SURVEY_FIELDS = ['Badge_Name', 'q1', 'q2', 'q3', 'q4', 'Saved_UTC']
MEETING_ITEMS = ['q1', 'q2', 'q3']
PERSON_ITEM = 'q4'
MIN_MEETINGS = 3
_SURVEY_LOCK = threading.Lock()
# Below this share of 500 ms bins with a speaker, the badges likely did not hear the talk (e.g. left on the table).
LOW_SPEECH_FRACTION = .1
MP4_EPOCH = datetime(1904, 1, 1, tzinfo=timezone.utc)
E4_SENSORS = ('ACC', 'BVP', 'TEMP', 'EDA')


# Loading and clocks

def load_badges(path: Path, tz: Optional[str] = None) -> pd.DataFrame:
    """Badge rows with UTC timestamps. Naive timestamps (legacy collector) need the PC's timezone."""
    frame = pd.read_csv(path, low_memory=False)
    required = {'Timestamp', 'Badge_Name', 'Sound_Level', 'Acceleration'}
    if not required <= set(frame):
        raise ValueError(f'{path} needs columns {sorted(required)}')
    stamps = pd.to_datetime(frame['Timestamp'], format='ISO8601')
    if stamps.dt.tz is None:
        if not tz:
            raise ValueError(f'{path} has timestamps without a timezone; pass the recording PC timezone')
        stamps = stamps.dt.tz_localize(tz, ambiguous='NaT', nonexistent='NaT').dt.tz_convert('UTC')
    else:
        stamps = stamps.dt.tz_convert('UTC')
    frame['Timestamp'] = stamps
    return frame.dropna(subset=['Timestamp']).sort_values('Timestamp', kind='stable').reset_index(drop=True)


def load_e4(folder: Path) -> dict[str, pd.DataFrame]:
    """E4 sensor tables with a per-sample UTC Timestamp.

    Packets share one phone receipt time; time_seconds is a steady per-sample clock.
    The smallest receipt-minus-sample offset anchors that clock to UTC.
    """
    tables = {}
    for sensor in E4_SENSORS:
        files = sorted(folder.glob(f'*_{sensor}.csv'))
        if not files:
            continue
        frame = pd.read_csv(files[0])
        if frame.empty:
            tables[sensor] = frame.assign(Timestamp=pd.Series(dtype='datetime64[ns, UTC]'))
            continue
        offset = (frame['timestamp_unix_ms'] / 1000 - frame['time_seconds']).min()
        frame['Timestamp'] = pd.to_datetime((frame['time_seconds'] + offset) * 1000, unit='ms', utc=True)
        tables[sensor] = frame.sort_values('Timestamp', kind='stable').reset_index(drop=True)
    return tables


def sync_events(folder: Path) -> dict[str, int]:
    files = sorted(folder.glob('*_sync_events.csv'))
    if not files:
        return {}
    events = pd.read_csv(files[0])
    return {row.event: int(row.wall_unix_ms) for row in events.itertuples()}


def _atoms(handle, start: int, end: int):
    pos = start
    while pos + 8 <= end:
        handle.seek(pos)
        size, kind = struct.unpack('>I4s', handle.read(8))
        header = 8
        if size == 1:
            size = struct.unpack('>Q', handle.read(8))[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            return
        yield kind.decode('latin-1'), pos + header, pos + size
        pos += size


def video_info(path: Path) -> dict:
    """Duration, frame count, and file timestamps from the MP4 header, without decoding frames."""
    info = {'file': str(path), 'finalized': False}
    end = path.stat().st_size
    with path.open('rb') as handle:
        moov = [(a, b) for kind, a, b in _atoms(handle, 0, end) if kind == 'moov']
        if not moov:
            return info
        boxes = []

        def walk(start: int, stop: int) -> None:
            for kind, a, b in _atoms(handle, start, stop):
                if kind in ('trak', 'mdia', 'minf', 'stbl'):
                    walk(a, b)
                else:
                    boxes.append((kind, a, b))

        walk(*moov[0])
        handler = None
        for kind, a, b in boxes:
            handle.seek(a)
            data = handle.read(min(b - a, 40))
            if kind == 'mvhd':
                if data[0] == 0:
                    created, _, scale, duration = struct.unpack('>IIII', data[4:20])
                else:
                    created, _, scale, duration = struct.unpack('>QQIQ', data[4:32])
                info['duration_s'] = duration / scale
                info['written_utc'] = (MP4_EPOCH + timedelta(seconds=created)).isoformat()
            elif kind == 'hdlr':
                handler = data[8:12].decode('latin-1')
                info.setdefault('tracks', []).append(handler)
            elif kind == 'stts' and handler == 'vide':
                handle.seek(a)
                raw = handle.read(b - a)
                count = struct.unpack('>I', raw[4:8])[0]
                frames = sum(struct.unpack('>I', raw[8 + 8 * i:12 + 8 * i])[0] for i in range(count))
                info['frames'] = frames
        info['finalized'] = 'duration_s' in info
        if info.get('frames') and info.get('duration_s'):
            info['fps'] = info['frames'] / info['duration_s']
        info['has_audio'] = 'soun' in info.get('tracks', [])
    return info


def video_start(info: dict, events: dict[str, int]) -> Optional[pd.Timestamp]:
    """First-frame UTC from the recorder's start callback, or from the file's end time minus duration."""
    if 'VIDEO_START_CALLBACK' in events:
        return pd.Timestamp(events['VIDEO_START_CALLBACK'], unit='ms', tz='UTC')
    if info.get('written_utc') and info.get('duration_s'):
        return pd.Timestamp(info['written_utc']) - pd.Timedelta(seconds=info['duration_s'])
    return None


def _span(stamps: pd.Series) -> Optional[list[pd.Timestamp]]:
    stamps = stamps.dropna()
    return [stamps.min(), stamps.max()] if len(stamps) else None


def _grid_series(stamps: pd.Series, values: pd.Series, grid: pd.DatetimeIndex) -> np.ndarray:
    series = pd.Series(values.to_numpy(float), index=pd.DatetimeIndex(stamps))
    series = series.groupby(level=0).mean().resample('100ms').mean()
    series = series.reindex(grid).interpolate(limit_area='inside').fillna(0).rolling(10, min_periods=1).mean()
    std = series.std()
    return ((series - series.mean()) / std).to_numpy() if std > 0 else np.zeros(len(series))


def wrist_motion(acc: pd.DataFrame) -> pd.Series:
    return pd.Series(np.r_[0, np.abs(np.diff(acc[['x_g', 'y_g', 'z_g']].to_numpy(float), axis=0)).sum(1)],
                     index=acc.index)


def wrist_correlation(badges: pd.DataFrame, acc: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp,
                      max_lag_s: float = 15) -> dict[str, dict]:
    """Correlate wrist motion with each badge's motion; the wearer's badge should stand out."""
    grid = pd.date_range(start.ceil('100ms'), end.floor('100ms'), freq='100ms')
    if len(grid) < 600:
        return {}
    wrist = _grid_series(acc['Timestamp'], wrist_motion(acc), grid)
    lags = range(-int(max_lag_s * 10), int(max_lag_s * 10) + 1)
    result = {}
    for badge, rows in badges.groupby('Badge_Name'):
        motion = _grid_series(rows['Timestamp'], rows['Acceleration'], grid)
        scores = [float(np.mean(wrist[max(0, -lag):len(wrist) - max(0, lag)] *
                                motion[max(0, lag):len(motion) - max(0, -lag)])) for lag in lags]
        best = int(np.argmax(scores))
        result[str(badge)] = {'r_at_0': round(scores[len(scores) // 2], 3), 'best_r': round(scores[best], 3),
                              'best_lag_s': lags[best] / 10}
    return result


# Meeting folders

def _rel(path: Optional[Path], base: Path) -> Optional[str]:
    if path is None:
        return None
    try:
        return os.path.relpath(path, base)
    except ValueError:
        return str(Path(path).resolve())


def _resolve(base: Path, value: Optional[str]) -> Optional[Path]:
    return (base / value).resolve() if value else None


def read_meeting(folder: Path) -> dict:
    config = json.loads((folder / 'meeting.json').read_text(encoding='utf-8'))
    config['folder'] = folder
    return config


def meeting_sources(config: dict) -> dict:
    folder = config['folder']
    e4 = config.get('e4') or {}
    video = config.get('video') or {}
    return {
        'badges_csv': _resolve(folder, config['badges']['csv']),
        'timezone': config['badges'].get('timezone'),
        'e4_folder': _resolve(folder, e4.get('folder')),
        'e4_badge': e4.get('badge'),
        'video_file': _resolve(folder, video.get('file')),
        'regions': video.get('regions') or {},
    }


def alignment_report(sources: dict) -> dict:
    badges = load_badges(sources['badges_csv'], sources['timezone'])
    spans = {'badges': _span(badges['Timestamp'])}
    report: dict = {'badges': sorted(badges['Badge_Name'].astype(str).unique())}
    acc = None
    if sources['e4_folder']:
        tables = load_e4(sources['e4_folder'])
        for sensor, table in tables.items():
            report.setdefault('e4_samples', {})[sensor] = len(table)
        acc = tables.get('ACC')
        if acc is not None and len(acc):
            spans['e4'] = _span(acc['Timestamp'])
        events = sync_events(sources['e4_folder'])
    else:
        events = {}
    if sources['video_file']:
        info = video_info(sources['video_file'])
        start = video_start(info, events)
        report['video'] = info
        if info['finalized'] and start is not None:
            spans['video'] = [start, start + pd.Timedelta(seconds=info['duration_s'])]
            if info.get('written_utc'):
                end_by_file = pd.Timestamp(info['written_utc'])
                report['video']['start_check_s'] = round(
                    (end_by_file - pd.Timedelta(seconds=info['duration_s']) - start).total_seconds(), 3)
    starts = [span[0] for span in spans.values() if span]
    ends = [span[1] for span in spans.values() if span]
    overlap = [max(starts), min(ends)] if starts and max(starts) < min(ends) else None
    report['spans_utc'] = {name: [t.isoformat() for t in span] for name, span in spans.items() if span}
    report['overlap_utc'] = [t.isoformat() for t in overlap] if overlap else None
    report['overlap_s'] = round((overlap[1] - overlap[0]).total_seconds(), 1) if overlap else 0
    if acc is not None and len(acc) and overlap:
        report['wrist_correlation'] = wrist_correlation(badges, acc, *overlap)
    return report


def init_meeting(output: Path, badges_csv: Path, tz: Optional[str], e4_folder: Optional[Path],
                 e4_badge: Optional[str], video: Optional[Path], meeting_id: Optional[str]) -> dict:
    output.mkdir(parents=True, exist_ok=True)
    if video is None and e4_folder and (e4_folder / 'video.mp4').exists():
        video = e4_folder / 'video.mp4'
    config = {
        'meeting_id': meeting_id or output.name,
        'badges': {'csv': _rel(badges_csv, output), 'timezone': tz},
        'e4': {'folder': _rel(e4_folder, output), 'badge': e4_badge} if e4_folder else None,
        'video': {'file': _rel(video, output), 'regions': {}} if video else None,
    }
    config['folder'] = output
    report = alignment_report(meeting_sources(config))
    del config['folder']
    with (output / 'meeting.json').open('x', encoding='utf-8') as handle:
        json.dump(config, handle, indent=2)
    with (output / 'alignment.json').open('w', encoding='utf-8') as handle:
        json.dump(report, handle, indent=2)
    return report


# Video motion

def video_motion(path: Path, start: pd.Timestamp, regions: dict[str, list[float]],
                 sample_fps: float = 5, width: int = 160) -> pd.DataFrame:
    """Per-second motion energy: mean absolute change between sampled grayscale frames, 0 to 1."""
    try:
        import cv2
    except ImportError as error:
        raise ValueError('Video features need OpenCV: run .\\run.bat setup') from error
    capture = cv2.VideoCapture(str(path))
    if not capture.isOpened():
        raise ValueError(f'Cannot open {path}')
    step_ms = 1000 / sample_fps
    next_ms = 0.0
    previous = None
    rows = []
    while capture.grab():
        pos_ms = capture.get(cv2.CAP_PROP_POS_MSEC)
        if pos_ms + 1e-6 < next_ms:
            continue
        next_ms = pos_ms + step_ms
        ok, frame = capture.retrieve()
        if not ok:
            break
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        height = max(1, round(gray.shape[0] * width / gray.shape[1]))
        gray = cv2.resize(gray, (width, height), interpolation=cv2.INTER_AREA).astype(np.float32) / 255
        if previous is not None:
            change = np.abs(gray - previous)
            row = {'seconds': pos_ms / 1000, 'motion_all': float(change.mean())}
            for badge, (x, y, w, h) in regions.items():
                x0, y0 = int(x * width), int(y * height)
                patch = change[y0:max(y0 + 1, int((y + h) * height)), x0:max(x0 + 1, int((x + w) * width))]
                row[f'motion_{badge}'] = float(patch.mean())
            rows.append(row)
        previous = gray
    capture.release()
    if not rows:
        raise ValueError(f'No frames decoded from {path}')
    frame = pd.DataFrame(rows)
    frame['Timestamp'] = (start + pd.to_timedelta(frame.pop('seconds'), unit='s')).dt.floor('1s')
    return frame.groupby('Timestamp', as_index=False).mean()


def compute_video_motion(folder: Path) -> Path:
    config = read_meeting(folder)
    sources = meeting_sources(config)
    if not sources['video_file']:
        raise ValueError(f'{folder} has no video')
    info = video_info(sources['video_file'])
    if not info['finalized']:
        raise ValueError(f'{sources["video_file"]} was never finalized and cannot be read')
    events = sync_events(sources['e4_folder']) if sources['e4_folder'] else {}
    start = video_start(info, events)
    motion = video_motion(sources['video_file'], start, sources['regions'])
    target = folder / 'video_motion.csv'
    motion.to_csv(target, index=False)
    return target


# Features

def _gini(values: np.ndarray) -> float:
    values = np.sort(np.asarray(values, float))
    if values.sum() <= 0:
        return float('nan')
    n = len(values)
    return float((2 * np.arange(1, n + 1) - n - 1).dot(values) / (n * values.sum()))


def _entropy(values: np.ndarray) -> float:
    values = np.asarray(values, float)
    if len(values) < 2 or values.sum() <= 0:
        return float('nan')
    p = values[values > 0] / values.sum()
    return float(-(p * np.log(p)).sum() / np.log(len(values)))


def speaking_features(labeled: pd.DataFrame, badges: list[str], minutes: float) -> tuple[dict, dict[str, dict]]:
    """Meeting and per-badge speaking features from replayed 500 ms speaker labels."""
    bins = labeled.drop_duplicates('time_bin').sort_values('time_bin')[['time_bin', 'auto_speaker']]
    speaker = bins['auto_speaker'].where(bins['auto_speaker'] != 'no_speaker')
    gap = bins['time_bin'].diff() > pd.Timedelta('500ms')
    run = ((speaker != speaker.shift()) | gap).cumsum()
    turns = pd.DataFrame({'speaker': speaker, 'run': run}).dropna().groupby('run').agg(
        speaker=('speaker', 'first'), bins=('speaker', 'size'))
    seconds = np.array([(speaker == badge).sum() * .5 for badge in badges])
    switches = int((turns['speaker'] != turns['speaker'].shift()).sum() - 1) if len(turns) else 0
    meeting = {
        'speaking_fraction': float(speaker.notna().mean()) if len(bins) else float('nan'),
        'turns_per_min': len(turns) / minutes,
        'switches_per_min': max(switches, 0) / minutes,
        'mean_turn_s': float(turns['bins'].mean() * .5) if len(turns) else float('nan'),
        'speaking_gini': _gini(seconds),
        'speaking_entropy': _entropy(seconds),
        'max_speaking_share': float(seconds.max() / seconds.sum()) if seconds.sum() > 0 else float('nan'),
    }
    people = {}
    for badge, spoke in zip(badges, seconds):
        own = turns[turns['speaker'] == badge]
        rows = labeled[labeled['Badge_Name'].astype(str) == badge]
        people[badge] = {
            'speaking_share': spoke / seconds.sum() if seconds.sum() > 0 else float('nan'),
            'speaking_s_per_min': spoke / minutes,
            'turns_per_min': len(own) / minutes,
            'mean_turn_s': float(own['bins'].mean() * .5) if len(own) else 0.0,
            'sound_mean': float(rows['Sound_Level'].mean()),
            'badge_motion_mean': float(rows['Acceleration'].mean()),
        }
    return meeting, people


def low_speech_warning(meeting_id: str, speaking_fraction: float) -> Optional[str]:
    if speaking_fraction >= LOW_SPEECH_FRACTION:
        return None
    return (f'Warning: {meeting_id}: a speaker was detected in only {speaking_fraction:.1%} of the meeting. '
            'Check the badges were pinned to shirts; speaking features for this meeting are unreliable.')


def heart_rate(bvp: pd.DataFrame) -> dict:
    """Heart rate from BVP peaks. The E4 BVP decoder is community-built and not clinically validated."""
    empty = {'hr_mean': float('nan'), 'hr_sd': float('nan'), 'rmssd_ms': float('nan')}
    if len(bvp) < 64 * 30:
        return empty
    seconds = (bvp['Timestamp'] - bvp['Timestamp'].iloc[0]).dt.total_seconds().to_numpy()
    signal = bvp['bvp_filtered_candidate'].to_numpy(float)
    signal = signal - pd.Series(signal).rolling(64, center=True, min_periods=1).mean().to_numpy()
    candidates = np.where((signal[1:-1] > signal[:-2]) & (signal[1:-1] >= signal[2:]) & (signal[1:-1] > 0))[0] + 1
    peaks: list[int] = []
    for index in candidates:
        if peaks and seconds[index] - seconds[peaks[-1]] < .33:
            if signal[index] > signal[peaks[-1]]:
                peaks[-1] = index
            continue
        peaks.append(index)
    ibi = np.diff(seconds[peaks])
    ibi = ibi[(ibi >= .33) & (ibi <= 1.5)]
    if len(ibi) < 30:
        return empty
    ibi = ibi[np.abs(ibi - np.median(ibi)) <= .3 * np.median(ibi)]
    if len(ibi) < 30:
        return empty
    return {'hr_mean': float(np.mean(60 / ibi)), 'hr_sd': float(np.std(60 / ibi)),
            'rmssd_ms': float(np.sqrt(np.mean(np.diff(ibi) ** 2)) * 1000)}


def e4_features(tables: dict[str, pd.DataFrame]) -> dict:
    features = {}
    bvp = tables.get('BVP')
    features.update(heart_rate(bvp) if bvp is not None else heart_rate(pd.DataFrame()))
    acc = tables.get('ACC')
    features['wrist_motion_mean'] = float(wrist_motion(acc).mean()) if acc is not None and len(acc) else float('nan')
    temp = tables.get('TEMP')
    if temp is not None and len(temp) > 1:
        first = temp[temp['Timestamp'] <= temp['Timestamp'].iloc[0] + pd.Timedelta('60s')]['temp_C'].mean()
        last = temp[temp['Timestamp'] >= temp['Timestamp'].iloc[-1] - pd.Timedelta('60s')]['temp_C'].mean()
        features['temp_change_c'] = float(last - first)
    else:
        features['temp_change_c'] = float('nan')
    eda = tables.get('EDA')
    features['eda_mean'] = float(eda['eda_uS'].mean()) if eda is not None and len(eda) else float('nan')
    return features


def load_survey(folder: Path) -> pd.DataFrame:
    path = folder / 'survey.csv'
    if not path.exists():
        return pd.DataFrame(columns=SURVEY_FIELDS)
    survey = pd.read_csv(path)
    survey['Badge_Name'] = survey['Badge_Name'].astype(str)
    return survey


def _clip(frame: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    return frame[(frame['Timestamp'] >= start) & (frame['Timestamp'] <= end)]


def meeting_tables(folder: Path) -> tuple[dict, list[dict]]:
    """One meeting row and one row per badge, computed over the window all sources share."""
    from pipeline import replay_frame
    config = read_meeting(folder)
    sources = meeting_sources(config)
    report = alignment_report(sources)
    if not report['overlap_utc']:
        raise ValueError(f'{folder}: sources do not overlap in time')
    start, end = (pd.Timestamp(t) for t in report['overlap_utc'])
    minutes = (end - start).total_seconds() / 60
    badges = _clip(load_badges(sources['badges_csv'], sources['timezone']), start, end)
    names = sorted(badges['Badge_Name'].astype(str).unique())
    labeled = replay_frame(badges.assign(Timestamp=badges['Timestamp'].dt.strftime('%Y-%m-%dT%H:%M:%S.%f+00:00')))
    labeled['Badge_Name'] = labeled['Badge_Name'].astype(str)
    meeting, people = speaking_features(labeled, names, minutes)
    meeting = {'meeting_id': config['meeting_id'], 'minutes': minutes, 'participants': len(names), **meeting}
    warning = low_speech_warning(config['meeting_id'], meeting['speaking_fraction'])
    if warning:
        print(warning, file=sys.stderr)
    if sources['e4_folder']:
        main = sources['e4_badge']
        if main not in people:
            raise ValueError(f'{folder}: set e4.badge in meeting.json to the main person\'s badge '
                             f'(one of {", ".join(names)})')
        others = [people[badge]['speaking_share'] for badge in names if badge != main]
        meeting.update({
            'main_speaking_share': people[main]['speaking_share'],
            'main_turns_per_min': people[main]['turns_per_min'],
            'main_share_vs_others': (people[main]['speaking_share'] / np.mean(others)
                                     if others and np.mean(others) > 0 else float('nan')),
        })
        tables = {name: _clip(table, start, end) for name, table in load_e4(sources['e4_folder']).items()}
        wearer = e4_features(tables)
        meeting.update({f'e4_{key}': value for key, value in wearer.items()})
        people[main].update({f'e4_{key}': value for key, value in wearer.items()})
    motion_path = folder / 'video_motion.csv'
    if motion_path.exists():
        motion = pd.read_csv(motion_path)
        motion['Timestamp'] = pd.to_datetime(motion['Timestamp'], utc=True)
        motion = _clip(motion, start, end)
        meeting.update({'video_motion_mean': motion['motion_all'].mean(), 'video_motion_sd': motion['motion_all'].std(),
                        'video_motion_p90': motion['motion_all'].quantile(.9)})
        for badge in names:
            if f'motion_{badge}' in motion:
                people[badge]['video_motion_mean'] = motion[f'motion_{badge}'].mean()
    survey = load_survey(folder)
    if len(survey):
        meeting['meeting_score'] = float(survey[MEETING_ITEMS].mean(axis=1).mean())
        meeting['survey_spread'] = float(survey[MEETING_ITEMS].mean(axis=1).std(ddof=0))
    person_rows = []
    for badge, features in people.items():
        answer = survey[survey['Badge_Name'] == badge]
        person_rows.append({'meeting_id': config['meeting_id'], 'Badge_Name': badge, **features,
                            'person_score': float(answer[PERSON_ITEM].iloc[0]) if len(answer) else float('nan')})
    return meeting, person_rows


def meeting_folders(paths: list[Path]) -> list[Path]:
    """Meeting folders, or the meeting folders directly inside a parent folder."""
    found = []
    for path in paths:
        found.extend([path] if (path / 'meeting.json').exists()
                     else sorted(child for child in path.iterdir() if (child / 'meeting.json').exists()))
    if not found:
        raise ValueError('No meeting.json found in the given folders')
    return found


def feature_tables(folders: list[Path]) -> tuple[pd.DataFrame, pd.DataFrame]:
    meetings, people = [], []
    for folder in meeting_folders(folders):
        meeting, rows = meeting_tables(folder)
        meetings.append(meeting)
        people.extend(rows)
    return pd.DataFrame(meetings), pd.DataFrame(people)


# Model

def leave_one_meeting_out(table: pd.DataFrame, target: str) -> dict:
    """Ridge regression scored on each held-out meeting, against predicting the training mean."""
    from sklearn.impute import SimpleImputer
    from sklearn.linear_model import Ridge
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    rows = table[table[target].notna()] if target in table else table.iloc[0:0]
    meetings = rows['meeting_id'].unique() if len(rows) else []
    if len(meetings) < MIN_MEETINGS:
        return {'target': target, 'error': f'needs survey answers from at least {MIN_MEETINGS} meetings; '
                                           f'found {len(meetings)}'}
    excluded = {'meeting_id', 'Badge_Name', 'meeting_score', 'person_score', 'survey_spread'}
    columns = [c for c in rows.columns if c not in excluded and pd.api.types.is_numeric_dtype(rows[c])
               and rows[c].notna().any()]
    x, y = rows[columns].to_numpy(float), rows[target].to_numpy(float)

    def model():
        return make_pipeline(SimpleImputer(strategy='median'), StandardScaler(), Ridge(alpha=1.0))

    predictions, baseline = np.empty(len(rows)), np.empty(len(rows))
    for meeting in meetings:
        test = (rows['meeting_id'] == meeting).to_numpy()
        predictions[test] = model().fit(x[~test], y[~test]).predict(x[test])
        baseline[test] = y[~test].mean()
    fitted = model().fit(x, y)
    kept = [c for c, keep in zip(columns, ~np.isnan(fitted[0].statistics_)) if keep]
    weights = dict(sorted(zip(kept, fitted[-1].coef_.round(4).tolist()), key=lambda item: -abs(item[1])))
    return {
        'target': target, 'meetings': len(meetings), 'rows': len(rows), 'features': len(kept),
        'mae_model': float(np.mean(np.abs(predictions - y))),
        'mae_baseline_training_mean': float(np.mean(np.abs(baseline - y))),
        'predictions': [{'meeting_id': m, **({'Badge_Name': b} if b else {}), 'actual': float(a), 'predicted': float(p)}
                        for m, b, a, p in zip(rows['meeting_id'], rows.get('Badge_Name', [None] * len(rows)), y,
                                              predictions)],
        'standardized_weights_all_meetings': weights,
        'note': 'Small sample; held-out error is the number to trust, not the weights.',
    }


def train_effectiveness(meetings: pd.DataFrame, people: pd.DataFrame) -> dict:
    return {'meeting': leave_one_meeting_out(meetings, 'meeting_score'),
            'person': leave_one_meeting_out(people, 'person_score')}


def append_survey(folder: Path, badge: str, answers: list[int]) -> None:
    if len(answers) != len(SURVEY_ITEMS) or not all(isinstance(a, int) and 1 <= a <= 7 for a in answers):
        raise ValueError('Answer every item from 1 to 7')
    path = folder / 'survey.csv'
    with _SURVEY_LOCK:
        if badge in set(load_survey(folder)['Badge_Name']):
            raise ValueError(f'{badge} already answered this survey')
        new = not path.exists()
        with path.open('a', newline='', encoding='utf-8') as handle:
            writer = csv.writer(handle)
            if new:
                writer.writerow(SURVEY_FIELDS)
            writer.writerow([badge, *answers, datetime.now(timezone.utc).isoformat()])
