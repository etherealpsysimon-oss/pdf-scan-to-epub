"""参考文献解析测试（纯标准库实现）。"""

from pdfscan2epub import reference_parser as rp


SAMPLE = (
    "1. Smith, J. (2019). A book title. New York: Publisher.\n"
    "2. Doe, A. B., & Roe, C. (2020). Another article. Journal of Tests, 12(3), 45-67.\n"
    "3. Brown, K. (2021). Third entry here."
)


def test_parse_reference_entries():
    refs = rp._parse_reference_entries(SAMPLE)
    assert len(refs) == 3
    assert refs["1"].startswith("Smith")
    assert "Journal of Tests" in refs["2"]


def test_parse_numbered_references():
    refs = rp._parse_numbered_references(SAMPLE)
    assert set(refs) == {"1", "2", "3"}


def test_analyze_ref_alphabet():
    result = rp.analyze_ref_alphabet(rp._parse_reference_entries(SAMPLE))
    assert result["total"] == 3
    assert result["latin_count"] == 3
    assert set(result["covered_letters"]) == {"S", "D", "B"}


def test_extract_refs_structural():
    text = (
        "参考文献\n\n"
        "Smith, J. (2019). A book title about the history of psychology in the modern era. "
        "New York: Example Publisher, pp. 12-34.\n"
        "Doe, A. B. (2020). Another article about cognitive development in children. "
        "Journal of Tests, 12(3), 45-67.\n"
        "Brown, K. (2021). Third entry discussing methods and results in detail. "
        "London: Academic Press.\n"
        "Green, L. (2018). Fourth entry with some length to pass the minimum size check. "
        "Cambridge: University Press.\n"
        "White, R. (2017). Fifth entry also long enough for structural detection to run. "
        "Oxford: Oxford Press.\n"
    )
    entries = rp.extract_refs_structural(text)
    assert len(entries) >= 2
