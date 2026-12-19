"""Tests for the sync speedups: bundle file cache, parallel downloads, shared client."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from omnifocus import store as store_module
from omnifocus.store import _BUNDLE_FILES_DIRNAME, _DOWNLOAD_CONCURRENCY, OFocusStore
from omnifocus.sync import webdav as webdav_module
from omnifocus.sync.protocol import build_bundle_state
from omnifocus.sync.webdav import WebDAVClient, _ChallengeAuth, resolve_redirect_url
from tests.conftest import make_zip

_EMPTY_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<omnifocus xmlns="http://www.omnigroup.com/namespace/OmniFocus/v2"/>'
)
BASE = "00000000000000=base+tail0.zip"
TX = "20260322154011=tail0+tail1.zip"


def _store(tmp_path: Path, entries: list[str]) -> tuple[OFocusStore, AsyncMock]:
    client = AsyncMock(spec=WebDAVClient)
    client.list_entries = AsyncMock(return_value=entries)
    client.get_file = AsyncMock(return_value=make_zip(_EMPTY_XML))
    return OFocusStore(client=client, cache_dir=tmp_path), client


class TestBundleFileCache:
    @pytest.mark.asyncio
    async def test_rebuild_downloads_only_new_files(self, tmp_path: Path) -> None:
        store, client = _store(tmp_path, [BASE])
        await store.load()
        assert client.get_file.call_count == 1
        # A new transaction appears (another device, or this client's own write).
        client.list_entries.return_value = [BASE, TX]
        await store.load()
        assert [c.args[0] for c in client.get_file.call_args_list] == [BASE, TX]
        assert sorted(p.name for p in (tmp_path / _BUNDLE_FILES_DIRNAME).iterdir()) == [BASE, TX]

    @pytest.mark.asyncio
    async def test_compacted_files_are_pruned(self, tmp_path: Path) -> None:
        store, client = _store(tmp_path, [BASE, TX])
        await store.load()
        new_base = "00000000000000=base2+tail2.zip"
        client.list_entries.return_value = [new_base]
        await store.load()
        assert [p.name for p in (tmp_path / _BUNDLE_FILES_DIRNAME).iterdir()] == [new_base]

    @pytest.mark.asyncio
    async def test_order_and_duplicates_preserved(self, tmp_path: Path) -> None:
        store, client = _store(tmp_path, [])
        client.get_file = AsyncMock(side_effect=lambda name: name.encode())
        assert await store._fetch_bundle_files(["b.zip", "a.zip", "b.zip"]) == [
            b"b.zip",
            b"a.zip",
            b"b.zip",
        ]
        assert client.get_file.call_count == 2

    @pytest.mark.asyncio
    async def test_unsafe_or_non_zip_names_are_not_cached(self, tmp_path: Path) -> None:
        store, client = _store(tmp_path, [])
        client.get_file = AsyncMock(return_value=b"x")
        for name in ("encrypted", "../evil.zip", "a\\b.zip", ".hidden.zip"):
            assert await store._fetch_bundle_files([name]) == [b"x"]
        assert not (tmp_path / _BUNDLE_FILES_DIRNAME).exists()
        assert store._bundle_file_path("sub/x.zip") is None

    @pytest.mark.asyncio
    async def test_cache_write_failure_only_costs_a_download(self, tmp_path: Path) -> None:
        blocker = tmp_path / "file"
        blocker.write_text("not a directory")
        client = AsyncMock(spec=WebDAVClient)
        client.get_file = AsyncMock(return_value=b"zip")
        store = OFocusStore(client=client, cache_dir=blocker)
        assert await store._fetch_bundle_files(["a.zip"]) == [b"zip"]
        assert await store._fetch_bundle_files(["a.zip"]) == [b"zip"]
        assert client.get_file.call_count == 2
        store._prune_bundle_files(set())  # missing directory is ignored

    @pytest.mark.asyncio
    async def test_downloads_run_in_parallel_with_a_limit(self, tmp_path: Path) -> None:
        store, client = _store(tmp_path, [])
        running = 0
        peak = 0

        async def slow(name: str) -> bytes:
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.01)
            running -= 1
            return name.encode()

        client.get_file = AsyncMock(side_effect=slow)
        names = [f"{i:02d}.zip" for i in range(3 * _DOWNLOAD_CONCURRENCY)]
        assert await store._fetch_bundle_files(names) == [n.encode() for n in names]
        assert peak == _DOWNLOAD_CONCURRENCY

    @pytest.mark.asyncio
    async def test_client_documents_fetched_in_parallel(self, tmp_path: Path) -> None:
        names = [f"20260322154011={i}.client" for i in range(3)]
        store, client = _store(tmp_path, [])
        started = asyncio.Event()
        in_flight = 0

        async def get(name: str) -> bytes:
            nonlocal in_flight
            in_flight += 1
            if in_flight == len(names):
                started.set()
            await asyncio.wait_for(started.wait(), 1)
            raise RuntimeError("stop")

        client.get_file = AsyncMock(side_effect=get)
        state = build_bundle_state([BASE, *names])
        with pytest.raises(RuntimeError):
            await store._load_remote_client_documents(state)
        assert started.is_set()


class TestSharedClient:
    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OF_WEBDAV_URL", "https://dav.example.com/of/")
        monkeypatch.setenv("OF_WEBDAV_USER", "u")
        monkeypatch.setenv("OF_WEBDAV_PASS", "p")
        monkeypatch.setattr(store_module, "_shared_client", None)
        monkeypatch.setattr(store_module, "resolve_redirect_url", lambda url: url)

    @pytest.mark.asyncio
    async def test_shared_client_is_reused_and_left_open(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first = OFocusStore.from_env(shared_client=True)
        async with first:
            pass
        second = OFocusStore.from_env(shared_client=True)
        assert second._client is first._client
        assert not first._client._client.is_closed
        monkeypatch.setenv("OF_WEBDAV_USER", "someone-else")
        assert OFocusStore.from_env(shared_client=True)._client is not first._client
        await first._client.aclose()

    def test_new_event_loop_gets_a_new_client(self) -> None:
        async def make() -> WebDAVClient:
            return OFocusStore.from_env(shared_client=True)._client

        assert asyncio.run(make()) is not asyncio.run(make())


class TestRedirectMemo:
    def test_resolved_redirect_is_remembered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(webdav_module, "_RESOLVED_URLS", {})
        url = "https://sync.example.com/u/OmniFocus.ofocus/"
        backend = "https://sync2.example.com/u/OmniFocus.ofocus/"
        with patch.object(webdav_module, "_probe_redirect_url", return_value=backend) as probe:
            assert resolve_redirect_url(url) == backend
            assert resolve_redirect_url(url) == backend
        assert probe.call_count == 1

    def test_unchanged_url_is_probed_again(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(webdav_module, "_RESOLVED_URLS", {})
        url = "https://dav.example.com/of/"
        with patch.object(webdav_module, "_probe_redirect_url", return_value=url) as probe:
            resolve_redirect_url(url)
            resolve_redirect_url(url)
        assert probe.call_count == 2


class TestDigestReuse:
    def test_one_digest_auth_per_client(self) -> None:
        auth = _ChallengeAuth("u", "p")
        assert isinstance(auth._digest, httpx.DigestAuth)
        digest = auth._digest
        auth._mode = "digest"
        flow = auth.auth_flow(httpx.Request("GET", "https://dav.example.com/of/a.zip"))
        next(flow)
        assert auth._digest is digest
