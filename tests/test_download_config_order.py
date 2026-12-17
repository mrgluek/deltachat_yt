import os
import sys
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot

YT = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
RU = "http://ru-user:ru-secret@ru.example:3128"
BK = "http://bk-user:bk-secret@bk.example:3128"


def _full_homepage(extra=""):
    # Real-looking: the JS config of the normal homepage names captcha / recaptcha keys.
    cfg = ('{"LOGGED_IN": true, "ACCOUNT_NAME": "x", "EXPERIMENT_FLAGS": {"enable_recaptcha_v3": true, '
           '"captcha_settings": "https://www.google.com/recaptcha/api.js"}, "RECAPTCHA_SITE_KEY": "6Lc"}')
    return ("<!DOCTYPE html><html><head><script>var ytcfg = {}; ytcfg.set(" + cfg + ");</script></head><body>"
            + "<div id='x'>" + "a" * 200_000 + "</div>" + extra + "</body></html>")


CHALLENGE_PAGE = ('<html><body><form action="/sorry/index" method="get"><div class="g-recaptcha" '
                  'data-sitekey="6Lfx"></div><p>Our systems have detected unusual traffic</p></form></body></html>')


class TestChallengeDetection(unittest.TestCase):
    CASES = [
        ("full homepage with captcha in JS config", "https://www.youtube.com/", _full_homepage(), False),
        ("full homepage, no captcha", "https://www.youtube.com/", "<html>" + "a" * 100_000 + "ytcfg.set({})</html>", False),
        ("consent redirect", "https://consent.youtube.com/m?continue=x", "<html></html>", True),
        ("sorry redirect", "https://www.google.com/sorry/index?continue=x", "<html></html>", True),
        ("recaptcha url", "https://www.google.com/recaptcha/enterprise/anchor", "<html></html>", True),
        ("small challenge page", "https://www.youtube.com/", CHALLENGE_PAGE, True),
        ("small page with ytcfg and captcha word", "https://www.youtube.com/", "<script>ytcfg.set({});</script> captcha", False),
        ("small page without captcha", "https://www.youtube.com/", "<html>hello</html>", False),
    ]

    def test_cases(self):
        for name, url, html, expected in self.CASES:
            with self.subTest(name):
                self.assertEqual(bot._is_youtube_challenge(url, html), expected)


def _run_check(html, final_url="https://www.youtube.com/", error=None):
    jar = MagicMock()
    c = MagicMock()
    c.domain = ".youtube.com"
    c.name = "LOGIN_INFO"
    jar.__iter__.return_value = [c]
    resp = MagicMock()
    resp.read.return_value = html.encode()
    resp.geturl.return_value = final_url
    opener = MagicMock()
    if error:
        opener.open.side_effect = error
    else:
        opener.open.return_value.__enter__.return_value = resp
    with patch("os.path.exists", return_value=True), patch("bot._load_cookiejar", return_value=jar), \
         patch("urllib.request.build_opener", return_value=opener) as bo, \
         patch.object(bot.netsafe, "local_proxy_url", return_value="http://127.0.0.1:9") as lp:
        return bot._check_youtube_status(), bo, lp


class TestYoutubeStatus(unittest.TestCase):
    def test_full_homepage_is_not_a_challenge(self):
        (ok, msg), _, _ = _run_check(_full_homepage())
        self.assertTrue(ok, msg)
        self.assertNotIn("CAPTCHA", msg)

    def test_challenge_page(self):
        (ok, msg), _, _ = _run_check(CHALLENGE_PAGE)
        self.assertFalse(ok)
        self.assertIn("CAPTCHA", msg)

    def test_consent_redirect(self):
        (ok, msg), _, _ = _run_check("<html></html>", final_url="https://consent.youtube.com/m")
        self.assertFalse(ok)
        self.assertIn("CAPTCHA", msg)

    def test_http_429(self):
        err = urllib.error.HTTPError("https://www.youtube.com/", 429, "Too Many Requests", {}, None)
        (ok, msg), _, _ = _run_check("", error=err)
        self.assertFalse(ok)
        self.assertIn("429", msg)

    def test_uses_download_proxy_path(self):
        with patch.object(bot, "PROXY", "http://p-user:p-secret@proxy.example:1"), \
             patch.dict(os.environ, {"DOWNLOAD_CONFIG_ORDER": ""}):
            (_, _), _, lp = _run_check(_full_homepage())
        lp.assert_called_once_with("http://p-user:p-secret@proxy.example:1")

    def test_uses_first_cookie_config_of_configured_order(self):
        with patch.object(bot, "RU_PROXY", RU), patch.dict(os.environ, {"DOWNLOAD_CONFIG_ORDER": "ru+cookies,direct"}):
            (_, _), _, lp = _run_check(_full_homepage())
        lp.assert_called_once_with(RU)


