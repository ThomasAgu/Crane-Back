''' Runs Docker operations without blocking the API or letting two of them change the same app. '''
import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from functools import wraps
from weakref import WeakValueDictionary

MAX_DEPLOYMENTS = 3

_deployments = asyncio.Semaphore(MAX_DEPLOYMENTS)
_locks = WeakValueDictionary()
_held = ContextVar("apps_held", default=frozenset())


@asynccontextmanager
async def exclusive(app_id):
    ''' Wait until nobody else is changing the app. Whoever already has it can ask for it again '''
    key = str(app_id)
    if key in _held.get():
        yield
        return
    lock = _locks.get(key) or _locks.setdefault(key, asyncio.Lock())
    async with lock:
        token = _held.set(_held.get() | {key})
        try:
            yield
        finally:
            _held.reset(token)


def one_at_a_time(operation):
    ''' For functions that receive the session and the ID of the app they change '''
    @wraps(operation)
    async def wrapper(db, app_id, *args, **kwargs):
        async with exclusive(app_id):
            return await operation(db, app_id, *args, **kwargs)
    return wrapper


async def compose_up(docker, **options):
    ''' Start the containers of an app, which can download images. Only a few apps do it at once '''
    async with _deployments:
        # Quiet, so that the error includes what Docker answered
        await asyncio.to_thread(docker.compose.up, detach=True, quiet=True, **options)
