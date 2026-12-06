"""Live preview for ``kivyforge run --watch`` (docs/design/dev/run-watch-proposal.md).

The platform-neutral half: a polling watcher (:mod:`.watch`), the rule that
decides whether a change needs a full build (:mod:`.classify`), and the loop
that ties them to a platform's build, send and restart (:mod:`.loop`). Each
mobile backend supplies a :class:`~.loop.LiveTarget`.
"""
