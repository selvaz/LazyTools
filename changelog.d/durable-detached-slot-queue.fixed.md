`lazytools-code-bridge run --detach --wait-for-slot` now keeps its queue waiter
in the detached worker and bounds the wait with `--slot-timeout` (six hours by
default). Queued jobs remain visible and cancellable while waiting, then start
when their engine slot becomes available.
