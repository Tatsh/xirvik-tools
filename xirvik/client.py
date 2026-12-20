"""Client for ruTorrent."""
from __future__ import annotations

from datetime import UTC, datetime
from functools import cached_property
from http import HTTPStatus
from netrc import netrc
from pathlib import Path
from typing import TYPE_CHECKING, Any, ForwardRef, Literal, Self, cast, overload
from urllib.parse import quote, urlsplit
import inspect
import json
import logging
import time
import xmlrpc.client as xmlrpc

from anyio.to_thread import run_sync
from keyring.errors import KeyringError
from niquests import AsyncResponse, AsyncSession, PreparedRequest
from niquests.adapters import AsyncHTTPAdapter
from typing_extensions import override
from urllib3.util import Retry
import anyio
import keyring
import niquests
import platformdirs

from .typing import (
    FileDownloadStrategy,
    FilePriority,
    SavedCookie,
    TorrentInfo,
    TorrentTrackedFile,
)
from .utils import parse_header

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
    from types import TracebackType

    from niquests.structures import CaseInsensitiveDict

__all__ = ('LoginError', 'UnexpectedruTorrentError', 'XirvikClient', 'ruTorrentClient')

log = logging.getLogger(__name__)

KEYRING_SERVICE_PREFIX = 'xirvik:'
"""
Prefix of the keyring service name. The host name without the port follows it.

:meta hide-value:
"""
LOGIN_PATH = '/dashboard/api/auth/login'
"""
Path of the dashboard login endpoint.

:meta hide-value:
"""
SESSION_COOKIE_NAME = '__Host-XirvikSession'
"""
Name of the session cookie set by the dashboard login endpoint.

:meta hide-value:
"""


class LoginError(Exception):
    """Raised when logging in to the dashboard fails."""


class UnexpectedruTorrentError(Exception):
    """Raised when an unexpected error occurs."""


class ListTorrentsError(Exception):
    """Raised when ``ruTorrentClient.list_torrents`` has an exception."""


FIRST_YEAR_XIRVIK = 2009


def _keyring_credentials(hostname: str, name: str | None) -> tuple[str, str] | None:
    try:
        credential = keyring.get_credential(f'{KEYRING_SERVICE_PREFIX}{hostname}', name)
    except KeyringError:
        log.debug('Keyring lookup failed.', exc_info=True)
        return None
    if credential is None or not credential.username or not credential.password:
        return None
    return credential.username, credential.password


def _netrc_credentials(netrc_path: str | Path, hostname: str,
                       name: str | None) -> tuple[str, str] | None:
    try:
        netrc_data = netrc(netrc_path).authenticators(hostname)
    except FileNotFoundError:
        return None
    match netrc_data:
        case (login, _, str() as password) if not name or login == name:
            return login, password
        case _:
            return None


def _is_login_rejection(status_code: int | None, location: object) -> bool:
    if status_code in {HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN}:
        return True
    return (status_code is not None
            and HTTPStatus.MULTIPLE_CHOICES <= status_code < HTTPStatus.BAD_REQUEST
            and urlsplit(str(location or '')).path == LOGIN_PATH)


class _LoginRefreshingSession(AsyncSession):
    def __init__(self, refresh_rejected_login: Callable[[], Awaitable[bool]]) -> None:
        super().__init__()
        self._refresh_rejected_login = refresh_rejected_login

    # AsyncSession makes the synchronous Session.send asynchronous. Mypy cannot express the
    # change as a compatible override.
    @overload  # type: ignore[override]
    async def send(self, request: PreparedRequest, *, stream: Literal[True],
                   **kwargs: Any) -> AsyncResponse:
        ...

    @overload
    async def send(self, request: PreparedRequest, **kwargs: Any) -> niquests.Response:
        ...

    @override
    async def send(self, request: PreparedRequest,
                   **kwargs: Any) -> niquests.Response | AsyncResponse:
        response = cast('niquests.Response | AsyncResponse', await super().send(request, **kwargs))
        # Each redirect hop is sent through here again with redirects disabled. Only the outermost
        # call sees the whole chain.
        if (not kwargs.get('allow_redirects', True) or not any(
                _is_login_rejection(r.status_code,
                                    r.headers.get('Location') if r.headers else None)
                for r in (*response.history, response))
                or not await self._refresh_rejected_login()):
            return response
        retry = request.copy()
        # A prepared request always has headers. Otherwise prepare_cookies() fails.
        cast('CaseInsensitiveDict[str | bytes, str | bytes]', retry.headers).pop('Cookie', None)
        retry.prepare_cookies(self.cookies)
        return cast('niquests.Response | AsyncResponse', await super().send(retry, **kwargs))


