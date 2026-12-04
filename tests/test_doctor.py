"""环境自检（doctor）测试：纯标准库、失败安全、可 JSON 序列化。"""

import json


def test_collect_report_structure():
    from pdfscan2epub.doctor import collect_report

    report = collect_report()
    for key in ("app", "hardware", "dependencies", "engines",
                "capabilities", "warnings", "recommendations"):
        assert key in report
    assert report["app"]["version"]
    assert report["app"]["python"]
    assert report["dependencies"]["ebooklib"]["installed"] is True
    assert isinstance(report["capabilities"]["text_pdf"], bool)


def test_report_json_serializable():
    from pdfscan2epub.doctor import collect_report

    data = collect_report()
    text = json.dumps(data, ensure_ascii=False)
    assert json.loads(text)["capabilities"] == data["capabilities"]


def test_format_report_mentions_key_modes():
    from pdfscan2epub.doctor import collect_report, format_report

    text = format_report(collect_report())
    assert "环境自检" in text
    assert "文字版" in text
    assert "MinerU" in text
    assert "DeepSeek" in text
    assert "无需" in text or "不需要" in text or "可选" in text


def test_main_json(capsys):
    from pdfscan2epub import doctor

    code = doctor.main(["--json"])
    out = capsys.readouterr().out
    data = json.loads(out)
    assert "capabilities" in data
    assert code in (0, 1)


def test_mineru_available_helper():
    from pdfscan2epub.mineru_engine import mineru_available

    assert isinstance(mineru_available(), bool)


def test_oxr_configured_status(monkeypatch):
    from pdfscan2epub import doctor

    monkeypatch.setenv("OXR_API_BASE", "http://127.0.0.1:8000/api/v1")
    report = doctor.collect_report()
    assert report["engines"]["oxr"]["configured"] is True
    assert report["capabilities"]["scan_pdf_remote_oxr"] is True
    assert report["engines"]["oxr"]["docs_url"].startswith("https://")


def test_recommend_oxr_when_no_scan_engine(monkeypatch):
    """本地 MinerU 不可用且 OXR 未配置时，建议里应优先出现 OXR。"""
    from pdfscan2epub import doctor

    monkeypatch.delenv("OXR_API_BASE", raising=False)
    report = doctor.collect_report()
    if not report["capabilities"]["scan_pdf_local_mineru"]:
        advice = " ".join(report["recommendations"])
        assert "OXR" in advice
        assert "文本层" in advice


def test_oxr_setup_guidance(monkeypatch):
    """OXR 未配置时应给出复制即用的配置模板与文档链接。"""
    from pdfscan2epub import doctor

    monkeypatch.delenv("OXR_API_BASE", raising=False)
    report = doctor.collect_report()
    setup = report["engines"]["oxr"]["setup"]
    assert setup["env_example"]["OXR_API_KEY"] == "dummy"
    assert setup["docs_url"].startswith("https://")
    assert "OXR_API_BASE" in setup["powershell"]
    assert "OXR_API_BASE" in setup["bash"]

    text = doctor.format_report(report)
    assert "OXR 快速配置" in text
    assert "OXR_API_BASE" in text
    assert "pdf2epub scan.pdf" in text
