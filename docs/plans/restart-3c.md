# Restart 3C: retire dead state and keep readiness responsive

Keep storage preparation and relocation ahead of credential resolution. Overlap that one fresh runtime read with the controller import, join before construction, and load optional transport and authentication dependencies on use. Test both failure paths and fresh-process imports; existing tests run with populated module caches.

After durable recovery, give the control listener a bounded chance to register before publishing readiness. Give the first health request time to run before optional work competes for the same loop. Test a real listener with a slow startup hook and the failed-listener fallback; publication order alone does not exercise HTTP.

Retire watchdog indexes on stop. Roll back warm freeze on unexpected listener loss, not intentional process shutdown. Drop controller-owned graph edges only after cleanup, logging drain and safe lock release. Check normal finalizers and measure the post-atexit tail in isolated children. Keep direct transport shutdown serial: pairing and turnover require supervisor retirement before ingress teardown.

No migration, UI change, credential cache, early lock release or forced exit. Isolated segment measurements do not establish live restart time.

Verification: fresh CPython 3.15.2 children, three pairs per segment, medians in ms vs `e3974741e9`: frozen 500k-list owner, atexit to observed exit 159.6 → 9.3; publication to authenticated health 200 with a 400 ms first tick 559.6 → 21.6; simulated 330 ms unseal and 400 ms import 803.4 → 442.8. Fresh `-I -B` imports: controller 1466 → 1324, UI server 2893 → 2743. Import timings were noisy; these intervals overlap and must not be added together.
