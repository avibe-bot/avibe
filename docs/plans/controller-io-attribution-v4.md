# Controller I/O: bound history and measure synchronous work

The previous process partition conserves bytes but misses several worker-side writes, and a keyed SQLite search can still walk accepted history. Keep storage, recovery, durability and diagnostic routes compatible.

- Test bound and literal plans with and without statistics: successful filtering alone misses history-dependent work. Preserve Show/human classification and ordered recovered watches on readers missing a hint.
- Compare the committed definition post-image to an exact mirror baseline. Reload counts alone miss ABA and failed writes: exercise competing writers, repair, retirement and generation publication.
- Exercise carry boundaries, per-snapshot roster hydration, pruning ownership races and catalog replacement. Existing output checks alone do not detect repeated reads or stale shared state.
- Verify process-byte conservation under nesting and contention, and numeric-only logical counters at actual I/O boundaries. Do not change artifact capture, cleanup safety, checkpoints or metering timers.

After deployment compare total process rates and logical counters under comparable work. Reclassification alone is not a reduction in device traffic.
