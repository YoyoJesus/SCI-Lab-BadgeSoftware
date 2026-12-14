"""Post-meeting survey that participants fill in on their own phones over the local network."""
from __future__ import annotations

import hmac
import html
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from meeting import SURVEY_ITEMS, append_survey, load_survey
from remote_observer import lan_address

PORT = 8766


class PhoneSurvey:
    def __init__(self, folder: Path, badges: list[str], host: str = '0.0.0.0', port: int = PORT) -> None:
        self.folder = folder
        self.badges = list(badges)
        self.code = f'{secrets.randbelow(10 ** 6):06d}'
        try:
            self.server = ThreadingHTTPServer((host, port), self.handler())
        except OSError as error:
            raise OSError(f'Could not start the phone survey on port {port}: {error}') from error
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.url = f'http://{lan_address() if host == "0.0.0.0" else host}:{self.port}/{self.code}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def remaining(self) -> list[str]:
        answered = set(load_survey(self.folder)['Badge_Name'])
        return [badge for badge in self.badges if badge not in answered]

    def submit(self, form: dict[str, list[str]]) -> str:
        badge = form.get('badge', [''])[0]
        if badge not in self.badges:
            raise ValueError('Pick your badge.')
        try:
            answers = [int(form.get(f'q{index}', ['0'])[0]) for index in range(1, len(SURVEY_ITEMS) + 1)]
        except ValueError:
            raise ValueError('Answer every item from 1 to 7') from None
        append_survey(self.folder, badge, answers)
        return badge

    def page(self, message: str = '', error: bool = False, form: bool = True) -> str:
        remaining = self.remaining()
        notice = f'<p class="{"error" if error else "done"}">{html.escape(message)}</p>' if message else ''
        if form and remaining:
            options = ''.join(f'<option value="{html.escape(b)}">{html.escape(b)}</option>' for b in remaining)
            items = ''.join(
                f'<fieldset><legend>{html.escape(item)}</legend><div class="scale">'
                + ''.join(f'<label><input type="radio" name="q{i}" value="{s}" required><span>{s}</span></label>'
                          for s in range(1, 8))
                + '</div><div class="ends"><span>Disagree</span><span>Agree</span></div></fieldset>'
                for i, item in enumerate(SURVEY_ITEMS, 1))
            body = (f'<form method="post"><label class="badge">Your badge<select name="badge" required>'
                    f'<option value="">Pick the badge you wore</option>{options}</select></label>'
                    f'{items}<button type="submit">Submit</button></form>')
        elif not remaining:
            body = '<p>Everyone has answered. You can close this page.</p>'
        else:
            body = ''
        return PAGE.format(notice=notice, body=body)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def handler(self) -> type:
        survey = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_: object) -> None:
                pass

            def allowed(self) -> bool:
                if hmac.compare_digest(self.path.split('?')[0].strip('/'), survey.code):
                    return True
                self.send_error(404)
                return False

            def reply(self, status: int, text: str) -> None:
                body = text.encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                if self.allowed():
                    self.reply(200, survey.page())

            def do_POST(self) -> None:
                if not self.allowed():
                    return
                length = int(self.headers.get('Content-Length') or 0)
                if not 0 < length <= 2048:
                    return self.send_error(400)
                form = parse_qs(self.rfile.read(length).decode('utf-8', 'replace'))
                try:
                    badge = survey.submit(form)
                except (ValueError, OSError) as error:
                    return self.reply(400, survey.page(str(error), error=True))
                self.reply(200, survey.page(f'Thanks. Your answers for {badge} are saved.', form=False))

        return Handler


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Post-meeting survey</title>
<style>
body {{ font: 17px/1.4 system-ui, sans-serif; margin: 0 auto; max-width: 34rem; padding: 1rem; color: #1d1d1b; background: #f6f6f4; }}
h1 {{ font-size: 1.3rem; margin: .2rem 0 .4rem; }}
.badge {{ display: block; font-weight: 600; margin: 1rem 0; }}
select {{ display: block; width: 100%; font-size: 1rem; padding: .6rem; margin-top: .3rem; }}
fieldset {{ border: 1px solid #d9d8d2; border-radius: 8px; background: #fff; margin: 0 0 .8rem; padding: .7rem; }}
legend {{ font-weight: 600; padding: 0 .3rem; }}
.scale {{ display: grid; grid-template-columns: repeat(7, 1fr); gap: 4px; }}
.scale input {{ position: absolute; opacity: 0; }}
.scale span {{ display: block; text-align: center; padding: .6rem 0; border: 1px solid #d9d8d2; border-radius: 6px; }}
.scale input:checked + span {{ background: #1f6f43; color: #fff; border-color: #1f6f43; }}
.scale input:focus-visible + span {{ outline: 2px solid #1d1d1b; }}
.ends {{ display: flex; justify-content: space-between; font-size: .85rem; color: #66655f; margin-top: .2rem; }}
button {{ width: 100%; font-size: 1.05rem; padding: .8rem; border: 0; border-radius: 8px; background: #1d1d1b; color: #fff; }}
.error {{ color: #a12a1f; font-weight: 600; }}
.done {{ color: #1f6f43; font-weight: 600; }}
</style></head><body>
<h1>Post-meeting survey</h1>
<p>Rate each statement from 1 (disagree) to 7 (agree).</p>
{notice}{body}
</body></html>
"""
