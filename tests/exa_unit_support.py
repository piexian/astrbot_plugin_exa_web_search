"""快速单测的插件导入环境，只记录 provide 调用。"""

import sys
from contextlib import contextmanager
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

    def add_llm_tools(self, *tools):
        self.tools.extend(tools)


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


class FakeMessageSession:
    @staticmethod
    def from_str(umo):
        platform, message_type, session = umo.split(":", 2)
        if message_type not in ("GroupMessage", "FriendMessage", "OtherMessage"):
            raise ValueError(message_type)
        return SimpleNamespace(platform_id=platform, session_id=session)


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
    stub("astrbot.api.platform", MessageSession=FakeMessageSession)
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