class TestConfigOrder(unittest.TestCase):
    def configs(self, order, *, cookies=True, ru=RU, backup=BK, proxy=None, video=YT):
        env = {"DOWNLOAD_CONFIG_ORDER": order} if order is not None else {}
        with patch.dict(os.environ, env, clear=False), patch("os.path.exists", return_value=cookies), \
             patch.object(bot, "RU_PROXY", ru), patch.object(bot, "BACKUP_PROXY", backup), \
             patch.object(bot, "PROXY", proxy), patch.object(bot, "YANDEX_PROXY", None):
            if order is None:
                os.environ.pop("DOWNLOAD_CONFIG_ORDER", None)
            return bot._get_fallback_configs(video)

    def summary(self, cfgs):
        return [(c["use_cookies"], c["proxy"]) for c in cfgs]

    def test_unset_and_empty_keep_current_order(self):
        expected = [(True, None), (False, None), (False, BK), (True, BK)]
        self.assertEqual(self.summary(self.configs(None)), expected)
        self.assertEqual(self.summary(self.configs("")), expected)
        self.assertEqual(self.summary(self.configs(" , ")), expected)

    def test_owner_order(self):
        cfgs = self.configs("direct+cookies,ru+cookies")
        self.assertEqual(self.summary(cfgs), [(True, ""), (True, RU)])
        self.assertEqual([c["desc"] for c in cfgs], ["direct (no proxy) with cookies", "RU proxy with cookies"])

    def test_cookieless_direct_omitted_unless_listed(self):
        cfgs = self.configs("direct+cookies,ru+cookies")
        self.assertNotIn((False, ""), self.summary(cfgs))

    def test_all_names(self):
        cfgs = self.configs("backup, ru, direct, default+cookies")
        self.assertEqual(self.summary(cfgs), [(False, BK), (False, RU), (False, ""), (True, None)])

    def test_case_and_duplicates(self):
        cfgs = self.configs("RU+Cookies,ru+cookies")
        self.assertEqual(self.summary(cfgs), [(True, RU)])

    def test_unknown_name_ignored_with_warning(self):
        bot._warned_config_names.discard("bogus")
        with self.assertLogs(bot.logger, level="WARNING") as cm:
            cfgs = self.configs("bogus,direct+cookies")
        self.assertEqual(self.summary(cfgs), [(True, "")])
        self.assertTrue(any("bogus" in m for m in cm.output))

    def test_missing_proxies_skipped(self):
        cfgs = self.configs("ru+cookies,backup,direct", ru=None, backup=None)
        self.assertEqual(self.summary(cfgs), [(False, "")])

    def test_no_cookies_file_skips_cookie_entries(self):
        cfgs = self.configs("direct+cookies,ru+cookies,ru", cookies=False)
        self.assertEqual(self.summary(cfgs), [(False, RU)])

    def test_nothing_usable_falls_back_to_default(self):
        with self.assertLogs(bot.logger, level="WARNING"):
            cfgs = self.configs("ru,backup", ru=None, backup=None, cookies=False)
        self.assertEqual(self.summary(cfgs), [(True, None)])

    def test_credentials_not_in_desc(self):
        for c in self.configs("direct+cookies,ru+cookies,ru,backup+cookies,backup,default"):
            for secret in ("ru-secret", "bk-secret", "ru.example", "bk.example"):
                self.assertNotIn(secret, c["desc"])

    def test_direct_overrides_global_proxy(self):
        cfgs = self.configs("direct+cookies", proxy="http://g:1")
        with patch.object(bot, "PROXY", "http://g:1"):
            self.assertIsNone(bot._get_active_proxy(YT, cfgs[0]["proxy"]))


if __name__ == "__main__":
    unittest.main()
