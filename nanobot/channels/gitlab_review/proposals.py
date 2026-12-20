"""Review drafts: what the agent proposes and what the human approves.

The agent never publishes. It ends its answer with a machine-readable block of
proposed GitLab actions; the channel stores them, shows them in Telegram, and
publishes only the items the human approves there. Keeping the format and its
validation here makes "what can reach GitLab" a closed, testable list.

In a conversation about a review the agent may also ask for a publication or a
cancellation with a decision block, when it reads the human's message as such a
request. The channel acts on it only for the draft the human was shown.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from nanobot.channels.gitlab_review.refs import PROJECT_NAME, MrRef

ACTIONS_FENCE = "gitlab-review-actions"
DECISION_FENCE = "gitlab-review-decision"
TELEGRAM_LIMIT = 4000
DRAFT_FOLLOWS = "(черновик — следующим сообщением)"

ActionType = Literal["discussion", "note", "reply", "approve"]
_ACTION_TYPES: frozenset[str] = frozenset({"discussion", "note", "reply", "approve"})

_FENCE_RE = re.compile(
    r"```" + re.escape(ACTIONS_FENCE) + r"[ \t]*\r?\n(?P<body>.*?)\r?\n```",
    re.DOTALL,
)
_COMMAND_RE = re.compile(
    rf"^\s*/?(?P<verb>публикуй|опубликуй|publish|отмена|отмени|cancel)\s+(?P<project>{PROJECT_NAME})?\s*!(?P<iid>\d+)"
    r"(?:/(?P<version>\d+))?(?P<items>(?:[\s,]+\d+)*)\s*$",
    re.IGNORECASE,
)
_REPLY_RE = re.compile(
    r"^\s*/?(?P<verb>публикуй|опубликуй|publish|отмена|отмени|cancel)"
    r"(?P<items>(?:[\s,]+\d+)*)\s*$",
    re.IGNORECASE,
)
_PUBLISH_VERBS = frozenset({"публикуй", "опубликуй", "publish"})
_MEDIA_RE = re.compile(r"^[ \t`]*MEDIA:(?P<path>\S.*)$", re.MULTILINE)
_DECISION_RE = re.compile(
    r"```" + re.escape(DECISION_FENCE) + r"[ \t]*\r?\n(?P<body>.*?)\r?\n```",
    re.DOTALL,
)


@dataclass(frozen=True)
class ProposedAction:
    """One GitLab write the human may approve."""

    type: ActionType
    body: str = ""
    path: str | None = None
    line: int | None = None
    old_line: int | None = None
    discussion_id: str | None = None
    awaits_author: bool = True

    def label(self) -> str:
        if self.type == "discussion":
            line = self.line if self.line is not None else self.old_line
            return f"инлайн {self.path}:{line}"
        if self.type == "reply":
            outcome = "ждёт автора" if self.awaits_author else "закрывает тред"
            return f"ответ в тред {self.discussion_id}, {outcome}"
        if self.type == "approve":
            return "аппрув MR"
        return "общий комментарий"


@dataclass(frozen=True)
class ReviewDraft:
    """Everything parsed from one agent answer."""

    summary: str
    actions: tuple[ProposedAction, ...]
    errors: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class ApprovalCommand:
    publish: bool
    ref: MrRef
    items: tuple[int, ...]
    version: int | None = None


@dataclass(frozen=True)
class ChatAnswer:
    """The agent's answer in a conversation about a review.

    ``draft`` is set only when the answer carries a new actions block: a
    revised draft replacing the current one. ``decision`` is the agent's
    reading of the human's message as a publish or cancel request.
    """

    text: str
    draft: ReviewDraft | None = None
    decision: ApprovalCommand | None = None
    draft_iid: int | None = None


def parse_draft(answer: str) -> ReviewDraft:
    """Split an agent answer into its human summary and its proposed actions.

    A missing or broken block yields no actions rather than an exception: the
    summary still reaches the human, who can see that nothing is publishable.
    """
    matches = list(_FENCE_RE.finditer(answer or ""))
    if not matches:
        return ReviewDraft(summary=(answer or "").strip(), actions=())
    block = matches[-1]
    summary = (answer[: block.start()] + answer[block.end():]).strip()
    try:
        data: object = json.loads(block.group("body"))
    except json.JSONDecodeError as exc:
        return ReviewDraft(summary=summary, actions=(), errors=(f"блок действий не JSON: {exc}",))

    mapping = _as_mapping(data)
    raw_actions = mapping.get("actions") if mapping is not None else data
    if not isinstance(raw_actions, list):
        return ReviewDraft(summary=summary, actions=(), errors=("в блоке нет списка actions",))

    actions: list[ProposedAction] = []
    errors: list[str] = []
    for index, raw in enumerate(cast("list[object]", raw_actions), start=1):
        action, error = _parse_action(raw)
        if action is not None:
            actions.append(action)
        else:
            errors.append(f"действие {index}: {error}")
    return ReviewDraft(summary=summary, actions=tuple(actions), errors=tuple(errors))


def parse_command(text: str) -> ApprovalCommand | None:
    """Recognise «публикуй motors!6308», «публикуй motors!6308/2 1,3», «отмена motors!6308».

    Without a project («публикуй !6308») the project of the result is empty:
    the caller must refuse it, since MR numbers repeat between projects.
    """
    match = _COMMAND_RE.match(text or "")
    if match is None:
        return None
    items = tuple(int(item) for item in re.findall(r"\d+", match.group("items") or ""))
    version = match.group("version")
    return ApprovalCommand(
        publish=match.group("verb").casefold() in _PUBLISH_VERBS,
        ref=MrRef(match.group("project") or "", int(match.group("iid"))),
        items=items,
        version=int(version) if version else None,
    )


def parse_reply_command(text: str, ref: MrRef, version: int | None) -> ApprovalCommand | None:
    """Recognise «публикуй», «публикуй 1,3», «отмена» sent as a reply to a draft message."""
    match = _REPLY_RE.match(text or "")
    if match is None:
        return None
    items = tuple(int(item) for item in re.findall(r"\d+", match.group("items") or ""))
    return ApprovalCommand(
        publish=match.group("verb").casefold() in _PUBLISH_VERBS,
        ref=ref,
        items=items,
        version=version,
    )


def parse_bare_command(text: str) -> tuple[bool, tuple[int, ...]] | None:
    """Recognise «публикуй», «публикуй 1,3», «отмена» naming no draft: ``(publish, items)``."""
    match = _REPLY_RE.match(text or "")
    if match is None:
        return None
    items = tuple(int(item) for item in re.findall(r"\d+", match.group("items") or ""))
    return match.group("verb").casefold() in _PUBLISH_VERBS, items


def parse_chat_answer(answer: str, project: str, iid: int | None) -> ChatAnswer:
    """Split a conversation answer into its text, a revised draft and a decision."""
    text = answer or ""
    decision: ApprovalCommand | None = None
    decisions = list(_DECISION_RE.finditer(text))
    if decisions:
        decision = _parse_decision(decisions[-1].group("body"), project, iid)
        for match in reversed(decisions):
            text = text[: match.start()] + text[match.end():]
    draft: ReviewDraft | None = None
    draft_iid: int | None = None
    fences = list(_FENCE_RE.finditer(text))
    if fences:
        try:
            block: object = json.loads(fences[-1].group("body"))
        except json.JSONDecodeError:
            block = None
        mapping = _as_mapping(block)
        draft_iid = _int(mapping.get("iid")) if mapping is not None else None
        draft = parse_draft(text)
        last = fences[-1]
        text = text[: last.start()] + DRAFT_FOLLOWS + text[last.end():]
        text = re.sub(r"\n{3,}", "\n\n", text)
    return ChatAnswer(text=text.strip(), draft=draft, decision=decision, draft_iid=draft_iid)


def _parse_decision(body: str, project: str, iid: int | None) -> ApprovalCommand | None:
    try:
        data: object = json.loads(body)
    except json.JSONDecodeError:
        return None
    mapping = _as_mapping(data)
    if mapping is None:
        return None
    kind = mapping.get("decision")
    if kind not in ("publish", "cancel"):
        return None
    target = _int(mapping.get("iid")) or iid
    if target is None:
        return None
    raw_items = mapping.get("items")
    items = tuple(
        number
        for number in (_int(item) for item in cast("list[object]", raw_items))
        if number is not None
    ) if isinstance(raw_items, list) else ()
    return ApprovalCommand(
        publish=kind == "publish",
        ref=MrRef(project, target),
        items=items,
        version=_int(mapping.get("version")),
    )


_CODE_RE = re.compile(r"```.*?```|`[^`\n]*`|https?://\S+", re.DOTALL)
_CYRILLIC_RE = re.compile(r"[а-яёіїєґ]", re.IGNORECASE)
_LATIN_RE = re.compile(r"[a-z]", re.IGNORECASE)


def written_in_english(text: str) -> bool:
    """Whether prose meant for a Russian reader came out in English (code and links aside)."""
    prose = _CODE_RE.sub(" ", text or "")
    latin = len(_LATIN_RE.findall(prose))
    cyrillic = len(_CYRILLIC_RE.findall(prose))
    return latin >= 80 and latin > 2 * cyrillic


def split_json_block(answer: str, fence: str) -> tuple[dict[str, Any] | None, str]:
    """The object in the last block fenced as *fence*, and the answer without such blocks."""
    regex = re.compile(r"```" + re.escape(fence) + r"[ \t]*\r?\n(?P<body>.*?)\r?\n```", re.DOTALL)
    matches = list(regex.finditer(answer))
    if not matches:
        return None, answer
    try:
        data: object = json.loads(matches[-1].group("body"))
    except json.JSONDecodeError:
        data = None
    return _as_mapping(data), regex.sub("", answer).strip()


def extract_media(text: str) -> tuple[str, list[str]]:
    """Split off the ``MEDIA:/path`` lines that name files to send to the chat."""
    paths = [match.group("path").strip("`\"' ") for match in _MEDIA_RE.finditer(text)]
    return re.sub(r"\n{3,}", "\n\n", _MEDIA_RE.sub("", text)).strip(), list(dict.fromkeys(paths))


def render_chat(name: str | None, text: str) -> list[str]:
    """A conversation answer, marked with its MR so parallel talks stay apart."""
    prefix = f"{name} · " if name is not None else ""
    return _chunk(prefix + (text or "(пустой ответ)"))


def render_draft(
    ref: MrRef,
    title: str,
    draft: ReviewDraft,
    *,
    web_url: str = "",
    version: int = 1,
    task: str = "",
    name: str = "",
) -> list[str]:
    """Render a draft as Telegram messages, each within the message size limit.

    ``name`` is how people read the MR; the command to type keeps the short *ref*.
    """
    name = name or str(ref)
    header = f"{name} {title}".strip()
    if web_url:
        header += f"\n{web_url}"
    if task:
        header += f"\n{task}"
    header += f"\nЧерновик {name}/{version}"
    parts = [header, draft.summary or "(без пояснений)"]
    for number, action in enumerate(draft.actions, start=1):
        text = f"{number}. [{action.label()}]"
        if action.body:
            text += f"\n{action.body}"
        parts.append(text)
    if draft.errors:
        parts.append("Не разобрано:\n" + "\n".join(draft.errors))
    if draft.actions:
        parts.append(
            "Ответьте на это сообщение: «публикуй» (всё), «публикуй 1,3» (выборочно) или «отмена». "
            f"Или командой: «публикуй {ref}/{version}»."
        )
    else:
        parts.append("Публиковать нечего.")
    return _chunk("\n\n".join(parts))


def render_notice(name: str, title: str, text: str, *, task: str = "") -> list[str]:
    header = f"{name} {title}".strip() + (f"\n{task}" if task else "")
    return _chunk(header + "\n\n" + text)


def _parse_action(raw: object) -> tuple[ProposedAction | None, str]:
    item = _as_mapping(raw)
    if item is None:
        return None, "не объект"
    kind = item.get("type")
    if kind not in _ACTION_TYPES:
        return None, f"неизвестный type {kind!r}"
    body = item.get("body")
    body = body.strip() if isinstance(body, str) else ""
    if kind != "approve" and not body:
        return None, "пустой body"
    if kind == "discussion":
        path = item.get("path")
        line = _int(item.get("line"))
        old_line = _int(item.get("old_line"))
        if not isinstance(path, str) or not path or (line is None and old_line is None):
            return None, "для инлайн-комментария нужны path и line"
        return ProposedAction("discussion", body, path=path, line=line, old_line=old_line), ""
    if kind == "reply":
        discussion_id = item.get("discussion_id")
        if not isinstance(discussion_id, str) or not discussion_id:
            return None, "для ответа нужен discussion_id"
        awaits_author = item.get("awaits_author") is not False
        return ProposedAction("reply", body, discussion_id=discussion_id, awaits_author=awaits_author), ""
    if kind == "approve":
        return ProposedAction("approve"), ""
    return ProposedAction("note", body), ""


def _chunk(text: str) -> list[str]:
    chunks: list[str] = []
    current = ""
    for paragraph in text.split("\n\n"):
        candidate = f"{current}\n\n{paragraph}" if current else paragraph
        if len(candidate) <= TELEGRAM_LIMIT:
            current = candidate
            continue
        if current:
            chunks.append(current)
        while len(paragraph) > TELEGRAM_LIMIT:
            chunks.append(paragraph[:TELEGRAM_LIMIT])
            paragraph = paragraph[TELEGRAM_LIMIT:]
        current = paragraph
    if current:
        chunks.append(current)
    return chunks


def _as_mapping(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    mapping = cast("Mapping[Any, Any]", value)
    return {str(key): item for key, item in mapping.items()}


def _int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip()) or None
    return None
