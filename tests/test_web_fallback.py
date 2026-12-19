from __future__ import annotations

import base64

from app.crawler import extract_username, load_seeds
from app.web_fallback import canonical_tme, is_ddg_challenge, parse_bing_html, parse_ddg_html

DDG = """
<div class="results">
  <div class="result results_links results_links_deep web-result">
    <h2 class="result__title">
      <a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Ft.me%2Fsspai&amp;rut=abc">少数派 - Telegram</a>
    </h2>
    <a class="result__snippet">科技与生活</a>
  </div>
  <div class="result results_links result--ad">
    <a class="result__a" href="https://t.me/adchannel">Ad</a>
  </div>
  <div class="result web-result">
    <a class="result__a" href="https://t.me/s/solidot/123">Solidot post</a>
  </div>
  <div class="result web-result">
    <a class="result__a" href="https://example.com/not-telegram">Other</a>
  </div>
  <div class="result web-result">
    <a class="result__a" href="https://t.me/joinchat/AAAAAE">Invite</a>
  </div>
</div>
"""


def _bing_redirect(url: str) -> str:
    return "https://www.bing.com/ck/a?!&&u=a1" + base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")


def test_parse_ddg_html_unwraps_and_filters():
    res = parse_ddg_html(DDG)
    assert [r.url for r in res] == ["https://t.me/sspai", "https://t.me/solidot/123"]
    assert res[0].title == "少数派 - Telegram"
    assert res[0].snippet == "科技与生活"
    assert res[1].username == "solidot"


def test_parse_bing_html():
    html = f"""
    <ol id="b_results">
      <li class="b_algo"><h2><a href="{_bing_redirect('https://t.me/zaobaosg')}">联合早报</a></h2>
        <div class="b_caption"><p>新闻</p></div></li>
      <li class="b_algo"><h2><a href="https://example.org">Other</a></h2></li>
    </ol>
    """
    res = parse_bing_html(html)
    assert len(res) == 1
    assert res[0].url == "https://t.me/zaobaosg"
    assert res[0].snippet == "新闻"


def test_canonical_tme():
    assert canonical_tme("https://t.me/s/durov/5") == ("https://t.me/durov/5", "durov")
    assert canonical_tme("https://telegram.me/Durov") == ("https://t.me/Durov", "durov")
    assert canonical_tme("https://t.me/c/123/456") is None
    assert canonical_tme("https://t.me/+abcdef") is None
    assert canonical_tme("https://google.com") is None


def test_ddg_challenge_detection():
    assert is_ddg_challenge(202, "")
    assert is_ddg_challenge(200, "<script src=anomaly.js>")
    assert not is_ddg_challenge(200, DDG)


def test_extract_username_variants():
    assert extract_username("@Durov") == "durov"
    assert extract_username("https://t.me/s/durov") == "durov"
    assert extract_username("t.me/durov/123") == "durov"
    assert extract_username("https://t.me/+invite") is None
    assert extract_username("ab") is None


def test_load_seeds(tmp_path):
    p = tmp_path / "seeds.txt"
    p.write_text("# comment\n@durov 1.5\nhttps://t.me/sspai\n\nbad!\n", encoding="utf-8")
    assert load_seeds(p) == [("durov", 1.5), ("sspai", 1.0)]


def test_example_seeds_parse():
    from pathlib import Path

    seeds = load_seeds(Path(__file__).resolve().parent.parent / "config" / "seeds.example.txt")
    assert 20 <= len(seeds) <= 30
