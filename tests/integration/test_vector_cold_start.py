"""冷启动时的并发首次请求和初始化失败后的恢复。 / Concurrent first requests on a cold start, and recovery after a failed start."""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from chromadb.api.client import Client
from chromadb.api.rust import RustBindingsAPI
from fastapi.testclient import TestClient

from app import dependencies
from app.dependencies import get_vector_repository
from app.demo_data import DEMO_DOCUMENT_CHUNKS
from app.main import app

REQUESTS = 8


@pytest.fixture(autouse=True)
def cold_store(tmp_path, monkeypatch):
    """每个用例使用全新的目录和空缓存。 / Every test starts from an empty cache and a fresh directory."""
    path = tmp_path / "store"
    monkeypatch.setenv("RAG_VECTOR_PATH", str(path))
    monkeypatch.setenv("RAG_EMBEDDING_MODE", "hash")
    monkeypatch.setenv("RAG_RERANK_MODE", "off")
    get_vector_repository.cache_clear()
    yield path
    get_vector_repository.cache_clear()


def call_together(function, count=REQUESTS):
    """让所有线程同时开始。 / Releases all threads at the same moment."""
    gate = threading.Barrier(count)

    def run(_):
        gate.wait(timeout=30)
        return function()

    with ThreadPoolExecutor(count) as pool:
        return list(pool.map(run, range(count)))


def test_concurrent_first_calls_share_one_working_repository() -> None:
    repositories = call_together(get_vector_repository)

    assert len({id(repository) for repository in repositories}) == 1
    repositories[0].upsert_chunks(DEMO_DOCUMENT_CHUNKS)
    assert len(get_vector_repository().list_all_chunks()) == len(DEMO_DOCUMENT_CHUNKS)


def test_slow_start_is_not_visible_to_other_requests(monkeypatch) -> None:
    """放大启动窗口，使竞争必然出现。 / Widens the start window so that the race always happens."""
    started = []
    start = RustBindingsAPI.start

    def slow_start(self):
        started.append(1)
        threading.Event().wait(0.3)
        start(self)

    monkeypatch.setattr(RustBindingsAPI, "start", slow_start)
    repositories = call_together(get_vector_repository)
    assert len(started) == 1
    assert len({id(repository) for repository in repositories}) == 1


def test_concurrent_first_http_requests_all_succeed(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)  # business.db is relative to the working directory
    headers = {"X-User-Id": "U001", "X-Role-Ids": "EMPLOYEE"}
    with TestClient(app, raise_server_exceptions=False) as client:
        responses = call_together(
            lambda: client.post("/api/chat", headers=headers, json={"message": "出張の宿泊費の上限"}))
    assert [response.status_code for response in responses] == [200] * REQUESTS


def test_failed_start_is_reported_and_the_next_call_recovers(monkeypatch) -> None:
    start = RustBindingsAPI.start
    attempts = []

    def fail_once(self):
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("disk busy")
        start(self)

    monkeypatch.setattr(RustBindingsAPI, "start", fail_once)
    with pytest.raises(OSError, match="disk busy"):
        get_vector_repository()
    assert get_vector_repository().list_all_chunks() == []
    assert len(attempts) == 2


def test_unusable_path_recovers_once_it_is_repaired(cold_store) -> None:
    cold_store.write_text("not a directory")
    with pytest.raises(Exception) as error:
        get_vector_repository()
    assert "bindings" not in str(error.value), "the real cause must be reported"
    cold_store.unlink()
    assert get_vector_repository().list_all_chunks() == []


def test_failure_after_the_start_keeps_the_running_system(monkeypatch) -> None:
    """启动成功后的失败不得重复启动 Chroma，否则每次重试都会泄漏一个实例。
    A failure after a successful start must not start Chroma again; each retry would leak an instance."""
    started = []
    start = RustBindingsAPI.start
    create = Client.get_or_create_collection
    failures = [OSError("busy"), OSError("busy")]

    def fail_twice(self, *args, **kwargs):
        if failures:
            raise failures.pop()
        return create(self, *args, **kwargs)

    monkeypatch.setattr(RustBindingsAPI, "start", lambda self: (started.append(1), start(self)))
    monkeypatch.setattr(Client, "get_or_create_collection", fail_twice)
    for _ in range(2):
        with pytest.raises(OSError, match="busy"):
            get_vector_repository()
    assert get_vector_repository().list_all_chunks() == []
    assert len(started) == 1


def test_every_waiting_request_retries_after_a_failure(monkeypatch) -> None:
    """一个请求失败后，排队的请求自行重试，不沿用失败结果。 / Waiting requests retry instead of inheriting the failure."""
    build = dependencies.build_embedding_provider
    failures = [ValueError("temporary")]

    def fail_once():
        if failures:
            raise failures.pop()
        return build()

    monkeypatch.setattr(dependencies, "build_embedding_provider", fail_once)

    def attempt():
        try:
            return id(get_vector_repository())
        except ValueError as error:
            return str(error)

    results = call_together(attempt)
    assert results.count("temporary") == 1
    assert len(set(results)) == 2
