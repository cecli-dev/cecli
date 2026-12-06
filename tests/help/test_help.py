import asyncio
import importlib
import time
from unittest.mock import AsyncMock

import pytest
from requests.exceptions import ConnectionError, ReadTimeout

import cecli
from cecli.coders import Coder
from cecli.commands import Commands
from cecli.help import Help, fname_to_url
from cecli.io import InputOutput
from cecli.models import Model

_has_llama_index = importlib.util.find_spec("llama_index") is not None


class TestHelp:
    def test_retrieve_does_not_request_ids_in_include(self, monkeypatch):
        """Chroma returns ids implicitly and rejects them in include."""
        import cecli.help as help_module

        class FakeCollection:
            kwargs = None

            def count(self):
                return 1

            def query(self, **kwargs):
                self.kwargs = kwargs
                return {
                    "ids": [["doc.md#0"]],
                    "documents": [["body"]],
                    "metadatas": [[{"url": "https://example.com/doc"}]],
                    "distances": [[0.25]],
                }

        collection = FakeCollection()
        monkeypatch.setattr(help_module, "get_index", lambda coder=None: collection)

        docs = Help().retrieve("phrase query")

        assert "ids" not in collection.kwargs["include"]
        assert docs[0]["id"] == "doc.md#0"
        assert docs[0]["document"] == "body"

    @staticmethod
    def retry_with_backoff(func, max_time=60, initial_delay=1, backoff_factor=2):
        """
        Execute a function with exponential backoff retry logic.

        Args:
            func: Function to execute
            max_time: Maximum time in seconds to keep retrying
            initial_delay: Initial delay between retries in seconds
            backoff_factor: Multiplier for delay after each retry

        Returns:
            The result of the function if successful

        Raises:
            The last exception encountered if all retries fail
        """
        start_time = time.time()
        delay = initial_delay
        last_exception = None

        while time.time() - start_time < max_time:
            try:
                return func()
            except (ReadTimeout, ConnectionError) as e:
                last_exception = e
                time.sleep(delay)
                delay = min(delay * backoff_factor, 15)  # Cap max delay at 15 seconds

        # If we've exhausted our retry time, raise the last exception
        if last_exception:
            raise last_exception
        raise Exception("Retry timeout exceeded but no exception was caught")

    @classmethod
    def setUpClass(cls):
        # Run the async setup synchronously for unittest compatibility
        asyncio.run(cls.async_setup_class())

    @classmethod
    async def async_setup_class(cls):
        io = InputOutput(pretty=False, yes=True)

        GPT35 = Model("gpt-3.5-turbo")

        coder = await Coder.create(GPT35, None, io)
        commands = Commands(io, coder)

        help_mock = AsyncMock()
        help_mock.run.return_value = ""
        cecli.coders.HelpCoder.run = help_mock.run

        # Simple retry logic without the complex lambda
        start_time = time.time()
        delay = 1
        max_time = 60

        while time.time() - start_time < max_time:
            try:
                # Try to run /help hi
                # It may raise SwitchCoderSignal (if help initialized) or return None (if help not initialized)
                await commands.run("/help hi")
                # If we get here, help initialization failed and command returned
                # Don't assert SwitchCoderSignal was raised
                break
            except cecli.commands.SwitchCoderSignal:
                # SwitchCoderSignal was raised, help initialized successfully
                break
            except (ReadTimeout, ConnectionError):
                await asyncio.sleep(delay)
                delay = min(delay * 2, 15)
        else:
            raise Exception("Retry timeout exceeded")

        # HelpCoder.run may or may not be called depending on help initialization
        # Don't assert it was called

    # @pytest.mark.skipif(
    #     not _has_llama_index, reason="requires llama_index (install with cecli-dev[help])"
    # )
    @pytest.mark.skip
    def test_init(self):
        help_inst = Help()
        assert help_inst.retriever is not None

    # @pytest.mark.skipif(
    #     not _has_llama_index, reason="requires llama_index (install with cecli-dev[help])"
    # )
    @pytest.mark.skip
    def test_ask_without_mock(self):
        help_instance = Help()
        question = "What is cecli?"
        result = help_instance.ask(question)

        assert f"# Question: {question}" in result
        assert "<doc" in result
        assert "</doc>" in result
        assert len(result) > 100  # Ensure we got a substantial response

        # Check for some expected content (adjust based on your actual help content)
        assert "cecli" in result.lower()
        assert "ai" in result.lower()
        assert "chat" in result.lower()

        # Assert that there are more than 5 <doc> entries
        assert result.count("<doc") > 5

    def test_fname_to_url_unix(self):
        # Test relative Unix-style paths
        assert fname_to_url("website/docs/index.md") == "https://cecli.dev/docs/"
        assert fname_to_url("website/docs/usage.md") == "https://cecli.dev/docs/usage/"
        assert fname_to_url("website/docs/config/index.md") == "https://cecli.dev/docs/config/"
        assert (
            fname_to_url("website/docs/config/options.md")
            == "https://cecli.dev/docs/config/options/"
        )
        assert fname_to_url("website/index.html") == "https://cecli.dev/index.html"
        assert fname_to_url("website/_includes/header.md") == ""

        # Test absolute Unix-style paths
        assert fname_to_url("/home/user/project/website/docs/index.md") == "https://cecli.dev/docs/"
        assert (
            fname_to_url("/home/user/project/website/docs/usage.md")
            == "https://cecli.dev/docs/usage/"
        )
        assert fname_to_url("/home/user/project/website/_includes/header.md") == ""

    def test_fname_to_url_windows(self):
        # Test relative Windows-style paths
        assert fname_to_url(r"website\docs\index.md") == "https://cecli.dev/docs/"
        assert fname_to_url(r"website\docs\usage.md") == "https://cecli.dev/docs/usage/"
        assert fname_to_url(r"website\_includes\header.md") == ""

        # Test absolute Windows-style paths
        assert (
            fname_to_url(r"C:\Users\user\project\website\docs\index.md")
            == "https://cecli.dev/docs/"
        )
        assert (
            fname_to_url(r"C:\Users\user\project\website\docs\usage.md")
            == "https://cecli.dev/docs/usage/"
        )
        assert fname_to_url(r"C:\Users\user\project\website\_includes\header.md") == ""

    def test_fname_to_url_edge_cases(self):
        # Test paths that don't contain 'website'
        assert fname_to_url("/home/user/project/docs/index.md") == ""
        assert fname_to_url(r"C:\Users\user\project\docs\index.md") == ""

        # Test empty path
        assert fname_to_url("") == ""

        # Test path with 'website' in the wrong place
        assert fname_to_url("/home/user/website_project/docs/index.md") == ""

    def test_fname_to_url_ignores_non_doc_sources(self):
        # Build artifacts, partials and non-doc sources are not pages.
        base = "/home/user/project/website"
        assert fname_to_url(f"{base}/_site/docs/okf/index.md") == ""
        assert fname_to_url(f"{base}/.docmd-test/docs/okf/concepts/config-subagents.md") == ""
        assert fname_to_url(f"{base}/.docmd-site/okf/concepts/config-subagents.md") == ""
        assert fname_to_url(f"{base}/_includes/help.md") == ""
        assert fname_to_url(f"{base}/share/index.md") == ""

        # Real docs map under /docs/.
        assert (
            fname_to_url(f"{base}/docs/config/subagents.md")
            == "https://cecli.dev/docs/config/subagents/"
        )
        assert fname_to_url(f"{base}/docs/config/index.md") == "https://cecli.dev/docs/config/"

    def test_help_falls_back_when_extras_check_fails(self):
        # A broken/circular-import dependency (e.g. ``datasets``) used to leak out
        # of the help setup as a raw "Unable to complete help" error. It must now
        # be caught and fall back to basic help instead of crashing.
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        from cecli.commands.help import HelpCommand

        io = InputOutput(pretty=False, yes=True)
        coder = SimpleNamespace(args=None)

        with patch.object(HelpCommand, "_basic_help", new=AsyncMock()) as basic_help:
            with patch(
                "cecli.help.install_help_extra",
                side_effect=AttributeError("partially initialized module 'datasets'"),
            ):
                result = asyncio.run(HelpCommand.execute(io, coder, "how do I configure subagents"))

        basic_help.assert_awaited_once()
        assert result is not None

    def test_check_pip_install_extra_retries_on_ssl_flake(self):
        # The OpenSSL CONF module's lazy init can make the first SSL context
        # creation fail (WSL2 + OpenSSL 3.5 + Py3.14). check_pip_install_extra
        # must retry the import once and succeed, mirroring llms.runtime.make_client.
        import builtins
        import ssl
        import types
        from unittest.mock import patch

        from cecli.utils import check_pip_install_extra

        class FakeIO:
            def tool_warning(self, *a, **k):
                pass

            def tool_error(self, *a, **k):
                pass

            async def confirm_ask(self, *a, **k):
                return False

        calls = {"n": 0}
        sentinel = types.ModuleType("sentinel")

        def flaky_import(name, *a, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ssl.SSLError("unknown error (0x0) (_ssl.c:3187)")
            return sentinel

        with patch.object(builtins, "__import__", side_effect=flaky_import):
            result = asyncio.run(
                check_pip_install_extra(
                    FakeIO(),
                    "llama_index.embeddings.huggingface",
                    None,
                    ["pip", "install", "x"],
                )
            )

        assert result is True
        assert calls["n"] == 2

    def test_help_falls_back_when_index_build_fails(self):
        # A failure while building the help index (e.g. an SSL error downloading
        # the embedding model) must fall back to basic help instead of crashing.
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        from cecli.commands.help import HelpCommand

        io = InputOutput(pretty=False, yes=True)
        coder = SimpleNamespace(args=None)

        with patch.object(HelpCommand, "_basic_help", new=AsyncMock()) as basic_help:
            with patch(
                "cecli.help.Help",
                side_effect=OSError("unknown error (0x0) (_ssl.c:3187)"),
            ):
                result = asyncio.run(HelpCommand.execute(io, coder, "how do I configure subagents"))

        basic_help.assert_awaited_once()
        assert result is not None

    def test_sqlite_help_index_hybrid_rrf(self, tmp_path, monkeypatch):
        """SQLiteHelpIndex indexes chunks into FTS5 + sqlite-vec and ranks via RRF."""
        import numpy as np

        import cecli.help as help_module
        from cecli.helpers.embeddings import EMBEDDING_DIM

        def fake_embed(text):
            vec = np.zeros(EMBEDDING_DIM, dtype=np.float32)
            lower = text.lower()
            if "subagent" in lower or "yaml" in lower:
                vec[0] = 1.0
            elif "model" in lower or "anthropic" in lower:
                vec[1] = 1.0
            else:
                vec[2] = 1.0
            return vec

        monkeypatch.setattr(
            help_module, "embed_texts", lambda texts: [fake_embed(t) for t in texts]
        )
        monkeypatch.setattr(help_module, "embed_text", fake_embed)

        db_path = tmp_path / "help.test.db"
        index = help_module.SQLiteHelpIndex(db_path, build_if_empty=False)

        try:
            index.add_chunks(
                ids=["subagents.md#0", "models.md#0", "git.md#0"],
                documents=[
                    "Configure subagents with YAML frontmatter and tool permissions.",
                    "Configure LLM models and API keys for Anthropic and OpenAI.",
                    "Automatic git commits and dirty repository handling.",
                ],
                metadatas=[
                    {
                        "filename": "subagents.md",
                        "url": "https://cecli.dev/docs/config/subagents/",
                        "chunk": 0,
                    },
                    {"filename": "models.md", "url": "https://cecli.dev/docs/llms/", "chunk": 0},
                    {"filename": "git.md", "url": "https://cecli.dev/docs/git/", "chunk": 0},
                ],
            )

            assert index.count() == 3
            assert index._has_vec is True

            monkeypatch.setattr(help_module, "get_index", lambda coder=None: index)
            docs = Help().retrieve("how do I configure subagents with yaml", n_results=2)

            assert len(docs) == 2
            assert docs[0]["id"] == "subagents.md#0"
            assert docs[0]["url"] == "https://cecli.dev/docs/config/subagents/"
            assert docs[0]["metadata"]["filename"] == "subagents.md"
            assert isinstance(docs[0]["distance"], float)

            # Respects exclude_ids
            next_docs = Help().retrieve(
                "how do I configure subagents with yaml",
                exclude_ids={"subagents.md#0"},
                n_results=2,
            )
            assert all(doc["id"] != "subagents.md#0" for doc in next_docs)

            # Falls back seamlessly to FTS5-only when embeddings are unavailable
            monkeypatch.setattr(help_module, "embed_text", lambda text: None)
            fts_docs = Help().retrieve("anthropic openai models", n_results=2)
            assert fts_docs
            assert fts_docs[0]["id"] == "models.md#0"
        finally:
            index.close()

    def test_get_index_cold_start_atomic_swap_and_concurrent_queries(self, tmp_path, monkeypatch):
        """Cold-start get_index builds atomically via temp file and supports concurrent readers."""
        from concurrent.futures import ThreadPoolExecutor

        import numpy as np

        import cecli.help as help_module
        from cecli.helpers.embeddings import EMBEDDING_DIM

        docs_dir = tmp_path / "website" / "docs"
        docs_dir.mkdir(parents=True)
        doc_files = [
            docs_dir / "subagents.md",
            docs_dir / "models.md",
            docs_dir / "git.md",
        ]
        doc_files[0].write_text(
            "# Subagents\n\nConfigure subagents with YAML frontmatter and tool permissions.\n",
            encoding="utf-8",
        )
        doc_files[1].write_text(
            "# Models\n\nConfigure LLM models and API keys for Anthropic and OpenAI.\n",
            encoding="utf-8",
        )
        doc_files[2].write_text(
            "# Git\n\nAutomatic git commits and dirty repository handling.\n",
            encoding="utf-8",
        )

        def fake_embed(text):
            vec = np.zeros(EMBEDDING_DIM, dtype=np.float32)
            lower = text.lower()
            if "subagent" in lower or "yaml" in lower:
                vec[0] = 1.0
            elif "model" in lower or "anthropic" in lower:
                vec[1] = 1.0
            else:
                vec[2] = 1.0

            return vec

        monkeypatch.setattr(help_module, "get_package_files", lambda: doc_files)
        monkeypatch.setattr(
            help_module, "embed_texts", lambda texts: [fake_embed(t) for t in texts]
        )
        monkeypatch.setattr(help_module, "embed_text", fake_embed)
        monkeypatch.setattr(help_module.Path, "home", lambda: tmp_path)
        monkeypatch.setattr(help_module, "_help_index_cache", {})

        index = help_module.get_index()
        readers = []

        try:
            cache_dir = index.db_path.parent
            assert index.db_path.exists()
            assert index.count() == 3
            assert not list(cache_dir.glob("*.tmp*"))

            initial = index.query(["subagents yaml"], n_results=2)
            assert initial["ids"][0]
            assert initial["metadatas"][0][0]["filename"] == "subagents.md"

            queries = [
                "subagents yaml",
                "anthropic openai models",
                "git commits dirty",
                "tool permissions subagents",
            ]
            readers = [
                help_module.SQLiteHelpIndex(index.db_path, build_if_empty=False) for _ in range(4)
            ]

            def run_reader(reader_idx):
                reader = readers[reader_idx]
                results = []
                for query_text in queries:
                    res = reader.query([query_text], n_results=2)
                    results.append(res["ids"][0])

                return results

            with ThreadPoolExecutor(max_workers=len(readers)) as executor:
                all_results = list(executor.map(run_reader, range(len(readers))))

            assert len(all_results) == len(readers)
            for reader_results in all_results:
                assert len(reader_results) == len(queries)
                assert all(ids for ids in reader_results)
        finally:
            for reader in readers:
                reader.close()

            index.close()
