"""The Gemini pipeline: page-by-page transcription, recitation fallback, text clean-up."""

from types import SimpleNamespace

import pymupdf
import pytest
from google.genai import types

from carrel import gemini as g

LETTER = {
    "title": "Letter from Brandborg to Preston", "doc_type": "letter", "date": "1972-06-08",
    "author": "Stewart M. Brandborg", "recipient": "Cornelia Preston", "publication": "",
    "people": ["Stewart M. Brandborg"], "organization": [], "locations": [], "overview": "",
}
FLASH, PRO = "gemini-3.8-flash", "gemini-3.1-pro-preview"
PAGES = [types.Part.from_text(text="page one image"), types.Part.from_text(text="page two image")]


def reply(text="", reason=types.FinishReason.STOP, parsed=None):
    return SimpleNamespace(
        text=text, parsed=parsed,
        candidates=[SimpleNamespace(finish_reason=reason)],
        usage_metadata=SimpleNamespace(prompt_token_count=10, candidates_token_count=5, thoughts_token_count=1),
    )


def processor(replies, model=FLASH, fallback=None):
    """A processor whose API returns `replies` in order; p.calls records each model used."""
    p = g.GeminiDocumentProcessor.__new__(g.GeminiDocumentProcessor)
    it = iter(replies)
    p.calls = []

    def generate_content(**kw):
        p.calls.append(kw["model"])
        return next(it)

    p.client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    p.model_name, p.fallback_model = model, fallback
    p.usage = {}
    return p


def test_transcribes_page_by_page_then_extracts_metadata():
    p = processor([reply("```markdown\nPage one\n```"), reply("Page two"), reply(parsed=g.DocMetadata(**LETTER))])
    text = p.transcribe(PAGES)
    assert text == "<!-- page 1 -->\n\nPage one\n\n<!-- page 2 -->\n\nPage two\n"
    assert p.extract_metadata(text)["title"] == LETTER["title"]
    assert (p.input_tokens, p.output_tokens) == (30, 18)


def test_cut_off_page_fails_the_item():
    p = processor([reply("Page one"), reply("Page t", types.FinishReason.MAX_TOKENS)])
    with pytest.raises(RuntimeError, match="page 2: incomplete response"):
        p.transcribe(PAGES)


def test_recitation_retries_only_that_page_with_the_fallback_model():
    p = processor([reply("Page one"), reply("Page t", types.FinishReason.RECITATION), reply("Page two")],
                  fallback=PRO)
    assert "Page two" in p.transcribe(PAGES)
    assert p.calls == [FLASH, FLASH, PRO] and p.last_page_models == [FLASH, PRO]
    assert p.estimated_cost() == pytest.approx((20 * 0.75 + 12 * 3.75 + 10 * 2.00 + 6 * 12.00) / 1_000_000)

    p = processor([reply("x", types.FinishReason.RECITATION)] * 4, fallback=PRO)
    with pytest.raises(g.RecitationError, match="every page: .*RECITATION.* from gemini-3.1-pro-preview"):
        p.transcribe(PAGES)  # nothing to keep: the item fails
    p = processor([reply("x", types.FinishReason.MAX_TOKENS)], fallback=PRO)
    with pytest.raises(RuntimeError, match="MAX_TOKENS"):
        p.transcribe(PAGES)
    assert p.calls == [FLASH]  # other failures are never retried


def test_a_declined_page_keeps_the_others():
    p = processor([reply("Page one"), reply("x", types.FinishReason.RECITATION), reply("x", types.FinishReason.RECITATION)],
                  fallback=PRO)
    text = p.transcribe(PAGES)
    assert text == f"<!-- page 1 -->\n\nPage one\n\n<!-- page 2 -->\n\n{g.DECLINED_PAGE}\n"
    assert p.last_page_models == [FLASH, g.DECLINED]
    assert p.usage[PRO] == [10, 6]  # the refused attempts are still paid for


