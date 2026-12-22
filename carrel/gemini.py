"""Gemini transcription: page-by-page transcripts, then metadata from the finished text.

Copied from claude-transcribe's batch_pdf_processor_gemini.py (commit b778ee6) so Carrel
runs on its own; only what Carrel uses is kept. A page every model declines (recitation
filter) is kept as DECLINED_PAGE, so the rest of the item is stored; a page cut short for
another reason (token limit, safety block) fails the item.
"""

import re
from collections import deque
from datetime import datetime

import pymupdf
from google import genai
from google.genai import types
from pydantic import BaseModel

DEFAULT_MODEL = "gemini-3.8-flash"
# Retries pages the default model refuses as recitation (common with newspaper text).
DEFAULT_FALLBACK_MODEL = "gemini-3.1-pro-preview"
# A run stops after this many documents in a row fail with API errors (quota, billing, outage).
MAX_API_FAILURES_IN_A_ROW = 3
# The SDK retries rate limits (429) and server errors (5xx) with backoff: ~10s, 20s, 40s, 60s.
HTTP_RETRIES = types.HttpRetryOptions(attempts=5, initial_delay=10, max_delay=60)
# Without a timeout a stalled connection waits forever and blocks the whole queue behind it.
HTTP_TIMEOUT_MS = 180_000
# The latest progress lines (time, level, item id, text) for the console on the Transcription page.
# In memory only: it starts empty when Carrel restarts.
CONSOLE: deque = deque(maxlen=300)


def say(text: str, level: str = "INF", item_id: int | None = None) -> None:
    """Print a progress line and keep it for the console."""
    print(f"    {text}" if item_id is None else f"#{item_id} {text}")
    CONSOLE.append((datetime.now().strftime("%H:%M:%S"), level, item_id, text))

DOC_TYPES = [
    "letter",
    "memorandum",
    "telegram",
    "newspaper",
    "report",
    "pamphlet",
    "circular",
    "resolution",
    "document",
]

TRANSCRIBE_PROMPT = """You are an expert archival transcriber. Transcribe this page of a historical document with absolute literal accuracy. The collection covers American environmental and land-use politics, 1960s to 1990s: letters, memoranda, reports, newsletters and newspaper clippings.

Rules:
1. Do NOT modernize or correct historical spelling, grammar, or punctuation. Keep typos as typed.
2. Keep paragraph breaks, but not the page's line breaks: write each paragraph of running prose (including quoted and indented passages) as one continuous line. Keep line breaks only where the layout carries meaning: addresses, datelines, headings, signature blocks, lists, tables and verse. For multi-column pages (e.g., newspapers), follow the intended reading order.
3. Wrap uncertain readings in square brackets with a question mark (e.g., [plow?]). Mark illegible words as [illegible]. Never guess or reconstruct.
4. Transcribe handwriting (marginal notes, initials, filing marks, dates, corrections or additions to the typescript) inline where it appears, as [handwritten: text]. Mark a signature as [handwritten: signature]. Inside a handwritten tag, mark an uncertain word with a trailing question mark instead of nested brackets (e.g., [handwritten: file Land Mgmt?]).
5. Keep the document's own markings. Mark struck-through text as ~~text~~ and keep it; a handwritten insertion or replacement goes where it belongs as [handwritten: text]. Mark underlined text as <u>text</u>. Transcribe stamps as [stamp: text] (e.g., [stamp: RECEIVED JUN 12 1972]). Keep markings such as CONFIDENTIAL, PERSONAL, COPY or DRAFT where they appear.
6. Rejoin every word split across a line break, on every page. Drop a hyphen that exists only because of the break (thought-/fulness becomes thoughtfulness; pro-/cedure becomes procedure). Keep a hyphen that belongs to the word (clear-/cutting becomes clear-cutting). When you cannot tell, keep the hyphen and still join (re-/referral becomes re-referral).
7. Put a pull quote (a line from the article repeated in large type, set off between columns or paragraphs) in its own Markdown blockquote ("> "), placed after the paragraph it interrupts, never inside it. Whenever a pull quote, photo, caption or column break cuts through a sentence or a word, continue the interrupted paragraph as one paragraph: rejoin the split word (following rule 6) or sentence, then put the pull quote (or caption) after that paragraph, never inside it. Note a photo, map, chart or cartoon as [photo], [map], [chart] or [cartoon], followed by its caption as its own paragraph.
8. Skip boilerplate letterhead (addresses, phone numbers, officer and staff lists) and note it as [letterhead omitted]. Skip newspaper mastheads, column headers, page numbers and advertisements, noted as [masthead omitted]. Keep dates, datelines, headlines, bylines, sender and recipient, and keep cc, enclosure and reference-initial lines (e.g., SMB:jw).
9. Transcribe only the main document. Ignore other papers visible around its edges.
10. Output only the transcription as plain Markdown: no frontmatter, no commentary, no code fence."""

