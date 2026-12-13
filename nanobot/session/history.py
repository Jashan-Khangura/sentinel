from __future__ import annotations

import asyncio
import re
import threading
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import CancelledError
from typing import Any, TypedDict, TypeVar, cast

from nanobot.runtime_context import public_history_message
from nanobot.session.history_visibility import is_hidden_history_message
from nanobot.session.manager import SessionHistoryPayload, SessionManager, metadata_title
from nanobot.session.session_handles import (
    SESSION_HANDLE_METADATA_KEY,
    SessionHandleResolver,
    normalize_session_handle,
)

_T = TypeVar("_T")
_SEARCH_STOP_WORDS = frozenset({
    "about", "after", "again", "and", "are", "because", "before", "but",
    "did", "does", "for", "from", "have", "how", "into", "its", "our",
    "please", "that", "the", "their", "them", "there", "this", "those",
    "through", "what", "when", "where", "which", "with", "would", "your",
})


class SessionMessage(TypedDict):
    message_index: int
    role: str
    timestamp: str | int | None
    content: str


class SessionMatch(TypedDict):
    session_key: str
    generation: str
    title: str
    updated_at: str | None
    messages: list[SessionMessage]


def _check_cancelled(cancelled: threading.Event | None) -> None:
    if cancelled is not None and cancelled.is_set():
        raise CancelledError()


async def _run_cancellable(operation: Callable[[threading.Event], _T]) -> _T:
    """Cancel queued work immediately; drain a started transaction before returning."""
    cancelled = threading.Event()
    start_lock = threading.Lock()
    started = False

    def run() -> _T:
        nonlocal started
        # Cancellation and entry into the operation have one atomic ownership
        # handoff. A dequeued worker may not touch the database after cancellation.
        with start_lock:
            if cancelled.is_set():
                raise CancelledError()
            started = True
        return operation(cancelled)

    worker = asyncio.create_task(asyncio.to_thread(run))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError as cancellation:
        with start_lock:
            cancelled.set()
            drain = started
        if not drain:
            worker.cancel()
            raise
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                # Repeated caller cancellation must not orphan an active reader.
                continue
            except BaseException:
                break
        try:
            worker.result()
        except (CancelledError, asyncio.CancelledError):
            pass
        except BaseException as exc:
            # Preserve unexpected worker failures while cancellation still wins.
            raise cancellation from exc
        raise


def _text(value: object) -> str:
    return value.strip()[:160] if isinstance(value, str) else ""


def session_search_terms(query: str) -> frozenset[str]:
    return frozenset(
        term
        for term in re.findall(r"[^\W_]+", query.casefold())
        if len(term) > 2 and term not in _SEARCH_STOP_WORDS
    )


def _matches_query_terms(text: str, needle: str, terms: frozenset[str]) -> bool:
    folded = text.casefold()
    if needle and needle in folded:
        return True
    if not terms:
        return False
    text_terms = set(re.findall(r"[^\W_]+", folded))
    minimum_matches = (len(terms) + 1) // 2
    return len(terms & text_terms) >= minimum_matches


def _title_rank(title: str, needle: str) -> int | None:
    folded = title.casefold()
    return (
        0 if folded == needle
        else 1 if folded.startswith(needle)
        else 2 if needle in folded
        else None
    )


