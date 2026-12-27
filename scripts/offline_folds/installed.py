"""Use installed startup and single controller. No router or provider changes."""
import asyncio


def serve(comparison):
    from vibe import service_main
    load = service_main._load_controller

    def load_once(config, logger):
        service_main._load_controller = load
        base, settings = load(config, logger)

        class Controller(base):
            _comparison = None

            async def _on_runtime_ready(self):
                await super()._on_runtime_ready()
                if not self.shutdown_requested and self._comparison is None:
                    assert self._loop is asyncio.get_running_loop()
                    self._comparison = asyncio.create_task(comparison(self))

        return Controller, settings

    service_main._load_controller = load_once
    service_main.main()
