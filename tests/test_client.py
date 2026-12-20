"""Client tests."""
from __future__ import annotations

from os import environ
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qsl
import json
import time
import xmlrpc.client

from keyring.errors import KeyringError
from niquests.exceptions import HTTPError
from niquests_mock import MockRouter, build_response
import anyio
import pytest

from tests.conftest import alist
from xirvik.client import (
    ListTorrentsError,
    LoginError,
    UnexpectedruTorrentError,
    log,
    ruTorrentClient,
)
from xirvik.typing import FileDownloadStrategy, FilePriority
from xirvik.utils import parse_header

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from niquests.models import PreparedRequest, Response
    from niquests_mock import MockRoute
    from pytest_mock.plugin import MockerFixture

    from tests.conftest import MemoryKeyring


def test_netrc() -> None:
    with NamedTemporaryFile('w', encoding='utf-8') as f:
        f.write('machine hostname-test.com login a password bbbb\n')
        f.flush()
        client = ruTorrentClient('hostname-test.com', netrc_path=f.name)
        assert client.name == 'a'
        assert client.password == 'bbbb'
        assert client.host == 'hostname-test.com'
        assert client.auth[0] == 'a'
        assert client.auth[1] == 'bbbb'


def test_no_netrc_path() -> None:
    with TemporaryDirectory() as d:
        environ['HOME'] = d
        path_d = Path(d)
        with (path_d / '.netrc').open('w') as f:
            f.write('machine hostname-test.com login a password b')
        client = ruTorrentClient('hostname-test.com')
        assert client.host == 'hostname-test.com'


def test_netrc_no_entry() -> None:
    with NamedTemporaryFile('w', encoding='utf-8') as f:
        f.write('machine other-host.com login a password b\n')
        f.flush()
        with pytest.raises(ValueError,
                           match=r'No keyring or netrc entry found for hostname-test\.com'):
            ruTorrentClient('hostname-test.com', netrc_path=f.name)


def test_name_required() -> None:
    with pytest.raises(ValueError, match='Username is required'):
        ruTorrentClient('hostname-test.com', password='bbbb')


def test_password_required(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match='Password is required'):
        ruTorrentClient('hostname-test.com', name='a', netrc_path=tmp_path / 'missing')


def test_keyring_credentials_preferred_over_netrc(memory_keyring: MemoryKeyring,
                                                  tmp_path: Path) -> None:
    memory_keyring.set_password('xirvik:hostname-test.com', 'k_user', 'k_pass')
    netrc = tmp_path / '.netrc'
    netrc.write_text('machine hostname-test.com login n_user password n_pass\n')
    client = ruTorrentClient('hostname-test.com:443', netrc_path=netrc)
    assert client.auth == ('k_user', 'k_pass')


def test_keyring_password_for_given_name(memory_keyring: MemoryKeyring, tmp_path: Path) -> None:
    memory_keyring.set_password('xirvik:hostname-test.com', 'other', 'other_pass')
    memory_keyring.set_password('xirvik:hostname-test.com', 'k_user', 'k_pass')
    client = ruTorrentClient('hostname-test.com', 'k_user', netrc_path=tmp_path / 'missing')
    assert client.auth == ('k_user', 'k_pass')


def test_keyring_error_falls_back_to_netrc(mocker: MockerFixture, tmp_path: Path) -> None:
    mocker.patch('keyring.get_credential', side_effect=KeyringError)
    netrc = tmp_path / '.netrc'
    netrc.write_text('machine hostname-test.com login n_user password n_pass\n')
    client = ruTorrentClient('hostname-test.com', netrc_path=netrc)
    assert client.auth == ('n_user', 'n_pass')


@pytest.mark.parametrize(('name', 'expected'), [('n_user', ('n_user', 'n_pass')),
                                                ('someone_else', None)])
def test_netrc_login_must_match_name(tmp_path: Path, name: str,
                                     expected: tuple[str, str] | None) -> None:
    netrc = tmp_path / '.netrc'
    netrc.write_text('machine hostname-test.com login n_user password n_pass\n')
    if expected is None:
        with pytest.raises(ValueError, match='Password is required'):
            ruTorrentClient('hostname-test.com', name, netrc_path=netrc)
    else:
        assert ruTorrentClient('hostname-test.com', name, netrc_path=netrc).auth == expected


