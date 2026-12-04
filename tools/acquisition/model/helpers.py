
from pathlib import Path
from typing import Optional, TYPE_CHECKING

from autotrainer.core import EventManager, get_verbose_logger
from autotrainer.core.configuration import SystemConfiguration
from tools.acquisition.model.user_preferences import get_default_configuration_location, UserPreferences

if TYPE_CHECKING:
    from autotrainer.api import ApiEventPlugin

logger = get_verbose_logger(__name__)


def get_config_location(preferences: UserPreferences, location: Optional[str] = None) -> Path:
    if location is None:
        # Check to see if there is a file in the new default location.  If so, use it.
        path = Path(preferences.configuration_location)
        logger.info(
            "did not receive explicit configuration file, trying default p_location=%s",
            path,
        )
        default_path = SystemConfiguration.make_default_yaml_config_path(path)
        if default_path.is_file():
            return default_path
        file_path = Path(preferences.last_configuration)
        if file_path.is_file():
            return file_path
        default_path = SystemConfiguration.make_default_yaml_config_path(
            get_default_configuration_location()
        )
        return default_path
    path = Path(location)
    if path.is_dir():
        return SystemConfiguration.make_default_yaml_config_path(path)
    return path


def try_register_api_event_plugin() -> "Optional[ApiEventPlugin]":
    """
    Create the API event plugin with the default API options, enable it (which starts the RPC service when the options
    enable RPC) and register it with the default event manager.

    Returns:
        The registered plugin, or None if creating or registering it failed; the failure is logged.
    """
    try:
        from autotrainer.api import ApiEventPlugin, create_default_api_options

        plugin = ApiEventPlugin(create_default_api_options())
        plugin.set_enable(True)
        EventManager.default().register_plugin(plugin)
        return plugin
    except Exception as err:
        logger.exception("API plugin creation or registration failed: %s", err)
    return None
