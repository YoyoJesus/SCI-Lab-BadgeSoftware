import urllib.error
import urllib.parse
import urllib.request

import pytest

from meeting import SURVEY_FIELDS, append_survey, load_survey
from phone_survey import PhoneSurvey


def fetch(url, form=None):
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=5) as reply:
            return reply.status, reply.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


@pytest.fixture
def survey(tmp_path):
    server = PhoneSurvey(tmp_path, ['Badge01', 'Badge02'], host='127.0.0.1', port=0)
    yield server
    server.close()


def test_phone_answers_land_in_the_meeting_survey_and_repeats_are_rejected(survey, tmp_path):
    status, page = fetch(survey.url)
    assert status == 200 and 'Badge01' in page and 'Everyone had a chance to contribute.' in page
    answers = {'badge': 'Badge01', 'q1': 6, 'q2': 5, 'q3': 7, 'q4': 4}
    status, page = fetch(survey.url, answers)
    assert status == 200 and 'saved' in page
    assert (tmp_path / 'survey.csv').read_text().splitlines()[0] == ','.join(SURVEY_FIELDS)
    assert load_survey(tmp_path)[['Badge_Name', 'q1', 'q2', 'q3', 'q4']].values.tolist() == [['Badge01', 6, 5, 7, 4]]
    status, page = fetch(survey.url, {**answers, 'q1': 1})
    assert status == 400 and 'already answered' in page
    assert len(load_survey(tmp_path)) == 1
    assert 'value="Badge01"' not in fetch(survey.url)[1]


def test_wrong_code_and_bad_answers_save_nothing(survey, tmp_path):
    assert fetch(survey.url.rsplit('/', 1)[0] + '/000000x')[0] == 404
    for form in ({'badge': 'Badge01', 'q1': 6, 'q2': 5, 'q3': 7},
                 {'badge': 'Badge01', 'q1': 9, 'q2': 5, 'q3': 7, 'q4': 4},
                 {'badge': 'Stranger', 'q1': 6, 'q2': 5, 'q3': 7, 'q4': 4},
                 {'badge': 'Badge01', 'q1': 'x', 'q2': 5, 'q3': 7, 'q4': 4}):
        assert fetch(survey.url, form)[0] == 400
    assert not (tmp_path / 'survey.csv').exists()


def test_badge_names_are_escaped(tmp_path):
    server = PhoneSurvey(tmp_path, ['<b>x</b>'], host='127.0.0.1', port=0)
    try:
        page = fetch(server.url)[1]
    finally:
        server.close()
    assert '<b>x</b>' not in page and '&lt;b&gt;x&lt;/b&gt;' in page


def test_page_says_when_everyone_answered(survey, tmp_path):
    append_survey(tmp_path, 'Badge01', [5, 5, 5, 5])
    append_survey(tmp_path, 'Badge02', [5, 5, 5, 5])
    page = fetch(survey.url)[1]
    assert 'Everyone has answered' in page and '<form' not in page


def test_laptop_form_shows_the_link_and_drops_badges_answered_on_phones(tmp_path, tk_window):
    from survey import SurveyForm
    form = SurveyForm(tk_window, tmp_path, ['Badge01', 'Badge02'], url='http://192.0.2.1:8766/123456')
    assert form.qr.find_all()
    form.badge.set('Badge01')
    append_survey(tmp_path, 'Badge01', [5, 5, 5, 5])
    form.poll()
    assert list(form.badge_box.cget('values')) == ['Badge02'] and form.badge.get() == ''
