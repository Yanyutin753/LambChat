"""boxd 沙箱设置定义：平台可选、密钥敏感、默认值与 Settings 字段一致。"""

from src.kernel.config.base import Settings
from src.kernel.config.definitions import SETTING_DEFINITIONS

BOXD_KEYS = (
    "BOXD_API_KEY",
    "BOXD_ORG",
    "BOXD_REGION",
    "BOXD_SNAPSHOT",
    "BOXD_NAME_PREFIX",
    "BOXD_TIMEOUT",
)


def test_boxd_is_a_sandbox_platform_option() -> None:
    assert "boxd" in SETTING_DEFINITIONS["SANDBOX_PLATFORM"]["options"]
    assert SETTING_DEFINITIONS["SANDBOX_PLATFORM"]["default"] == "daytona"


def test_boxd_definitions_depend_on_the_boxd_platform() -> None:
    for key in BOXD_KEYS:
        definition = SETTING_DEFINITIONS[key]
        assert definition["category"].value == "sandbox", key
        assert definition["subcategory"] == "boxd", key
        assert definition["depends_on"] == {"key": "SANDBOX_PLATFORM", "value": "boxd"}, key


def test_boxd_api_key_is_sensitive() -> None:
    assert SETTING_DEFINITIONS["BOXD_API_KEY"]["is_sensitive"] is True


def test_boxd_defaults_match_settings_fields() -> None:
    defaults = Settings()
    for key in BOXD_KEYS:
        assert SETTING_DEFINITIONS[key]["default"] == getattr(defaults, key), key
