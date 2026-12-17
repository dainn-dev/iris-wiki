"""Upload work is owned by the app, not by either kind of HTTP waiter."""

from __future__ import annotations

import asyncio
import json
import threading

import httpx
import pytest

from openkb import add_service
from openkb.api import create_app
from openkb.api_models import AddFileItem
from openkb.cli import AddFileResult
from openkb.config import register_kb_alias

AUTH = {"Authorization": "Bearer secret"}
ADD = "/api/v1/add"
ACTIVE = f"{ADD}/active"


def _upload(name: str, content: bytes = b"test"):
    return ("files", (name, content, "text/markdown"))


@pytest.fixture
def upload_app(monkeypatch, kb_dir):
    monkeypatch.setenv("OPENKB_API_TOKEN", "secret")
    config_dir = kb_dir.parent / "isolated-config"
    monkeypatch.setattr("openkb.config.GLOBAL_CONFIG_DIR", config_dir)
    monkeypatch.setattr("openkb.config.GLOBAL_CONFIG_PATH", config_dir / "global.yaml")
    register_kb_alias("upload-kb", kb_dir)
    register_kb_alias("other-alias", kb_dir)
    return create_app()


@pytest.mark.asyncio
async def test_rate_limit_details_are_safe_in_stream_and_snapshot(monkeypatch, upload_app):
    class ProviderError(Exception):
        status_code = 429

    def fail_compile(*args, **kwargs):
        raise ProviderError("private-provider-payload")

    monkeypatch.setattr("openkb.cli._run_compile_with_retry", fail_compile)
    transport = httpx.ASGITransport(app=upload_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            ADD,
            data={"kb": "upload-kb", "stream": "true"},
            files=[_upload("limited.md", b"# Test document\n\nA test note.")],
            headers=AUTH,
        )
        snapshot = await client.get(ACTIVE, params={"kb": "upload-kb"}, headers=AUTH)
    assert response.status_code == snapshot.status_code == 200
    assert "event: file_done" in response.text
    assert "HTTP 429" in response.text
    assert snapshot.json()["files"][0]["status"] == "failed"
    assert "HTTP 429" in snapshot.json()["files"][0]["message"]
    assert "private-provider-payload" not in response.text + snapshot.text


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False], ids=["sse-disconnect", "json-waiter-cancel"])
async def test_accepted_upload_outlives_waiter(monkeypatch, kb_dir, upload_app, stream):
    processing = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def fake_add(target_kb, path, name, *, upload_path, **kwargs):
        assert target_kb == kb_dir
        assert path.is_relative_to(kb_dir / ".openkb" / "staging")
        calls.append((path.name, path.read_bytes()))
        if len(calls) == 1:
            processing.set()
            await release.wait()
            return AddFileItem(
                original_name=name, saved_path=str(upload_path), status="added", message="ok"
            )
        return AddFileItem(original_name=name, status="failed", message="compile failed")

    monkeypatch.setattr(add_service, "_add_saved_file", fake_add)
    transport = httpx.ASGITransport(app=upload_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as observer:
        assert (await observer.get(ACTIVE, params={"kb": "upload-kb"})).status_code == 401
        initial = await observer.get(ACTIVE, params={"kb": "upload-kb"}, headers=AUTH)
        assert initial.status_code == 200 and initial.json() is None

        request = observer.build_request(
            "POST",
            ADD,
            data={"kb": "upload-kb", "stream": str(stream).lower()},
            files=[_upload("same.md", b"one"), _upload("same.md", b"two")],
            headers=AUTH,
        )
        body = request.read()
        request_received = False
        disconnect = asyncio.Event()
        started = asyncio.Event()
        frames = []

        async def receive():
            nonlocal request_received
            if not request_received:
                request_received = True
                return {"type": "http.request", "body": body}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                frames.append(message["body"].decode())
                if frames[-1].startswith("event: start\n"):
                    started.set()

        # ASGITransport buffers response bodies, so send http.disconnect directly.
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": ADD,
            "query_string": b"",
            "headers": [(name.lower(), value) for name, value in request.headers.raw],
        }
        waiter = asyncio.create_task(upload_app(scope, receive, send))
        try:
            await asyncio.wait_for(processing.wait(), timeout=5)
            if stream:
                await asyncio.wait_for(started.wait(), timeout=5)
                disconnect.set()
                await asyncio.wait_for(waiter, timeout=5)
            else:
                waiter.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(waiter, timeout=5)

            running = await observer.get(ACTIVE, params={"kb": "other-alias"}, headers=AUTH)
            assert running.status_code == 200
            snapshot = running.json()
            assert snapshot == {
                "id": snapshot["id"],
                "phase": "running",
                "started_at": snapshot["started_at"],
                "finished_at": None,
                "result": None,
                "error": None,
                "files": [
                    {"index": 0, "name": "same.md", "status": "processing", "message": None},
                    {
                        "index": 1,
                        "name": "same.md",
                        "status": "failed",
                        "message": "compile failed",
                    },
                ],
            }
            assert isinstance(snapshot["id"], str) and snapshot["id"]
            if stream:
                assert json.loads(frames[0].splitlines()[1].removeprefix("data: ")) == {
                    "endpoint": "add",
                    "kb": "upload-kb",
                    "file_count": 2,
                    "job_id": snapshot["id"],
                }
            conflict = await observer.post(
                ADD, data={"kb": "other-alias"}, headers=AUTH, files=[_upload("reject.md")]
            )
            assert conflict.status_code == 409
            deletion = await observer.post(
                "/api/v1/kb/delete",
                json={"kb": "other-alias", "confirm_name": "other-alias"},
                headers=AUTH,
            )
            assert deletion.status_code == 409
            assert list((kb_dir / "raw").iterdir()) == []
            staging = next((kb_dir / ".openkb" / "staging").glob("upload-*"))
            assert (staging / "same.md").read_bytes() == b"one"

            # A second app must not see the running or retained job.
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app()), base_url="http://test"
            ) as separate:
                inactive = await separate.get(ACTIVE, params={"kb": "upload-kb"}, headers=AUTH)
                assert inactive.status_code == 200 and inactive.json() is None
        finally:
            release.set()
            if not waiter.done():
                waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
            await asyncio.wait_for(upload_app.state.upload_registry.wait_for_jobs(), timeout=5)

        final = (await observer.get(ACTIVE, params={"kb": "upload-kb"}, headers=AUTH)).json()
        assert final["id"] == snapshot["id"]
        assert final["phase"] == "done"
        assert final["started_at"] == snapshot["started_at"]
        assert final["finished_at"] >= final["started_at"]
        assert final["error"] is None
        assert final["result"] == {"added_count": 1, "skipped_count": 0, "failed_count": 1}
        assert final["files"] == [
            {"index": 0, "name": "same.md", "status": "added", "message": "ok"},
            {"index": 1, "name": "same.md", "status": "failed", "message": "compile failed"},
        ]
        assert calls == [("same.md", b"one"), ("same-1.md", b"two")]


