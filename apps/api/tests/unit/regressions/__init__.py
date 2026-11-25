"""Regression tests, one file per gap-register finding: ``test_f<NN>_<slug>.py``.

Each file is written to fail on the unfixed code first; the failing run is recorded in
``docs/engineering/gap-register.md`` before the production fix lands.

This directory is a package so its module names cannot collide with the flat,
basename-imported modules in ``apps/api/tests/unit/``.
"""
