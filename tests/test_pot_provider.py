"""PO token provider (POT_PROVIDER): off by default, one switch for every channel, same filtering proxy and
guarded ffmpeg as without it, and the image pieces (plugin pin, script version) stay in step. No network."""
import asyncio
import os
import re
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

try:
    import deltachat2  # noqa: F401
except ImportError:
    sys.modules['deltachat2'] = MagicMock()
try:
    import deltabot_cli  # noqa: F401
except ImportError:
    m = MagicMock()
    m.BotCli = type("BotCli", (), {"__init__": lambda s, *a, **k: None, "on": lambda s, *a, **k: (lambda f: f),
                                   "on_init": lambda s, f: f, "on_start": lambda s, f: f, "start": lambda s: None})
    sys.modules['deltabot_cli'] = m

import bot

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
POT_ARG = f"youtubepot-bgutilscript:server_home={bot.BGUTIL_SERVER_HOME}"


def _read(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


class TestSwitch(unittest.TestCase):
    def test_off_by_default(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("POT_PROVIDER", None)
            self.assertFalse(bot._pot_enabled())
            self.assertEqual(bot._pot_args(), [])

    def test_off_values(self):
        for v in ("", "0", "false", "no", "off", " "):
            with patch.dict(os.environ, {"POT_PROVIDER": v}):
                self.assertEqual(bot._pot_args(), [], v)

    def test_on_values(self):
        for v in ("1", "true", "TRUE", "yes", "on", " 1 "):
            with patch.dict(os.environ, {"POT_PROVIDER": v}):
                self.assertEqual(bot._pot_args(), ["--extractor-args", POT_ARG], v)


class TestRunYtdlp(unittest.TestCase):
    def _run(self, pot, proxy):
        captured = {}

        async def fake_run_tool(cmd, timeout, env=None, **kw):
            captured["cmd"], captured["env"] = cmd, env
            return 0, b"{}", b""

        env = {"POT_PROVIDER": pot}
        real_exists = os.path.exists
        with patch.dict(os.environ, env), patch.object(bot, "_run_tool", fake_run_tool), \
                patch.object(bot.os.path, "exists", lambda p: True if str(p).endswith("ffprobe") else real_exists(p)), \
                patch.object(bot.netsafe, "local_proxy_url", return_value="http://127.0.0.1:4999"):
            asyncio.run(bot._run_ytdlp(["yt-dlp", "--no-config"], "https://youtu.be/x", active_proxy=proxy,
                                       use_cookies=False, timeout=5))
        return captured

    def test_every_channel_gets_the_provider_and_keeps_the_guards(self):
        for proxy in (None, "", "http://proxy.example:3128", "socks5://ru.example:1080"):
            cmd = self._run("1", proxy)["cmd"]
            self.assertEqual(cmd.count("--extractor-args"), 1, proxy)
            self.assertEqual(cmd[cmd.index("--extractor-args") + 1], POT_ARG)
            # still through the bot's local filtering proxy, with the guarded ffmpeg, URL last
            self.assertEqual(cmd[cmd.index("--proxy") + 1], "http://127.0.0.1:4999")
            self.assertEqual(cmd[cmd.index("--ffmpeg-location") + 1], bot.FFMPEG_GUARD_DIR)
            self.assertEqual(cmd[-1], "https://youtu.be/x")

    def test_off_adds_nothing(self):
        cmd = self._run("", None)["cmd"]
        self.assertNotIn("--extractor-args", cmd)
        self.assertNotIn(POT_ARG, cmd)

    def test_player_client_retry_keeps_both_extractor_args(self):
        captured = {}

        async def fake_run_tool(cmd, timeout, env=None, **kw):
            captured["cmd"] = cmd
            return 0, b"{}", b""

        with patch.dict(os.environ, {"POT_PROVIDER": "1"}), patch.object(bot, "_run_tool", fake_run_tool), \
                patch.object(bot.netsafe, "local_proxy_url", return_value="http://127.0.0.1:4999"):
            asyncio.run(bot._run_ytdlp(["yt-dlp", "--extractor-args", "youtube:player_client=android,ios,web"],
                                       "https://youtu.be/x", active_proxy=None, use_cookies=False, timeout=5))
        values = [captured["cmd"][i + 1] for i, a in enumerate(captured["cmd"]) if a == "--extractor-args"]
        self.assertEqual(values, ["youtube:player_client=android,ios,web", POT_ARG])

    def test_tool_env_has_what_the_provider_needs_and_no_secrets(self):
        env = bot._tool_env("http://127.0.0.1:4999")
        self.assertEqual(env["HTTP_PROXY"], "http://127.0.0.1:4999")  # deno inherits it too
        self.assertIn("PATH", env)
        self.assertIn("HOME", env)  # the script keeps its token cache in $HOME/.cache
        with patch.dict(os.environ, {"YANDEX_TOKEN": "secret", "PROXY": "http://u:p@h:1"}):
            env = bot._tool_env("http://127.0.0.1:4999")
        self.assertNotIn("YANDEX_TOKEN", env)
        self.assertNotIn("PROXY", env)


class TestImageFiles(unittest.TestCase):
    def test_plugin_and_script_versions_match(self):
        pin = re.search(r"^bgutil-ytdlp-pot-provider==([0-9.]+)$", _read("requirements.txt"), re.M)
        arg = re.search(r"^ARG BGUTIL_VERSION=([0-9.]+)$", _read("Dockerfile"), re.M)
        self.assertTrue(pin and arg)
        self.assertEqual(pin.group(1), arg.group(1))

    def test_script_is_pinned_to_a_commit(self):
        self.assertRegex(_read("Dockerfile"), r"(?m)^ARG BGUTIL_COMMIT=[0-9a-f]{40}$")

    def test_script_path_matches_the_image(self):
        self.assertIn(f"cp -r /tmp/bgutil/server {bot.BGUTIL_SERVER_HOME}", _read("Dockerfile"))

    def test_deno_version_satisfies_the_plugin(self):
        v = re.search(r"^ARG DENO_VERSION=([0-9.]+)$", _read("Dockerfile"), re.M).group(1)
        self.assertGreaterEqual(tuple(int(x) for x in v.split(".")), (2, 4, 3))

    def test_documented_and_passed_through_compose(self):
        self.assertRegex(_read("docker-compose.yml"), r"- POT_PROVIDER=\$\{POT_PROVIDER:-\}")
        self.assertRegex(_read(".env.example"), r"(?m)^POT_PROVIDER=$")  # off by default


if __name__ == "__main__":
    unittest.main()
