"""Focused reduced-window fixture check; offline mock, one serial pair, no sockets."""
import asyncio
import os
from pathlib import Path
import re

import httpx
from admission import Admission
from binding import Binding
from bounds import Budget, Clock, T0
from check_binding import Offline
from playback import Playback, blank_history, sample, template, SID
from scenario import CASES
from standin import NOW, ANSWER


class Dummy(Offline):
    session = SID
    window = 100000
    output = 8000

    def reply(self):
        state = self.operation.phase
        n = round(state.first_fold_size * state.ratio)
        if state.final:
            return ANSWER, 20000
        if self.sent % 5 in (1, 3):
            left = (self.scratch / 'mind.md').read_text()
            old = re.findall(r'^\(none yet:[^\n]*\)$', left, re.M)
            edits = [dict(oldText=o, newText=f'- [ ] 记录（{i}）。') for i, o in enumerate(dict.fromkeys(old))]
            if not edits:
                edits = [dict(oldText='（0）', newText='（新）')]
            return ('edit', dict(path=str(self.scratch / 'mind.md'), edits=edits)), n
        return '<checkpoint>\n' + NOW + '\n</checkpoint>', n
