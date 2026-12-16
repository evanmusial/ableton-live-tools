"""Start coverage.py in CLI subprocesses during coverage runs.

Python imports a discoverable sitecustomize module during interpreter startup.
The documented coverage command adds this directory to PYTHONPATH and sets
COVERAGE_PROCESS_START to .coveragerc, so subprocesses launched by CLI tests
join the coverage run without changes to production entry points.

This is opt-in tooling: ordinary unittest runs need not expose this directory.
When enabling it, install coverage.py first; the import is intentionally not
suppressed. .coveragerc requests parallel data files so independent subprocesses
can be combined after the suite, then evaluated against the report threshold.
"""

import coverage


# coverage.py reads COVERAGE_PROCESS_START itself. With that variable absent
# it does not start collection; with it present the configuration governs
# startup and process-exit data saving for this interpreter.
coverage.process_startup()
