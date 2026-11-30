"""Offline evals of the scorer's learning loop (#1331). Made-up data only.

Nothing in this package reads an instance's database, config or files, and nothing writes a
``cost_log`` row. ``stats`` and ``report`` are pure; ``made_up_data`` is pure except for an in-memory
database and the tracked data files; ``learning_loop`` works on a scratch database in its own folder.
"""
