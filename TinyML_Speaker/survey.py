"""Post-meeting survey, filled in by one participant at a time."""
from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import ttk

from meeting import SURVEY_ITEMS, append_survey, load_survey


class SurveyForm:
    def __init__(self, window: tk.Misc, folder: Path, badges: list[str]):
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
        self.refresh()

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


def launch(folder: Path, badges: list[str]) -> None:
    root = tk.Tk()
    SurveyForm(root, folder, badges)
    root.mainloop()
