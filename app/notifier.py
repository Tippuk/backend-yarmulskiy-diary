import asyncio

from redis.exceptions import RedisError

from app.diary_redis import EVENTS, redis_connection

CURSOR = "diary:notifier:cursor"


async def main():
    async with redis_connection() as redis:
        if redis is None:
            raise RuntimeError("Настройте REDIS_URL")
        while True:
            try:
                cursor = await redis.get(CURSOR) or "0-0"
                batches = await redis.xread({EVENTS: cursor}, count=20, block=1000)
                for _, messages in batches:
                    for message_id, fields in messages:
                        print(f"Получена оценка {message_id}: {fields['grade']}", flush=True)
                        await redis.set(CURSOR, message_id)
            except RedisError as exc:
                print(f"Redis: {type(exc).__name__}; повтор через секунду", flush=True)
                await asyncio.sleep(1)


if __name__ == "__main__":
    asyncio.run(main())
