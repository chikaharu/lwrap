import unittest

import browser_mcp_server as browser


class BrowserMCPContractTests(unittest.TestCase):
    def test_url_policy_accepts_http_and_https(self):
        self.assertEqual(browser.validate_url("https://example.com"), "https://example.com")
        self.assertEqual(browser.validate_url("http://localhost:3000"), "http://localhost:3000")

    def test_url_policy_rejects_non_web_schemes(self):
        for value in ("file:///etc/passwd", "javascript:alert(1)", "data:text/html,hi", ""):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    browser.validate_url(value)

    def test_tool_contract_exposes_browser_and_webchat_operations(self):
        names = {item["name"] for item in browser.TOOLS}
        self.assertTrue({
            "browser_open", "browser_navigate", "browser_inspect",
            "browser_screenshot", "browser_close",
            "webchat_send", "webchat_receive",
        }.issubset(names))

    def test_server_import_does_not_require_playwright(self):
        # Playwright is loaded only when a browser is actually opened.
        self.assertIn(browser._playwright_import_error(), (None, 'playwright_unavailable'))


if __name__ == "__main__":
    unittest.main()
