"""Additional long and repeated requests through the same TCP connection."""

import asyncio

from smoke import AsyncTcpClient, synthesize


async def run():
    async with AsyncTcpClient("127.0.0.1", 10200) as client:
        for i, phrase in enumerate(
            [
                "Сегодня 12.03.2026 в 07:15. Ул. Ленина, д. 5. Мощность 40 Вт.",
                "Я вижу старый замок. Закрой замок на двери. " * 10,
                *(["Все уже дома."] * 10),
            ]
        ):
            await synthesize(client, f"extra-{i}", (phrase,), 120)


asyncio.run(run())
