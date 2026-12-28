"""Unit tests for configuration management."""

from unittest.mock import patch

from instagram_mcp.config import Settings


class TestSettings:
    def test_settings_from_env(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "INSTAGRAM_USERNAME": "test_user",
                "INSTAGRAM_PASSWORD": "test_pass",
            },
        ):
            settings = Settings()

        assert settings.instagram_username == "test_user"
        assert settings.instagram_password.get_secret_value() == "test_pass"


class TestSubscriptions:
    def test_parse_aliases_and_bare_ids(self, mock_settings: Settings) -> None:
        settings = mock_settings.model_copy(
            update={"instagram_subscribe": "alex=111, 222 ,,mika = 333"}
        )
        assert settings.subscriptions() == [("alex", "111"), (None, "222"), ("mika", "333")]

    def test_empty(self, mock_settings: Settings) -> None:
        assert mock_settings.subscriptions() == []