class XirvikClient:
    """
    Client for a Xirvik host. Logs in to the dashboard and stores the authenticated session.

    Parameters
    ----------
    host : str
        Hostname with no protocol.

    name : str | None
        Username.

    password : str | None
        Password.

        If no password is passed, the system keyring is searched for the service
        ``xirvik:<host name>`` (for example, ``keyring set xirvik:example.xirvik.com user``),
        restricted to ``name`` if it is passed. If the keyring has no entry or cannot be used,
        ``~/.netrc`` is searched with the host name. The path can be overridden with the
        ``netrc_path`` argument. A netrc entry is only used if its login matches ``name``, when
        ``name`` is passed.

    max_retries : int
        Number of tries to retry any request.

    netrc_path : str | Path | None
        netrc file path.

    backoff_factor : int
        Factor used to calculate back-off time when retrying requests.

    Raises
    ------
    ValueError
        If no credentials are found for the host, or if username or password is not provided.
    """
    def __init__(self,
                 host: str,
                 name: str | None = None,
                 password: str | None = None,
                 max_retries: int = 10,
                 netrc_path: str | Path | None = None,
                 backoff_factor: int = 1) -> None:
        hostname = host.split(':', maxsplit=1)[0]
        if password is None and (credentials :=
                                 (_keyring_credentials(hostname, name) or _netrc_credentials(
                                     netrc_path or Path('~/.netrc').expanduser(), hostname, name))):
            name, password = credentials
        if not name and not password:
            msg = f'No keyring or netrc entry found for {host}'
            raise ValueError(msg)
        if name is None:
            msg = 'Username is required'
            raise ValueError(msg)
        if password is None:
            msg = 'Password is required'
            raise ValueError(msg)
        self.name = name
        """Username for authentication."""
        self.password = password
        """Password for authentication."""
        self.host = host
        """Hostname with no protocol."""
        retry = Retry(connect=max_retries,
                      read=max_retries,
                      redirect=False,
                      backoff_factor=backoff_factor)
        self._http_adapter = AsyncHTTPAdapter(max_retries=cast('Any', retry))
        self._session = _LoginRefreshingSession(self._refresh_rejected_login)
        self._session.mount('http://', self._http_adapter)
        self._session.mount('https://', self._http_adapter)
        self._using_cached_cookie = False

    async def aclose(self) -> None:
        """Close the underlying HTTP session and release resources."""
        await self._session.close()

    async def login(self) -> None:
        """
        Log in to the dashboard. The session cookie is stored for subsequent requests.

        If a session cookie that has not expired is cached in :py:attr:`cookie_cache_path`, it
        is used instead and no login request is made. After a successful login, the session
        cookie is written to the cache with mode ``0600``. If the server later rejects a cached
        cookie (HTTP 401, HTTP 403, or a redirect to the login page), the client logs in again
        and repeats the request once.

        The method is called automatically when the client is used as an async context manager.

        Raises
        ------
        LoginError
            If the response is not JSON or does not report success.
        """
        if await self._load_cached_cookie():
            log.debug('Using cached session cookie from `%s`.', self.cookie_cache_path)
            self._using_cached_cookie = True
            return
        r = await self._session.post(self.login_uri, auth=self.auth)
        r.raise_for_status()
        msg = f'Login failed for user `{self.name}`.'
        try:
            data = r.json()
        except niquests.exceptions.JSONDecodeError as e:
            raise LoginError(msg) from e
        if not isinstance(data, dict) or not data.get('ok'):
            raise LoginError(msg)
        if (SESSION_COOKIE_NAME not in self._session.cookies.get_dict()
                and (token := data.get('token'))):
            log.debug('Login response did not set a session cookie. Using the token from the body.')
            cast('Any', self._session.cookies).set(SESSION_COOKIE_NAME,
                                                   str(token),
                                                   domain=self.hostname,
                                                   path='/',
                                                   secure=True)
        await self._save_cookie()

    async def _refresh_rejected_login(self) -> bool:
        if not self._using_cached_cookie:
            return False
        log.debug('Cached session cookie was rejected. Logging in again.')
        self._using_cached_cookie = False
        await anyio.Path(self.cookie_cache_path).unlink(missing_ok=True)
        self._session.cookies.clear()
        await self.login()
        return True

    async def _load_cached_cookie(self) -> bool:
        try:
            saved: SavedCookie = json.loads(await anyio.Path(
                self.cookie_cache_path).read_text(encoding='utf-8'))
            if saved['expires'] is not None and saved['expires'] <= time.time():
                return False
            cast('Any', self._session.cookies).set(saved['name'],
                                                   saved['value'],
                                                   domain=saved['domain'],
                                                   expires=saved['expires'],
                                                   path=saved['path'],
                                                   secure=saved['secure'])
        except (FileNotFoundError, KeyError, TypeError, json.JSONDecodeError):
            return False
        return True

    async def _save_cookie(self) -> None:
        cookie = next((c for c in self._session.cookies if c.name == SESSION_COOKIE_NAME), None)
        if cookie is None or not cookie.value:
            log.debug('No session cookie to cache.')
            return
        path = anyio.Path(self.cookie_cache_path)
        await path.parent.mkdir(parents=True, exist_ok=True)
        await path.touch(mode=0o600, exist_ok=True)
        await path.chmod(0o600)
        await path.write_text(json.dumps(SavedCookie(domain=cookie.domain,
                                                     expires=cookie.expires,
                                                     name=cookie.name,
                                                     path=cookie.path,
                                                     secure=cookie.secure,
                                                     value=cookie.value),
                                         indent=2,
                                         sort_keys=True),
                              encoding='utf-8')

    async def __aenter__(self) -> Self:
        """
        Enter the async context manager and log in.

        Returns
        -------
        Self
            The client instance.
        """
        await self.login()
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc_val: BaseException | None,
                        exc_tb: TracebackType | None) -> None:
        """Exit the async context manager and close the session."""
        await self.aclose()

    @property
    def session(self) -> AsyncSession:
        """HTTP session that includes the login session cookie after :py:meth:`login`."""
        return self._session

    @cached_property
    def http_prefix(self) -> str:
        """HTTP URI for the host."""
        return f'https://{self.host:s}'

    @cached_property
    def cookie_cache_path(self) -> Path:
        """Path of the file the session cookie is cached in."""
        return platformdirs.user_cache_path('xirvik') / f'session-{self.hostname}-{self.name}.json'

    @cached_property
    def hostname(self) -> str:
        """Host name without the port."""
        return self.host.split(':', maxsplit=1)[0]

    @cached_property
    def login_uri(self) -> str:
        """HTTP URI of the dashboard login endpoint."""
        return f'{self.http_prefix}{LOGIN_PATH}'

    @cached_property
    def auth(self) -> tuple[str, str]:
        """Basic authentication credentials used to log in."""
        return (self.name, self.password)


