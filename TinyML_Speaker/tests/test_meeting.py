import json
import struct

import numpy as np
import pandas as pd
import pytest

from pathlib import Path

from meeting import (append_survey, heart_rate, init_meeting, leave_one_meeting_out, load_badges, load_e4,
                     load_survey, low_speech_warning, meeting_folders, meeting_tables, speaking_features, video_info,
                     video_motion, video_start)
from pipeline import label_frame


def box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack('>I', 8 + len(payload)) + kind + payload


def write_mp4(path, *, seconds=10.0, frames=300, created=0, finalized=True):
    mvhd = box(b'mvhd', bytes(4) + struct.pack('>IIII', created, created, 1000, int(seconds * 1000)) + bytes(80))
    hdlr = box(b'hdlr', bytes(8) + b'vide' + bytes(12))
    stts = box(b'stts', bytes(4) + struct.pack('>III', 1, frames, 3000))
    trak = box(b'trak', box(b'mdia', hdlr + box(b'minf', box(b'stbl', stts))))
    content = box(b'ftyp', b'isom' + bytes(4)) + box(b'mdat', bytes(32))
    if finalized:
        content += box(b'moov', mvhd + trak)
    path.write_bytes(content)


def test_naive_badge_times_need_a_timezone_and_convert_to_utc(tmp_path):
    path = tmp_path / 'badges.csv'
    pd.DataFrame({'Timestamp': ['2026-10-30 14:45:00.000'], 'Badge_Name': ['Badge01'], 'Sound_Level': [1],
                  'Acceleration': [0]}).to_csv(path, index=False)
    with pytest.raises(ValueError, match='timezone'):
        load_badges(path)
    assert load_badges(path, 'America/New_York')['Timestamp'][0] == pd.Timestamp('2026-10-30T18:45:00Z')


def test_e4_samples_anchor_to_the_fastest_packet(tmp_path):
    pd.DataFrame({'timestamp_unix_ms': [10_500, 10_500, 10_900], 'time_seconds': [100.0, 100.25, 100.5],
                  'x_g': 0, 'y_g': 0, 'z_g': 0}).to_csv(tmp_path / 's_ACC.csv', index=False)
    (tmp_path / 's_EDA.csv').write_text('timestamp_unix_ms,time_seconds,eda_uS\n')
    tables = load_e4(tmp_path)
    # Offsets are -89.5, -89.75, -89.6 s; the smallest places the last sample at 10.75 s.
    assert tables['ACC']['Timestamp'].iloc[-1] == pd.Timestamp(10_750, unit='ms', tz='UTC')
    assert tables['EDA'].empty


def test_video_header_gives_duration_and_frames_without_decoding(tmp_path):
    path = tmp_path / 'video.mp4'
    write_mp4(path, seconds=10, frames=300, created=4_000_000_000)
    info = video_info(path)
    assert info['finalized'] and info['duration_s'] == 10 and info['frames'] == 300
    assert info['fps'] == pytest.approx(30) and info['has_audio'] is False
    start = video_start(info, {})
    assert start == pd.Timestamp(info['written_utc']) - pd.Timedelta(seconds=10)
    assert video_start(info, {'VIDEO_START_CALLBACK': 1_000}) == pd.Timestamp(1_000, unit='ms', tz='UTC')


def test_unfinished_video_is_reported_not_parsed(tmp_path):
    path = tmp_path / 'video.mp4'
    write_mp4(path, finalized=False)
    assert video_info(path)['finalized'] is False


def bins(speakers):
    start = pd.Timestamp('2026-01-01T00:00:00Z')
    return pd.DataFrame({'time_bin': [start + pd.Timedelta(milliseconds=500 * i) for i in range(len(speakers))],
                         'auto_speaker': speakers, 'Badge_Name': 'A', 'Sound_Level': 1.0, 'Acceleration': 0.0})