def test_no_credentials_and_no_netrc_file(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r'No keyring or netrc entry found for hostname-test\.com'):
        ruTorrentClient('hostname-test.com', netrc_path=tmp_path / 'missing')


async def test_async_context_manager(niquests_mock: MockRouter) -> None:
    niquests_mock.post('https://hostname-test.com/dashboard/api/auth/login').respond(json={
        'ok': True,
        'token': 'tok',
        'user': 'a'
    })
    async with ruTorrentClient('hostname-test.com', 'a', 'b') as client:
        assert client.host == 'hostname-test.com'


async def test_login_uses_basic_auth_only_for_login(niquests_mock: MockRouter) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    login_route = niquests_mock.post(client.login_uri).respond(json={
        'ok': True,
        'token': 'tok',
        'user': 'a'
    })
    stop_route = niquests_mock.post(client.multirpc_action_uri).respond(json=[])
    await client.login()
    await client.stop('some hash')
    login_headers = login_route.calls[0].request.headers
    stop_headers = stop_route.calls[0].request.headers
    assert login_headers is not None
    assert stop_headers is not None
    assert str(login_headers['Authorization']).startswith('Basic ')
    assert 'Authorization' not in stop_headers


async def test_login_not_ok(niquests_mock: MockRouter) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    niquests_mock.post(client.login_uri).respond(json={'ok': False, 'token': '', 'user': 'a'})
    with pytest.raises(LoginError):
        await client.login()


def _cookie_setting_login(client: ruTorrentClient, value: str,
                          expires: int | None) -> Callable[[PreparedRequest], Response]:
    def login(request: PreparedRequest) -> Response:
        cast('Any', client.session.cookies).set('__Host-XirvikSession',
                                                value,
                                                domain='hostname-test.com',
                                                expires=expires,
                                                path='/',
                                                secure=True)
        return build_response(request, json={'ok': True, 'token': value, 'user': 'a'})

    return login


async def _write_cached_cookie(cache_dir: Path, expires: int | None) -> None:
    await anyio.Path(cache_dir).mkdir(parents=True)
    await anyio.Path(cache_dir / 'session-hostname-test.com-a.json').write_text(
        json.dumps({
            'domain': 'hostname-test.com',
            'expires': expires,
            'name': '__Host-XirvikSession',
            'path': '/',
            'secure': True,
            'value': 'cached'
        }))


async def test_login_without_set_cookie_uses_token(niquests_mock: MockRouter,
                                                   cache_dir: Path) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    niquests_mock.post(client.login_uri).respond(json={'ok': True, 'token': 'tok', 'user': 'a'})
    stop_route = niquests_mock.post(client.multirpc_action_uri).respond(json=[])
    await client.login()
    await client.stop('some hash')
    stop_headers = stop_route.calls[0].request.headers
    assert stop_headers is not None
    assert stop_headers.get('Cookie') == '__Host-XirvikSession=tok'
    assert not await anyio.Path(cache_dir).exists()


async def test_login_without_cookie_or_token_writes_no_cache(niquests_mock: MockRouter,
                                                             cache_dir: Path) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    niquests_mock.post(client.login_uri).respond(json={'ok': True, 'user': 'a'})
    with pytest.raises(LoginError):
        await client.login()
    assert not await anyio.Path(cache_dir).exists()


@pytest.mark.parametrize('response_kwargs', [{
    'text': '<html>Log in</html>'
}, {
    'json': ['ok']
}, {
    'content': b''
}])
async def test_login_unexpected_response(niquests_mock: MockRouter,
                                         response_kwargs: dict[str, Any]) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    niquests_mock.post(client.login_uri).respond(**response_kwargs)
    with pytest.raises(LoginError):
        await client.login()


async def test_login_saves_cookie(niquests_mock: MockRouter, cache_dir: Path) -> None:
    expires = int(time.time()) + 3600
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    niquests_mock.post(
        client.login_uri).mock(side_effect=_cookie_setting_login(client, 'tok', expires))
    await anyio.Path(cache_dir).mkdir(parents=True)
    path = anyio.Path(cache_dir / 'session-hostname-test.com-a.json')
    await path.write_text('{}')
    await path.chmod(0o644)
    await client.login()
    assert (await path.stat()).st_mode & 0o777 == 0o600
    assert json.loads(await path.read_text()) == {
        'domain': 'hostname-test.com',
        'expires': expires,
        'name': '__Host-XirvikSession',
        'path': '/',
        'secure': True,
        'value': 'tok'
    }


