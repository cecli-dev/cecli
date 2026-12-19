from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from cecli.args import get_parser
from cecli.commands import Commands
from cecli.io import InputOutput
from cecli.scrape import Scraper


class TestScrape:
    @pytest.fixture
    def commands(self):
        io = InputOutput(yes=True)

        class DummyCoder:
            def __init__(self):
                self.cur_messages = []
                self.main_model = type(
                    "M", (), {"edit_format": "code", "name": "dummy", "info": {}}
                )()
                self.tui = None
                self.args = SimpleNamespace(browser=None)
                self.io = io

            def get_rel_fname(self, fname):
                return fname

            def get_inchat_relative_files(self):
                return []

            def abs_root_path(self, fname):
                return fname

            def get_all_abs_files(self):
                return []

            def get_announcements(self):
                return []

        coder = DummyCoder()
        cmds = Commands(io, coder)
        cmds._test_coder = coder
        return cmds

    @patch("cecli.commands.web.is_browser_harness_available", return_value=True)
    @patch("cecli.commands.web.Scraper")
    async def test_cmd_web_uses_browser_harness_scraper(
        self, mock_scraper_class, _mock_harness_available, commands
    ):
        mock_scraper_instance = mock_scraper_class.return_value
        mock_scraper_instance.scrape = AsyncMock(return_value="Scraped content")
        commands.io.tool_error = MagicMock()

        result = await commands.execute("web", "https://example.com", return_content=True)

        assert "Scraped content" in result
        commands.io.tool_error.assert_not_called()

        _args, kwargs = mock_scraper_class.call_args
        assert kwargs["browser_harness_available"] is True

    async def test_scrape_uses_browser_harness_when_available(self):
        scraper = Scraper(
            print_error=MagicMock(),
            browser_harness_available=True,
        )
        html = "<html><body><h1>Rendered</h1></body></html>"
        scraper.scrape_with_browser_harness = AsyncMock(return_value=(html, "text/html"))
        scraper.html_to_markdown = MagicMock(return_value="# Rendered")

        result = await scraper.scrape("https://example.com")

        assert result == "# Rendered"
        scraper.html_to_markdown.assert_called_once_with(html)

    async def test_scrape_falls_back_to_httpx_when_browser_harness_fails(self):
        scraper = Scraper(
            print_error=MagicMock(),
            browser_harness_available=True,
        )
        scraper.scrape_with_browser_harness = AsyncMock(return_value=(None, None))
        scraper.scrape_with_httpx = MagicMock(return_value=("plain text", "text/plain"))

        result = await scraper.scrape("https://example.com")

        assert result == "plain text"
        scraper.scrape_with_httpx.assert_called_once_with("https://example.com")

    async def test_scrape_without_browser_harness_uses_httpx(self):
        scraper = Scraper(
            print_error=MagicMock(),
            browser_harness_available=False,
        )
        scraper.scrape_with_httpx = MagicMock(return_value=("plain text", "text/plain"))

        result = await scraper.scrape("https://example.com")

        assert result == "plain text"

    async def test_scrape_text_html(self):
        scraper = Scraper(
            print_error=MagicMock(),
            browser_harness_available=True,
        )
        html = "<html><body><h1>Test</h1><p>This is HTML content.</p></body></html>"
        scraper.scrape_with_browser_harness = AsyncMock(return_value=(html, "text/html"))
        scraper.html_to_markdown = MagicMock(return_value="# Test\n\nThis is HTML content.")

        result = await scraper.scrape("https://example.com")

        assert result == "# Test\n\nThis is HTML content."

    async def test_scrape_failure_returns_none(self):
        scraper = Scraper(
            print_error=MagicMock(),
            browser_harness_available=False,
        )
        scraper.scrape_with_httpx = MagicMock(return_value=(None, None))

        result = await scraper.scrape("https://example.com")

        assert result is None
        scraper.print_error.assert_called_once_with(
            "Failed to retrieve content from https://example.com"
        )

    def test_scraper_print_error_not_called(self):
        scraper = Scraper(print_error=MagicMock(), browser_harness_available=False)

        scraper.scrape_with_httpx("https://example.com")
        scraper.try_pandoc()
        scraper.html_to_markdown("<html><body><h1>Test</h1></body></html>")

        scraper.print_error.assert_not_called()

    def test_disable_playwright_cli_flag_parsing(self):
        parser = get_parser([], None)

        args, unknown = parser.parse_known_args([])
        assert args.disable_playwright is False
        assert unknown == []

        args, unknown = parser.parse_known_args(["--disable-playwright"])
        assert args.disable_playwright is True
        assert unknown == []

    @pytest.mark.parametrize("value", [True, False])
    def test_disable_playwright_config_yaml_boolean(self, tmp_path, value):
        config_file = tmp_path / ".cecli.conf.yml"
        config_file.write_text(yaml.dump({"disable-playwright": value}), encoding="utf-8")

        parser = get_parser([str(config_file)], None)
        args, unknown = parser.parse_known_args([])

        assert args.disable_playwright is value
        assert unknown == []

    @patch("cecli.commands.web.is_browser_harness_available", return_value=True)
    @patch("cecli.commands.web.Scraper")
    async def test_cmd_web_disables_browser_harness_when_flag_set(
        self, mock_scraper_class, mock_harness_available, commands
    ):
        commands._test_coder.args = SimpleNamespace(browser=None, disable_playwright=True)
        mock_scraper_instance = mock_scraper_class.return_value
        mock_scraper_instance.scrape = AsyncMock(return_value="Scraped via httpx")
        commands.io.tool_error = MagicMock()

        result = await commands.execute("web", "https://example.com", return_content=True)

        assert "Scraped via httpx" in result
        commands.io.tool_error.assert_not_called()
        mock_harness_available.assert_not_called()

        _args, kwargs = mock_scraper_class.call_args
        assert kwargs["browser_harness_available"] is False

    @patch("cecli.commands.web.is_browser_harness_available", return_value=True)
    async def test_cmd_web_disable_playwright_goes_straight_to_httpx(
        self, _mock_harness_available, commands
    ):
        commands._test_coder.args = SimpleNamespace(browser=None, disable_playwright=True)
        commands.io.tool_error = MagicMock()

        with (
            patch.object(
                Scraper, "scrape_with_browser_harness", new_callable=AsyncMock
            ) as mock_browser,
            patch.object(
                Scraper, "scrape_with_httpx", return_value=("plain text", "text/plain")
            ) as mock_httpx,
        ):
            result = await commands.execute("web", "https://example.com", return_content=True)

        assert "plain text" in result
        commands.io.tool_error.assert_not_called()
        mock_browser.assert_not_called()
        mock_httpx.assert_called_once_with("https://example.com")

    @patch("cecli.commands.web.is_browser_harness_available", return_value=True)
    @patch("cecli.commands.web.Scraper")
    async def test_cmd_web_uses_browser_harness_when_flag_false(
        self, mock_scraper_class, mock_harness_available, commands
    ):
        commands._test_coder.args = SimpleNamespace(browser=None, disable_playwright=False)
        mock_scraper_instance = mock_scraper_class.return_value
        mock_scraper_instance.scrape = AsyncMock(return_value="Rendered content")
        commands.io.tool_error = MagicMock()

        result = await commands.execute("web", "https://example.com", return_content=True)

        assert "Rendered content" in result
        commands.io.tool_error.assert_not_called()
        mock_harness_available.assert_called_once_with()

        _args, kwargs = mock_scraper_class.call_args
        assert kwargs["browser_harness_available"] is True

    async def test_scraper_tracks_last_scrape_method(self):
        scraper = Scraper(print_error=MagicMock(), browser_harness_available=True)
        assert scraper.last_scrape_method is None

        scraper.scrape_with_browser_harness = AsyncMock(return_value=("plain text", "text/plain"))
        await scraper.scrape("https://example.com")
        assert scraper.last_scrape_method == "browser-harness"

        scraper.scrape_with_browser_harness = AsyncMock(return_value=(None, None))
        scraper.scrape_with_httpx = MagicMock(return_value=("plain text", "text/plain"))
        await scraper.scrape("https://example.com")
        assert scraper.last_scrape_method == "httpx (fallback)"

        scraper.scrape_with_httpx = MagicMock(return_value=(None, None))
        await scraper.scrape("https://example.com")
        assert scraper.last_scrape_method is None

        httpx_scraper = Scraper(print_error=MagicMock(), browser_harness_available=False)
        httpx_scraper.scrape_with_httpx = MagicMock(return_value=("plain text", "text/plain"))
        await httpx_scraper.scrape("https://example.com")
        assert httpx_scraper.last_scrape_method == "httpx"

    @pytest.mark.parametrize(
        "disable_playwright,browser_result,httpx_result,expected_start,expected_done",
        [
            (
                False,
                ("plain text", "text/plain"),
                (None, None),
                "Scraping https://example.com via browser-harness...",
                "✓ Scraped https://example.com via browser-harness and added to chat",
            ),
            (
                True,
                None,
                ("plain text", "text/plain"),
                "Scraping https://example.com via httpx...",
                "✓ Scraped https://example.com via httpx and added to chat",
            ),
            (
                False,
                (None, None),
                ("plain text", "text/plain"),
                "Scraping https://example.com via browser-harness...",
                "✓ Scraped https://example.com via httpx (fallback) and added to chat",
            ),
            (
                True,
                None,
                (None, None),
                "Scraping https://example.com via httpx...",
                "✓ Scraped https://example.com and added to chat",
            ),
        ],
    )
    @patch("cecli.commands.web.is_browser_harness_available", return_value=True)
    @patch("cecli.commands.web.ConversationService.get_manager")
    async def test_cmd_web_output_reports_scrape_backend(
        self,
        _mock_conv_manager,
        _mock_harness_available,
        commands,
        disable_playwright,
        browser_result,
        httpx_result,
        expected_start,
        expected_done,
    ):
        commands._test_coder.args = SimpleNamespace(
            browser=None, disable_playwright=disable_playwright
        )
        outputs = []
        commands.io.tool_output = MagicMock(side_effect=lambda msg, *a, **k: outputs.append(msg))
        commands.io.tool_error = MagicMock()

        with (
            patch.object(
                Scraper,
                "scrape_with_browser_harness",
                new_callable=AsyncMock,
                return_value=browser_result or (None, None),
            ),
            patch.object(Scraper, "scrape_with_httpx", return_value=httpx_result),
        ):
            await commands.execute("web", "https://example.com")

        assert outputs == [expected_start, expected_done]

    @patch("cecli.commands.web.ConversationService.get_manager")
    async def test_cmd_web_output_with_custom_scraper_without_method_attrs(
        self, _mock_conv_manager, commands
    ):
        class MinimalScraper:
            async def scrape(self, url):
                return "custom content"

        outputs = []
        commands.io.tool_output = MagicMock(side_effect=lambda msg, *a, **k: outputs.append(msg))

        await commands.execute("web", "https://example.com", scraper=MinimalScraper())

        assert outputs == [
            "Scraping https://example.com...",
            "✓ Scraped https://example.com and added to chat",
        ]
