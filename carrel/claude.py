"""Claude transcription: the same prompts and page-by-page pipeline as gemini.py, via Anthropic's API.

Claude runs only when chosen for a job; nothing falls back to it. A page Claude declines (stop
reason "refusal") is kept as gemini.DECLINED_PAGE like a Gemini recitation block.
"""

import base64
import io
import os

import anthropic
from PIL import Image

from carrel import gemini

# Transcription is copying, not reasoning: low effort keeps thinking (billed as output) small.
EFFORT = "low"
# Claude takes images up to ~5 MB; larger phone photos are scaled to this long side first.
MAX_SIDE = 2000


class ClaudeDocumentProcessor:
    """Same surface as gemini.GeminiDocumentProcessor, so jobs.run_job can use either."""

    # $ per million tokens (in, out), from Anthropic's price list, October 2026.
    MODEL_COSTS = {
        "claude-haiku-5-5": (0.10, 0.50),
        "claude-sonnet-5-5": (2.00, 10.00),
        "claude-opus-5-5": (4.00, 20.00),
    }

    def __init__(self, model: str, api_key: str | None = None):
        self.client = anthropic.Anthropic(api_key=api_key or os.environ.get("ANTHROPIC_API_KEY"),
                                          timeout=gemini.HTTP_TIMEOUT_MS / 1000, max_retries=4)
        self.model_name = model
        self.usage: dict[str, list[int]] = {}
        self.last_page_models: list[str] = []

    @property
    def input_tokens(self) -> int:
        return sum(u[0] for u in self.usage.values())

    @property
    def output_tokens(self) -> int:
        return sum(u[1] for u in self.usage.values())

    def _count(self, response) -> None:
        totals = self.usage.setdefault(self.model_name, [0, 0])
        totals[0] += response.usage.input_tokens
        totals[1] += response.usage.output_tokens  # includes thinking

    @staticmethod
    def _block(page) -> dict:
        if page.mime == "application/pdf":
            data, kind, mime = page.data, "document", page.mime
        else:
            im = Image.open(io.BytesIO(page.data))
            if max(im.size) > MAX_SIDE:
                im.thumbnail((MAX_SIDE, MAX_SIDE))
                buf = io.BytesIO()
                im.convert("RGB").save(buf, "JPEG", quality=90)
                page = page._replace(data=buf.getvalue(), mime="image/jpeg")
            data, kind, mime = page.data, "image", page.mime
        return {"type": kind, "source": {"type": "base64", "media_type": mime,
                                         "data": base64.standard_b64encode(data).decode()}}

    def transcribe(self, pages: list) -> str:
        """Transcribe page by page; page markers come from the code, not the model."""
        parts = []
        self.last_page_models = []
        for n, page in enumerate(pages, 1):
            gemini.say(f"page {n}/{len(pages)} ({self.model_name})")
            response = self.client.messages.create(
                model=self.model_name, max_tokens=16000, system=gemini.TRANSCRIBE_PROMPT,
                output_config={"effort": EFFORT},
                messages=[{"role": "user", "content": [self._block(page)]}],
            )
            self._count(response)
            if response.stop_reason == "refusal":
                gemini.say(f"page {n}: declined by {self.model_name}; keeping the other pages", "WRN")
                self.last_page_models.append(gemini.DECLINED)
                parts.append(f"<!-- page {n} -->\n\n{gemini.DECLINED_PAGE}")
                continue
            if response.stop_reason != "end_turn":
                raise RuntimeError(f"page {n}: incomplete response ({response.stop_reason}) from {self.model_name}")
            text = "".join(b.text for b in response.content if b.type == "text")
            text = gemini.clean_page(text)
            self.last_page_models.append(self.model_name)
            parts.append(f"<!-- page {n} -->\n\n{text}")
        if pages and all(m == gemini.DECLINED for m in self.last_page_models):
            raise gemini.RecitationError(f"every page: declined (refusal) by {self.model_name}")
        return "\n\n".join(parts) + "\n"

    def extract_metadata(self, transcription: str) -> dict:
        prompt = gemini.METADATA_INSTRUCTIONS + transcription
        response = self.client.messages.parse(
            model=self.model_name, max_tokens=4000, output_config={"effort": EFFORT},
            messages=[{"role": "user", "content": prompt}], output_format=gemini.DocMetadata,
        )
        self._count(response)
        return response.parsed_output.model_dump()

    def estimated_cost(self) -> float | None:
        if any(m not in self.MODEL_COSTS for m in self.usage):
            return None
        return sum(i / 1_000_000 * self.MODEL_COSTS[m][0] + o / 1_000_000 * self.MODEL_COSTS[m][1]
                   for m, (i, o) in self.usage.items())
