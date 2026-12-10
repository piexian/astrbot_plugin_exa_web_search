"""快速单测的插件导入环境，只记录 provide 调用。"""

import sys
from contextlib import contextmanager
from contextvars import ContextVar
from enum import Enum
from importlib import import_module
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "astrbot_plugin_exa_web_search"


class FakeContext:
    def __init__(self):
        self.tools = []
        self.provided = []
        self.service = SimpleNamespace(provide=self.provided.append)
        self.platform_manager = SimpleNamespace(platform_insts=[])

    def add_llm_tools(self, *tools):
        self.tools.extend(tools)

    def get_platform_inst(self, platform_id):
        for platform in self.platform_manager.platform_insts:
            if platform.meta().id == platform_id:
                return platform
        return None


class FakeStar:
    def __init__(self, context):
        self.context = context


class FakeMessageChain:
    def __init__(self, chain=None):
        self.chain = list(chain or [])

    def message(self, text):
        self.chain.append(text)
        return self


class FakePlain:
    def __init__(self, text):
        self.text = text


class FakeFile:
    def __init__(self, name, file="", url=""):
        self.name = name
        self.file = file
        self.url = url


class FakeCommandGroup:
    def __init__(self, name, function):
        self.command_name = name
        self.permission_required = getattr(function, "__admin_only__", False)
        self.commands = {}

    def command(self, name):
        def decorate(function):
            self.commands[name] = function
            function.__command_name__ = name
            return function

        return decorate


class FakeFilter:
    CustomFilter = object
    PermissionType = SimpleNamespace(ADMIN="admin")

    @staticmethod
    def command_group(name):
        return lambda function: FakeCommandGroup(name, function)

    @staticmethod
    def command(name):
        def decorate(function):
            function.__command_name__ = name
            return function

        return decorate

    @staticmethod
    def permission_type(permission):
        def decorate(function):
            function.__admin_only__ = permission == "admin"
            return function

        return decorate

    @staticmethod
    def custom_filter(_filter):
        return lambda function: function


class FakeMessageType(Enum):
    GROUP_MESSAGE = "GroupMessage"
    FRIEND_MESSAGE = "FriendMessage"
    OTHER_MESSAGE = "OtherMessage"


class FakeMessageSession:
    @staticmethod
    def from_str(umo):
        platform, message_type, session = umo.split(":", 2)
        return SimpleNamespace(
            platform_id=platform,
            message_type=FakeMessageType(message_type),
            session_id=session,
        )


class FakeNotificationEvent:
    event_kind = "message"

    def __init__(self, umo, platform, *, raw=None, message_id="", button=None):
        self.unified_msg_origin = umo
        self.platform = platform
        self.message_obj = SimpleNamespace(
            type=FakeMessageSession.from_str(umo).message_type,
            raw_message=raw,
            message_id=message_id,
        )
        self.button = button
        self._execution_active = False

    def get_platform_name(self):
        return self.platform

    def is_private_chat(self):
        return self.message_obj.type == FakeMessageType.FRIEND_MESSAGE

    def get_button_interaction(self):
        return self.button


@contextmanager
def active_message_event(event):
    from astrbot.core.platform.astr_message_event import current_message_event

    token = current_message_event.set(event)
    event._execution_active = True
    try:
        yield
    finally:
        event._execution_active = False
        current_message_event.reset(token)


class FakeClientSession:
    def __init__(self, **_options):
        self.closed = False

    async def close(self):
        self.closed = True


@contextmanager
def plugin_imports():
    """用同一包名导入插件，退出时只恢复本次替换和加载的模块。"""
    stubs = {}

    def stub(name, **attributes):
        module = ModuleType(name)
        vars(module).update(attributes)
        stubs[name] = module
        parent, _, child = name.rpartition(".")
        if parent:
            setattr(stubs[parent], child, module)

    stub(PACKAGE, __path__=[str(PROJECT_ROOT)])
    stub(
        "aiohttp",
        ClientSession=FakeClientSession,
        ClientTimeout=SimpleNamespace,
        ClientError=type("ClientError", (Exception,), {}),
        ClientConnectionError=ConnectionError,
    )
    stub("astrbot", __path__=[])
    stub("astrbot.api", __path__=[], FunctionTool=object, logger=Mock())
    stub(
        "astrbot.api.event",
        AstrMessageEvent=object,
        MessageChain=FakeMessageChain,
        filter=FakeFilter,
    )
    stub(
        "astrbot.api.platform",
        MessageSession=FakeMessageSession,
        MessageType=FakeMessageType,
    )
    stub("astrbot.api.message_components", File=FakeFile, Plain=FakePlain)
    stub(
        "astrbot.api.star",
        Context=FakeContext,
        Star=FakeStar,
        StarTools=SimpleNamespace(
            get_data_dir=Mock(side_effect=AssertionError("需要临时数据目录"))
        ),
        service_contract=lambda _name: lambda protocol: protocol,
    )
    stub("astrbot.core", __path__=[])
    stub("astrbot.core.platform", __path__=[])
    stub(
        "astrbot.core.platform.astr_message_event",
        current_message_event=ContextVar("current_message_event", default=None),
    )
    stub("astrbot.core.star", __path__=[])
    stub("astrbot.core.star.filter", __path__=[])
    stub("astrbot.core.star.filter.command", GreedyStr=str)
    stub("astrbot.core.utils", __path__=[])
    stub(
        "astrbot.core.utils.session_waiter",
        SessionController=object,
        SessionFilter=object,
        session_waiter=lambda **_options: lambda function: function,
    )

    def scoped(name):
        return name in stubs or name.startswith(PACKAGE + ".")

    original = {name: mod for name, mod in sys.modules.copy().items() if scoped(name)}
    try:
        for name in original:
            del sys.modules[name]
        sys.modules.update(stubs)
        yield import_module(f"{PACKAGE}.main")
    finally:
        for name in tuple(sys.modules):
            if scoped(name):
                del sys.modules[name]
        sys.modules.update(original)


class PluginTestMixin:
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.module = cls.enterClassContext(plugin_imports())
        cls.public_api = import_module(f"{PACKAGE}.tools.public_api")
