"""Home Assistant's test fixtures (pytest-homeassistant) for the companion tests."""

import pytest

pytest_plugins = ["pytest_homeassistant"]


@pytest.fixture
def custom(enable_custom_integrations):
    """Let Home Assistant load custom_components/component_installer."""