@pytest.mark.parametrize(('expires', 'login_calls', 'cookie_header'),
                         [(int(time.time()) + 3600, 0, '__Host-XirvikSession=cached'),
                          (None, 1, '__Host-XirvikSession=tok'),
                          (int(time.time()) - 1, 1, '__Host-XirvikSession=tok')])
async def test_login_cached_cookie(niquests_mock: MockRouter, cache_dir: Path, expires: int | None,
                                   login_calls: int, cookie_header: str | None) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    await _write_cached_cookie(cache_dir, expires)
    login_route = niquests_mock.post(client.login_uri).respond(json={
        'ok': True,
        'token': 'tok',
        'user': 'a'
    })
    stop_route = niquests_mock.post(client.multirpc_action_uri).respond(json=[])
    await client.login()
    await client.stop('some hash')
    assert login_route.call_count == login_calls
    stop_headers = stop_route.calls[0].request.headers
    assert stop_headers is not None
    assert stop_headers.get('Cookie') == cookie_header


async def test_login_corrupt_cache(niquests_mock: MockRouter, cache_dir: Path) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    await anyio.Path(cache_dir).mkdir(parents=True)
    await anyio.Path(cache_dir / 'session-hostname-test.com-a.json').write_text('not json')
    login_route = niquests_mock.post(client.login_uri).respond(json={
        'ok': True,
        'token': 'tok',
        'user': 'a'
    })
    await client.login()
    assert login_route.call_count == 1


@pytest.mark.parametrize(('status_code', 'location', 'retried'),
                         [(401, None, True), (403, None, True),
                          (302, '/dashboard/api/auth/login', True),
                          (302, 'https://hostname-test.com/dashboard/api/auth/login', True),
                          (302, '/userpanel/index.php/login', True), (500, None, True),
                          (302, '/Login.php', True), (302, '/rtorrent/', False)])
async def test_rejected_cached_cookie(niquests_mock: MockRouter, cache_dir: Path, status_code: int,
                                      location: str | None, *, retried: bool) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    await _write_cached_cookie(cache_dir, int(time.time()) + 3600)
    login_route = niquests_mock.post(
        client.login_uri).mock(side_effect=_cookie_setting_login(client, 'fresh',
                                                                 int(time.time()) + 3600))

    def stop(request: PreparedRequest) -> Response:
        assert request.headers is not None
        if request.headers.get('Cookie') != '__Host-XirvikSession=cached':
            return build_response(request, json=[])
        if location is None:
            return build_response(request, json=[], status_code=status_code)
        response = build_response(request, text='<html></html>')
        response.history = [
            build_response(request, headers={'Location': location}, status_code=status_code)
        ]
        return response

    stop_route = niquests_mock.post(client.multirpc_action_uri).mock(side_effect=stop)
    await client.login()
    await client.stop('some hash')
    assert login_route.call_count == int(retried)
    assert stop_route.call_count == 1 + int(retried)
    last_headers = stop_route.calls[-1].request.headers
    assert last_headers is not None
    assert last_headers.get('Cookie') == ('__Host-XirvikSession=fresh'
                                          if retried else '__Host-XirvikSession=cached')
    saved = json.loads(await anyio.Path(cache_dir / 'session-hostname-test.com-a.json').read_text())
    assert saved['value'] == ('fresh' if retried else 'cached')


async def test_failed_request_with_fresh_cookie_retried_once(niquests_mock: MockRouter) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    login_route = niquests_mock.post(client.login_uri).respond(json={
        'ok': True,
        'token': 'tok',
        'user': 'a'
    })
    stop_route = niquests_mock.post(client.multirpc_action_uri).respond(401)
    await client.login()
    with pytest.raises(HTTPError):
        await client.stop('some hash')
    assert login_route.call_count == 2
    assert stop_route.call_count == 2


