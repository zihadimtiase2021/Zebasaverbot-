import asyncio

import pytest

from unified_core.utils import extract_urls, normalize_url, split_url_and_caption
from unified_services import generic
from unified_services.models import DownloadError


def test_any_site_only_when_asked():
    url = "https://example.org/watch?t=5"
    assert extract_urls(url) == []
    assert split_url_and_caption(url + " my text", any_site=True) == ([url], "my text")
    assert normalize_url(url) != normalize_url("https://example.org/watch?t=6")


def test_find_streams_in_scripts():
    page = r'<video src="/v/a.mp4"></video><script>x={"hls":"https:\/\/cdn.example.org\/m.m3u8?a=1\u0026b=2"}</script>'
    assert generic.find_streams(page, "https://example.org/p") == [
        "https://cdn.example.org/m.m3u8?a=1&b=2", "https://example.org/v/a.mp4"]


@pytest.mark.parametrize("url", ["http://127.0.0.1/a", "http://169.254.169.254/x", "http://10.0.0.1/", "file:///etc/passwd"])
def test_private_addresses_are_refused(url):
    with pytest.raises(DownloadError):
        asyncio.run(generic.check_public(url))
