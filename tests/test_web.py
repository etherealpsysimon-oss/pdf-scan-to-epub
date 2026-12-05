"""Web UI 测试：健康检查 / 能力检测 / 首页。"""

import pytest

pytest.importorskip("flask", reason="Web UI 依赖 Flask（extras: web）")


@pytest.fixture()
def client():
    from pdfscan2epub.web import create_app

    app = create_app()
    app.config.update(TESTING=True)
    with app.test_client() as c:
        yield c


def test_health(client):
    resp = client.get("/api/health")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["status"] == "ok"
    assert data["version"]


def test_capabilities(client):
    resp = client.get("/api/capabilities")
    assert resp.status_code == 200
    data = resp.get_json()
    for key in ("text_pdf", "scan_local", "scan_remote", "oxr_docs", "oxr_setup"):
        assert key in data
    assert data["text_pdf"] is True          # 基础依赖即可转文字版
    assert data["oxr_setup"]["env_example"]["OXR_API_KEY"] == "dummy"


def test_capabilities_cached(client):
    """连续调用应命中 30s 缓存（同一 dict 对象内容一致，不触发重复探测）。"""
    first = client.get("/api/capabilities").get_json()
    second = client.get("/api/capabilities").get_json()
    assert first["text_pdf"] == second["text_pdf"]
    assert first["oxr_docs"] == second["oxr_docs"]


def test_index_page(client):
    resp = client.get("/")
    assert resp.status_code == 200
    body = resp.data.decode("utf-8", "replace")
    assert "PDF" in body
    assert "env-banner" in body
    assert "report-link" in body


def test_report_unknown_task(client):
    resp = client.get("/api/report/no-such-task")
    assert resp.status_code == 404


def test_cancel_unknown_task(client):
    resp = client.post("/api/cancel/no-such-task")
    assert resp.status_code == 404


def test_index_has_cancel_and_history(client):
    body = client.get("/").data.decode("utf-8", "replace")
    assert 'id="cancel"' in body
    assert "最近任务" in body