async def test_failed_login_is_not_retried(niquests_mock: MockRouter) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    login_route = niquests_mock.post(client.login_uri).respond(401)
    with pytest.raises(HTTPError):
        await client.login()
    assert login_route.call_count == 1


@pytest.mark.parametrize(('cached', 'errcode'), [(True, 401), (True, 302), (True, 500),
                                                 (False, 401)])
async def test_delete_protocol_error(mocker: MockerFixture, niquests_mock: MockRouter,
                                     cache_dir: Path, errcode: int, *, cached: bool) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    if cached:
        await _write_cached_cookie(cache_dir, int(time.time()) + 3600)
    login_route = niquests_mock.post(
        client.login_uri).mock(side_effect=_cookie_setting_login(client, 'fresh', None))
    proxy = mocker.patch('xirvik.client.xmlrpc.ServerProxy')
    mc = mocker.patch('xirvik.client.xmlrpc.MultiCall')
    mc.return_value.side_effect = [
        xmlrpc.client.ProtocolError('url', errcode, 'error', {}),
        mocker.Mock(results=[{}])
    ]
    await client.login()
    login_calls = login_route.call_count
    await client.delete('some hash')
    assert login_route.call_count == login_calls + 1
    assert mc.return_value.call_count == 2
    first_cookie = 'cached' if cached else 'fresh'
    assert [c.kwargs['headers'] for c in proxy.call_args_list
            ] == [(('Cookie', f'__Host-XirvikSession={first_cookie}'),),
                  (('Cookie', '__Host-XirvikSession=fresh'),)]


async def test_redirect_chain_failure_logs_in_once(niquests_mock: MockRouter,
                                                   login_route: MockRoute) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    stop_route = niquests_mock.post(client.multirpc_action_uri).respond(
        307, headers={'Location': 'https://hostname-test.com/rtorrent/other'})
    other_route = niquests_mock.post('https://hostname-test.com/rtorrent/other').respond(401)
    with pytest.raises(HTTPError):
        await client.stop('some hash')
    assert login_route.call_count == 1
    assert stop_route.call_count == 2
    assert other_route.call_count == 2


async def test_delete_protocol_error_retried_once(mocker: MockerFixture,
                                                  login_route: MockRoute) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    mc = mocker.patch('xirvik.client.xmlrpc.MultiCall')
    mc.return_value.side_effect = xmlrpc.client.ProtocolError('url', 401, 'error', {})
    with pytest.raises(xmlrpc.client.ProtocolError):
        await client.delete('some hash')
    assert login_route.call_count == 1
    assert mc.return_value.call_count == 2


async def test_delete_sends_session_cookie(mocker: MockerFixture,
                                           niquests_mock: MockRouter) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    niquests_mock.post(client.login_uri).respond(json={'ok': True, 'token': 'tok', 'user': 'a'})
    proxy = mocker.patch('xirvik.client.xmlrpc.ServerProxy')
    mocker.patch('xirvik.client.xmlrpc.MultiCall').return_value.return_value.results = [{}]
    await client.login()
    await client.delete('some hash')
    proxy.assert_called_once_with('https://hostname-test.com/rtorrent/plugins/multirpc/action.php',
                                  headers=(('Cookie', '__Host-XirvikSession=tok'),))


async def test_rejected_cached_cookie_retried_once(niquests_mock: MockRouter,
                                                   cache_dir: Path) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    await _write_cached_cookie(cache_dir, int(time.time()) + 3600)
    login_route = niquests_mock.post(
        client.login_uri).mock(side_effect=_cookie_setting_login(client, 'fresh', None))
    stop_route = niquests_mock.post(client.multirpc_action_uri).respond(401)
    await client.login()
    with pytest.raises(HTTPError):
        await client.stop('some hash')
    assert login_route.call_count == 1
    assert stop_route.call_count == 2


def test_http_prefix() -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    assert client.http_prefix == 'https://hostname-test.com'


async def test_add_torrent_bad_status(niquests_mock: MockRouter, login_route: MockRoute) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    with NamedTemporaryFile('w', encoding='utf-8') as f:
        route = niquests_mock.post(client.add_torrent_uri).respond(400)
        with pytest.raises(HTTPError):
            await client.add_torrent(f.name)
    assert login_route.call_count == 1
    assert route.call_count == 2