def test_tuning_per_generation():
    assert g.generation_tuning("gemini-2.5-flash")["thinking_config"].thinking_budget == 0
    assert g.generation_tuning("gemini-2.5-pro")["thinking_config"].thinking_budget == 128
    new = g.generation_tuning(PRO)
    assert "temperature" not in new and new["thinking_config"].thinking_level == types.ThinkingLevel.LOW


def test_client_retries_rate_limits():
    p = g.GeminiDocumentProcessor("not-a-real-key")
    assert p.client._api_client._http_options.retry_options.attempts == 5
    assert p.client._api_client._http_options.timeout == 180_000  # a stalled request can't hang the queue


def test_pdf_page_gives_that_page_as_a_single_page_pdf(tmp_path):
    path = tmp_path / "two.pdf"
    with pymupdf.open() as doc:
        doc.new_page(width=100, height=100)
        doc.new_page(width=200, height=300)
        doc.save(path)
    sizes = []
    for data in (g.pdf_page(path, 0), g.pdf_page(path, 1)):
        with pymupdf.open(stream=data, filetype="pdf") as one:
            assert one.page_count == 1
            sizes.append(tuple(one[0].rect)[2:])
    assert sizes == [(100, 100), (200, 300)]
    with pytest.raises(IndexError):
        g.pdf_page(path, 2)


def test_rejoin_split_words_keeps_hyphen_and_layout():
    text = "Requests for re-\nreferral or to hold\nMr. Wyant\nclear-\nCutting\n- a list item\n"
    assert g.rejoin_split_words(text) == "Requests for re-referral or to hold\nMr. Wyant\nclear-\nCutting\n- a list item\n"


def test_mend_around_quotes_rejoins_a_paragraph_split_by_a_pull_quote():
    split_word = 'The grazing fees would rise sharply under the new pro-\n\n> "We will not be moved."\n\ncedure, officials said.'
    assert g.mend_around_quotes(split_word) == \
        'The grazing fees would rise sharply under the new pro-cedure, officials said.\n\n> "We will not be moved."'
    mid_sentence = 'Ranchers from three counties met in Elko on\n\n> "This is our land."\n\n> second quote\n\nthe first Tuesday to plan.'
    assert g.mend_around_quotes(mid_sentence) == \
        'Ranchers from three counties met in Elko on the first Tuesday to plan.\n\n> "This is our land."\n\n> second quote'


def test_mend_around_quotes_leaves_finished_paragraphs_alone():
    for text in (
        'The long meeting of the grazing association finally ended.\n\n> "A quote."\n\nlater that week, ranchers left.',
        'Ranchers from three counties met in Elko on\n\n> "This is our land."\n\nThe next day they left.',
        '# Heading\n\n> "A quote."\n\nlowercase start',
        'No quote here\n\nlowercase paragraph',
        'By John Smith\n\n> q\n\nlower case start',
        '- item one of the list that is long enough here\n\n> q\n\nlower',
        'Meeting called to order:\n\n> quoted passage\n\nand then more text',
    ):
        assert g.mend_around_quotes(text) == text


def test_mend_around_quotes_edge_cases():
    long = "Ranchers from three counties gathered in the high school gym on"
    assert g.mend_around_quotes("THE SHERIFF SAID THE NEW GRAZING FEE PRO-\n\n> q\n\ncedure is unfair.") \
        == "THE SHERIFF SAID THE NEW GRAZING FEE PRO-cedure is unfair.\n\n> q"
    assert g.mend_around_quotes(long + " Tuesday and the sheriff said—\n\n> q\n\nquietly, it ended.") \
        == long + " Tuesday and the sheriff said—quietly, it ended.\n\n> q"
    assert g.mend_around_quotes(long + "\n\n> q1\n\nfriday night, and the ranchers argued that\n\n> q2\n\nthe fees were unfair.") \
        == long + " friday night, and the ranchers argued that the fees were unfair.\n\n> q1\n\n> q2"
    crlf = long + "\r\n\r\n> q\r\n\r\nlower"
    assert g.mend_around_quotes(crlf) == crlf
