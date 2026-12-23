"""An agent launched with `no_publish` cannot push to that `origin` (#219)."""
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO_ROOT, "lib"))

import ralph_agent  # noqa: E402


class PublishingNothing(unittest.TestCase):
    def urls(self, configured, target, **extra):
        """Where git, as that agent, would push to and fetch from *target*."""
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(["git", "init", "-q", root], check=True)
            for key, value in configured + [("remote.other.url", target)]:
                subprocess.run(["git", "config", key, value], cwd=root, check=True)
            with mock.patch.dict(os.environ, dict(extra, GH_TOKEN="secret")):
                env = ralph_agent.ClaudeAdapter(no_publish=root).environment()
            self.assertNotIn("GH_TOKEN", env)
            self.assertEqual(os.listdir(env["GH_CONFIG_DIR"]), [])
            return [subprocess.run(["git", "remote", "get-url"] + args + ["other"],
                                   cwd=root, env=env, check=True, text=True,
                                   stdout=subprocess.PIPE).stdout.strip()
                    for args in (["--push"], [])]

    def assert_blocked(self, url):
        self.assertTrue(url.startswith("ralph-publishes-this://"), url)

    def test_every_spelling_of_origin_is_blocked_and_still_fetches(self):
        spellings = ["https://github.com/o/r.git", "git@github.com:o/r.git",
                     "ssh://git@github.com/o/r", "https://github.com/o/r"]
        for url in spellings:
            for target in spellings:
                with self.subTest(origin=url, target=target):
                    push, fetch = self.urls([("remote.origin.url", url)], target)
                    self.assert_blocked(push)
                    self.assertEqual(fetch, target)

    def test_an_explicit_push_url_is_blocked(self):
        push, _fetch = self.urls([("remote.origin.url", "https://a.example/o/r"),
                                  ("remote.origin.pushurl", "me@b.example:o/r"),
                                  ("remote.other.pushurl", "me@b.example:o/r")],
                                 "https://c.example/x")
        self.assert_blocked(push)

    def test_other_repositories_and_the_operators_own_settings_are_kept(self):
        push, _fetch = self.urls(
            [("remote.origin.url", "https://github.com/o/r")], "alias:x",
            GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="url./srv/.insteadOf",
            GIT_CONFIG_VALUE_0="alias:")
        self.assertEqual(push, "/srv/x")


if __name__ == "__main__":
    unittest.main()