def test_speaking_features_count_turns_and_balance():
    labeled = bins(['A'] * 4 + ['no_speaker'] * 2 + ['B'] * 2 + ['A'] * 2)
    meeting, people = speaking_features(labeled, ['A', 'B'], minutes=1)
    assert people['A']['speaking_share'] == pytest.approx(6 / 8)
    assert people['A']['turns_per_min'] == 2 and people['B']['mean_turn_s'] == 1.0
    assert meeting['switches_per_min'] == 2 and meeting['speaking_fraction'] == pytest.approx(.8)
    assert meeting['max_speaking_share'] == pytest.approx(.75)


def test_heart_rate_recovers_a_steady_pulse():
    seconds = np.arange(0, 60, 1 / 64)
    bvp = pd.DataFrame({'Timestamp': pd.Timestamp('2026-01-01', tz='UTC') + pd.to_timedelta(seconds, unit='s'),
                        'bvp_filtered_candidate': np.sin(2 * np.pi * 1.2 * seconds)})
    assert heart_rate(bvp)['hr_mean'] == pytest.approx(72, abs=1)
    assert np.isnan(heart_rate(bvp.iloc[:640])['hr_mean'])


def test_model_refuses_too_few_meetings_and_beats_the_mean_on_a_real_signal():
    few = pd.DataFrame({'meeting_id': ['a', 'b'], 'x': [1, 2], 'meeting_score': [3, 4]})
    assert 'at least 3' in leave_one_meeting_out(few, 'meeting_score')['error']
    rng = np.random.default_rng(0)
    x = rng.uniform(0, 1, 12)
    table = pd.DataFrame({'meeting_id': [f'm{i}' for i in range(12)], 'x': x, 'noise': rng.normal(size=12),
                          'empty': np.nan, 'meeting_score': 1 + 6 * x})
    report = leave_one_meeting_out(table, 'meeting_score')
    assert report['mae_model'] < report['mae_baseline_training_mean']
    assert list(report['standardized_weights_all_meetings'])[0] == 'x'
    assert 'empty' not in report['standardized_weights_all_meetings']


def test_survey_rejects_repeats_and_incomplete_answers(tmp_path):
    append_survey(tmp_path, 'Badge01', [5, 6, 7, 4])
    with pytest.raises(ValueError, match='already'):
        append_survey(tmp_path, 'Badge01', [1, 1, 1, 1])
    with pytest.raises(ValueError, match='1 to 7'):
        append_survey(tmp_path, 'Badge02', [0, 1, 1, 1])
    assert load_survey(tmp_path)[['q1', 'q4']].values.tolist() == [[5, 4]]


