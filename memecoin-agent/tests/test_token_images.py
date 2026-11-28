from __future__ import annotations

import httpx

from memecoin_agent.data.dexscreener import parse_pair
from memecoin_agent.ui.images import MAX_BYTES, TokenImages, allowed_image_url, sniff_image

from .test_ui import _wait, dashboard  # noqa: F401  (fixture)

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64
LOGO = "https://dd.dexscreener.com/ds-data/tokens/solana/GOOD.png?size=lg"


def _images(handler):
    calls = []

    def wrapped(request):
        calls.append(str(request.url))
        return handler(request)

    return TokenImages(client=httpx.Client(transport=httpx.MockTransport(wrapped))), calls


def test_allowed_image_urls():
    assert allowed_image_url(LOGO) == LOGO
    assert allowed_image_url("https://cdn.dexscreener.com/x.webp")
    for bad in ("http://dd.dexscreener.com/x.png", "https://evil.example/x.png", "https://dexscreener.com.evil.example/x.png",
                "https://user:pw@dd.dexscreener.com/x.png", "https://dd.dexscreener.com:8443/x.png",
                "file:///etc/passwd", "", None, 42):
        assert allowed_image_url(bad) == "", bad


def test_sniff_only_raster_images():
    assert sniff_image(PNG) == "image/png"
    assert sniff_image(b"\xff\xd8\xff\xe0rest") == "image/jpeg"
    assert sniff_image(b"GIF89a....") == "image/gif"
    assert sniff_image(b"RIFF\0\0\0\0WEBPVP8 ") == "image/webp"
    assert sniff_image(b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>") is None
    assert sniff_image(b"<html>") is None


def test_parse_pair_keeps_the_logo_url():
    pair = {"baseToken": {"address": "GOOD", "symbol": "GOOD"}, "priceUsd": "0.01", "chainId": "solana",
            "info": {"imageUrl": LOGO}}
    assert parse_pair(pair).image_url == LOGO
    assert parse_pair({**pair, "info": {}}).image_url == ""


def test_token_images_cache_and_refusals():
    images, calls = _images(lambda r: httpx.Response(200, content=PNG, headers={"Content-Type": "image/png"}))
    assert images.get(LOGO) == (PNG, "image/png")
    assert images.get(LOGO) == (PNG, "image/png")
    assert len(calls) == 1  # cached
    assert images.get("https://evil.example/x.png") is None and len(calls) == 1  # never fetched

    svg, svg_calls = _images(lambda r: httpx.Response(200, content=b"<svg/>", headers={"Content-Type": "image/png"}))
    assert svg.get(LOGO) is None
    assert svg.get(LOGO) is None and len(svg_calls) == 1  # a failure isn't retried on every refresh

    big, _ = _images(lambda r: httpx.Response(200, content=PNG + b"\0" * MAX_BYTES))
    assert big.get(LOGO) is None
    moved, _ = _images(lambda r: httpx.Response(302, headers={"Location": "http://169.254.169.254/"}))
    assert moved.get(LOGO) is None


def test_token_image_endpoint(dashboard):  # noqa: F811
    server, runner, client, _ = dashboard
    server.token_images, calls = _images(lambda r: httpx.Response(200, content=PNG))
    runner.agent.images["GOOD"] = LOGO
    runner.agent.images["BAD"] = "https://evil.example/x.png"

    r = client.get("/api/token-image", params={"mint": "GOOD"})
    assert r.status_code == 200 and r.content == PNG
    assert r.headers["content-type"] == "image/png" and r.headers["x-content-type-options"] == "nosniff"
    assert "max-age" in r.headers["cache-control"]
    # <img> can't send headers: the token in the query string works, and no token is refused.
    assert client.get("/api/token-image", params={"mint": "GOOD", "token": server.token},
                      headers={"X-UI-Token": ""}).status_code == 200
    assert httpx.get(f"http://127.0.0.1:{server.port}/api/token-image?mint=GOOD").status_code == 403

    assert client.get("/api/token-image", params={"mint": "BAD"}).status_code == 404
    assert client.get("/api/token-image", params={"mint": "NOPE"}).status_code == 404
    assert calls == [LOGO]

    # The view is republished on the next tick.
    _wait(lambda: [p["has_image"] for p in client.get("/api/view").json()["positions"]] == [True])