class ruTorrentClient(XirvikClient):  # ruff:ignore[non-camel-case-class-name]
    """
    ruTorrent client class.

    `Reference on RPC returned fields.`_

    .. _Reference on RPC returned fields.: https://goo.gl/DvmW4c
    """
    @cached_property
    def multirpc_action_uri(self) -> str:
        """HTTP ``multirpc/action.php`` URI for the host."""
        return f'{self.http_prefix}/rtorrent/plugins/multirpc/action.php'

    @cached_property
    def datadir_action_uri(self) -> str:
        """HTTP ``datadir/action.php`` URI for the host."""
        return f'{self.http_prefix}/rtorrent/plugins/datadir/action.php'

    @cached_property
    def add_torrent_uri(self) -> str:
        """HTTP URI to POST torrents to."""
        return f'{self.http_prefix}/rtorrent/php/addtorrent.php?'

    async def add_torrent(self, filepath: str, *, start_now: bool = True) -> None:
        """
        Add a torrent. Use ``start_now=False`` to start paused.

        Parameters
        ----------
        filepath : str
            File path to the torrent file.
        start_now : bool
            If the torrent should start immediately.
        """
        filepath_obj = anyio.Path(filepath)
        content = await filepath_obj.read_bytes()
        (await self._session.post(self.add_torrent_uri,
                                  data={'torrents_start_stopped': 'on'} if not start_now else {},
                                  files={'torrent_file': (str(
                                      filepath_obj.name), content)})).raise_for_status()

    async def list_torrents(self) -> AsyncIterator[TorrentInfo]:
        """
        Get all torrent information.

        Yields
        ------
        TorrentInfo
            Information about each torrent.

        Raises
        ------
        ListTorrentsError
            If the response is not as expected.
        """
        r = await self._session.post(self.multirpc_action_uri,
                                     data={
                                         'mode': 'list',
                                         'cmd': 'd.custom=seedingtime'
                                     })
        r.raise_for_status()
        possible_dict = cast('dict[str, list[Any]]', r.json()['t'])
        if not hasattr(possible_dict, 'items'):
            log.debug('Returned: %s', possible_dict)
            msg = f'Unexpected type in response: {type(possible_dict)}'
            raise ListTorrentsError(msg)
        annots = inspect.get_annotations(TorrentInfo)
        for hash_, x in possible_dict.items():
            del x[34]  # Delete unknown field
            type_cls: ForwardRef
            for i, (type_cls, val) in enumerate(
                    zip((t[1] for t in list(annots.items())[1:]), (y.strip() for y in x),
                        strict=False)):
                match type_cls.__forward_arg__:
                    case 'datetime | None':
                        try:
                            x[i] = datetime.fromtimestamp(float(val.strip() or '0'), UTC)
                            # First year xirvik.com existed
                            if x[i].year < FIRST_YEAR_XIRVIK:
                                x[i] = None
                        except ValueError:  # pragma no cover
                            x[i] = None
                    case 'int':
                        x[i] = int(val)
                    case 'float':
                        x[i] = float(val)
                    case 'bool':
                        x[i] = bool(int(val))
                    case 'HashingState' | 'State':
                        x[i] = int(val)
                    case _:
                        x[i] = val
            yield TorrentInfo(hash_, *x)

    async def get_torrent(self, hash_: str) -> tuple[niquests.Response, str]:
        r"""
        Prepare to get a torrent file given a hash.

        Parameters
        ----------
        hash\_ : str
            Hash of the torrent.

        Returns
        -------
        tuple[niquests.Response, str]
            :py:class:`~niquests.Response` object and the file name string.
        """
        source_torrent_uri = (f'{self.http_prefix}/rtorrent/plugins/source/'
                              f'action.php?hash={hash_}')
        r = await self._session.get(source_torrent_uri, stream=True)
        r.raise_for_status()
        fn = parse_header(str(r.headers['content-disposition']))[1]['filename']
        return r, fn

    async def move_torrent(self,
                           torrent_hash: str,
                           target_dir: str,
                           *,
                           fast_resume: bool = True) -> None:
        """
        Move a torrent's files to somewhere else on the server.

        Parameters
        ----------
        torrent_hash : str
            Hash of the torrent.
        target_dir : str
            Must be a valid and usable directory.
        fast_resume : bool
            Use fast resumption.

        Raises
        ------
        UnexpectedruTorrentError
            If the server returns errors in the response.
        """
        r = await self._session.post(self.datadir_action_uri,
                                     data={
                                         'hash': torrent_hash,
                                         'datadir': target_dir,
                                         'move_addpath': '1',
                                         'move_datafiles': '1',
                                         'move_fastresume': '1' if fast_resume else '0'
                                     })
        r.raise_for_status()
        json = r.json()
        if json.get('errors'):
            raise UnexpectedruTorrentError(str(json['errors']))

    async def set_label_to_hashes(self, **kwargs: Any) -> None:
        """
        Set a label to a list of info hashes. The label can be a new label.

        To remove a label, pass an empty string as the ``label`` keyword argument.

        Example use::

            client.set_labels(hashes=[hash_1, hash_2],
                              label='my new label')

        Parameters
        ----------
        **kwargs : Any
            Expected keys: ``hashes`` (list of hash strings), ``label`` (str), and optionally
            ``allow_recursive_fix`` (bool), ``recursion_limit`` (int), ``recursion_attempt`` (int).

        Raises
        ------
        TypeError
            If the ``hashes`` or ``label`` keyword arguments are not passed.
        """
        hashes = kwargs.pop('hashes', [])
        label = kwargs.pop('label', None)
        allow_recursive_fix = kwargs.pop('allow_recursive_fix', True)
        recursion_limit = kwargs.pop('recursion_limit', 5)
        recursion_attempt = kwargs.pop('recursion_attempt', 0)
        if not hashes or not label:
            msg = '"hashes" (list) and "label" (str) keyword arguments are required.'
            raise TypeError(msg)
        # The way to set a label to multiple torrents is to specify the hashes
        # using hash=, then the v parameter as many times as there are hashes,
        # and then the s=label for as many times as there are hashes.
        # Example:
        #    mode=setlabel&hash=...&hash=...&v=label&v=label&s=label&s=label
        # This method builds this string in pieces because it is not possible
        # to set the same key twice in a dictionary.
        data = b'mode=setlabel'
        for hash_ in hashes:
            data += f'&hash={hash_}'.encode()
        data += f'&v={label}'.encode() * len(hashes)
        data += b'&s=label' * len(hashes)
        log.debug('set_labels() with data: %s', data.decode())
        r = await self._session.post(self.multirpc_action_uri, data=data)
        r.raise_for_status()
        json = r.json()
        # This may not be an error, but sometimes just `[]` is returned.
        if len(json) != len(hashes):
            log.warning(
                'JSON returned should have been an array with same length as hashes list passed '
                'in: %s', json)
            # Even with the retries, sometimes all but one torrent gets a label.
            if allow_recursive_fix and recursion_attempt < recursion_limit:
                recursion_attempt += 1
                log.info('Attempting label again '
                         '(%d out of %d)', recursion_attempt, recursion_limit)
                data = b'mode=setlabel'
                new_hashes = []
                async for v in self.list_torrents():
                    hash_ = v.hash
                    if hash_ in hashes or not (v.custom1 or '').strip():
                        data += f'&hash={hash_}'.encode()
                        new_hashes.append(hash_)
                if not new_hashes:
                    log.debug('Found no torrents to correct')
                    return
                await self.set_label_to_hashes(hashes=new_hashes,
                                               label=label,
                                               recursion_limit=recursion_limit,
                                               recursion_attempt=recursion_attempt)
            else:
                log.warning('Passed recursion limit for label fix')

    async def set_label(self, label: str, torrent_hash: str) -> None:
        """
        Set a label to a torrent.

        Parameters
        ----------
        label : str
            Label to use.
        torrent_hash : str
            Hash of the torrent.
        """
        await self.set_label_to_hashes(hashes=[torrent_hash], label=label)

    async def list_files(self, hash_: str) -> AsyncIterator[TorrentTrackedFile]:
        r"""
        List files for a given torrent hash.

        Returns a generator of named tuples with fields (in this order):
        - name
        - total number of pieces
        - number of pieces downloaded
        - size in bytes
        - priority
        - download strategy

        Example use:

        .. code-block:: python

           async for name, pieces, pieces_dl, size, priority, dl_strategy in client.list_files():

        Parameters
        ----------
        hash\_ : str
            Hash of the torrent.

        Yields
        ------
        TorrentTrackedFile
            Named tuple with file information.
        """
        r = await self._session.post(
            self.multirpc_action_uri,
            data=(f'mode=fls&hash={hash_}' + '&' +
                  '&'.join(f'cmd={x}'
                           for x in (quote('f.prioritize_first='), quote('f.prioritize_last=')))))
        r.raise_for_status()
        for x in r.json():
            # Fix the numeric values which come as strings.
            x[1] = int(x[1])  # total number of pieces
            x[2] = int(x[2])  # downloaded pieces
            x[3] = int(x[3])  # size in bytes
            x[4] = FilePriority(int(x[4]))  # priority ID
            x[5] = FileDownloadStrategy(int(x[5]))  # download strategy ID
            yield TorrentTrackedFile(*x[:6])

    async def list_all_files(self) -> AsyncIterator[TorrentTrackedFile]:
        """
        List all files tracked by rTorrent.

        If there are thousands of torrents, this may take well over 10 minutes.

        Returns a generator of tracked files.

        Yields
        ------
        TorrentTrackedFile
            Named tuple with file information.
        """
        async for info in self.list_torrents():
            async for tracked_file in self.list_files(info.hash):
                yield tracked_file

    async def delete(self, hash_: str) -> None:
        r"""
        Delete a torrent and its files by hash.

        Use the remove() method to remove the torrent but keep the data.

        Returns if successful. Faults are converted to :py:class:`xmlrpc.Fault` exceptions.

        Parameters
        ----------
        hash\_ : str
            Hash of the torrent.

        Raises
        ------
        xmlrpc.client.ProtocolError
            If the request fails at the HTTP level. A rejected cached session cookie is refreshed
            and the request repeated once before the error is raised.
        """
        try:
            await run_sync(self._delete_sync, hash_)
        except xmlrpc.ProtocolError as e:
            if (not _is_login_rejection(e.errcode, e.headers.get('Location'))
                    or not await self._refresh_rejected_login()):
                raise
            await run_sync(self._delete_sync, hash_)

    def _delete_sync(self, hash_: str) -> None:
        token = self._session.cookies.get_dict().get(SESSION_COOKIE_NAME)
        mc = xmlrpc.MultiCall(
            xmlrpc.ServerProxy(self.multirpc_action_uri,
                               headers=(('Cookie', f'{SESSION_COOKIE_NAME}={token}'),)))
        getattr(mc, 'd.custom5.set')(hash_, '1')
        getattr(mc, 'd.delete_tied')(hash_)
        getattr(mc, 'd.erase')(hash_)
        for x in mc().results:
            x_typed = cast('dict[str, Any]', x)
            if 'faultCode' in x_typed and 'faultString' in x_typed:
                raise xmlrpc.Fault(x_typed['faultCode'], x_typed['faultString'])

    async def remove(self, hash_: str) -> None:
        r"""
        Remove a torrent from the client but keep the data.

        Use the delete() method to remove and delete the torrent data.

        Returns if successful. Can raise a :py:class:`~niquests.exceptions.HTTPError` exception.

        Parameters
        ----------
        hash\_ : str
            Hash of the torrent.
        """
        (await self._session.post(self.multirpc_action_uri, data={
            'mode': 'remove',
            'hash': hash_
        })).raise_for_status()

    async def stop(self, hash_: str) -> None:
        r"""
        Stop a torrent by hash.

        Returns if successful. Can raise a :py:class:`~niquests.exceptions.HTTPError` exception.

        Parameters
        ----------
        hash\_ : str
            Hash of the torrent.
        """
        (await self._session.post(self.multirpc_action_uri, data={
            'mode': 'stop',
            'hash': hash_
        })).raise_for_status()

    async def add_torrent_url(self, url: str) -> None:
        """
        Add a torrent via URI.

        Parameters
        ----------
        url : str
            URI to the torrent file. Must be available either under the current credentials or
            public.
        """
        (await self._session.post(self.add_torrent_uri, data={'url': url})).raise_for_status()

    async def edit_torrents(self,
                            hashes: Iterable[str],
                            *,
                            comment: str | None = None,
                            private: bool | None = None,
                            trackers: Iterable[str] | None = None) -> niquests.Response:
        """
        Edit torrent properties.

        Parameters
        ----------
        hashes : Iterable[str]
            List of torrent hashes to edit.
        comment : str | None
            Comment to set.
        private : bool | None
            Value for the private flag.
        trackers : Iterable[str] | None
            Tracker URLs.

        Returns
        -------
        niquests.Response
            The response object.
        """
        r = await self._session.post(f'{self.http_prefix}/rtorrent/plugins/edit/action.php',
                                     data=[
                                         *(({
                                             'comment': comment.strip(),
                                             'set_comment': '1'
                                         } if comment else {}) | ({
                                             'private': '1' if private else '0',
                                             'set_private': '1'
                                         } if private is not None else {}) | ({
                                             'set_trackers': '1'
                                         } if trackers else {})).items(),
                                         *(('hash', h) for h in hashes or []),
                                         *(('tracker', t) for t in trackers or [])
                                     ])
        r.raise_for_status()
        return r
