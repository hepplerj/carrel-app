"""The Claude pipeline: same page-by-page shape as Gemini's, refusals kept as declined pages."""

import io
from types import SimpleNamespace

import pytest
from PIL import Image

from carrel import claude, gemini, pages
from test_gemini import LETTER

SONNET = "claude-sonnet-5-5"


def reply(text="", stop="end_turn"):
    return SimpleNamespace(stop_reason=stop, content=[SimpleNamespace(type="text", text=text)],
                           usage=SimpleNamespace(input_tokens=1000, output_tokens=200))


def processor(replies, parsed=None):
    """A processor whose API returns `replies` in order; p.requests records each request."""
    p = claude.ClaudeDocumentProcessor(SONNET, api_key="not-a-real-key")
    it = iter(replies)
    p.requests = []

    def create(**kw):
        p.requests.append(kw)
        return next(it)

    def parse(**kw):
        p.requests.append(kw)
        return SimpleNamespace(parsed_output=gemini.DocMetadata(**parsed),
                               usage=SimpleNamespace(input_tokens=500, output_tokens=100))

    p.client = SimpleNamespace(messages=SimpleNamespace(create=create, parse=parse))
    return p


PDF = pages.PagePart(b"%PDF-1.7 fake", "application/pdf")


def test_page_by_page_with_the_shared_prompt_and_low_effort():
    p = processor([reply("```markdown\nPage one\n```"), reply("Page two")], parsed=LETTER)
    text = p.transcribe([PDF, PDF])
    assert text == "<!-- page 1 -->\n\nPage one\n\n<!-- page 2 -->\n\nPage two\n"
    assert p.last_page_models == [SONNET, SONNET]
    first = p.requests[0]
    assert first["system"] == gemini.TRANSCRIBE_PROMPT and first["output_config"] == {"effort": "low"}
    assert first["messages"][0]["content"][0]["type"] == "document"
    assert p.extract_metadata(text)["title"] == LETTER["title"]
    assert (p.input_tokens, p.output_tokens) == (2500, 500)
    assert p.estimated_cost() == pytest.approx((2500 * 2 + 500 * 10) / 1_000_000)


def test_a_refused_page_is_declined_and_the_others_kept():
    p = processor([reply("Page one"), reply("", stop="refusal")])
    assert p.transcribe([PDF, PDF]).endswith(f"<!-- page 2 -->\n\n{gemini.DECLINED_PAGE}\n")
    assert p.last_page_models == [SONNET, gemini.DECLINED]
    with pytest.raises(gemini.RecitationError, match="every page"):
        processor([reply("", stop="refusal")]).transcribe([PDF])
    with pytest.raises(RuntimeError, match="page 1: incomplete response \\(max_tokens\\)"):
        processor([reply("Pa", stop="max_tokens")]).transcribe([PDF])


def test_big_photos_are_scaled_down_for_claude():
    buf = io.BytesIO()
    Image.new("RGB", (4000, 3000), "white").save(buf, "JPEG")
    block = claude.ClaudeDocumentProcessor._block(pages.PagePart(buf.getvalue(), "image/jpeg"))
    import base64
    assert block["type"] == "image"
    assert Image.open(io.BytesIO(base64.b64decode(block["source"]["data"]))).size == (2000, 1500)