def synthetic_meeting(tmp_path):
    rng = np.random.default_rng(1)
    start = pd.Timestamp('2026-10-30 14:00:00')
    times = start + pd.to_timedelta(np.arange(0, 120, .06), unit='s')
    rows = []
    for badge, phase in (('Badge01', 0), ('Badge02', 30)):
        talking = ((times - start).total_seconds() + phase) % 60 < 20
        sound = np.where(talking, 500, 20) + rng.normal(0, 3, len(times))
        rows.append(pd.DataFrame({'Timestamp': times.strftime('%Y-%m-%d %H:%M:%S.%f'), 'Badge_Name': badge,
                                  'Sound_Level': sound, 'Acceleration': .002 + talking * .02}))
    badges_csv = tmp_path / 'badges.csv'
    pd.concat(rows).to_csv(badges_csv, index=False)
    e4 = tmp_path / 'e4'
    e4.mkdir()
    utc0 = int(pd.Timestamp('2026-10-30T18:00:00Z').value // 1_000_000)
    seconds = np.arange(0, 120, 1 / 32)
    pd.DataFrame({'timestamp_unix_ms': utc0 + (seconds * 1000).astype(int), 'time_seconds': seconds,
                  'x_g': rng.normal(0, .01, len(seconds)), 'y_g': 0, 'z_g': 1}).to_csv(e4 / 's_ACC.csv', index=False)
    folder = tmp_path / 'meeting'
    init_meeting(folder, badges_csv, 'America/New_York', e4, 'Badge01', None, None)
    return folder


def test_meeting_folder_produces_features_and_scores(tmp_path, capsys):
    folder = synthetic_meeting(tmp_path)
    config = json.loads((folder / 'meeting.json').read_text())
    assert config['e4']['badge'] == 'Badge01' and config['video'] is None
    append_survey(folder, 'Badge01', [6, 6, 6, 7])
    append_survey(folder, 'Badge02', [4, 4, 4, 3])
    meeting, people = meeting_tables(folder)
    assert meeting_folders([folder.parent]) == [folder]
    assert meeting['meeting_score'] == 5 and meeting['participants'] == 2
    assert meeting['minutes'] == pytest.approx(2, abs=.05)
    assert 0 < meeting['speaking_fraction'] <= 1
    assert 'Warning' not in capsys.readouterr().err
    by_badge = {row['Badge_Name']: row for row in people}
    assert by_badge['Badge01']['person_score'] == 7 and 'e4_wrist_motion_mean' in by_badge['Badge01']
    assert 'e4_wrist_motion_mean' not in by_badge['Badge02']
    assert meeting['main_speaking_share'] == by_badge['Badge01']['speaking_share']
    assert meeting['main_share_vs_others'] == pytest.approx(
        by_badge['Badge01']['speaking_share'] / by_badge['Badge02']['speaking_share'])


def test_meeting_with_e4_needs_the_main_person(tmp_path):
    folder = synthetic_meeting(tmp_path)
    config = json.loads((folder / 'meeting.json').read_text())
    config['e4']['badge'] = None
    (folder / 'meeting.json').write_text(json.dumps(config))
    with pytest.raises(ValueError, match='main person'):
        meeting_tables(folder)


def test_video_motion_measures_change_per_region(tmp_path):
    cv2 = pytest.importorskip('cv2')
    path = tmp_path / 'clip.mp4'
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*'mp4v'), 10, (64, 32))
    for i in range(30):
        frame = np.zeros((32, 64, 3), np.uint8)
        frame[:, 32:] = 255 * (i % 2)
        writer.write(frame)
    writer.release()
    start = pd.Timestamp('2026-01-01T00:00:00Z')
    motion = video_motion(path, start, {'left': [0, 0, .5, 1], 'right': [.5, 0, .5, 1]}, sample_fps=10, width=64)
    assert motion['Timestamp'].iloc[0] == start
    assert motion['motion_right'].mean() > .5 > .05 > motion['motion_left'].mean()


def test_survey_form_saves_one_person_at_a_time(tmp_path, tk_window):
    from survey import SurveyForm
    form = SurveyForm(tk_window, tmp_path, ['Badge01', 'Badge02'])
    form.submit()
    assert 'Pick your badge' in form.status.get()
    form.badge.set('Badge01')
    for answer in form.answers:
        answer.set(5)
    form.submit()
    assert list(form.badge_box.cget('values')) == ['Badge02']
    assert load_survey(tmp_path)['Badge_Name'].tolist() == ['Badge01']


NOV20 = Path(__file__).resolve().parents[1] / 'outputs/LAB_Meeting_11-20-26'


@pytest.mark.skipif(not (NOV20 / 'reference.csv').exists(), reason='Nov 20 tabletop recording is local only')
def test_tabletop_meeting_with_continuous_speech_is_flagged():
    """Regression: badges left on the table on Nov 20 detected almost none of the observed speech."""
    rows = pd.read_csv(NOV20 / '20261120T190016139815Z_raw.csv', nrows=60_000)
    labeled = label_frame(rows)
    start, end = labeled['Timestamp'].min(), labeled['Timestamp'].max()
    reference = pd.read_csv(NOV20 / 'reference.csv', parse_dates=['Start', 'End'])
    reference = reference[(reference['Start'] >= start) & (reference['End'] <= end)]
    spoken = reference[reference['activity_label'] == 'active']
    assert (spoken['End'] - spoken['Start']).dt.total_seconds().sum() > .5 * (end - start).total_seconds()
    meeting, _ = speaking_features(labeled, ['badge05', 'badge09'], (end - start).total_seconds() / 60)
    assert meeting['speaking_fraction'] < .1
    assert 'shirts' in low_speech_warning('2026-11-20-lab', meeting['speaking_fraction'])


def test_normal_speech_share_is_not_flagged():
    assert low_speech_warning('m', .27) is None
