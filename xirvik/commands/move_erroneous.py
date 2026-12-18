"""Move torrents in error state to another location."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, TypeVar
import asyncio
import logging

from bascom import setup_logging
import anyio
import click

from xirvik.client import ruTorrentClient

from .utils import command_with_config_file, common_options_and_arguments

if TYPE_CHECKING:
    from collections.abc import Iterable

    from xirvik.typing import TorrentInfo

__all__ = ('main',)

logger = logging.getLogger(__name__)
PREFIX = '/torrents/{}/_completed-not-active'
BAD_MESSAGES = ('unregistered torrent', "couldn't connect to server", 'server returned nothing')
T = TypeVar('T')


def _has_one(look_for_list: Iterable[T], val: Iterable[T]) -> bool:
    return any(candidate in val for candidate in look_for_list)


def _should_process(x: TorrentInfo) -> bool:
    logger.debug('Name: %s, message: %s, is_hash_checking: %s, left_bytes: %s', x.name, x.message,
                 'true' if x.is_hash_checking else 'false', x.left_bytes)
    return (_has_one(BAD_MESSAGES, x.message.lower()) and not x.is_hash_checking
            and x.left_bytes == 0 and bool(x.custom1))


def _make_move_to(prefix: str, label: str) -> str:
    return f'{prefix}/{label}'


@click.command(cls=command_with_config_file('config', 'move-erroneous'),
               context_settings={'help_option_names': ('-h', '--help')})
@common_options_and_arguments
@click.option('--sleep-time',
              type=int,
              default=10,
              help='Time to sleep between batches in seconds.')
def main(
        host: str,
        netrc: str | None = None,
        username: str | None = None,
        password: str | None = None,
        sleep_time: int = 10,
        max_retries: int = 10,
        *,
        debug: bool = False,
        **kwargs: Any  # ruff:ignore[unused-function-parameter]
) -> None:
    """Move torrents in error state to another location."""
    async def _main() -> None:
        setup_logging(debug=debug,
                      loggers={
                          'urllib3': {},
                          'urllib3.util.retry': {
                              'level': 'WARNING'
                          },
                          'xirvik': {}
                      })
        async with ruTorrentClient(host,
                                   name=username,
                                   password=password,
                                   max_retries=max_retries,
                                   netrc_path=netrc) as client:
            prefix = PREFIX.format(client.name)
            to_delete: list[tuple[str, str]] = []
            items = [info async for info in client.list_torrents() if _should_process(info)]
            for count, info in enumerate(items):
                logger.info('Stopping %s.', info.name)
                await client.stop(info.hash)
                if count > 0 and (count % 10) == 0:
                    await anyio.sleep(sleep_time)
            for count, info in enumerate(items):
                move_to = _make_move_to(prefix, info.custom1.lower())
                to_delete.append((info.hash, info.name))
                logger.info('Moving %s to %s/.', info.name, move_to)
                await client.move_torrent(info.hash, move_to)
                await client.stop(info.hash)
                if count > 0 and (count % 10) == 0:
                    await anyio.sleep(sleep_time)
            for count, (hash_, name) in enumerate(to_delete):
                logger.info('Removing torrent "%s" (without deleting data).', name)
                await client.remove(hash_)
                if count > 0 and (count % 10) == 0:
                    await anyio.sleep(sleep_time)

    asyncio.run(_main())
