from autotrainer.api import ApiEventPlugin, ApiOptions

from tools.acquisition.model import helpers
from tools.acquisition.model.helpers import try_register_api_event_plugin


def test_registers_plugin_with_default_event_manager(mock_event_manager, monkeypatch):
    # the default options enable RPC, which would start a ZeroMQ service bound to ports 5556 and 5557
    monkeypatch.setattr(helpers, "create_default_api_options", lambda: ApiOptions(rpc=None))
    result = try_register_api_event_plugin()
    assert isinstance(result, ApiEventPlugin)
    assert result.service is None
    mock_event_manager.register_plugin.assert_called_once_with(result)


def test_returns_none_and_logs_when_creation_fails(mock_event_manager, monkeypatch, caplog):
    def fail(_options):
        raise RuntimeError("boom")

    monkeypatch.setattr(helpers, "ApiEventPlugin", fail)
    result = try_register_api_event_plugin()
    assert result is None
    assert "API plugin creation or registration failed: boom" in caplog.text
    mock_event_manager.register_plugin.assert_not_called()