@pytest.mark.asyncio
async def test_terminal_error_and_retention(monkeypatch, kb_dir, upload_app):
    second_kb = kb_dir / "second"
    (second_kb / ".openkb").mkdir(parents=True)
    (second_kb / "wiki").mkdir()
    register_kb_alias("second", second_kb)
    monkeypatch.setattr(add_service, "_MAX_TERMINAL_SNAPSHOTS", 1)

    def fake_add(path, kb, *, bundle, _batch_stop=None, **kwargs):
        if path.name == "broken.md":
            raise RuntimeError(f"read failed: {path}")
        return AddFileResult(path.name, None, "skipped", "duplicate")

    monkeypatch.setattr(add_service, "_add_for_api", fake_add)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=upload_app), base_url="http://test", headers=AUTH
    ) as client:
        broken = await client.post(
            ADD, data={"kb": "upload-kb"}, files=[_upload("broken.md"), _upload("unreached.md")]
        )
        assert broken.status_code == 200
        events = [chunk.splitlines()[0] for chunk in broken.text.strip().split("\n\n")]
        # An already-running sibling can finish even on a batch-level error.
        assert events[0] == "event: start"
        assert events.count("event: uploaded") == 2
        assert events.count("event: file_start") == 2
        assert "event: error" in events
        assert events[-1] == "event: done"
        error = (await client.get(ACTIVE, params={"kb": "upload-kb"})).json()
        assert error["phase"] == "error" and error["error"]
        assert str(kb_dir) not in json.dumps(error)
        assert error["finished_at"] >= error["started_at"]
        assert error["result"] == {"added_count": 0, "skipped_count": 1, "failed_count": 1}
        assert [item["status"] for item in error["files"]] == ["failed", "skipped"]
        assert [item["index"] for item in error["files"]] == [0, 1]

        replacement = await client.post(
            ADD, data={"kb": "upload-kb", "stream": "false"}, files=[_upload("replacement.md")]
        )
        assert replacement.status_code == 200 and replacement.json()["skipped_count"] == 1
        retained = (await client.get(ACTIVE, params={"kb": "other-alias"})).json()
        assert retained["id"] != error["id"]
        assert retained["phase"] == "done"
        assert retained["files"] == [
            {"index": 0, "name": "replacement.md", "status": "skipped", "message": "duplicate"}
        ]

        response = await client.post(ADD, data={"kb": "second"}, files=[_upload("second.md")])
        assert response.status_code == 200
        assert (await client.get(ACTIVE, params={"kb": "upload-kb"})).json() is None
        assert (await client.get(ACTIVE, params={"kb": "second"})).json()["phase"] == "done"
        monkeypatch.setattr(add_service, "_TERMINAL_TTL_SECONDS", 0)
        assert (await client.get(ACTIVE, params={"kb": "second"})).json() is None


