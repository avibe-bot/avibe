"""Two local boundaries: authority at release; command acceptance at commit."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

from core.mobile_health_contract import MobileError


_current = ContextVar('device_schedule_admission', default=None)
_output = ContextVar('device_command_output', default=None)


class CommandOutput:
    """A synchronous writer that returns only after the CLI has flushed its output."""
    def __init__(self, write):
        self.write = write
        self.attempted = False
        self.written = False

    def deliver(self, response):
        self.attempted = True
        self.write(response)
        self.written = True


def run_with_output(write, command, *args, **kwargs):
    output = CommandOutput(write)
    token = _output.set(output)
    try:
        result = command(*args, **kwargs)
        if not output.written:
            output.deliver(result)
    finally:
        _output.reset(token)


def command_output():
    return _output.get()


class TargetVeto(MobileError):
    """Only the selected target lost its admitted activity window, not the owner proof."""
    def __init__(self):
        super().__init__('instance_eligibility_unavailable', 503)


class LeaseDeadline(Exception):
    """Internal rollback: do not publish the staged first lease."""


class EvidenceRefusal(Exception):
    """The proposed refusal is not an answer. Re-evaluate this read-only predicate after rollback."""
    def __init__(self, predicate):
        super().__init__()
        self.predicate = predicate


def checked(predicate):
    """Run a scoped read-only decision. Its refusal must cross the evidence boundary."""
    try:
        return predicate()
    except MobileError as error:
        if error.status >= 500:
            raise
        raise EvidenceRefusal(predicate) from None


class Admission:
    """A per-transaction decision, never a reusable owner proof."""
    def __init__(self):
        self.idle_from = self.idle_until = None
        self.bearer_until = None
        self.empty_poll_replied = False
        self.first_deadline = None
        self.push_deadline = None
        self.ttl = None

    @contextmanager
    def bind(self):
        token = _current.set(self)
        try:
            yield
        finally:
            _current.reset(token)

    def target(self, until):
        from storage.device_channel_registry import idle_window_start
        start = idle_window_start(until)
        self.idle_from = start if self.idle_from is None else max(self.idle_from, start)
        self.idle_until = until if self.idle_until is None else min(self.idle_until, until)

    def first_lease(self, deadline):
        self.first_deadline = deadline

    def decide(self, *, wall, monotonic, proof, started, attachment=None):
        # Both clock reads are HERE, after any writer/attachment contention, not
        # carried over from the scan. A sticky lease has no first_deadline.
        if attachment is not None and attachment.is_set():
            raise MobileError('poll_detached', 409)
        now = proof.decision_wall(wall=wall, elapsed=monotonic)
        if now is None:
            raise MobileError('instance_eligibility_unavailable', 503)
        from storage.device_channel_registry import idle_window_start
        if self.bearer_until is not None and not idle_window_start(self.bearer_until) <= now < self.bearer_until:
            raise MobileError('instance_eligibility_unavailable', 503)
        if ((self.idle_from is not None and now < self.idle_from) or
                (self.idle_until is not None and now >= self.idle_until)):
            raise TargetVeto()
        if self.first_deadline is not None and now >= self.first_deadline:
            raise LeaseDeadline
        if self.push_deadline is not None:
            self.ttl = int(self.push_deadline - now)
            if self.ttl <= 0:
                raise MobileError('push_delivery_unavailable', 409)
        return now


def selected_link(row, cutoff):
    serving = _current.get()
    if serving is not None:
        serving.target(cutoff)
    return row


class AcceptedReceipt:
    """The fallback exists iff the private commit returned successfully."""
    def __init__(self):
        self.pending = self.accepted = None
        self.commit_attempted = False

    def attempting_commit(self):
        self.commit_attempted = True

    @staticmethod
    def facts(request):
        facts = {k:request[k] for k in ('id','capability','operation','device_id','device','state','notified')}
        if request.get('reason') == 'item_not_managed' and request['operation'] in ('alarm.cancel','reminder.cancel') and request['state']=='failed':
            facts['reason'] = 'item_not_managed'
        # An uncertain managed-item match is a status fact, not original intent.
        if request.get('item_state') in ('unknown', 'canceling'):
            facts['item_state'] = request['item_state']
        return facts

    def stage(self, response):
        # Only ``reused is True`` (a cancel that returned an existing removal) rides beside the request facts.
        self.pending = {k:v if k == 'reused' and v is True else self.facts(v) for k,v in response.items()}

    def committed(self):
        self.accepted = self.pending

    def observed(self, response):
        # An authorized later outcome can refine delivery facts, never add
        # intent to the fallback. Keep both IDs for a withdrawing command.
        for key, row in response.items():
            self.accepted[key] = self.facts(row)
        return response

    @classmethod
    def run(cls, command, *args):
        receipt = cls()
        try:
            return command(receipt, *args)
        except Exception:
            if receipt.commit_attempted and receipt.accepted is None:
                raise MobileError('execution_unknown', 503) from None
            output = command_output()
            if receipt.accepted is None or (output is not None and output.attempted and not output.written):
                raise
            return receipt.accepted
