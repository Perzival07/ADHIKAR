"""In-app assistant: answer a free-text question from retrieved scheme documents (POST /v1/assistant).

retrieval -> numbered <doc n=".."> context -> llm-gateway ("assistant" alias, plain text) -> drop citations to
passages that were never shown -> translate if the language is not written directly.
If the model is unavailable the matching passages are returned instead (mode "retrieval_only").
"""
from __future__ import annotations

import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from adhikar_common import get_request_id

from . import prompts
from .clients import Clients, DependencyError
from .config import Settings
from .context import escape_doc_text, est_tokens
from .contract_models import (
    AssistantRequest,
    AssistantResponse,
    AssistantSource,
    ChatMessage,
    ChatRequest,
    Chunk,
)
from .metrics import Metrics

log = logging.getLogger("recommendation_service")
Emit = Callable[[str, dict[str, Any]], Awaitable[None]]
_CITE = re.compile(r"\[(\d{1,3})\]")


def _attr(s: str) -> str:
    return s.replace('"', "'")


def drop_unknown_citations(text: str, n_sources: int) -> str:
    """Remove [n] markers that point at no passage (the model invented them)."""
    return _CITE.sub(lambda m: m.group(0) if 1 <= int(m.group(1)) <= n_sources else "", text)


def to_source(c: Chunk) -> AssistantSource:
    meta = c.meta
    return AssistantSource(chunk_id=c.chunk_id, scheme_id=c.scheme_id, name=(meta.name if meta and meta.name else c.scheme_id),
                           section=c.section or "", url=(meta.official_portal_url if meta else "") or "", text=c.text)


class Assistant:
    def __init__(self, settings: Settings, clients: Clients, metrics: Metrics,
                 generation_language: Callable[[str], str],
                 translate: Callable[[list[str], str], Awaitable[list[str] | None]]):
        self.s, self.clients, self.metrics = settings, clients, metrics
        self.generation_language, self.translate = generation_language, translate

    def _query(self, req: AssistantRequest) -> str:
        """The question, plus the previous question so short follow-ups ("which documents?") keep their topic."""
        prev = next((t.content for t in reversed(req.history) if t.role == "user"), "")
        return f"{req.message} {prev}".strip()[:500]

    def _budget(self, chunks: list[Chunk]) -> list[Chunk]:
        out, used = [], 0
        for c in chunks:
            cost = est_tokens(c.text) + 16
            if used + cost > self.s.assistant_context_token_budget:
                if not out:  # always keep at least one (truncated) passage
                    out.append(c.model_copy(update={"text": c.text[: self.s.assistant_context_token_budget * 4]}))
                break
            out.append(c)
            used += cost
        return out

    @staticmethod
    def docs_text(chunks: list[Chunk]) -> str:
        blocks = []
        for n, c in enumerate(chunks, 1):
            name = c.meta.name if c.meta and c.meta.name else c.scheme_id
            warn = ' flagged="true"' if c.flagged else ""
            blocks.append(f'<doc n="{n}" scheme="{_attr(name)}" section="{_attr(c.section or "")}"{warn}>\n'
                          f"{escape_doc_text(c.text)}\n</doc>")
        return "\n".join(blocks)

    def _response(self, answer: str, sources: list[AssistantSource], lang: str, mode: str, reason: str | None = None):
        self.metrics.inc(f"assistant_mode_{mode}_total")
        return AssistantResponse(answer=answer, sources=sources, answer_language=lang, mode=mode,
                                 trace_id=get_request_id(), fallback_reason=reason)

    def _retrieval_only(self, sources: list[AssistantSource], reason: str) -> AssistantResponse:
        self.metrics.inc("fallback_total")
        lines = [prompts.assistant_text(self.s.assistant_prompt_version, "retrieval_only")]
        lines += [f"[{n}] {s.name}{' - ' + s.section if s.section else ''}" for n, s in enumerate(sources, 1)]
        return self._response("\n".join(lines), sources, "en", "retrieval_only", reason)

    async def answer(self, req: AssistantRequest, emit: Emit | None = None) -> AssistantResponse:
        """Raises DependencyError only when retrieval fails (nothing to answer from)."""
        t0 = time.monotonic()
        self.metrics.inc("assistant_requests_total")

        async def say(event: str, data: dict[str, Any]) -> None:
            if emit:
                await emit(event, data)

        # 1. retrieval
        t_stage = time.monotonic()
        state = req.profile.state if req.profile else None
        chunks = await self.clients.search(self._query(req), [req.scheme_id] if req.scheme_id else None, state, req.language,
                                           top_k=self.s.assistant_top_k, per_scheme=self.s.assistant_chunks_per_scheme)
        self.metrics.observe_stage("assistant_retrieval", time.monotonic() - t_stage)
        chunks = self._budget(chunks)
        sources = [to_source(c) for c in chunks]
        await say("retrieval", {"sources": [s.model_dump(mode="json") for s in sources]})
        if not chunks:
            return self._response(prompts.assistant_text(self.s.assistant_prompt_version, "no_docs"), [], "en", "no_documents")

        # 2. model
        v, gen_lang = self.s.assistant_prompt_version, self.generation_language(req.language)
        history = req.history[-self.s.assistant_history_turns:] if self.s.assistant_history_turns > 0 else []
        chat = ChatRequest(
            model_alias=self.s.assistant_alias,
            messages=[
                ChatMessage(role="system", content=prompts.assistant_system(v, gen_lang)),
                *(ChatMessage(role=t.role, content=t.content) for t in history),
                ChatMessage(role="user", content=prompts.assistant_user(
                    v, gen_lang, req.message, self.docs_text(chunks), prompts.profile_summary(req.profile) if req.profile else "")),
            ],
            max_tokens=self.s.assistant_max_tokens, temperature=self.s.llm_temperature,
        )
        timeout = max(2.0, min(self.s.llm_timeout, self.s.request_deadline - (time.monotonic() - t0)))
        t_stage = time.monotonic()
        try:
            if emit is not None:
                text = ""
                async for delta in self.clients.chat_stream(chat, timeout):
                    text += delta
                    await say("llm_token", {"delta": delta})
            else:
                text = (await self.clients.chat(chat, timeout)).text
        except DependencyError as e:
            self.metrics.inc("llm_errors_total")
            log.warning("assistant llm failed: %s", e)
            return self._retrieval_only(sources, "llm_circuit_open" if e.circuit else f"llm_{e.status or 'unavailable'}")
        self.metrics.observe_stage("assistant_llm", time.monotonic() - t_stage)

        text = drop_unknown_citations(text, len(sources)).strip()
        if not text:
            return self._retrieval_only(sources, "llm_output_empty")
        lang = gen_lang
        if gen_lang != req.language:
            tr = await self.translate([text], req.language)
            if tr is not None:
                text, lang = tr[0], req.language
        log.info("assistant", extra={"fields": {"sources": len(sources), "language": lang, "ms": int((time.monotonic() - t0) * 1000)}})
        return self._response(text, sources, lang, "rag")
