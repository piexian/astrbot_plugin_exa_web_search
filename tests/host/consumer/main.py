import asyncio

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import ServiceRequirement, Star, requires_services
from astrbot.core.star.filter.command import GreedyStr

PROVIDER = "piexian/astrbot_plugin_exa_web_search"
SERVICE = "exa-web-search"


@requires_services([ServiceRequirement("exa", PROVIDER, SERVICE)])
class SearchBinding:
    def __init__(self):
        self.changes = asyncio.Queue()

    async def on_services_ready(self):
        self.changes.put_nowait(self.exa)

    async def on_services_lost(self):
        self.changes.put_nowait(None)


class SearchConsumer(Star):
    async def initialize(self):
        self.binding = SearchBinding()
        self.context.service.attach(self.binding)

    @filter.command("exaprobe")
    async def search(self, event: AstrMessageEvent, query: GreedyStr):
        service = await self.context.service.require(PROVIDER, SERVICE)
        rows = await service.search(str(query), num_results=1)
        yield event.plain_result(rows[0]["title"])

    @filter.command("exataskprobe")
    async def research(self, event: AstrMessageEvent):
        service = await self.context.service.require(PROVIDER, SERVICE)
        result = await service.agent_create(
            "tests/exa_test_consumer",
            "research",
            notification={"umo": event.unified_msg_origin},
        )
        yield event.plain_result(result["task"]["task_id"])
