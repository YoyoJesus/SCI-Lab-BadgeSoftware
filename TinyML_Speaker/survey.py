"""Post-meeting survey, filled in by one participant at a time."""
from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import ttk
from typing import Optional

from meeting import SURVEY_ITEMS, append_survey, load_survey


class SurveyForm:
    def __init__(self, window: tk.Misc, folder: Path, badges: list[str], url: Optional[str] = None):
        self.window = window
        self.folder = folder
        self.badges = badges
        window.title('Post-meeting survey')
        frame = ttk.Frame(window, padding=16)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='Pick the badge you wore, then rate each statement from 1 (disagree) to 7 (agree).',
                  wraplength=520).grid(row=0, column=0, columnspan=8, sticky='w', pady=(0, 10))
        ttk.Label(frame, text='Your badge').grid(row=1, column=0, sticky='w')
        self.badge = tk.StringVar()
        self.badge_box = ttk.Combobox(frame, textvariable=self.badge, state='readonly', width=18)
        self.badge_box.grid(row=1, column=1, columnspan=4, sticky='w', pady=4)
        self.answers = [tk.IntVar(value=0) for _ in SURVEY_ITEMS]
        for index, (item, answer) in enumerate(zip(SURVEY_ITEMS, self.answers)):
            ttk.Label(frame, text=item, wraplength=260).grid(row=2 + index, column=0, sticky='w', pady=6)
            for score in range(1, 8):
                ttk.Radiobutton(frame, text=str(score), value=score, variable=answer).grid(
                    row=2 + index, column=score, padx=2)
        self.status = tk.StringVar()
        ttk.Label(frame, textvariable=self.status, wraplength=520).grid(
            row=3 + len(SURVEY_ITEMS), column=0, columnspan=8, sticky='w', pady=(10, 0))
        ttk.Button(frame, text='Submit', command=self.submit).grid(
            row=4 + len(SURVEY_ITEMS), column=0, sticky='w', pady=(8, 0))
        if url:
            self.show_link(frame, url)
        self.refresh()

    def show_link(self, frame: ttk.Frame, url: str) -> None:
        import qrcode
        code = qrcode.QRCode(border=2)
        code.add_data(url)
        code.make(fit=True)
        matrix = code.get_matrix()
        cell = 6
        self.qr = tk.Canvas(frame, width=len(matrix) * cell, height=len(matrix) * cell, background='white',
                            highlightthickness=0)
        for y, row in enumerate(matrix):
            for x, dark in enumerate(row):
                if dark:
                    self.qr.create_rectangle(x * cell, y * cell, (x + 1) * cell, (y + 1) * cell,
                                             fill='black', width=0)
        self.qr.grid(row=1, column=8, rowspan=len(SURVEY_ITEMS) + 2, sticky='n', padx=(24, 0))
        ttk.Label(frame, text=f'Or scan to answer on your phone:\n{url}', wraplength=220).grid(
            row=3 + len(SURVEY_ITEMS), column=8, rowspan=2, sticky='n', padx=(24, 0))
        self.poll()

    def poll(self) -> None:
        """Drop badges answered on phones from the list without clearing a half-filled form."""
        if not self.window.winfo_exists():
            return
        remaining = self.remaining()
        self.badge_box.configure(values=remaining)
        if self.badge.get() and self.badge.get() not in remaining:
            self.badge.set('')
        if not remaining:
            self.status.set('Everyone has answered. You can close this window.')
        self.window.after(2000, self.poll)

    def remaining(self) -> list[str]:
        answered = set(load_survey(self.folder)['Badge_Name'])
        return [badge for badge in self.badges if badge not in answered]

    def refresh(self) -> None:
        remaining = self.remaining()
        self.badge_box.configure(values=remaining)
        self.badge.set('')
        for answer in self.answers:
            answer.set(0)
        if not remaining:
            self.status.set('Everyone has answered. You can close this window.')

    def submit(self) -> None:
        badge = self.badge.get()
        if not badge:
            self.status.set('Pick your badge first.')
            return
        try:
            append_survey(self.folder, badge, [answer.get() for answer in self.answers])
        except (ValueError, OSError) as error:
            self.status.set(str(error))
            return
        self.refresh()
        if self.remaining():
            self.status.set('Saved. Pass the computer to the next person.')


def launch(folder: Path, badges: list[str], phone: bool = False, port: Optional[int] = None) -> None:
    server = None
    if phone:
        from phone_survey import PORT, PhoneSurvey
        server = PhoneSurvey(folder, badges, port=PORT if port is None else port)
        print(f'Phone survey: {server.url}')
    root = tk.Tk()
    SurveyForm(root, folder, badges, server.url if server else None)
    try:
        root.mainloop()
    finally:
        if server:
            server.close()