def _handle_name(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    try:
        return normalize_session_handle(raw)
    except ValueError:
        return None


def _message_text(message: Mapping[str, Any], cancelled: threading.Event | None) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for raw_block in cast(list[object], content):
        _check_cancelled(cancelled)
        if not isinstance(raw_block, dict):
            continue
        block = cast(dict[object, object], raw_block)
        text = block.get("text")
        if block.get("type") == "text" and isinstance(text, str):
            parts.append(text)
    return "\n".join(parts).strip()


def _visible_message(
    index: int, message: dict[str, Any], cancelled: threading.Event | None,
) -> SessionMessage | None:
    _check_cancelled(cancelled)
    role = message.get("role")
    if role not in {"user", "assistant"} or message.get("_command") or is_hidden_history_message(message):
        return None
    public = public_history_message(message)
    text = _message_text(public, cancelled)
    if not text:
        return None
    timestamp = public.get("timestamp")
    return {
        "message_index": index,
        "role": cast(str, role),
        "timestamp": timestamp if isinstance(timestamp, (str, int)) else None,
        "content": text,
    }


def _matching_messages(
    messages: Iterator[tuple[int, dict[str, Any]]], *, needle: str, limit: int,
    cancelled: threading.Event | None, terms: frozenset[str] | None = None,
) -> list[SessionMessage]:
    matches: list[SessionMessage] = []
    for index, message in messages:
        visible = _visible_message(index, message, cancelled)
        if visible is None:
            continue
        text = visible["content"]
        if terms is None:
            if needle and needle not in text.casefold():
                continue
        elif not _matches_query_terms(text, needle, terms):
            continue
        matches.append(visible)
        if len(matches) == limit:
            break
    matches.reverse()
    return matches


def _contextual_messages(
    messages: Iterator[tuple[int, dict[str, Any]]], *, target_index: int, limit: int,
    cancelled: threading.Event | None,
) -> list[SessionMessage]:
    newer: list[SessionMessage] = []
    for index, message in messages:
        visible = _visible_message(index, message, cancelled)
        if visible is None:
            continue
        if index == target_index:
            context_limit = limit - 1
            preferred_newer = min(context_limit - context_limit // 2, len(newer))
            older_limit = context_limit - preferred_newer
            older: list[SessionMessage] = []
            if older_limit:
                for older_index, older_message in messages:
                    older_visible = _visible_message(older_index, older_message, cancelled)
                    if older_visible is None:
                        continue
                    older.append(older_visible)
                    if len(older) == older_limit:
                        break
            if len(older) + preferred_newer < context_limit:
                preferred_newer = min(len(newer), context_limit - len(older))
            selected_newer = list(reversed(newer[-preferred_newer:])) if preferred_newer else []
            return list(reversed(older)) + [visible] + selected_newer
        newer.append(visible)
        if len(newer) >= limit:
            del newer[0]
    return []


_SearchCandidate = tuple[int, int, str | SessionMatch]
_SearchMatch = tuple[int, int, SessionMatch]


class SessionHistoryReader:
    """Search full persisted history, including messages before summary checkpoints."""

    def __init__(self, sessions: SessionManager) -> None:
        self._sessions = sessions

    async def asearch(
        self, query: str, limit: int, *, handles: SessionHandleResolver,
        exclude_session_key: str | None = None,
    ) -> list[tuple[SessionMatch, str | None]]:
        candidates, matches = await _run_cancellable(lambda cancelled: self._start_search(
            query, limit, exclude_session_key, cancelled,
        ))
        if not matches:
            return []
        resolved = await handles.alist_all_by_key()
        names = {key: handle.name for key, handle in resolved.items()}
        return await _run_cancellable(lambda cancelled: self._sessions.read_batch(
            lambda: self._complete_search(query, candidates, matches, names, limit, cancelled),
        ))

    def search(
        self, query: str, limit: int, *, exclude_session_key: str | None = None,
        cancelled: threading.Event | None = None,
    ) -> list[SessionMatch]:
        _, matches = self._start_search(query, limit, exclude_session_key, cancelled)
        return [match for _, _, match in matches]

    def _start_search(
        self, query: str, limit: int, exclude_session_key: str | None,
        cancelled: threading.Event | None,
    ) -> tuple[list[_SearchCandidate], list[_SearchMatch]]:
        candidates: list[_SearchCandidate] = []
        needle = query.casefold()
        terms = session_search_terms(query)

        def headers() -> None:
            # Capture ranking and visibility together, then release the snapshot
            # before scanning any history. The last candidate is the next to visit.
            for position, row in enumerate(self._sessions.list_sessions()):
                _check_cancelled(cancelled)
                key = row.get("key")
                if not isinstance(key, str) or key == exclude_session_key:
                    continue
                payload = self._sessions.read_history_header(key)
                if payload is None or not self._sessions.types.public_history(payload["metadata"]):
                    continue
                title = _text(row.get("title"))
                rank = _title_rank(title, needle)
                if rank is None and _matches_query_terms(title, needle, terms):
                    rank = 3
                if rank is None:
                    candidates.append((3, position, key))
                    continue
                updated = row.get("updated_at")
                candidates.append((rank, position, {
                    "session_key": key,
                    "generation": payload["generation"],
                    "title": title,
                    "updated_at": updated if isinstance(updated, str) else None,
                    "messages": [],
                }))

        def start() -> list[_SearchMatch]:
            self._sessions.read_consistently(headers, cancelled=cancelled)
            candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
            return self._take_matches(query, candidates, limit, cancelled)

        matches = self._sessions.read_batch(start)
        return candidates, matches

    def _take_matches(
        self, query: str, candidates: list[_SearchCandidate], limit: int,
        cancelled: threading.Event | None,
    ) -> list[_SearchMatch]:
        matches: list[_SearchMatch] = []
        needle = query.casefold()
        while candidates and len(matches) < limit:
            _check_cancelled(cancelled)
            rank, position, candidate = candidates.pop()
            if isinstance(candidate, str):
                # A body match needs a fresh header and history from one snapshot.
                match = self.read(candidate, query=query, limit=2, cancelled=cancelled, _for_search=True)
                if match is None:
                    continue
                title_rank = _title_rank(match["title"], needle)
                if title_rank is not None:
                    rank = title_rank
                    match["messages"] = []
                elif match["messages"]:
                    match["title"] = match["title"] or _text(match["messages"][0]["content"])
                else:
                    continue
            else:
                match = candidate
            matches.append((rank, position, match))
        return sorted(matches, key=lambda item: (item[0], item[1]))

    def _complete_search(
        self, query: str, candidates: list[_SearchCandidate], matches: list[_SearchMatch],
        handles: Mapping[str, str], limit: int, cancelled: threading.Event,
    ) -> list[tuple[SessionMatch, str | None]]:
        while True:
            _check_cancelled(cancelled)
            valid = self._validate(
                [match for _, _, match in matches], handles, cancelled,
                conflict_minimum=limit if candidates else 0,
            )
            if len(valid) >= limit or not candidates:
                return valid
            keys = {match["session_key"] for match, _ in valid}
            matches = [item for item in matches if item[2]["session_key"] in keys]
            matches.extend(self._take_matches(query, candidates, limit - len(matches), cancelled))
            matches.sort(key=lambda item: (item[0], item[1]))

    async def aread(
        self, session_key: str, *, query: str, limit: int,
        exclude_session_key: str | None = None, around_message_index: int | None = None,
    ) -> SessionMatch | None:
        return await _run_cancellable(lambda cancelled: self.read(
            session_key, query=query, limit=limit, exclude_session_key=exclude_session_key,
            cancelled=cancelled, around_message_index=around_message_index,
        ))

    def read(
        self,
        session_key: str,
        *,
        query: str,
        limit: int,
        exclude_session_key: str | None = None,
        cancelled: threading.Event | None = None,
        _for_search: bool = False,
        around_message_index: int | None = None,
    ) -> SessionMatch | None:
        if session_key == exclude_session_key:
            return None

        def project(
            payload: SessionHistoryPayload, messages: Iterator[tuple[int, dict[str, Any]]],
        ) -> SessionMatch | None:
            _check_cancelled(cancelled)
            metadata = payload["metadata"]
            if not self._sessions.types.public_history(metadata):
                return None
            updated = payload.get("updated_at")
            return {
                "session_key": session_key,
                "generation": payload["generation"],
                "title": _text(metadata_title(metadata) if _for_search else metadata.get("title")),
                "updated_at": updated if isinstance(updated, str) else None,
                "messages": (
                    _contextual_messages(
                        messages, target_index=around_message_index, limit=limit, cancelled=cancelled,
                    )
                    if around_message_index is not None
                    else _matching_messages(
                        messages,
                        needle=query.casefold(),
                        limit=limit,
                        cancelled=cancelled,
                        terms=session_search_terms(query) if _for_search else None,
                    )
                ),
            }

        return self._sessions.read_consistently(
            lambda: self._sessions.project_session_messages(session_key, project), cancelled=cancelled,
        )

    async def avalidate(
        self, matches: list[SessionMatch], handles: Mapping[str, str],
    ) -> list[tuple[SessionMatch, str | None]]:
        return await _run_cancellable(lambda cancelled: self._validate(matches, handles, cancelled))

    def _validate(
        self, matches: list[SessionMatch], handles: Mapping[str, str], cancelled: threading.Event,
        *, conflict_minimum: int = 0,
    ) -> list[tuple[SessionMatch, str | None]]:
        def validate() -> list[tuple[SessionMatch, str | None]]:
            valid: list[tuple[SessionMatch, str | None]] = []
            for match in matches:
                _check_cancelled(cancelled)
                key = match["session_key"]
                payload = self._sessions.read_history_header(key)
                if payload is None or payload["generation"] != match["generation"]:
                    continue
                metadata = payload["metadata"]
                if not self._sessions.types.public_history(metadata):
                    continue
                handle = handles.get(key)
                if (
                    not self._sessions.types.needs_handle(metadata)
                    or _handle_name(metadata.get(SESSION_HANDLE_METADATA_KEY)) != handle
                ):
                    handle = None
                valid.append((match, handle))

            if len(valid) < conflict_minimum:
                return valid
            names = {handle for _, handle in valid if handle is not None}
            if not names:
                return valid

            def conflicts(rows: Iterator[tuple[str, object]]) -> set[str]:
                seen: set[str] = set()
                ambiguous: set[str] = set()
                for key, raw_name in rows:
                    _check_cancelled(cancelled)
                    name = _handle_name(raw_name)
                    if name not in names:
                        continue
                    payload = self._sessions.read_history_header(key)
                    if payload is None or not self._sessions.types.needs_handle(payload["metadata"]):
                        continue
                    if name in seen:
                        ambiguous.add(name)
                    else:
                        seen.add(name)
                return ambiguous

            # Another process may have imported a duplicate name after the
            # resolver snapshot. Do not return a handle that could route away.
            ambiguous = self._sessions.project_session_handle_names(conflicts)
            return [(match, None if handle in ambiguous else handle) for match, handle in valid]

        return self._sessions.read_consistently(validate, cancelled=cancelled)
