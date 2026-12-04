import unittest

from hub.config import ConfigurationError, identify_terminal, load_config


class HubConfigTests(unittest.TestCase):
    def test_example_config_is_rejected_until_keys_are_changed(self):
        with self.assertRaises(ConfigurationError):
            load_config("config/assistant.yaml")

    def test_api_key_maps_to_its_terminal(self):
        terminal = {"device_id": "room", "api_key": "secret"}
        self.assertIs(identify_terminal("secret", [terminal]), terminal)
        self.assertIsNone(identify_terminal("wrong", [terminal]))
        self.assertIsNone(identify_terminal(None, [terminal]))


if __name__ == "__main__":
    unittest.main()
