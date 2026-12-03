"""Seal an already populated, test-owned home under the landed restart admission."""
from contextlib import ExitStack, contextmanager

import pytest

from storage.device_cutover import verify_sealed_source
from storage.device_cutover_admission import CutoverUILease
from tests.fixtures.cutover_admission import admitted, seal_main
from vibe import runtime


@contextmanager
def upgraded_home():
    with ExitStack() as lifetime:
        gate = lifetime.enter_context(CutoverUILease())
        # The only predecessor was the isolated writer subprocess, already joined.
        # Release the service handle only after its guard borrow has ended.
        lifetime.callback(runtime.release_service_instance_lock)
        guard = lifetime.enter_context(admitted(gate))
        seal_main(guard)
        yield verify_sealed_source(guard=guard)


@pytest.fixture
def seal_home(request, monkeypatch):
    # Oracle and slice exercise identical live consumers and commit boundaries.
    with ExitStack() as stack:
        def seal():
            source = stack.enter_context(upgraded_home())
            if getattr(request, 'param', 'slice') == 'full':
                from tests.fixtures.device_evidence_oracle import use_full_sources
                use_full_sources(stack, monkeypatch, source)
            return source
        yield seal