async def test_list_torrents_bad_status(niquests_mock: MockRouter, login_route: MockRoute) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    route = niquests_mock.post(client.multirpc_action_uri).respond(400)
    with pytest.raises(HTTPError):
        await alist(client.list_torrents())
    assert login_route.call_count == 1
    assert route.call_count == 2


@pytest.mark.parametrize('body', [{'t': []}, []])
async def test_list_torrents_bad_type(niquests_mock: MockRouter, login_route: MockRoute,
                                      body: Any) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    route = niquests_mock.post(client.multirpc_action_uri).respond(json=body)
    with pytest.raises(ListTorrentsError):
        await alist(client.list_torrents())
    assert login_route.call_count == 1
    assert route.call_count == 2


async def test_list_torrents_empty_then_logs_in_again(niquests_mock: MockRouter,
                                                      login_route: MockRoute) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    bodies: Iterator[dict[str, Any]] = iter(({'t': []}, {'t': {}}))
    route = niquests_mock.post(
        client.multirpc_action_uri).mock(side_effect=lambda r: build_response(r, json=next(bodies)))
    assert await alist(client.list_torrents()) == []
    assert login_route.call_count == 1
    assert route.call_count == 2


async def test_list_torrents(niquests_mock: MockRouter) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    niquests_mock.post(client.multirpc_action_uri).respond(
        json={
            't': {
                'hash here': [
                    '1', '0', '1', '1', 'name of torrent?', '1000', '1', '1024', '1000', '0',
                    '0.14', '0', '0', '512', 'label'
                ] + (20 * ['0']) + ['1633423132\n']
            },
            'cid': 92385
        })
    result = await alist(client.list_torrents())
    assert result[0].name == 'name of torrent?'


async def test_get_torrent(niquests_mock: MockRouter) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    uri = (f'{client.http_prefix}/rtorrent/plugins/source/action.php'
           '?hash=hash_of_torrent')
    niquests_mock.get(uri).respond(
        headers={'content-disposition': 'attachment; '
                                        'filename=test.torrent'})
    _, fn = await client.get_torrent('hash_of_torrent')
    assert fn == 'test.torrent'


async def test_list_files(niquests_mock: MockRouter) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    niquests_mock.post(client.multirpc_action_uri).respond(
        json=[['name of file', '14', '13', '8192', '1', '0', '0'] + (19 * ['0'])])
    files = await alist(client.list_files('test_hash'))
    assert files[0][0] == 'name of file'
    assert files[0][1] == 14
    assert files[0][2] == 13
    assert files[0][3] == 8192
    assert files[0][4] == FilePriority.NORMAL
    assert files[0][5] == FileDownloadStrategy.NORMAL


async def test_list_all_files(niquests_mock: MockRouter) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    call_count = 0
    list_torrents_json: dict[str, Any] = {
        't': {
            'hash here': [
                '1', '0', '1', '1', 'name of torrent?', '1000', '1', '1024', '1000', '0', '0.14',
                '0', '0', '512', 'label'
            ] + (20 * ['0']) + ['1633423132\n']
        },
        'cid': 92385
    }
    list_files_json = [['name of file', '14', '13', '8192', '1', '0', '0'] + (19 * ['0'])]
    responses: list[dict[str, Any]] = [{'json': list_torrents_json}, {'json': list_files_json}]

    def side_effect(request: PreparedRequest) -> Response:
        nonlocal call_count
        resp = responses[min(call_count, len(responses) - 1)]
        call_count += 1
        return build_response(request, **resp)

    niquests_mock.post(client.multirpc_action_uri).mock(side_effect=side_effect)
    files = await alist(client.list_all_files())
    assert files[0][0] == 'name of file'
    assert files[0][1] == 14
    assert files[0][2] == 13
    assert files[0][3] == 8192
    assert files[0][4] == FilePriority.NORMAL
    assert files[0][5] == FileDownloadStrategy.NORMAL


async def test_set_label_to_hashes_bad_args() -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    with pytest.raises(TypeError):
        await client.set_label_to_hashes()