METADATA_PROMPT = """Below is a transcription of a historical document. Extract its metadata.

An empty field is always better than a guess. Fill a field only when the document states it explicitly; otherwise leave the string empty or the list empty. Use only what the document itself says: never add roles, occupations, titles, dates or context from outside knowledge, and never infer a value from [handwritten: ...] annotations.

- doc_type: one of {doc_types}. Use "document" unless the type is clear from the document itself.
- title: for a letter, memorandum or telegram, "Letter from <author surname> to <recipient surname>" (or "Memorandum from ...", "Telegram from ..."). Drop the "from" or "to" part when that person isn't stated; leave empty if neither is. For anything else, the title or headline printed on the document; empty if it has none.
- date: the date written on the document, as YYYY-MM-DD, YYYY-MM or YYYY, using only the parts that are given.
- author: the writer, sender or byline as signed or typed, as a full name without honorifics. Not an organization from the letterhead. Several authors are separated by "; ".
- recipient: for correspondence, the addressee as written, as a full name without honorifics; otherwise empty. Several addressees are separated by "; ".
- publication: the newspaper or periodical title printed on the document.
- people, organization, locations: only names explicitly mentioned in the document body, plus the author and recipient. Never take people from letterhead, staff lists, officer lists or rosters. Full names as written, without honorifics. Each entity once, under its fullest name in the document: skip shortened references to one already listed (\"the Society\" when The Wilderness Society is listed). Never take locations from a news story's dateline (the place that opens the article, such as \"WASHINGTON (AP) —\" or \"BISMARCK, N.D., Jan. 5 —\") or from the masthead; list such a place only if the article's text mentions it again. Skip street names, and any name you can't tell is a person, organization or place. If uncertain, leave it out.
- overview: 1 to 2 factual sentences on what the document is and why it matters historically. No interpretation.

Transcription:

"""
# The metadata prompt as sent (before the transcription) and as recorded in a version's provenance.
METADATA_INSTRUCTIONS = METADATA_PROMPT.format(doc_types=" | ".join(DOC_TYPES))


class DocMetadata(BaseModel):
    title: str
    doc_type: str
    date: str
    author: str
    recipient: str
    publication: str
    people: list[str]
    organization: list[str]
    locations: list[str]
    overview: str


def generation_tuning(model: str) -> dict:
    """Sampling and thinking settings, which differ between Gemini generations."""
    if model.startswith("gemini-2"):
        # 2.x: low temperature for literal transcription; Pro can't turn thinking fully off.
        budget = 0 if "flash" in model else 128
        return dict(temperature=0.1, thinking_config=types.ThinkingConfig(thinking_budget=budget))
    # 3+: thinking can't be disabled; LOW is the cheapest level Flash and Pro share.
    # Temperature stays at the default 1.0, since Google warns lower values can cause looping.
    return dict(thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW))


def pdf_page(path, n: int) -> bytes:
    """Page n (counting from 0) of a PDF as its own single-page PDF."""
    with pymupdf.open(path) as doc, pymupdf.open() as one:
        if not 0 <= n < doc.page_count:
            raise IndexError(f"{path} has no page {n + 1}")
        one.insert_pdf(doc, from_page=n, to_page=n)
        return one.tobytes()


