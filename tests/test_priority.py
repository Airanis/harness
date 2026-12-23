import asyncio

from airanis_harness.priority import Priority


def test_background_waits_for_calm():
    async def main():
        p = Priority(calm=0.3)
        order = []

        async def chat():
            async with p.interactive():
                await asyncio.sleep(0.2)
                order.append("chat")

        async def background():
            await asyncio.sleep(0.05)
            await p.wait()
            order.append("background")

        await asyncio.gather(chat(), background())
        return order
    assert asyncio.run(main()) == ["chat", "background"]


def test_nothing_running_means_no_wait():
    async def main():
        p = Priority(calm=5)
        await asyncio.wait_for(p.wait(), 1)
    asyncio.run(main())