async def test_set_label_to_hashes_normal(mocker: MockerFixture, niquests_mock: MockRouter) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    spy_log_warning = mocker.spy(log, 'warning')
    niquests_mock.post(client.multirpc_action_uri).respond(json=[{}])
    await client.set_label_to_hashes(hashes=['hash1'], label='new label', allow_recursive_fix=False)
    assert spy_log_warning.call_count == 0


async def test_set_label_to_hashes_recursion_limit_5(niquests_mock: MockRouter) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    hashes = ['hash1', 'hash2']
    label = 'my new label'
    list_torrents_json: dict[str, Any] = {
        't': {
            'hash1': [
                '1', '0', '1', '1', 'torrent name', '250952849', '958', '958', '250952849',
                '357999402', '1426', '0', '0', '262144', ''
            ] + (20 * ['0']) + ['1633423132\n'],
            'hash2': [
                '1', '0', '1', '1', 'torrent name2', '250952849', '958', '958', '250952849',
                '357999402', '1426', '0', '0', '262144', ''
            ] + (20 * ['0']) + ['1633423132\n'],
            'hash3': [
                '1', '0', '1', '1', 'torrent name2', '250952849', '958', '958', '250952849',
                '357999402', '1426', '0', '0', '262144', ''
            ] + (20 * ['0']) + ['1633423132\n']
        },
        'cid': 92983
    }
    response_sequence = cast('list[dict[str, Any]]', [{
        'json': []
    }, {
        'json': list_torrents_json
    }, {
        'json': []
    }, {
        'json': list_torrents_json
    }, {
        'json': []
    }, {
        'json': list_torrents_json
    }, {
        'json': []
    }, {
        'json': list_torrents_json
    }, {
        'json': []
    }, {
        'json': list_torrents_json
    }, {
        'json': []
    }])
    call_count = 0

    def side_effect(request: PreparedRequest) -> Response:
        nonlocal call_count
        resp = response_sequence[min(call_count, len(response_sequence) - 1)]
        call_count += 1
        return build_response(request, **resp)

    niquests_mock.post(client.multirpc_action_uri).mock(side_effect=side_effect)
    await client.set_label_to_hashes(hashes=hashes, label=label, recursion_limit=5)


async def test_set_label_to_hashes_no_torrents_to_correct(mocker: MockerFixture,
                                                          niquests_mock: MockRouter) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    spy_log_debug = mocker.spy(log, 'debug')
    list_torrents_json: dict[str, Any] = {
        't': {
            'hash1': [
                '1', '0', '1', '1', 'torrent name', '250952849', '958', '958', '250952849',
                '357999402', '1426', '0', '0', '262144', 'existing label'
            ] + (20 * ['0']) + ['1633423132\n']
        },
        'cid': 92983
    }
    response_sequence = cast('list[dict[str, Any]]', [{'json': []}, {'json': list_torrents_json}])
    call_count = 0

    def side_effect(request: PreparedRequest) -> Response:
        nonlocal call_count
        resp = response_sequence[min(call_count, len(response_sequence) - 1)]
        call_count += 1
        return build_response(request, **resp)

    niquests_mock.post(client.multirpc_action_uri).mock(side_effect=side_effect)
    await client.set_label_to_hashes(hashes=['hashX'], label='my new label')
    spy_log_debug.assert_any_call('Found no torrents to correct')


async def test_set_label(niquests_mock: MockRouter) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    list_torrents_json: dict[str, Any] = {
        't': {
            'hash1': [
                '1', '0', '1', '1', 'torrent name', '250952849', '958', '958', '250952849',
                '357999402', '1426', '0', '0', '262144', 'a label'
            ] + (20 * ['0']) + ['1633423132\n']
        },
        'cid': 92983
    }
    response_sequence = cast('list[dict[str, Any]]', [{'json': []}, {'json': list_torrents_json}])
    call_count = 0

    def side_effect(request: PreparedRequest) -> Response:
        nonlocal call_count
        resp = response_sequence[min(call_count, len(response_sequence) - 1)]
        call_count += 1
        return build_response(request, **resp)

    niquests_mock.post(client.multirpc_action_uri).mock(side_effect=side_effect)
    await client.set_label('a label', 'hash1')


