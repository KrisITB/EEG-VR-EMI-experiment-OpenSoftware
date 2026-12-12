"""Run checks: the checks that decide whether a Run may start, as modules.

``contract.py`` is the interface, ``registry.py`` the one ordered list of
active checks, ``controller.py`` the runner, and ``checks/`` one module per
check. See ``contract.py`` for the rules a check module follows.
"""
