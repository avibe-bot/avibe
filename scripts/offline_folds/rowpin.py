"""Only in the hosted isolated rehearsal. No network, authorization or operational controls."""
from scenario import CASES


class RowPin:
    def __init__(self, generation):
        assert generation == 'synthetic'

    def consume(self, allowed):
        assert allowed()
        return {c[0]: 'src_' + str(i+1)*12 for i, c in enumerate(CASES.values())}