@pytest.mark.usefixtures('login_route')
async def test_move_torrent(niquests_mock: MockRouter) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    call_count = 0

    def side_effect(request: PreparedRequest) -> Response:
        nonlocal call_count
        call_count += 1
        if call_count <= 2:
            return build_response(request, status_code=400, json=[])
        return build_response(request, json={'errors': ['some error']})

    niquests_mock.post(client.datadir_action_uri).mock(side_effect=side_effect)
    with pytest.raises(HTTPError):
        await client.move_torrent('hash1', 'new_place')
    with pytest.raises(UnexpectedruTorrentError):
        await client.move_torrent('hash1', 'new_place')


async def test_move_torrent_no_errors(niquests_mock: MockRouter) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    niquests_mock.post(client.datadir_action_uri).respond(json={})
    try:
        await client.move_torrent('hash1', 'new_place')
    except UnexpectedruTorrentError:  # pragma no cover
        pytest.fail('Unexpected ruTorrent error exception')


@pytest.mark.usefixtures('login_route')
async def test_remove(niquests_mock: MockRouter) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    niquests_mock.post(client.multirpc_action_uri).respond(400, json=[])
    with pytest.raises(HTTPError):
        await client.remove('some hash')


@pytest.mark.usefixtures('login_route')
async def test_stop(niquests_mock: MockRouter) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    niquests_mock.post(client.multirpc_action_uri).respond(400, json=[])
    with pytest.raises(HTTPError):
        await client.stop('some hash')


@pytest.mark.usefixtures('login_route')
async def test_add_torrent_url(niquests_mock: MockRouter) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    niquests_mock.post(client.add_torrent_uri).respond(400, json=[])
    with pytest.raises(HTTPError):
        await client.add_torrent_url('https://some-url')


async def test_delete(mocker: MockerFixture) -> None:
    mc = mocker.patch('xirvik.client.xmlrpc.MultiCall')
    mc.return_value.return_value.results = [{'faultCode': '2000', 'faultString': 'some string'}]
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    with pytest.raises(xmlrpc.client.Fault):
        await client.delete('some hash')


async def test_delete2(mocker: MockerFixture) -> None:
    mc = mocker.patch('xirvik.client.xmlrpc.MultiCall')
    mc.return_value.return_value.results = [{}]
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    try:
        await client.delete('some hash')
    except xmlrpc.client.Fault:  # pragma no cover
        pytest.fail('Unexpected fault')


def test_parse_header_quotes() -> None:
    res = parse_header(r'something/blah; def=123; abc="abc\"de\"";')
    assert res[0] == 'something/blah'
    assert isinstance(res[1], dict)
    assert len(res[1].keys()) == 2
    assert res[1]['def'] == '123'
    assert res[1]['abc'] == 'abc"de"'


def test_parse_header_bad_quotes() -> None:
    res = parse_header(r'something/blah; bad="123; good=234;')
    assert res[0] == 'something/blah'
    assert isinstance(res[1], dict)
    assert len(res[1].keys()) == 1
    assert res[1]['bad'] == '"123; good=234;'


def test_parse_header() -> None:
    res = parse_header('something/blah')
    assert res[0] == 'something/blah'
    assert isinstance(res[1], dict)
    assert len(res[1].keys()) == 0


async def test_edit_torrent(niquests_mock: MockRouter) -> None:
    client = ruTorrentClient('hostname-test.com', 'a', 'b')
    route = niquests_mock.post(f'{client.http_prefix}/rtorrent/plugins/edit/action.php').respond()
    r = await client.edit_torrents(
        ['hash1', 'hash2'],
        comment='New comment',
        private=True,
        trackers=['http://tracker.example.com', 'http://tracker2.example.com'])
    assert r.status_code == 200
    assert route.call_count == 1
    body = route.calls[0].request.body
    assert isinstance(body, (str, bytes))
    pairs = parse_qsl(body if isinstance(body, str) else body.decode(), keep_blank_values=True)
    assert ('comment', 'New comment') in pairs
    assert ('set_comment', '1') in pairs
    assert ('private', '1') in pairs
    assert ('set_private', '1') in pairs
    assert ('set_trackers', '1') in pairs
    assert ('hash', 'hash1') in pairs
    assert ('hash', 'hash2') in pairs
    assert ('tracker', 'http://tracker.example.com') in pairs
    assert ('tracker', 'http://tracker2.example.com') in pairs