@pytest.mark.asyncio
async def test_delete_blocks_upload_and_forgets_snapshot(monkeypatch, kb_dir, upload_app):
    from openkb import api_kbs_router

    def fake_add(path, kb, *, bundle, _batch_stop=None, **kwargs):
        return AddFileResult(path.name, None, "skipped", "duplicate")

    monkeypatch.setattr(add_service, "_add_for_api", fake_add)
    entered = asyncio.Event()
    release = asyncio.Event()
    real_run = api_kbs_router.run_in_threadpool

    async def gate_delete(fn, *args, **kwargs):
        if fn is api_kbs_router.delete_kb:
            entered.set()
            await release.wait()
        return await real_run(fn, *args, **kwargs)

    monkeypatch.setattr(api_kbs_router, "run_in_threadpool", gate_delete)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=upload_app), base_url="http://test", headers=AUTH
    ) as client:
        upload = {"kb": "upload-kb", "stream": "false"}
        first = await client.post(ADD, data=upload, files=[_upload("first.md")])
        assert first.status_code == 200
        assert (await client.get(ACTIVE, params=upload)).json()["phase"] == "done"

        deletion = asyncio.create_task(
            client.post("/api/v1/kb/delete", json={"kb": "upload-kb", "confirm_name": "upload-kb"})
        )
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            rejected = await client.post(ADD, data=upload, files=[_upload("blocked.md")])
            assert rejected.status_code == 409
            assert rejected.json()["detail"]["code"] == "kb_deleting"
        finally:
            release.set()
            deleted = await asyncio.wait_for(deletion, timeout=5)
        assert deleted.status_code == 200, deleted.text
        assert not kb_dir.exists()

        (kb_dir / ".openkb").mkdir(parents=True)
        (kb_dir / "wiki").mkdir()
        register_kb_alias("upload-kb", kb_dir)
        fresh = await client.get(ACTIVE, params=upload)
        assert fresh.status_code == 200 and fresh.json() is None
        assert (await client.post(ADD, data=upload, files=[_upload("new.md")])).status_code == 200