def strip_fence(text: str) -> str:
    """Remove a ```markdown fence the model sometimes wraps its whole answer in."""
    m = re.fullmatch(r"\s*```(?:markdown|md)?\s*\n(.*?)\n?```\s*", text, re.DOTALL)
    return m.group(1) if m else text.strip()


def rejoin_split_words(text: str) -> str:
    """
    Safety net for words the model left split across a line break ("re-\nreferral").
    Joins them keeping the hyphen, since code can't tell a line-break hyphen from a real
    one, so no character is ever dropped.
    """
    return re.sub(r"(?<=[a-z]-)\n(?=[a-z])", "", text)


SENTENCE_END = re.compile(r"""[.!?:;)\]"'\u201d\u2019]\s*$""")
NOT_PROSE = re.compile(r"^\s*(>|#|<!--|\||\[|[-*+]\s|\d+[.)]\s)")
MIN_PROSE_WORDS = 8  # shorter blocks are headlines, bylines or datelines, not split paragraphs


def _is_split_prose(block: str) -> bool:
    return bool(block.strip()) and not NOT_PROSE.match(block) and len(block.split()) >= MIN_PROSE_WORDS


def _join(before: str, after: str) -> str | None:
    """The two halves of a paragraph split around a pull quote, or None if before is complete."""
    tail = before.rstrip().rstrip("*_")  # ignore trailing Markdown emphasis
    if re.search(r"[A-Za-z]-$", tail) or tail.endswith(("\u2014", "\u2013", "--")):
        return before.rstrip() + after  # mid-word or a dash: no space (hyphen kept, as above)
    if SENTENCE_END.search(tail):
        return None
    return before.rstrip() + " " + after


def clean_page(text: str) -> str:
    """A page as a model returned it, tidied: code fence off, split words and paragraphs rejoined."""
    return mend_around_quotes(rejoin_split_words(strip_fence(text)))


def mend_around_quotes(text: str) -> str:
    """
    Safety net for a newspaper paragraph the model split around a pull quote: a prose paragraph
    that stops mid-word or mid-sentence, then blockquote(s), then a paragraph starting in lower
    case. The halves are joined and the blockquotes move after the mended paragraph. Any "> "
    block counts as a pull quote; letters' quoted passages normally end their lead-in with ":"
    or a full stop, which leaves them alone.
    """
    blocks = text.split("\n\n")
    out, i = [], 0
    while i < len(blocks):
        block, held = blocks[i], []
        while _is_split_prose(block):
            j = i + 1
            while j < len(blocks) and blocks[j].lstrip().startswith(">"):
                j += 1
            quotes = blocks[i + 1:j]
            after = blocks[j] if j < len(blocks) else ""
            joined = _join(block, after) if quotes and after[:1].islower() else None
            if joined is None:
                break
            block, held = joined, held + quotes
            del blocks[i + 1:j + 1]
        out.append(block)
        out.extend(held)
        i += 1
    return "\n\n".join(out)


class RecitationError(RuntimeError):
    """The model stopped because its output matched published text too closely."""


# A page every model refused stands in the text as this line, so the other pages are kept and the
# gap is visible (Library: "partial"); its page model is DECLINED.
DECLINED = "declined"
DECLINED_PAGE = "[not transcribed: Gemini declined this page because its text matched published material]"
# A page set to skip keeps its marker (so markers line up with photos) with this line instead of text.
SKIPPED = "skipped"
SKIPPED_PAGE = "[not transcribed: skipped]"


