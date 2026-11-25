"""Property 38: Live credentials abort the test run.

*For any* environment mapping in which any variable value starts with ``rzp_live_``,
``sk_live_``, ``rk_live_``, or ``pk_live_``, the live-credential guard SHALL abort before any
test or network call. *For any* environment without such a value, the guard SHALL allow the
run.

**Validates: Requirements 28.3**

The guard is exercised two ways: the pure ``find_live_credential_variables`` function against
a reference model built from the Req 28.3 prefix list, and the repository-root
``pytest_sessionstart`` hook itself with ``os.environ`` replaced by the generated mapping.
"""

from __future__ import annotations

import os
from typing import cast

import conftest as root_conftest
import pytest
from hypothesis import given
from hypothesis import strategies as st

from properties.strategies import (
    LIVE_CREDENTIAL_PREFIXES_REQ_28_3,
    environment_variable_names,
    live_credential_values,
    non_live_credential_values,
)
from support.live_guard import LIVE_CREDENTIAL_EXIT_CODE, find_live_credential_variables

# ``pytest_sessionstart`` never reads its session argument; a placeholder keeps the hook call
# independent of the running session.
_UNUSED_SESSION = cast(pytest.Session, object())


def _expected_live_variables(environ: dict[str, str]) -> list[str]:
    """Reference model: names whose value starts with a Req 28.3 prefix, exact and case-sensitive."""
    return sorted(
        name
        for name, value in environ.items()
        if any(value.startswith(prefix) for prefix in LIVE_CREDENTIAL_PREFIXES_REQ_28_3)
    )


def _run_session_start(environ: dict[str, str]) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "environ", environ)
        root_conftest.pytest_sessionstart(_UNUSED_SESSION)


@given(
    environ=st.dictionaries(
        environment_variable_names(),
        st.one_of(live_credential_values(), non_live_credential_values()),
        max_size=12,
    )
)
def test_guard_flags_exactly_the_live_credential_variables(environ: dict[str, str]) -> None:
    assert find_live_credential_variables(environ) == _expected_live_variables(environ)


@given(
    environ=st.dictionaries(environment_variable_names(), non_live_credential_values(), max_size=12)
)
def test_environment_without_live_credentials_allows_the_run(environ: dict[str, str]) -> None:
    assert find_live_credential_variables(environ) == []
    _run_session_start(environ)  # must return without calling pytest.exit


@given(
    safe=st.dictionaries(environment_variable_names(), non_live_credential_values(), max_size=8),
    live=st.dictionaries(
        environment_variable_names(), live_credential_values(), min_size=1, max_size=4
    ),
)
def test_any_live_credential_aborts_naming_variables_not_values(
    safe: dict[str, str], live: dict[str, str]
) -> None:
    environ = {**safe, **live}
    with pytest.raises(pytest.exit.Exception) as aborted:
        _run_session_start(environ)

    assert aborted.value.returncode == LIVE_CREDENTIAL_EXIT_CODE
    message = aborted.value.msg
    for name in live:
        assert name in message
    for value in live.values():
        assert value not in message
        # The secret part after the prefix never leaks either (it starts with the marker).
        secret_part = value.split("_live_", 1)[1]
        assert secret_part not in message
