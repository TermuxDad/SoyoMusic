# PyTgCalls 3.0.1 migration notes

Pinned runtime:
- kurigram[fast]==2.2.28
- py-tgcalls==3.0.1
- ntgcalls==3.0.7

Code migration:
- Removed the PyTgCalls 2.x `cache_duration` constructor argument. PyTgCalls 3.0.1's constructor accepts the MTProto client and `workers`.
- `Call` is now a plain manager class. It owns five independent `PyTgCalls` instances and should not inherit from `PyTgCalls` without initializing its base.
- Existing 3.x-supported calls (`play`, `pause`, `resume`, `leave_call`, `on_update`) and stream types are retained.

Validation note:
- Python syntax compilation can be run locally without installing native dependencies.
- A real Telegram voice-chat test is still required after installing the pinned wheels; it cannot be performed from this archive-only environment.
