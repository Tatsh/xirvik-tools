"""Configuration for Pytest."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, NoReturn
import os
import re

from click.testing import CliRunner
from keyring.backend import KeyringBackend
from keyring.credentials import SimpleCredential
from typing_extensions import override
import keyring
import platformdirs
import pytest

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable, Iterator
    import pathlib

    from niquests_mock import MockRoute, MockRouter

if os.getenv('_PYTEST_RAISE', '0') != '0':  # pragma no cover

    @pytest.hookimpl(tryfirst=True)
    def pytest_exception_interact(call: pytest.CallInfo[None]) -> NoReturn:
        assert call.excinfo is not None
        raise call.excinfo.value

    @pytest.hookimpl(tryfirst=True)
    def pytest_internalerror(excinfo: pytest.ExceptionInfo[BaseException]) -> NoReturn:
        raise excinfo.value


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


class MemoryKeyring(KeyringBackend):
    """In-memory keyring backend."""

    priority = 1
    """Backend priority."""
    def __init__(self) -> None:
        # KeyringBackend.__init__ has no annotations upstream.
        super().__init__()  # type: ignore[no-untyped-call]
        self.passwords: dict[tuple[str, str], str] = {}

    @override
    def delete_password(self, service: str, username: str) -> None:
        del self.passwords[service, username]

    @override
    def get_credential(self, service: str, username: str | None) -> SimpleCredential | None:
        return next(
            (SimpleCredential(u, p)
             for (s, u), p in self.passwords.items() if s == service and username in {None, u}),
            None)

    @override
    def get_password(self, service: str, username: str) -> str | None:
        return self.passwords.get((service, username))

    @override
    def set_password(self, service: str, username: str, password: str) -> None:
        self.passwords[service, username] = password


@pytest.fixture(autouse=True)
def memory_keyring() -> Iterator[MemoryKeyring]:
    previous = keyring.get_keyring()
    backend = MemoryKeyring()
    keyring.set_keyring(backend)
    yield backend
    keyring.set_keyring(previous)


@pytest.fixture(autouse=True)
def cache_dir(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    path = tmp_path / 'cache'
    monkeypatch.setattr(platformdirs, 'user_cache_path', lambda name: path / name)
    return path / 'xirvik'


@pytest.fixture
def login_route(niquests_mock: MockRouter) -> MockRoute:
    return niquests_mock.post(re.compile(r'.*/dashboard/api/auth/login$')).respond(json={
        'ok': True,
        'token': 'tok',
        'user': 'some_name'
    })


@pytest.fixture
def tmp_netrc(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    netrc = tmp_path / '.netrc'
    netrc.write_text('machine machine.com login some_name password pass\n')
    monkeypatch.setenv('HOME', str(tmp_path))
    return netrc


async def alist(ait: AsyncIterator[Any]) -> list[Any]:
    """Collect an async iterator into a list."""
    return [item async for item in ait]


async def async_iter(items: Iterable[Any]) -> AsyncIterator[Any]:  # ruff:ignore[unused-async]
    """
    Create an async iterator from a sync iterable.

    Parameters
    ----------
    items : Iterable[Any]
        Items to iterate over.

    Yields
    ------
    Any
        Each item from the iterable.
    """
    for item in items:
        yield item