def _sse(response):
    return [
        (event.removeprefix("event: "), json.loads(data.removeprefix("data: ")))
        for event, data in (block.splitlines() for block in response.text.strip().split("\n\n"))
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_upload_compiles_at_most_five_and_preserves_order(
    monkeypatch, kb_dir, upload_app, stream
):
    from openkb.locks import atomic_write_text, kb_ingest_lock_held

    names = [f"doc-{i}.md" for i in range(7)]
    entered = asyncio.Queue()
    releases = [threading.Event() for _ in names]
    running = set()
    peak = 0
    guard = threading.Lock()
    loop = asyncio.get_running_loop()

    async def compile_doc(doc_name, source, kb, model, **kwargs):
        nonlocal peak
        index = int(doc_name.split("-")[-1])
        assert kb == kb_dir and kwargs["defer_writes"]
        assert not kb_ingest_lock_held(kb / ".openkb")
        assert source.read_text() == f"# Doc {index}"
        with guard:
            running.add(index)
            peak = max(peak, len(running))
        loop.call_soon_threadsafe(entered.put_nowait, index)
        try:
            assert releases[index].wait(10)
        finally:
            with guard:
                running.remove(index)

        def apply():
            assert kb_ingest_lock_held(kb / ".openkb")
            atomic_write_text(kb / "wiki" / "summaries" / names[index], f"# Summary {index}")

        return apply

    monkeypatch.setattr("openkb.agent.compiler.compile_short_doc", compile_doc)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=upload_app), base_url="http://test", headers=AUTH
    ) as client:
        params = {"kb": "upload-kb"}
        request = asyncio.create_task(
            client.post(
                ADD,
                data={**params, "stream": str(stream).lower()},
                files=[_upload(name, f"# Doc {i}".encode()) for i, name in enumerate(names)],
            )
        )
        try:
            assert {await asyncio.wait_for(entered.get(), 5) for _ in range(5)} == set(range(5))
            snapshot = (await client.get(ACTIVE, params=params)).json()
            assert [f["status"] for f in snapshot["files"]] == ["processing"] * 5 + ["pending"] * 2
            assert not list((kb_dir / "wiki" / "summaries").glob("*.md"))
            # Finish index 4 first; it must commit without waiting for index 0.
            releases[4].set()
            assert await asyncio.wait_for(entered.get(), 5) == 5
            snapshot = (await client.get(ACTIVE, params=params)).json()
            assert [(f["index"], f["name"]) for f in snapshot["files"]] == list(enumerate(names))
            assert [f["status"] for f in snapshot["files"]] == [
                "processing",
                "processing",
                "processing",
                "processing",
                "added",
                "processing",
                "pending",
            ]
        finally:
            for release in releases:
                release.set()
            response = await asyncio.wait_for(request, 10)
        assert response.status_code == 200
        assert peak == add_service.MAX_CONCURRENT_COMPILES == 5
        if stream:
            events = _sse(response)
            starts = [data for event, data in events if event == "file_start"]
            assert sorted((d["index"], d["original_name"]) for d in starts) == list(
                enumerate(names)
            )
            dones = [data for event, data in events if event == "file_done"]
            assert dones[0]["index"] == 4
            assert sorted((d["index"], d["original_name"], d["status"]) for d in dones) == [
                (i, name, "added") for i, name in enumerate(names)
            ]
            result = next(data for event, data in events if event == "final")
        else:
            result = response.json()
        assert [f["original_name"] for f in result["files"]] == names
        assert all("index" not in f for f in result["files"])
        final = (await client.get(ACTIVE, params=params)).json()
        assert final["phase"] == "done" and result["added_count"] == 7
        assert [(f["index"], f["name"], f["status"]) for f in final["files"]] == [
            (i, name, "added") for i, name in enumerate(names)
        ]


@pytest.mark.asyncio
async def test_overlapping_duplicate_upload_commits_only_once(monkeypatch, kb_dir, upload_app):
    barrier = threading.Barrier(2, timeout=5)

    async def compile_doc(*args, **kwargs):
        # Both workers passed the converter's hash check before either commits.
        barrier.wait()

    monkeypatch.setattr("openkb.agent.compiler.compile_short_doc", compile_doc)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=upload_app), base_url="http://test", headers=AUTH
    ) as client:
        response = await client.post(
            ADD,
            data={"kb": "upload-kb"},
            files=[_upload("a.md"), _upload("b.md")],
        )
        snapshot = (await client.get(ACTIVE, params={"kb": "upload-kb"})).json()
    assert response.status_code == 200
    done = sorted((d for e, d in _sse(response) if e == "file_done"), key=lambda d: d["index"])
    assert [(d["index"], d["original_name"]) for d in done] == [(0, "a.md"), (1, "b.md")]
    assert sorted(d["status"] for d in done) == ["added", "skipped"]
    assert [f["status"] for f in snapshot["files"]] == [d["status"] for d in done]
    winner = next(d for d in done if d["status"] == "added")
    assert sorted(p.name for p in (kb_dir / "raw").iterdir()) == [winner["original_name"]]
    hashes = json.loads((kb_dir / ".openkb" / "hashes.json").read_text())
    assert [meta["name"] for meta in hashes.values()] == [winner["original_name"]]
    assert not list((kb_dir / ".openkb" / "staging").iterdir())
