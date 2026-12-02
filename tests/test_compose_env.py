"""Every environment variable the bot reads must be passed by docker-compose.yml (it has no env_file)."""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Read by the code but intentionally not passed through compose (name -> reason).
NOT_PASSED = {
    "DC_DB_DIR": "set to a fixed path in compose and the Dockerfile",
}

_READ = re.compile(r"""(?:os\.environ\.get|os\.getenv|os\.environ\[)\s*\(?\s*["']([A-Z][A-Z0-9_]*)["']""")


def _read(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


def _code_vars():
    found = set()
    for name in ("bot.py", "database.py", "dc_fingerprint.py", "transports_view.py", "netsafe.py"):
        found.update(_READ.findall(_read(name)))
    return found


def _compose_vars():
    block = _read("docker-compose.yml").split("    environment:\n", 1)[1]
    names = set()
    for line in block.splitlines():
        m = re.match(r"\s+- ([A-Z][A-Z0-9_]*)=", line)
        if not m:
            break
        names.add(m.group(1))
    return names


def _example_vars():
    return set(re.findall(r"^([A-Z][A-Z0-9_]*)=", _read(".env.example"), re.M))


class ComposeEnvTest(unittest.TestCase):
    def test_parsers_find_variables(self):
        self.assertIn("MAX_CONCURRENT_YTDLP", _code_vars())
        self.assertIn("DB_PATH", _compose_vars())
        self.assertIn("MAX_CONCURRENT_YTDLP", _example_vars())

    def test_code_variables_are_passed_by_compose(self):
        missing = _code_vars() - _compose_vars() - set(NOT_PASSED)
        self.assertEqual(sorted(missing), [], "read by the code, not in the compose environment list")

    def test_example_variables_are_passed_by_compose(self):
        missing = _example_vars() - _compose_vars() - set(NOT_PASSED)
        self.assertEqual(sorted(missing), [], "in .env.example, not in the compose environment list")

    def test_entrypoint_variables_are_passed_by_compose(self):
        used = set(re.findall(r"\$\{(BOT_[A-Z]+)", _read("docker-entrypoint.sh")))
        self.assertTrue(used)
        self.assertEqual(sorted(used - _compose_vars()), [])


if __name__ == "__main__":
    unittest.main()