class GeminiDocumentProcessor:
    """Process historical PDFs using Google Gemini API"""

    # ponytail: approximate paid-tier $ per million tokens (in, out) from third-party
    # listings, October 2026. Check https://ai.google.dev/pricing before trusting estimates.
    MODEL_COSTS = {
        "gemini-3.8-flash": (0.75, 3.75),
        "gemini-3.1-pro-preview": (2.00, 12.00),
        "gemini-2.5-flash": (0.30, 2.50),
        "gemini-2.5-pro": (1.25, 10.00),
    }

    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_MODEL,
        fallback_model: str | None = DEFAULT_FALLBACK_MODEL,
    ):
        self.client = genai.Client(
            api_key=api_key, http_options=types.HttpOptions(timeout=HTTP_TIMEOUT_MS, retry_options=HTTP_RETRIES)
        )
        self.model_name = model
        self.fallback_model = fallback_model if fallback_model != model else None
        self.usage: dict[str, list[int]] = {}  # model -> [input tokens, output tokens]

    @property
    def input_tokens(self) -> int:
        return sum(u[0] for u in self.usage.values())

    @property
    def output_tokens(self) -> int:
        return sum(u[1] for u in self.usage.values())

    def _generate(
        self, contents: list, model: str | None = None, **config
    ) -> types.GenerateContentResponse:
        """One request. Raises unless the model finished normally."""
        model = model or self.model_name
        response = self.client.models.generate_content(
            model=model,
            contents=contents,
            config=types.GenerateContentConfig(**generation_tuning(model), **config),
        )

        usage = response.usage_metadata
        if usage:
            totals = self.usage.setdefault(model, [0, 0])
            totals[0] += usage.prompt_token_count or 0
            # Thinking tokens are billed as output.
            totals[1] += (usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)

        candidate = response.candidates[0] if response.candidates else None
        reason = candidate.finish_reason if candidate else f"blocked: {response.prompt_feedback}"
        # RECITATION and MAX_TOKENS still return partial text; never treat that as complete.
        if reason == types.FinishReason.RECITATION:
            raise RecitationError(f"incomplete response ({reason}) from {model}")
        if reason != types.FinishReason.STOP:
            raise RuntimeError(f"incomplete response ({reason}) from {model}")
        return response

    def transcribe(self, pages: list[types.Part]) -> str:
        """Transcribe page by page; page markers come from the code, not the model."""
        parts = []
        self.last_page_models: list[str] = []
        for n, page in enumerate(pages, 1):
            say(f"page {n}/{len(pages)}")
            if not isinstance(page, types.Part):  # a pages.PagePart
                page = types.Part.from_bytes(data=page.data, mime_type=page.mime)
            request = dict(
                contents=[page],
                system_instruction=TRANSCRIBE_PROMPT,
                media_resolution=types.MediaResolution.MEDIA_RESOLUTION_HIGH,
            )
            model_used = self.model_name
            try:
                try:
                    response = self._generate(**request)
                except RecitationError:
                    if not self.fallback_model:
                        raise
                    say(f"page {n}: recitation block, retrying with {self.fallback_model}", "WRN")
                    response = self._generate(model=self.fallback_model, **request)
                    model_used = self.fallback_model
            except RecitationError as e:
                say(f"page {n}: declined ({e}); keeping the other pages", "WRN")
                self.last_page_models.append(DECLINED)
                parts.append(f"<!-- page {n} -->\n\n{DECLINED_PAGE}")
                continue
            except RuntimeError as e:
                raise RuntimeError(f"page {n}: {e}") from None
            self.last_page_models.append(model_used)
            text = clean_page(response.text or "")
            parts.append(f"<!-- page {n} -->\n\n{text}")
        if all(m == DECLINED for m in self.last_page_models):
            raise RecitationError(f"every page: incomplete response (RECITATION) from {self.fallback_model or self.model_name}")
        return "\n\n".join(parts) + "\n"

    def extract_metadata(self, transcription: str) -> dict:
        prompt = METADATA_INSTRUCTIONS + transcription
        response = self._generate(
            [prompt],
            response_mime_type="application/json",
            response_schema=DocMetadata,
        )
        return response.parsed.model_dump()

    def estimated_cost(self) -> float | None:
        """Paid-tier estimate across every model used, or None if any model's price is unknown."""
        if any(m not in self.MODEL_COSTS for m in self.usage):
            return None
        return sum(
            tokens_in / 1_000_000 * self.MODEL_COSTS[m][0]
            + tokens_out / 1_000_000 * self.MODEL_COSTS[m][1]
            for m, (tokens_in, tokens_out) in self.usage.items()
        )

