import json
import os
from contextlib import asynccontextmanager
from uuid import uuid4

EVENTS = "diary:grade-events"


def new_cache_key():
    return f"diary:stats:{uuid4().hex}"


@asynccontextmanager
async def redis_connection():
    url = os.getenv("REDIS_URL")
    if not url:
        yield None
        return

    from redis.asyncio import Redis

    async with Redis.from_url(url, decode_responses=True, socket_connect_timeout=1,
                              socket_timeout=3) as client:
        yield client


async def redis_call(operation, *args, **kwargs):
    from redis.exceptions import RedisError

    try:
        return await operation(*args, **kwargs)
    except RedisError as exc:
        print(f"Redis: {type(exc).__name__}", flush=True)
        return None


async def publish_grade(redis, grade):
    await redis_call(redis.xadd, EVENTS, {"grade": json.dumps(grade, ensure_ascii=False)},
                     maxlen=1000, approximate=True)
