import atexit
import os
import shutil
import sys
import tempfile

import pytest
import onetalk.web


_SESSION_HOME = tempfile.mkdtemp(prefix="onetalk-pytest-")
os.environ["ONETALK_HOME"] = _SESSION_HOME
atexit.register(shutil.rmtree, _SESSION_HOME, ignore_errors=True)


@pytest.fixture
def temp_onetalk_home(tmp_path, monkeypatch):
    target = tmp_path / "OneTalk"
    target.mkdir(parents=True)
    monkeypatch.setenv("ONETALK_HOME", str(target))
    monkeypatch.delitem(sys.modules, "onetalk.web.backend", raising=False)
    monkeypatch.delattr(onetalk.web, "backend", raising=False)
    return target


@pytest.fixture
def fake_tencent():
    from fake_tencent_server import FakeTencentServer, TEST_SECRET_KEY

    server = FakeTencentServer(verify_secret=TEST_SECRET_KEY).start()
    yield server
    server.stop()


@pytest.fixture
def fake_asr_provider():
    from fake_provider import FakeProvider
    from onetalk.core import asr_providers

    asr_providers.register_provider("fake", lambda credentials: FakeProvider(credentials))
    yield
    asr_providers.unregister_provider("fake")
