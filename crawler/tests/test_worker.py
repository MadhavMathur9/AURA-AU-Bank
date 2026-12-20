import asyncio
import json
import sys
import types

from crawler.worker import run_full_crawl, sqs_loop


class _FakeConn:
    def __init__(self, prev_docs, new_count, calls):
        self.prev_docs = prev_docs
        self.new_count = new_count
        self.calls = calls

    async def fetchval(self, sql, *args):
        if "FROM index_versions WHERE status = 'active'" in sql:
            return 1
        if "INSERT INTO index_versions" in sql:
            return 2
        if "SELECT count(*) FROM documents" in sql:
            return self.new_count
        return None

    async def fetch(self, sql, *args):
        if "FROM documents WHERE index_version" in sql:
            return self.prev_docs
        return []

    async def execute(self, sql, *args):
        self.calls.append((sql, args))

    def transaction(self):
        return _Acquire(self)


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class _FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _Acquire(self.conn)


async def test_run_full_crawl_discards_when_below_min_activate_ratio(monkeypatch):
    monkeypatch.setenv("CRAWL_MIN_ACTIVATE_RATIO", "0.5")
    monkeypatch.setenv("CRAWL_ALLOWED_HOSTS", "www.au.bank.in")
    monkeypatch.setenv("CANONICAL_HOST", "www.au.bank.in")
    monkeypatch.setenv("CRAWL_RATE_PER_SEC", "0")

    prev_docs = [
        {
            "doc_id": f"00000000-0000-0000-0000-00000000000{i}",
            "canonical_url": f"https://www.au.bank.in/p{i}/",
            "source_url": f"https://www.au.bank.in/p{i}/",
            "doc_type": "html",
            "content_hash": "a" * 64,
            "etag": None,
            "last_modified": None,
            "product_line": "Savings Account",
        }
        for i in range(6)
    ]
    calls = []
    pool = _FakePool(_FakeConn(prev_docs=prev_docs, new_count=2, calls=calls))
    discarded = []
    activated = []
    updates = []

    class FakeRobots:
        def crawl_delay(self):
            return None

        def allowed(self, url):
            return True

    class FakeDisc:
        urls = [d["canonical_url"] for d in prev_docs]
        robots = FakeRobots()

    async def fake_start_run(p, trigger_type):
        return "run-123"

    async def fake_discover(client, cfg):
        return FakeDisc()

    async def fake_fetch(self, url, etag=None, last_modified=None):
        from crawler.fetcher import FetchResult

        return FetchResult(url, url, url, 503, error="HTTP 503")

    async def fake_discard(conn, version, reason):
        discarded.append((version, reason))

    async def fake_activate(conn, version):
        activated.append(version)
        return 1

    async def fake_update_run(p, run_id, **kwargs):
        updates.append((run_id, kwargs))

    monkeypatch.setattr("crawler.worker.start_run", fake_start_run)
    monkeypatch.setattr("crawler.worker.discover_urls", fake_discover)
    monkeypatch.setattr("crawler.fetcher.Fetcher.fetch", fake_fetch)
    monkeypatch.setattr("crawler.worker.discard_version", fake_discard)
    monkeypatch.setattr("crawler.worker.activate_version", fake_activate)
    monkeypatch.setattr("crawler.worker.update_run", fake_update_run)

    run_id = await run_full_crawl(pool, trigger_type="manual_full", embedder=object())
    assert run_id == "run-123"
    assert len(discarded) == 1
    assert discarded[0][0] == 2 and "2 docs vs 6" in discarded[0][1]
    assert activated == []
    assert updates[-1][1]["status"] == "failed"
    assert updates[-1][1]["completed"] is True


async def test_sqs_loop_handles_url_full_and_error_retry(monkeypatch):
    messages = [
        {"Body": json.dumps({"type": "url", "url": "https://www.au.bank.in/fd/"}), "ReceiptHandle": "rh-1"},
        {"Body": json.dumps({"type": "full", "trigger_type": "scheduled_24h", "max_pages": 5}), "ReceiptHandle": "rh-2"},
        {"Body": json.dumps({"type": "url", "url": "https://www.au.bank.in/fail/"}), "ReceiptHandle": "rh-3"},
    ]
    deleted = []
    reindexed = []
    full_calls = []
    stop_event = asyncio.Event()

    class FakeSQS:
        def receive_message(self, **kwargs):
            if messages:
                return {"Messages": [messages.pop(0)]}
            stop_event.set()
            return {"Messages": []}

        def delete_message(self, QueueUrl, ReceiptHandle):
            deleted.append((QueueUrl, ReceiptHandle))

    fake_boto3 = types.ModuleType("boto3")
    fake_boto3.client = lambda svc, region_name=None: FakeSQS()
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)
    monkeypatch.setattr("crawler.worker.get_embedder", lambda: object())

    async def fake_reindex(pool, url, embedder):
        if "fail" in url:
            raise RuntimeError("transient db error")
        reindexed.append(url)
        return {"status": "updated", "url": url}

    async def fake_full(pool, trigger_type, max_pages):
        full_calls.append((trigger_type, max_pages))
        return "run-999"

    monkeypatch.setattr("crawler.indexer.reindex_single_url", fake_reindex)
    monkeypatch.setattr("crawler.worker.run_full_crawl", fake_full)

    task = asyncio.create_task(sqs_loop(object(), "https://sqs.ap-south-1.amazonaws.com/123/crawl"))
    await asyncio.wait_for(stop_event.wait(), timeout=3.0)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert reindexed == ["https://www.au.bank.in/fd/"]
    assert full_calls == [("scheduled_24h", 5)]
    # rh-3 raised inside the handler so it must NOT be deleted (remains for SQS retry / DLQ)
    assert deleted == [
        ("https://sqs.ap-south-1.amazonaws.com/123/crawl", "rh-1"),
        ("https://sqs.ap-south-1.amazonaws.com/123/crawl", "rh-2"),
    ]
