"""GitLab review channel.

Flow:

1. A GitLab webhook arrives; :mod:`events` drops anything that can never
   concern the reviewer.
2. Activity is debounced per MR and queued; thread replies that arrive while
   the MR is quiet for ``threadDebounceSeconds`` are checked in one run.
   Projects are served side by side, the work of one project one item at a
   time, so two reviews never share a repository clone.
3. Before a run, live GitLab state is checked in code: the MR is open, not a
   draft, not authored by the reviewer unless ``reviewOwnMergeRequests`` is on;
   a note passes :mod:`triage`; the MR is within its hourly run budget, else
   the run waits until the budget frees up. An approval of the reviewer's own
   MR is never drafted nor published.
4. The agent reviews in draft mode and answers with proposed actions.
5. The draft goes to the Telegram chat of its project. Only an explicit «публикуй» from its
   approver makes the channel post to GitLab — as a reply to the draft, with
   its number, or bare when exactly one draft is waiting — and only if the
   branch has not moved since the review. A review that runs out of time is
   stopped, and an answer that arrives after that is not turned into a draft.
6. Any other message from the approver is a conversation. It continues the
   Claude session of the review it is about (the one replied to, or the only
   waiting draft), so the agent remembers what it read; every new review
   starts a new session. The agent may answer, revise the draft, or ask for a
   publication or a cancellation, which the channel then performs on the draft
   the human was shown, if the branch has not moved. Every review, draft, decision and message is kept in an archive the
   agent can consult when asked about an earlier review.
9. After a restart, and on «проверь новые», open MRs updated within
   ``catchUpDays`` that have no finished review of their current commit are
   queued, so webhooks lost while the reviewer was down, or reviews cut short
   by a restart, are not lost for good.
8. With ``vpnControl`` set, the channel watches the VPN container that gives
   access to Jira (:mod:`vpn`): it asks in Telegram for the authenticator code
   when the VPN waits for one and passes on the six digits sent back.
7. The agent may also note what it learned about the developers involved. The
   notes are kept as evidence; once a day each developer's profile is
   consolidated from it and from their own messages in the reviewer's threads
   (:mod:`people`), and the profile comes back in the next prompt about them.

One channel serves every project of the config. An MR is named by its project
and number (:mod:`refs`); its run starts in the project's clone, and whoever
writes from a chat sees and decides only about the projects of that chat. What
concerns the whole reviewer (VPN, profiles) goes to the owner's chat.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import threading
import uuid
from collections import Counter
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

from nanobot.bus.events import InboundMessage, OutboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.channels.base import BaseChannel
from nanobot.channels.gitlab_review.checks import Signal, extract_verdicts, find_signals
from nanobot.channels.gitlab_review.config import GitLabReviewConfig, GitLabReviewProject
from nanobot.channels.gitlab_review.descriptors import stale_descriptors
from nanobot.channels.gitlab_review.events import ReviewCandidate, is_draft, parse_event
from nanobot.channels.gitlab_review.gitlab_api import GitLabApi, GitLabApiError
from nanobot.channels.gitlab_review.lessons import (
    Lesson,
    MatchedLesson,
    load_lessons,
    render_lessons,
    select_lessons,
)
from nanobot.channels.gitlab_review.localization import localization_faults
from nanobot.channels.gitlab_review.mcp_client import McpServer
from nanobot.channels.gitlab_review.people import (
    PeopleStore,
    PersonNote,
    accept_notes,
    extract_people,
    mentioned_usernames,
    parse_profile,
)
from nanobot.channels.gitlab_review.prompts import (
    RUSSIAN_RETRY,
    chat_prompt,
    check_rules,
    descriptor_rules,
    dream_prompt,
    localization_rules,
    recheck_prompt,
    replies_prompt,
    reply_prompt,
    review_prompt,
)
from nanobot.channels.gitlab_review.proposals import (
    ApprovalCommand,
    ChatAnswer,
    ProposedAction,
    ReviewDraft,
    extract_media,
    parse_bare_command,
    parse_chat_answer,
    parse_command,
    parse_draft,
    parse_reply_command,
    render_chat,
    render_draft,
    render_notice,
    written_in_english,
)
from nanobot.channels.gitlab_review.refs import PROJECT_NAME, MrRef
from nanobot.channels.gitlab_review.relevance import JevScorer
from nanobot.channels.gitlab_review.reverts import (
    Net,
    is_exact_revert,
    label,
    net_from_changes,
    net_from_raw,
    reverted_refs,
)
from nanobot.channels.gitlab_review.state import GitLabReviewStateStore, ReviewRecord
from nanobot.channels.gitlab_review.tasks import TaskLookup, find_task_keys
from nanobot.channels.gitlab_review.telegram_api import (
    TelegramApi,
    TelegramApiError,
    TelegramMessage,
)
from nanobot.channels.gitlab_review.triage import by_reviewer, triage_thread
from nanobot.channels.gitlab_review.vpn import asks_reconnect, verification_code, vpn_request
from nanobot.config.paths import get_runtime_subdir
from nanobot.events import ResponseSourceEvent
from nanobot.providers.claude_cli_provider import SESSION_METADATA_KEY

MAX_WEBHOOK_BYTES = 1024 * 1024
TELEGRAM_OFFSET_KEY = "telegram_offset"
POLL_RETRY_S = 5.0
SOCKET_TIMEOUT_S = 30.0
STOP_COMMAND = "/stop"
MAX_TASKS = 5
ARCHIVE_LIMIT = 5
ARCHIVE_ENTRY_CHARS = 6000
TYPING_INTERVAL_S = 4.0
_MR_REF_RE = re.compile(rf"({PROJECT_NAME})?!(\d+)")
_CATCH_UP_RE = re.compile(r"^\s*(?:проверь|проверить|check)\s+(?:новые|все|new)(?:\s+(?:mr|мр|ревью))?\s*$", re.IGNORECASE)
_REVIEW_REQUEST_RE = re.compile(
    rf"^\s*(?:проверь|отревьюй|ревью|review)\s+(?:({PROJECT_NAME})?\s*!)?(\d+)\s*$", re.IGNORECASE
)
_REVIEW_ARGUMENT_RE = re.compile(rf"\s*(?:({PROJECT_NAME})?\s*!)?(\d+)\s*")
_SLASH_RE = re.compile(r"^\s*/([a-z_]+)(?:@\w+)?(?:\s+(.*?))?\s*$", re.IGNORECASE | re.DOTALL)
BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("queue", "Найти MR без ревью и поставить в очередь"),
    ("review", "Ревью MR: /review проект!6386"),
    ("drafts", "Черновики, ждущие решения"),
    ("state", "VPN, очередь, автопубликация и автоапрув"),
    ("vpn", "Переподключить VPN"),
)
STATE_FILE = "projects.sqlite3"
SINGLE_PROJECT_STATE_FILE = "state.sqlite3"
_NO_PROJECTS = "За этим чатом не закреплён ни один проект."
EXCERPT_CHARS = 16000
MAX_SIGNALS = 6
CHECK_TRIAL = 10
CHECK_WORTH = 0.3
CONTINUE_WINDOW = timedelta(hours=12)
_TIED_TO_CODE = frozenset({"discussion", "approve"})
_REMARKS = frozenset({"discussion", "note"})
DREAM_CURSOR_KEY = "people_dream_cursor"
DREAM_MR_LIMIT = 30
DREAM_MESSAGES = 15
DREAM_MESSAGE_CHARS = 500


class GitLabWebhookError(ValueError):
    """A webhook that must be rejected with a specific status code."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


@dataclass
class _PendingRun:
    future: asyncio.Future[None]
    head_sha: str
    title: str
    web_url: str
    own: bool = False
    task: str = ""
    kind: str = "review"
    review_id: int | None = None
    project: str = ""
    ref: MrRef | None = None
    user_text: str = ""
    authors: tuple[str, ...] = ()
    session: str = ""
    retried: bool = False
    signals: tuple[Signal, ...] = ()
    awaited: bool = False


@dataclass(frozen=True)
class _CatchUpRequest:
    """Look for open MRs whose current commit has not been reviewed."""

    projects: tuple[str, ...]
    asked: bool = False


@dataclass(frozen=True)
class _DreamRequest:
    """Time to consolidate the developer profiles."""


@dataclass(frozen=True)
class _ChatRequest:
    """A message from the approver that is not a command."""

    text: str
    chat_id: str
    projects: tuple[str, ...]
    reply_to: int | None = None


def _only_approve(draft: ReviewDraft) -> bool:
    """A draft whose sole proposal is the approval: no remark, question or reply."""
    return not draft.errors and len(draft.actions) == 1 and draft.actions[0].type == "approve"


def _notes(discussion: dict[str, Any]) -> list[dict[str, Any]]:
    notes = discussion.get("notes")
    if not isinstance(notes, list):
        return []
    return [cast("dict[str, Any]", note) for note in cast("list[object]", notes) if isinstance(note, dict)]


def _unresolved(discussion: dict[str, Any]) -> bool:
    return any(note.get("resolvable") and not note.get("resolved") for note in _notes(discussion))


def _check_bot_commands() -> None:
    """Refuse to start when a menu command would shadow a built-in nanobot command such as /new."""
    from nanobot.command.application import register_builtin_commands
    from nanobot.command.router import CommandRouter

    router = CommandRouter()
    register_builtin_commands(router)
    taken = [name for name, _ in BOT_COMMANDS if router.command_name(f"/{name}") is not None]
    if taken:
        raise RuntimeError("GitLab review commands clash with nanobot commands: " + ", ".join(f"/{n}" for n in taken))


def _resolved(discussion: dict[str, Any]) -> bool:
    """A resolvable thread somebody closed; a reply alone does not reopen it in GitLab."""
    return any(note.get("resolvable") for note in _notes(discussion)) and not _unresolved(discussion)


@dataclass
class _MergeRequestInfo:
    ref: MrRef
    title: str
    web_url: str
    head_sha: str
    author: str | None
    open: bool
    draft: bool
    diff_refs: dict[str, Any] = field(default_factory=dict)
    description: str = ""
    state: str = "opened"
    has_conflicts: bool = False

    @property
    def state_label(self) -> str:
        return {"merged": "смёржен", "closed": "закрыт", "locked": "заблокирован"}.get(self.state, self.state)


class GitLabReviewChannel(BaseChannel):
    """Draft reviews of merge requests and publish them on approval."""

    name = "gitlab_review"
    display_name = "GitLab Review"

    def __init__(
        self,
        config: Any,
        bus: MessageBus,
        *,
        state_path: Path | None = None,
        gitlab_apis: dict[str, GitLabApi] | None = None,
        telegram_api: TelegramApi | None = None,
        task_lookup: TaskLookup | None = None,
        relevance: JevScorer | None = None,
    ) -> None:
        if isinstance(config, dict):
            config = GitLabReviewConfig.model_validate(config)
        super().__init__(config, bus)
        self.config: GitLabReviewConfig = config
        state_path = state_path or get_runtime_subdir("gitlab_review") / STATE_FILE
        self._state = GitLabReviewStateStore(state_path)
        self._import_single_project(state_path.with_name(SINGLE_PROJECT_STATE_FILE))
        self._gitlab: dict[str, GitLabApi] = dict(gitlab_apis or {})
        self._telegram = telegram_api
        self._task_lookup = task_lookup
        self._relevance = relevance
        people_path = self.config.people_dir.strip()
        self._people = PeopleStore(Path(people_path).expanduser()) if people_path else None
        self._server: _ReusableThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue[ReviewCandidate | _ChatRequest | _DreamRequest | _CatchUpRequest] | None = None
        self._timers: dict[tuple[MrRef, str], asyncio.TimerHandle] = {}
        self._deferred: dict[tuple[MrRef, str], asyncio.TimerHandle] = {}
        self._answered_threads: dict[MrRef, list[str]] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._pending: dict[str, _PendingRun] = {}
        self._turns = {project.name: asyncio.Lock() for project in self.config.projects}
        self._waiting: Counter[str] = Counter()
        self._items: set[asyncio.Task[None]] = set()
        self._dream_report: list[str] = []
        self._vpn_reported: set[str] = set()
        self._vpn_down_since: float | None = None

    def _import_single_project(self, source: Path) -> None:
        """Take over the records of the reviewer's single-project time, once, for the first project."""
        if not self.config.projects or not source.exists() or not self._state.is_empty():
            return
        project = self.config.projects[0]
        self._state.import_single_project(source, project.name, project.telegram_chat_id)
        self.logger.info("records of {} imported for project {}", source, project.name)

    def _chat(self, project: str) -> str:
        """The Telegram chat that decides about *project*."""
        return self.config.project(project).telegram_chat_id

    def _label(self, ref: MrRef) -> str:
        """How messages name an MR: ``Astana Motors !6308``, or ``motors!6308`` without a display name."""
        display = self.config.project(ref.project).display_name
        return f"{display} !{ref.iid}" if display else str(ref)

    def _short_names(self, text: str, projects: tuple[str, ...]) -> str:
        """*text* with ``Astana Motors !6308`` turned into ``motors!6308``, as commands are written."""
        shown = {
            project.display_name.casefold(): project.name
            for project in map(self.config.project, projects) if project.display_name
        }
        if not shown:
            return text
        names = "|".join(re.escape(name) for name in sorted(shown, key=len, reverse=True))
        return re.sub(
            rf"(?<!\w)({names})\s*!(?=\d)", lambda match: f"{shown[match.group(1).casefold()]}!", text, flags=re.IGNORECASE
        )

    async def start(self) -> None:
        self.config.validate_runtime()
        _check_bot_commands()
        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue()
        gitlab = McpServer("gitlab", self.config.gitlab_mcp_command)
        for project in self.config.projects:
            self._gitlab.setdefault(project.name, GitLabApi(gitlab, project.path))
        if self._telegram is None:
            self._telegram = TelegramApi(self.config.telegram_bot_token)
        try:
            await self._telegram.set_commands(list(BOT_COMMANDS))
        except TelegramApiError as exc:
            self.logger.warning("Telegram command menu not set: {}", exc)
        if self._task_lookup is None:
            clickup = McpServer("clickup", self.config.clickup_mcp_command) if self.config.clickup_mcp_command else None
            self._task_lookup = TaskLookup(clickup=clickup, jira_url=self.config.jira_url)
        if self._relevance is None and self.config.jev_api_key:
            self._relevance = JevScorer(self.config.jev_api_key)
        try:
            self._server = _ReusableThreadingHTTPServer(
                (self.config.host, self.config.port), self._make_handler()
            )
        except OSError:
            await self._close_clients()
            raise
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="nanobot-gitlab-review", daemon=True
        )
        self._thread.start()
        self._tasks = [
            asyncio.create_task(self._worker(), name="gitlab-review-worker"),
            asyncio.create_task(self._poll_telegram(), name="gitlab-review-telegram"),
        ]
        if self._people is not None:
            self._tasks.append(asyncio.create_task(self._dream_clock(), name="gitlab-review-dream"))
        if self.config.vpn_control:
            self._tasks.append(asyncio.create_task(self._watch_vpn(), name="gitlab-review-vpn"))
        if self.config.catch_up_days > 0:
            self._queue.put_nowait(_CatchUpRequest(tuple(project.name for project in self.config.projects)))
        self._running = True
        self.logger.info(
            "GitLab review webhook listening on {}:{}{} for {}",
            self.config.host,
            self.config.port,
            self.config.webhook_path,
            ", ".join(project.path for project in self.config.projects),
        )

    async def stop(self) -> None:
        self._running = False
        for timer in (*self._timers.values(), *self._deferred.values()):
            timer.cancel()
        self._timers.clear()
        self._deferred.clear()
        tasks, self._tasks, self._items = [*self._tasks, *self._items], [], set()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for pending in self._pending.values():
            if not pending.future.done():
                pending.future.cancel()
        self._pending.clear()
        server, self._server = self._server, None
        if server is not None:
            await asyncio.to_thread(server.shutdown)
            server.server_close()
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive():
            await asyncio.to_thread(thread.join, 2.0)
        await self._close_clients()
        self._loop = None

    async def _close_clients(self) -> None:
        for client in (*self._gitlab.values(), self._telegram, self._task_lookup, self._relevance):
            if client is not None:
                await client.aclose()

    async def send(self, msg: OutboundMessage) -> None:
        """Receive the agent's answer and forward it as a draft or a conversation reply."""
        if msg.event is not None and not isinstance(msg.event, ResponseSourceEvent):
            return
        if not msg.content.strip():
            return
        pending = self._pending.get(msg.chat_id)
        notes, content = extract_people(msg.content)
        if pending is None:
            ref = self.config.ref_from_chat_id(msg.chat_id)
            if ref is None:
                return
            self.logger.warning("MR {}: answer arrived with no review waiting, dropped", ref)
            await self._tell_safe(
                self._chat(ref.project),
                render_notice(
                    self._label(ref), "", "Ответ ревью пришёл после таймаута; черновик не сохранён."
                )
            )
            return
        if pending.kind != "dream" and not pending.retried and written_in_english(
            parse_draft(extract_media(content)[0]).summary
        ):
            pending.retried = True
            self.logger.info("{}: answer came in English, asking for it in Russian", msg.chat_id)
            await self.bus.publish_inbound(
                InboundMessage(
                    channel=self.name,
                    sender_id="gitlab-review",
                    chat_id=msg.chat_id,
                    content=RUSSIAN_RETRY,
                    timestamp=datetime.now(),
                    metadata=self._session_metadata(pending, resume=True),
                )
            )
            return
        try:
            if pending.kind == "dream":
                await self._deliver_profile(msg.content, pending)
            elif pending.kind == "chat":
                await self._deliver_chat(content, pending)
            else:
                assert pending.ref is not None
                content = self._file_verdicts(pending.ref, content, pending)
                await self._deliver_draft(pending.ref, content, pending)
            await self._file_people(notes, pending)
        finally:
            if not pending.future.done():
                pending.future.set_result(None)

    def _file_verdicts(self, ref: MrRef, answer: str, pending: _PendingRun) -> str:
        """Keep what the reviewer said about each signal; return the answer without that block."""
        verdicts, text = extract_verdicts(answer, pending.signals)
        for verdict in verdicts:
            self._state.add_check_verdict(
                ref, verdict.signal.check.name, verdict.signal.place, verdict.signal.confidence,
                confirmed=verdict.confirmed, why=verdict.why,
            )
        if pending.signals and pending.review_id is not None:
            lines = [
                f"- {'confirmed' if verdict.confirmed else 'dismissed'}: {verdict.signal.check.check} — "
                f"{verdict.signal.place}: {verdict.why}"
                for verdict in verdicts
            ]
            unanswered = len(pending.signals) - len(verdicts)
            if unanswered:
                lines.append(f"- without an answer: {unanswered}")
            self._state.add_event(pending.review_id, "system", "Signals of the requirements:\n" + "\n".join(lines))
        return text

    async def _file_people(self, notes: list[PersonNote], pending: _PendingRun) -> None:
        """File what the agent noted about the developers of this work, after the guards."""
        if self._people is None or not notes:
            return
        kept, refused = accept_notes(notes, pending.authors)
        if refused:
            self.logger.warning("people notes refused: {}", "; ".join(refused))
        if not kept:
            return
        for note in kept:
            self._state.add_evidence(
                note.username, pending.project, pending.ref.iid if pending.ref is not None else None, note.text
            )
        self.logger.info("people: {} notes kept as evidence", len(kept))
        if pending.review_id is not None:
            self._state.add_event(
                pending.review_id,
                "system",
                "Evidence for profiles:\n" + "\n".join(f"- {note.username}: {note.text}" for note in kept),
            )

    async def catch_up(self, *, projects: tuple[str, ...] | None = None, asked: bool = False) -> None:
        """Queue reviews for open MRs whose current commit has no finished review."""
        days = self.config.catch_up_days or 3
        lead = "Нашёл MR без ревью текущей версии" if asked else "После перезапуска нашёл MR без ревью"
        clean: list[GitLabReviewProject] = []
        for project in self.config.projects:
            if projects is not None and project.name not in projects:
                continue
            chat = project.telegram_chat_id
            try:
                found = await self._queue_unreviewed(project, days)
            except Exception as exc:
                self.logger.exception("{}: catch-up failed", project.name)
                if asked:
                    await self._tell_safe(chat, [f"{project.title}: проверка новых MR не удалась: {exc}"])
                continue
            if found:
                await self._tell_safe(chat, [f"{lead} (за {days} дн.), ставлю в очередь:\n" + "\n".join(found)])
            else:
                clean.append(project)
        if asked and clean:
            names = ", ".join(project.title for project in clean)
            await self._tell_safe(
                clean[0].telegram_chat_id, [f"{names}: открытых MR без ревью за последние {days} дн. нет."]
            )

    async def _queue_unreviewed(self, project: GitLabReviewProject, days: int) -> list[str]:
        """Queue the project's open MRs not reviewed at their current commit; return a line for each."""
        assert self._queue is not None
        since = (datetime.now().astimezone() - timedelta(days=days)).isoformat(timespec="seconds")
        found: list[str] = []
        for mr in await self._gitlab[project.name].list_open_merge_requests(since):
            iid, sha = mr.get("iid"), str(mr.get("sha") or "")
            if not isinstance(iid, int) or not sha or is_draft(mr) or iid in project.manual_only:
                continue
            author = mr.get("author")
            username = cast("dict[str, Any]", author).get("username") if isinstance(author, dict) else None
            own = self.config.is_reviewer(username if isinstance(username, str) else None)
            if own and not self.config.review_own_merge_requests:
                continue
            ref = MrRef(project.name, iid)
            if self._state.reviewed_head(ref, sha):
                continue
            self._queue.put_nowait(ReviewCandidate(kind="merge_request", ref=ref))
            found.append(f"{self._label(ref)} {str(mr.get('title') or '')[:70]}".rstrip())
        return found

    async def _watch_vpn(self) -> None:
        """Say once per outage that the Jira VPN waits for a code or is down; reconnect a dead one quietly."""
        assert self._loop is not None
        while True:
            status = await vpn_request(self.config.vpn_control, "status")
            now = self._loop.time()
            if status == "ok":
                self._vpn_reported.clear()
                self._vpn_down_since = None
            elif status == "needs_code":
                self._vpn_down_since = None
                if status not in self._vpn_reported:
                    self._vpn_reported.add(status)
                    await self._tell_safe(self.config.telegram_chat_id, [
                        "Kerio VPN ждёт код подтверждения — без него Jira недоступна. "
                        "Пришлите 6 цифр из приложения-аутентификатора. Больше напоминать не буду."
                    ])
            elif status == "jira_down":
                self._vpn_down_since = None
                if status not in self._vpn_reported:
                    self._vpn_reported.add(status)
                    await self._tell_safe(self.config.telegram_chat_id, ["Jira не отвечает (отказ соединения)"])
            else:
                self._vpn_down_since = self._vpn_down_since or now
                if now - self._vpn_down_since >= self.config.vpn_reconnect_after_s:
                    self._vpn_down_since = now
                    reconnected = await vpn_request(self.config.vpn_control, "reconnect") == "ok"
                    if "down" not in self._vpn_reported:
                        self._vpn_reported.add("down")
                        await self._tell_safe(self.config.telegram_chat_id, [
                            "Kerio VPN не подключён — Jira недоступна. "
                            + ("Переподключаю сам и дальше буду пробовать молча."
                               if reconnected else "Переподключить не удалось: контейнер VPN не отвечает.")
                        ])
            await asyncio.sleep(self.config.vpn_check_interval_s)

    async def _reconnect_vpn(self, why: str) -> None:
        answer = await vpn_request(self.config.vpn_control, "reconnect")
        if answer == "ok":
            await self._tell_safe(self.config.telegram_chat_id, [f"Kerio VPN: переподключаю ({why})."])
        else:
            await self._tell_safe(self.config.telegram_chat_id, [f"Kerio VPN не отвечает, переподключить не удалось ({why})."])

    async def _submit_vpn_code(self, code: str) -> None:
        answer = await vpn_request(self.config.vpn_control, f"code {code}")
        if answer == "ok":
            await self._tell(self.config.telegram_chat_id, ["Kerio VPN: код принят, Jira доступна."])
        elif answer == "down":
            await self._tell(self.config.telegram_chat_id, ["Kerio VPN не отвечает — код не передан."])
        else:
            await self._tell(self.config.telegram_chat_id, [f"Kerio VPN: код не принят ({answer.removeprefix('error: ')}). Пришлите новый."])

    async def _dream_clock(self) -> None:
        """Queue the profile consolidation daily at ``peopleDreamHour``, and once at first start."""
        assert self._queue is not None
        if self._state.get_value(DREAM_CURSOR_KEY) is None:
            self._queue.put_nowait(_DreamRequest())
        while True:
            now = datetime.now()
            due = now.replace(hour=self.config.people_dream_hour, minute=0, second=0, microsecond=0)
            if due <= now:
                due += timedelta(days=1)
            await asyncio.sleep((due - now).total_seconds())
            self._queue.put_nowait(_DreamRequest())

    async def dream(self) -> None:
        """Consolidate the profile of every developer with something new since the last time."""
        if self._people is None:
            return
        assert self._loop is not None
        now = datetime.now()
        stored = self._state.get_value(DREAM_CURSOR_KEY)
        history = now - timedelta(days=self.config.people_history_days)
        since = datetime.fromisoformat(stored) if stored else history
        messages = await self._thread_messages(history)
        fresh = {
            name
            for name, items in messages.items()
            if any(item[0] >= since.isoformat(timespec="seconds") for item in items)
        }
        candidates = sorted(
            {*self._state.evidence_users(since), *fresh},
            key=str.casefold,
        )
        self._dream_report = []
        for username in candidates:
            if not self.config.may_profile(username):
                continue
            evidence = [
                f"- {day} {ref}: {text}" if ref is not None else f"- {day}: {text}"
                for day, ref, text in self._state.evidence_for(username, history)
            ]
            own = [
                f"- {at[:10]} {ref}: {body}"
                for at, ref, body in messages.get(username, [])[-DREAM_MESSAGES:]
            ]
            if not evidence and not own:
                continue
            prompt = dream_prompt(
                username,
                profile=self._people.read(username),
                evidence=evidence,
                messages=own,
                max_chars=self.config.people_profile_chars,
            )
            pending = _PendingRun(
                self._loop.create_future(), "", "", "", kind="dream", user_text=username
            )
            finished = await self._ask_agent(
                f"{self.config.chat_id}:dream-{username.casefold()}",
                prompt,
                pending,
                session=str(uuid.uuid4()),
            )
            if not finished:
                self._dream_report.append(f"{username}: не уложился во время, профиль прежний")
        self._state.set_value(DREAM_CURSOR_KEY, now.isoformat(timespec="seconds"))
        if self._dream_report:
            await self._tell_safe(self.config.telegram_chat_id, ["Профили разработчиков, ночная сводка:\n\n" + "\n\n".join(self._dream_report)])

    async def _thread_messages(self, since: datetime) -> dict[str, list[tuple[str, MrRef, str]]]:
        """What each developer wrote in the reviewer's threads of recently reviewed MRs."""
        found: dict[str, list[tuple[str, MrRef, str]]] = {}
        for ref in self._state.reviewed_since(since, DREAM_MR_LIMIT):
            known = self.config.find_project(ref.project)
            if known is None or not known.profiles:
                continue
            try:
                discussions = await self._gitlab[ref.project].list_discussions(ref.iid)
            except GitLabApiError as exc:
                self.logger.warning("MR {}: threads unavailable for profiles: {}", ref, exc)
                continue
            for discussion in discussions:
                raw_notes = discussion.get("notes")
                notes = cast("list[dict[str, Any]]", raw_notes if isinstance(raw_notes, list) else [])
                if not notes or not self.config.is_reviewer(_note_author(notes[0])):
                    continue
                for note in notes[1:]:
                    author = _note_author(note)
                    if not author or note.get("system") or self.config.is_reviewer(author):
                        continue
                    body = " ".join(str(note.get("body") or "").split())[:DREAM_MESSAGE_CHARS]
                    found.setdefault(author, []).append((_local_time(note.get("created_at")), ref, body))
        for items in found.values():
            items.sort()
        return found

    async def _deliver_profile(self, answer: str, pending: _PendingRun) -> None:
        """Write a consolidated profile once it passes the guards; note what changed."""
        assert self._people is not None
        username = pending.user_text
        profile, refusal = parse_profile(answer, self.config.people_profile_chars)
        if profile is None:
            self.logger.warning("profile of {} refused: {}", username, refusal)
            self._dream_report.append(f"{username}: профиль не обновлён — {refusal}")
            return
        before = self._people.read(username)
        if before.strip() == profile.strip():
            return
        self._people.write(username, profile)
        old = {line for line in before.splitlines() if line.startswith("- ")}
        new = {line for line in profile.splitlines() if line.startswith("- ")}
        added = [f"+ {line[2:]}" for line in profile.splitlines() if line in new - old]
        removed = [f"− {line[2:]}" for line in before.splitlines() if line in old - new]
        if not added and not removed:
            return
        self._dream_report.append(
            f"{username}: +{len(added)} −{len(removed)}\n" + "\n".join([*added, *removed])
        )

    def _profiled(self, project: str, usernames: list[str]) -> list[str]:
        """The people of this work who may have a profile, without repeats."""
        if self._people is None or not self.config.project(project).profiles:
            return []
        return list(dict.fromkeys(name for name in usernames if self.config.may_profile(name)))

    def _people_for(self, usernames: list[str]) -> str:
        """Profiles of *usernames* for a prompt; never blocks a run on failure."""
        if self._people is None or not usernames:
            return ""
        try:
            stats = {name: self._state.author_stats(name) for name in usernames}
            return self._people.render(usernames, self.config.people_budget_chars, stats)
        except Exception:
            self.logger.exception("people profiles unavailable, continuing without them")
            return ""

    async def _deliver_draft(self, ref: MrRef, answer: str, pending: _PendingRun) -> None:
        draft = parse_draft(answer)
        unparsed = bool(draft.errors)
        if pending.own and any(action.type == "approve" for action in draft.actions):
            draft = ReviewDraft(
                summary=draft.summary,
                actions=tuple(action for action in draft.actions if action.type != "approve"),
                errors=(*draft.errors, "аппрув своего MR снят"),
            )
        project = self.config.project(ref.project)
        approval_tried = bool(project.auto_approve) and _only_approve(draft)
        if approval_tried:
            blocker = await self._approve_unattended(ref, pending)
            if blocker is None:
                await self._report_auto_approval(ref, draft, pending)
                return
            draft = ReviewDraft(
                summary=draft.summary, actions=draft.actions,
                errors=(*draft.errors, f"сам не аппрувлю: {blocker}"),
            )
        await self._send_draft(ref, draft, pending)
        if project.auto_publish and draft.actions and not (pending.own or unparsed or approval_tried):
            await self._publish_unattended(ref)

    async def _publish_unattended(self, ref: MrRef) -> None:
        """Publish the draft just shown, as if the approver answered «публикуй» to it."""
        stored = self._state.load_draft(ref)
        if stored is None:
            return
        await self._tell(self._chat(ref.project), [f"{self._label(ref)}/{stored.version}: публикую сам — включена автопубликация."])
        await self.publish(ApprovalCommand(True, ref, (), stored.version))

    async def _approve_unattended(self, ref: MrRef, pending: _PendingRun) -> str | None:
        """Approve when nothing stands in the way; otherwise say what does."""
        try:
            info = await self._merge_request(ref)
            if not info.open:
                return f"MR уже {info.state_label}"
            if info.draft:
                return "MR в статусе Draft"
            if pending.own or self.config.is_reviewer(info.author):
                return "это ваш MR"
            if info.head_sha != pending.head_sha:
                return f"ветка изменилась после ревью ({pending.head_sha[:10]} → {info.head_sha[:10]})"
            blocker = await self._approval_blocker(info, ())
            if blocker is not None:
                return blocker
            await self._gitlab[ref.project].approve(ref.iid, info.head_sha)
        except GitLabApiError as exc:
            return f"GitLab ответил ошибкой — {exc}"
        return None

    async def _approval_blocker(
        self, info: _MergeRequestInfo, alongside: tuple[ProposedAction, ...]
    ) -> str | None:
        """Why the MR must not be approved now, or ``None``.

        An approval goes out only when the reviewer has nothing left to say:
        no remark in the same draft and no unresolved thread the reviewer
        opened. Other people's threads are theirs to close.
        """
        if info.draft:
            return "MR в статусе Draft"
        if info.has_conflicts:
            return "у MR конфликты"
        if any(action.type in _REMARKS for action in alongside):
            return "в этом же черновике замечание, апрув — после его закрытия"
        open_threads = [
            discussion for discussion in await self._gitlab[info.ref.project].list_discussions(info.ref.iid)
            if _unresolved(discussion) and self._opened_by_reviewer(discussion, info)
        ]
        if open_threads:
            return f"не закрыто ваших тредов: {len(open_threads)}"
        return None

    async def _report_auto_approval(self, ref: MrRef, draft: ReviewDraft, pending: _PendingRun) -> None:
        self._state.delete_draft(ref)
        text = (
            f"{draft.summary or 'Замечаний нет.'}\n\n"
            f"Замечаний нет — апрув поставлен автоматически на {pending.head_sha[:10]}."
        )
        chunks = render_notice(self._label(ref), pending.title, text, task=pending.task)
        message_ids = await self._tell(self._chat(ref.project), chunks)
        if pending.review_id is not None:
            self._state.record_review_messages(pending.review_id, self._chat(ref.project), message_ids)
            self._state.add_event(pending.review_id, "system", "\n\n".join(chunks))
            self._state.add_published(pending.review_id, 1)
            self._state.set_review_status(pending.review_id, "approved automatically")

    async def _send_draft(self, ref: MrRef, draft: ReviewDraft, pending: _PendingRun) -> None:
        """Store a new draft version of this MR, show it, and file it in the archive."""
        version = self._state.next_draft_version(ref)
        if draft.actions:
            self._state.save_draft(ref, pending.head_sha, draft.actions, version)
        else:
            self._state.delete_draft(ref)
        chunks = render_draft(
            ref,
            pending.title,
            draft,
            web_url=pending.web_url,
            version=version,
            task=pending.task,
            name=self._label(ref),
        )
        message_ids = await self._tell(self._chat(ref.project), chunks)
        if draft.actions and message_ids:
            self._state.record_draft_messages(ref, version, self._chat(ref.project), message_ids)
        if pending.review_id is not None:
            self._state.record_review_messages(pending.review_id, self._chat(ref.project), message_ids)
            self._state.add_event(pending.review_id, "reviewer", "\n\n".join(chunks))
            self._state.set_review_status(
                pending.review_id,
                f"draft {ref}/{version} awaiting a decision" if draft.actions else "nothing to publish",
            )

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        channel = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = SOCKET_TIMEOUT_S

            def do_POST(self) -> None:  # noqa: N802
                try:
                    status, body = channel.handle_webhook(self)
                except GitLabWebhookError as exc:
                    status, body = exc.status, str(exc).encode()
                except Exception:  # pragma: no cover
                    channel.logger.exception("GitLab webhook handling failed")
                    status, body = 500, b"internal error"
                self._send(status, body)

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send(self, status: int, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)

        return Handler

    def handle_webhook(self, handler: BaseHTTPRequestHandler) -> tuple[int, bytes]:
        """Validate one delivery and schedule the work it asks for."""
        if handler.path.rstrip("/") != self.config.webhook_path.rstrip("/"):
            raise GitLabWebhookError("not found", status=404)

        raw = self._read_body(handler)
        self._verify_token(handler)
        payload = self._decode(raw)

        candidate = parse_event(
            handler.headers.get("X-Gitlab-Event"),
            payload,
            project_name=self._project_name,
            is_reviewer=self.config.is_reviewer,
        )
        if candidate is None:
            return 200, b'{"ok":true,"ignored":true}'

        delivery_key = self._delivery_key(handler, raw)
        if not self._state.claim(delivery_key):
            return 200, b'{"ok":true,"duplicate":true}'

        loop = self._loop
        if loop is None or not self._running:
            self._state.release(delivery_key)
            raise GitLabWebhookError("channel is not running", status=503)

        loop.call_soon_threadsafe(self._schedule, candidate)
        return 200, b'{"ok":true}'

    def _project_name(self, path: str) -> str | None:
        project = self.config.project_at(path)
        return project.name if project is not None else None

    def _schedule(self, candidate: ReviewCandidate) -> None:
        """Restart the quiet-period timer for this MR, collecting the threads answered meanwhile."""
        key = candidate.debounce_key
        if candidate.kind == "note" and candidate.discussion_id:
            self._remember_threads(candidate.ref, [candidate.discussion_id])
        if key in self._deferred:
            return
        previous = self._timers.pop(key, None)
        if previous is not None:
            previous.cancel()
        if self._loop is None:
            return
        delay = self.config.thread_debounce_seconds if candidate.kind == "note" else self.config.debounce_seconds
        self._timers[key] = self._loop.call_later(delay, self._enqueue, key, candidate)

    def _remember_threads(self, ref: MrRef, discussion_ids: list[str]) -> None:
        threads = self._answered_threads.setdefault(ref, [])
        threads.extend(item for item in discussion_ids if item not in threads)

    def _enqueue(self, key: tuple[MrRef, str], candidate: ReviewCandidate) -> None:
        self._timers.pop(key, None)
        self._deferred.pop(key, None)
        if self._queue is not None:
            self._queue.put_nowait(candidate)

    async def _defer(self, candidate: ReviewCandidate, info: _MergeRequestInfo, threads: list[str]) -> None:
        """Run later, when the MR's hourly budget frees up; say so once."""
        self._remember_threads(info.ref, threads)
        self._state.set_value(f"recheck:{info.ref}", "")
        key = candidate.debounce_key
        if key in self._deferred or self._loop is None:
            return
        at = self._state.run_slot_frees_at(info.ref, self.config.max_runs_per_mr_per_hour)
        delay = max((at - datetime.now()).total_seconds(), 0.0) + 5
        self._deferred[key] = self._loop.call_later(delay, self._enqueue, key, candidate)
        await self._tell(self._chat(info.ref.project), render_notice(
            self._label(info.ref),
            info.title,
            f"Лимит запусков ревью на этот MR за час исчерпан. Проверю в {at:%H:%M}; "
            "что придёт до этого, войдёт в ту же проверку.",
        ))

    async def _worker(self) -> None:
        """Start every item at once; the items of one project wait for each other in their turn."""
        assert self._queue is not None
        while True:
            task = asyncio.create_task(self._handle(await self._queue.get()))
            self._items.add(task)
            task.add_done_callback(self._items.discard)

    def _busy(self, project: str) -> bool:
        return self._turns[project].locked() or self._waiting[project] > 0

    @asynccontextmanager
    async def _turn(self, project: str) -> AsyncGenerator[None]:
        """Work on *project* once everything queued for it before is done."""
        self._waiting[project] += 1
        try:
            await self._turns[project].acquire()
        finally:
            self._waiting[project] -= 1
        try:
            yield
        finally:
            self._turns[project].release()

    async def _handle(self, item: ReviewCandidate | _ChatRequest | _DreamRequest | _CatchUpRequest) -> None:
        assert self._queue is not None
        try:
            if isinstance(item, _CatchUpRequest):
                await self.catch_up(projects=item.projects, asked=item.asked)
            elif isinstance(item, _DreamRequest):
                async with self._turn(self.config.projects[0].name):
                    await self.dream()
            elif isinstance(item, _ChatRequest):
                await self.converse(item)
            else:
                async with self._turn(item.ref.project):
                    await self.process(item)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if isinstance(item, _CatchUpRequest):
                self.logger.exception("catch-up failed")
            elif isinstance(item, _DreamRequest):
                self.logger.exception("profile consolidation failed")
            elif isinstance(item, _ChatRequest):
                self.logger.exception("conversation turn failed")
                await self._tell_safe(item.chat_id, [f"Ответ не получен: {exc}"])
            else:
                self.logger.exception("review of MR {} failed", item.ref)
                await self._tell_safe(
                    self._chat(item.ref.project),
                    render_notice(self._label(item.ref), "", f"Ревью не выполнено: {exc}"),
                )
        finally:
            self._queue.task_done()

    async def process(self, candidate: ReviewCandidate) -> None:
        """Apply the code guards and, if they pass, run one review."""
        if candidate.kind == "closed":
            await self._drop_draft_of_closed(candidate.ref)
            return
        project = self.config.project(candidate.ref.project)
        chat = project.telegram_chat_id
        gitlab = self._gitlab[project.name]
        info = await self._merge_request(candidate.ref)
        if not info.open or info.draft:
            return

        if candidate.kind == "merge_request" and not candidate.requested:
            if info.ref.iid in project.manual_only:
                self.logger.info("MR {}: reviewed only on request", info.ref)
                return
            if self._state.reviewed_head(info.ref, info.head_sha):
                self.logger.info("MR {}: commit {} already reviewed", info.ref, info.head_sha[:10])
                return
            reverted = await self._reverted_by(info.ref)
            if reverted:
                await self._tell(chat, [
                    f"{self._label(info.ref)} — ревёрт {', '.join(reverted)}, ревью пропущено. "
                    f"Проверить всё же: «проверь {info.ref}»."
                ])
                return

        own = self.config.is_reviewer(info.author)
        authors = self._profiled(project.name, [info.author] if info.author else [])
        threads: list[str] = []
        signals: list[Signal] = []
        if candidate.kind == "merge_request":
            if own and not self.config.review_own_merge_requests:
                return
            changes = await self._changes(info.ref)
            signals = await self._signals_for(info, changes)
            prompt = review_prompt(
                info.ref.iid,
                skill=project.skill,
                project=project.path,
                own=own,
                descriptors="" if changes is None or not project.creatio else descriptor_rules(stale_descriptors(changes)),
                localization="" if changes is None or not project.schema_titles else localization_rules(
                    [fault.render() for fault in localization_faults(changes)]
                ),
                checks=check_rules(signals),
                lessons=await self._lessons_for(info, changes),
                people=self._people_for(authors),
                authors=authors,
                attachments_dir=self._folder(self.config.attachments_dir, project.name),
            )
        else:
            assert candidate.discussion_id
            threads = self._answered_threads.pop(info.ref, [])
            if candidate.discussion_id not in threads:
                threads.append(candidate.discussion_id)
            answers: list[tuple[str, str | None, str]] = []
            for discussion_id in threads:
                try:
                    discussion = await gitlab.get_discussion(info.ref.iid, discussion_id)
                except GitLabApiError as exc:
                    if exc.status != 404:
                        raise
                    self.logger.info("MR {}: thread {} was deleted before the check", info.ref, discussion_id)
                    continue
                notes = discussion.get("notes")
                decision = triage_thread(
                    cast("list[dict[str, Any]]", notes if isinstance(notes, list) else []),
                    mr_author=info.author,
                    is_reviewer=self.config.is_reviewer,
                )
                if decision.action == "skip":
                    self.logger.info("MR {}: {}", info.ref, decision.reason)
                elif decision.action in ("notify", "ask"):
                    text = f"{decision.reason}.\nТред {discussion_id}, {decision.note_author}:\n{decision.note_body}"
                    await self._tell(
                        chat, render_notice(self._label(info.ref), info.title, text, task=await self._task_line(info))
                    )
                else:
                    answers.append((discussion_id, decision.note_author, decision.note_body))
            if not answers:
                return
            authors = self._profiled(project.name, [*(author or "" for _, author, _ in answers), info.author or ""])
            answered = await self._all_threads_answered(info)
            if answered == []:
                return
            history = [
                self._state.render_review(review)[:ARCHIVE_ENTRY_CHARS]
                for review in self._state.find_reviews(project.name, [info.ref.iid], [], ARCHIVE_LIMIT)
            ]
            if answered is not None and len(answered) > 1:
                prompt = recheck_prompt(
                    info.ref.iid,
                    answered,
                    skill=project.skill,
                    project=project.path,
                    lessons=await self._lessons_for(info),
                    people=self._people_for(authors),
                    authors=authors,
                    attachments_dir=self._folder(self.config.attachments_dir, project.name),
                    history=history,
                )
            elif len(answers) > 1:
                prompt = replies_prompt(
                    info.ref.iid,
                    answers,
                    skill=project.skill,
                    project=project.path,
                    lessons=await self._lessons_for(info),
                    people=self._people_for(authors),
                    authors=authors,
                    attachments_dir=self._folder(self.config.attachments_dir, project.name),
                    history=history,
                )
            else:
                discussion_id, note_author, note_body = answers[0]
                prompt = reply_prompt(
                    info.ref.iid,
                    discussion_id,
                    note_author,
                    note_body,
                    skill=project.skill,
                    project=project.path,
                    lessons=await self._lessons_for(info),
                    people=self._people_for(authors),
                    authors=authors,
                    attachments_dir=self._folder(self.config.attachments_dir, project.name),
                    history=history,
                )

        if not self._state.try_start_run(info.ref, self.config.max_runs_per_mr_per_hour):
            await self._defer(candidate, info, threads)
            return
        await self._run_agent(
            info,
            prompt,
            own=own,
            kind="review" if candidate.kind == "merge_request" else "thread",
            authors=authors,
            signals=signals,
            awaited=candidate.requested,
        )

    def _by_reviewer(self, note: dict[str, Any], info: _MergeRequestInfo) -> bool:
        return by_reviewer(
            note, own_merge_request=self.config.is_reviewer(info.author), is_reviewer=self.config.is_reviewer
        )

    def _opened_by_reviewer(self, discussion: dict[str, Any], info: _MergeRequestInfo) -> bool:
        notes = _notes(discussion)
        return bool(notes) and self._by_reviewer(notes[0], info)

    async def _all_threads_answered(self, info: _MergeRequestInfo) -> list[str] | None:
        """The reviewer's answered threads when none still waits for an answer.

        ``None`` while some thread of the reviewer is open with the reviewer's
        note last: then only the replied thread is checked. ``[]`` when this
        very state was already rechecked, so replies to several threads at
        once lead to one recheck, not one per thread.
        """
        threads = [
            discussion for discussion in await self._gitlab[info.ref.project].list_discussions(info.ref.iid)
            if self._opened_by_reviewer(discussion, info)
        ]

        def last_by_reviewer(thread: dict[str, Any]) -> bool:
            notes = [note for note in _notes(thread) if not note.get("system")]
            return bool(notes) and self._by_reviewer(notes[-1], info)

        if any(_unresolved(thread) and last_by_reviewer(thread) for thread in threads):
            return None
        answered = [
            str(thread.get("id")) for thread in threads
            if any(not self._by_reviewer(note, info) for note in _notes(thread))
        ]
        if not answered:
            return None
        seen = max((int(note.get("id") or 0) for thread in threads for note in _notes(thread)), default=0)
        mark = f"{info.head_sha}:{seen}"
        key = f"recheck:{info.ref}"
        if self._state.get_value(key) == mark:
            self.logger.info("MR {}: answers in all threads already rechecked", info.ref)
            return []
        self._state.set_value(key, mark)
        return answered

    async def _reverted_by(self, mr: MrRef) -> list[str]:
        """What the MR reverts, when it provably does nothing else; otherwise nothing.

        See :mod:`reverts`: every commit must name what it reverts, and the
        MR's changes must be the exact inverse of it. Anything unverifiable is
        reviewed as usual.
        """
        gitlab = self._gitlab[mr.project]
        try:
            commits = await gitlab.get_commits(mr.iid)
            refs = reverted_refs(str(commit.get("message") or "") for commit in commits)
            if not refs:
                return []
            originals: list[Net | None] = []
            for kind, value in refs:
                if kind == "mr":
                    originals.append(net_from_raw(await gitlab.get_raw_diff(int(value))))
                    continue
                parents = (await gitlab.get_commit(value)).get("parent_ids")
                if not isinstance(parents, list) or not parents:
                    return []
                first = str(cast("list[object]", parents)[0])
                originals.append(net_from_changes(await gitlab.compare(first, value)))
            current = net_from_raw(await gitlab.get_raw_diff(mr.iid))
        except GitLabApiError as exc:
            self.logger.warning("MR {}: revert not verifiable, reviewing as usual: {}", mr, exc)
            return []
        if not is_exact_revert(current, originals):
            self.logger.info("MR {}: names a revert but changes more than that, reviewing", mr)
            return []
        return [label(ref) for ref in refs]

    async def _task_line(self, info: _MergeRequestInfo) -> str:
        """«Задача: KEY — name» with a link per task the MR names, or nothing."""
        keys = find_task_keys(self.config.task_key_pattern, info.title, info.description)
        if not keys or self._task_lookup is None:
            return ""
        lines: list[str] = []
        for key in keys[:MAX_TASKS]:
            try:
                lines.append((await self._task_lookup.lookup(key)).line())
            except Exception:
                self.logger.exception("MR {}: lookup of {} failed", info.ref, key)
                lines.append(f"Задача: {key}")
        return "\n".join(lines)

    async def _changes(self, ref: MrRef) -> list[dict[str, Any]] | None:
        """Changed files of the MR, or ``None`` when GitLab does not give them; never blocks a review."""
        try:
            return await self._gitlab[ref.project].get_changes(ref.iid)
        except Exception:
            self.logger.exception("MR {}: changed files unavailable, reviewing without the checks on them", ref)
            return None

    async def _signals_for(
        self, info: _MergeRequestInfo, changes: list[dict[str, Any]] | None
    ) -> list[Signal]:
        """Where the added lines may break a requirement of the project; never blocks a review.

        A requirement whose signals the reviewer keeps dismissing is no longer asked.
        """
        project = info.ref.project
        directory = self.config.project(project).lessons_dir.strip()
        if self._relevance is None or not directory or not changes:
            return []
        try:
            notes = await asyncio.to_thread(load_lessons, Path(directory).expanduser())
            checks: list[Lesson] = []
            for note in notes:
                if not note.check:
                    continue
                confirmed, judged = self._state.check_record(project, note.name)
                if judged >= CHECK_TRIAL and confirmed / judged < CHECK_WORTH:
                    self.logger.info("{}: {} skipped, {} of {} signals confirmed", project, note.name, confirmed, judged)
                    continue
                checks.append(note)
            signals, missing = await find_signals(self._relevance, checks, changes)
        except Exception:
            self.logger.exception("MR {}: requirements not checked, reviewing without them", info.ref)
            return []
        self.logger.info(
            "MR {}: {} requirements, {} signals, {} answers missing", info.ref, len(checks), len(signals), missing
        )
        return signals[:MAX_SIGNALS]

    async def _lessons_for(self, info: _MergeRequestInfo, changes: list[dict[str, Any]] | None = None) -> str:
        """Lessons matching this MR's changes; never blocks a review on failure."""
        ref = info.ref
        directory = self.config.project(ref.project).lessons_dir.strip()
        if not directory or self.config.lessons_budget_chars <= 0:
            return ""
        try:
            notes = await asyncio.to_thread(load_lessons, Path(directory).expanduser(), tagged_only=False)
            lessons = [note for note in notes if note.applies_to or note.keywords]
            if not notes:
                return ""
            if changes is None:
                changes = await self._gitlab[ref.project].get_changes(ref.iid)
            paths = {
                str(change.get(key) or "")
                for change in changes
                for key in ("new_path", "old_path")
            }
            diff_text = "\n".join(
                line[1:]
                for change in changes
                for line in str(change.get("diff") or "").splitlines()
                if line[:1] in "+-" and not line.startswith(("+++", "---"))
            )
            matched = select_lessons(lessons, paths, diff_text)
            if self._relevance is not None:
                matched = await self._weigh_lessons(info, notes, matched, sorted(p for p in paths if p), diff_text)
        except Exception:
            self.logger.exception("MR {}: lesson selection failed, reviewing without it", ref)
            return ""
        self.logger.info(
            "MR {}: {} of {} tagged lessons match", ref, len(matched), len(lessons)
        )
        return render_lessons(matched, self.config.lessons_budget_chars)

    async def _weigh_lessons(
        self,
        info: _MergeRequestInfo,
        notes: list[Lesson],
        matched: list[MatchedLesson],
        paths: list[str],
        diff_text: str,
    ) -> list[MatchedLesson]:
        """Keep the tagged lessons Jev finds relevant and add untagged ones it rates highly."""
        assert self._relevance is not None
        about = (
            f"Merge request {info.ref}: {info.title}\n\nDescription:\n{info.description[:1500]}\n\n"
            f"Changed files ({len(paths)}):\n" + "\n".join(paths[:60])
        )
        excerpts = [
            diff_text[start:start + EXCERPT_CHARS] for start in range(0, len(diff_text) or 1, EXCERPT_CHARS)
        ]
        states = [f"{about}\n\nChanged lines:\n{excerpt}" for excerpt in excerpts]
        tagged = {item.lesson.name for item in matched}
        scores = await self._relevance.score(
            states,
            [(note.name, note.description) for note in notes if note.name in tagged],
            [(note.name, note.description) for note in notes if note.name not in tagged],
        )
        if scores is None:
            return matched
        rated = {name: value for name, value in scores.items() if value is not None}
        kept = [
            item for item in matched
            if rated.get(item.lesson.name, self.config.jev_keep_min) >= self.config.jev_keep_min
        ]
        added = [
            MatchedLesson(note, (f"Jev {rated[note.name]:.2f}",))
            for note in notes
            if note.name not in tagged and rated.get(note.name, 0.0) >= self.config.jev_add_min
        ]
        chosen = sorted([*kept, *added], key=lambda item: -rated.get(item.lesson.name, self.config.jev_keep_min))
        self.logger.info(
            "MR {}: Jev kept {} of {} tagged lessons and added {}", info.ref, len(kept), len(matched), len(added)
        )
        return chosen

    async def _run_agent(
        self,
        info: _MergeRequestInfo,
        prompt: str,
        *,
        own: bool = False,
        kind: str = "review",
        authors: list[str] | None = None,
        signals: list[Signal] | None = None,
        awaited: bool = False,
    ) -> None:
        """Run one review in a Claude session of its own."""
        assert self._loop is not None
        record = self._state.start_review(
            project=info.ref.project,
            iid=info.ref.iid,
            title=info.title,
            web_url=info.web_url,
            task_keys=find_task_keys(self.config.task_key_pattern, info.title, info.description),
            kind=kind,
            session_id=str(uuid.uuid4()),
            head_sha=info.head_sha,
            author=info.author or "",
        )
        pending = _PendingRun(
            self._loop.create_future(),
            info.head_sha,
            info.title,
            info.web_url,
            own=own,
            task=await self._task_line(info),
            review_id=record.id,
            project=info.ref.project,
            ref=info.ref,
            authors=tuple(authors or ()),
            signals=tuple(signals or ()),
            awaited=awaited,
        )
        finished = await self._ask_agent(
            self.config.review_chat_id(info.ref), prompt, pending, session=record.session_id
        )
        if not finished:
            self._state.set_review_status(record.id, "stopped on timeout")
            await self._tell(
                self._chat(info.ref.project),
                render_notice(
                    self._label(info.ref), info.title, "Ревью не завершилось за отведённое время и остановлено."
                )
            )

    async def _ask_agent(
        self, chat_id: str, prompt: str, pending: _PendingRun, *, session: str, resume: bool = False
    ) -> bool:
        """Hand *prompt* to the agent and wait for its answer; ``False`` on timeout."""
        self._pending[chat_id] = pending
        pending.session = session
        metadata = self._session_metadata(pending, resume=resume)
        if pending.ref is not None:
            metadata["gitlab"] = {"iid": pending.ref.iid, "project": self.config.project(pending.project).path}
        typing = asyncio.create_task(self._keep_typing(self._chat(pending.project))) if pending.awaited else None
        try:
            await self.bus.publish_inbound(
                InboundMessage(
                    channel=self.name,
                    sender_id=f"gitlab-mr-{pending.ref}" if pending.ref is not None else "gitlab-chat",
                    chat_id=chat_id,
                    content=prompt,
                    timestamp=datetime.now(),
                    metadata=metadata,
                )
            )
            try:
                await asyncio.wait_for(asyncio.shield(pending.future), self.config.review_timeout_s)
            except TimeoutError:
                await self._stop_turn(chat_id)
                return False
            return True
        finally:
            if typing is not None:
                typing.cancel()
            self._pending.pop(chat_id, None)

    def _session_metadata(self, pending: _PendingRun, *, resume: bool) -> dict[str, Any]:
        """Name the Claude session and, for work on a project, the clone to run in."""
        session: dict[str, Any] = {"session_id": pending.session, "resume": resume}
        if pending.project:
            session["cwd"] = str(Path(self.config.project(pending.project).repo_dir).expanduser())
        return {SESSION_METADATA_KEY: session}

    @staticmethod
    def _folder(directory: str, project: str) -> str:
        """The project's own part of a shared folder, so projects do not mix their files."""
        return f"{directory.rstrip('/')}/{project}" if directory else ""

    async def _keep_typing(self, chat_id: str) -> None:
        assert self._telegram is not None
        while True:
            try:
                await self._telegram.send_typing(chat_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.debug("typing indicator failed: {}", exc)
            await asyncio.sleep(TYPING_INTERVAL_S)

    async def _stop_turn(self, chat_id: str) -> None:
        """Cancel the agent turn so it cannot run alongside the next one."""
        await self.bus.publish_inbound(
            InboundMessage(
                channel=self.name,
                sender_id="gitlab-review",
                chat_id=chat_id,
                content=STOP_COMMAND,
                timestamp=datetime.now(),
            )
        )

    async def _poll_telegram(self) -> None:
        assert self._telegram is not None
        stored = self._state.get_value(TELEGRAM_OFFSET_KEY)
        offset = int(stored) if stored and stored.isdigit() else None
        while True:
            try:
                messages = await self._telegram.get_updates(offset)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.warning("Telegram polling failed: {}", exc)
                await asyncio.sleep(POLL_RETRY_S)
                continue
            for message in messages:
                offset = message.update_id + 1
                self._state.set_value(TELEGRAM_OFFSET_KEY, str(offset))
                try:
                    await self.handle_telegram(message)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.logger.exception("Telegram command failed: {!r}", message.text[:80])
                    await self._tell_safe(message.chat_id, [f"Команда не выполнена: {exc}"])

    async def handle_telegram(self, message: TelegramMessage) -> None:
        """Act on a message from an approver; ignore every other chat and sender.

        Commands are recognised in code and run at once. Anything else is a
        question or a request to the reviewer and goes to the agent. Either
        way the sender reaches only the projects they approve from this chat;
        the VPN belongs to the owner of the whole reviewer.
        """
        projects = tuple(
            project.name for project in self.config.projects_of(message.chat_id, message.sender_id)
        )
        owner = self.config.is_owner(message.chat_id, message.sender_id)
        if not projects and not owner:
            return
        text = self._short_names(message.text or "", projects)
        if not text.strip():
            return
        chat = message.chat_id
        slash = _SLASH_RE.match(text)
        if slash is not None and slash.group(1).lower() in {name for name, _ in BOT_COMMANDS}:
            await self._run_bot_command(
                slash.group(1).lower(), slash.group(2) or "", chat=chat, projects=projects, owner=owner
            )
            return
        if owner and self.config.vpn_control:
            code = verification_code(text)
            if code is not None:
                await self._submit_vpn_code(code)
                return
            if asks_reconnect(text):
                await self._reconnect_vpn("по вашей просьбе")
                return
        if not projects:
            await self._tell(chat, [_NO_PROJECTS])
            return
        assert self._queue is not None
        if _CATCH_UP_RE.match(text):
            self._queue.put_nowait(_CatchUpRequest(projects, asked=True))
            return
        requested = _REVIEW_REQUEST_RE.match(text)
        if requested is not None:
            await self._request_review(requested, chat, projects)
            return
        command = self._command_for(text, chat, projects, message.reply_to)
        if command is None and message.reply_to is None:
            bare = parse_bare_command(text)
            if bare is not None:
                command = await self._command_for_only_draft(chat, projects, *bare)
                if command is None:
                    return
        if command is not None:
            verb = "публикуй" if command.publish else "отмена"
            ref = await self._allowed_ref(command.ref, chat, projects, verb)
            if ref is not None:
                await self.apply_command(replace(command, ref=ref), text)
            return
        self._queue.put_nowait(_ChatRequest(text, chat, projects, message.reply_to))

    async def _allowed_ref(
        self, ref: MrRef, chat: str, projects: tuple[str, ...], verb: str
    ) -> MrRef | None:
        """*ref* with the project's configured name, or ``None`` after telling what is wrong with it.

        The project must be named: numbers repeat between projects, and one
        person may decide about several. A project of another chat is answered
        like one that does not exist.
        """
        if not ref.project:
            variants = " или ".join(f"«{verb} {MrRef(name, ref.iid)}»" for name in projects)
            await self._tell(chat, [f"Укажите проект: {variants}."])
            return None
        name = next((name for name in projects if name.casefold() == ref.project.casefold()), None)
        if name is None:
            await self._tell(chat, [f"Проекта {ref.project} нет среди ваших: {', '.join(projects)}."])
            return None
        return MrRef(name, ref.iid)

    async def _request_review(self, match: re.Match[str], chat: str, projects: tuple[str, ...]) -> None:
        """Queue the review a person asked for, of an MR named as ``project!number``."""
        assert self._queue is not None
        named = MrRef(match.group(1) or "", int(match.group(2)))
        ref = await self._allowed_ref(named, chat, projects, "проверь")
        if ref is None:
            return
        busy = " после текущей работы" if self._busy(ref.project) else ""
        self._queue.put_nowait(ReviewCandidate(kind="merge_request", ref=ref, requested=True))
        await self._tell(chat, [f"{self._label(ref)}: запускаю ревью{busy}."])

    async def _run_bot_command(
        self, name: str, argument: str, *, chat: str, projects: tuple[str, ...], owner: bool
    ) -> None:
        """One of :data:`BOT_COMMANDS`, typed or picked from the Telegram menu."""
        assert self._queue is not None
        if name == "state":
            await self._tell(chat, [await self._state_report(projects, owner=owner)])
        elif name == "vpn":
            if not self.config.vpn_control:
                await self._tell(chat, ["VPN не настроен."])
            elif not owner:
                await self._tell(chat, ["VPN переподключает владелец ревьюера."])
            else:
                await self._reconnect_vpn("по вашей просьбе")
        elif not projects:
            await self._tell(chat, [_NO_PROJECTS])
        elif name == "queue":
            self._queue.put_nowait(_CatchUpRequest(projects, asked=True))
            await self._tell(chat, ["Ищу MR без ревью."])
        elif name == "review":
            requested = _REVIEW_ARGUMENT_RE.fullmatch(argument)
            if requested is None:
                await self._tell(chat, [f"Укажите проект и номер MR: /review {projects[0]}!6386"])
                return
            await self._request_review(requested, chat, projects)
        else:
            drafts = self._state.pending_drafts(list(projects))
            await self._tell(chat, [
                "Черновики, ждущие решения («публикуй проект!N/V» или ответом на черновик):\n"
                + "\n".join(self._describe_draft(ref, version) for ref, version in drafts)
                if drafts else "Нет черновиков, ждущих решения."
            ])

    async def _state_report(self, projects: tuple[str, ...], *, owner: bool) -> str:
        running = sorted({
            run.ref for run in self._pending.values() if run.ref is not None and run.ref.project in projects
        })
        deferred = sorted({ref for ref, _ in self._deferred if ref.project in projects})
        lines = [
            "Сейчас проверяю: " + (", ".join(map(self._label, running)) if running else "ничего"),
            f"В очереди: {sum(self._waiting[name] for name in projects)}",
            f"Ждут решения: {len(self._state.pending_drafts(list(projects)))} черновиков",
        ]
        if deferred:
            lines.append("Отложено из-за лимита: " + ", ".join(map(self._label, deferred)))
        if owner and self.config.vpn_control:
            lines.append(f"VPN: {await vpn_request(self.config.vpn_control, 'status')}")
        for name in projects:
            project = self.config.project(name)
            lines.append(
                f"{project.title}: автоапрув {'включён' if project.auto_approve else 'выключен'}, "
                f"автопубликация {'включена' if project.auto_publish else 'выключена'}"
            )
        return "\n".join(lines)

    def _command_for(
        self, text: str, chat: str, projects: tuple[str, ...], reply_to: int | None
    ) -> ApprovalCommand | None:
        """A command naming its draft: by reply to a draft or its review, or by project and number."""
        if reply_to is not None:
            shown = self._state.draft_for_message(chat, reply_to)
            if shown is not None and shown[0].project in projects:
                return parse_reply_command(text, *shown) or parse_command(text)
            review = self._state.review_for_message(chat, reply_to)
            if review is not None and review.ref is not None and review.project in projects:
                stored = self._state.load_draft(review.ref)
                command = parse_reply_command(
                    text, review.ref, stored.version if stored is not None else None
                )
                if command is not None:
                    return command
        return parse_command(text)

    async def _command_for_only_draft(
        self, chat: str, projects: tuple[str, ...], publish: bool, items: tuple[int, ...]
    ) -> ApprovalCommand | None:
        """Apply a bare «публикуй»/«отмена» to the only waiting draft, or say why not."""
        drafts = self._state.pending_drafts(list(projects))
        if len(drafts) == 1:
            ref, version = drafts[0]
            return ApprovalCommand(publish=publish, ref=ref, items=items, version=version)
        if not drafts:
            await self._tell(chat, ["Нет черновиков, ждущих решения."])
            return None
        await self._tell(chat, [
            "Черновиков несколько — ответьте на сообщение нужного или назовите его "
            "(«публикуй проект!N/V»):\n" + "\n".join(self._describe_draft(ref, v) for ref, v in drafts)
        ])
        return None

    def _describe_draft(self, ref: MrRef, version: int) -> str:
        review = self._state.latest_review(ref)
        title = f" {review.title}" if review is not None and review.title else ""
        return f"{self._label(ref)}/{version}{title}"

    async def apply_command(self, command: ApprovalCommand, text: str = "") -> None:
        """Publish or cancel a draft, and file the decision in the archive."""
        ref, chat = command.ref, self._chat(command.ref.project)
        review = self._state.latest_review(ref)
        if review is not None and text:
            self._state.add_event(review.id, "human", text)
        if not command.publish and command.version is not None:
            stored = self._state.load_draft(ref)
            if stored is not None and stored.version != command.version:
                await self._tell(chat, [
                    f"{self._label(ref)}: черновик {ref}/{command.version} уже заменён, "
                    f"актуальный — {ref}/{stored.version}. Ничего не отменено."
                ])
                return
        if not command.publish:
            if self._state.load_draft(ref) is None:
                await self._tell(chat, [f"{self._label(ref)}: нет черновика для отмены."])
                return
            self._state.delete_draft(ref)
            message_ids = await self._tell(chat, [f"{self._label(ref)}: черновик отменён, ничего не опубликовано."])
            if review is not None:
                self._state.set_review_status(review.id, "draft cancelled")
                self._state.record_review_messages(review.id, chat, message_ids)
            return
        await self.publish(command)

    async def converse(self, request: _ChatRequest) -> None:
        """Answer one message of the approver in the session of the review it is about.

        A conversation belongs to one project: it runs in that project's clone
        and sees only its drafts and archive.
        """
        found = self._conversation_target(request)
        if found is None:
            await self._tell(request.chat_id, [
                "Не понял, о каком проекте речь. Ответьте на сообщение ревью или назовите проект: "
                + ", ".join(request.projects) + "."
            ])
            return
        project = found[0]
        if self._busy(project):
            await self._tell(request.chat_id, ["Принял. Отвечу, как закончу текущую работу."])
        async with self._turn(project):
            await self._answer(replace(request, projects=(project,)))

    def _conversation_target(
        self, request: _ChatRequest
    ) -> tuple[str, ReviewRecord | None, MrRef | None] | None:
        """The project a message is about, with its review or the MR of its draft if there is one."""
        named = [
            name for name in request.projects
            if any(
                re.search(rf"(?<![\w-]){re.escape(known)}(?![\w-])", request.text, re.IGNORECASE)
                for known in (name, self.config.project(name).title)
            )
        ]
        scope = named if len(named) == 1 else list(request.projects)
        target: ReviewRecord | None = None
        ref: MrRef | None = None
        if request.reply_to is not None:
            target = self._state.review_for_message(request.chat_id, request.reply_to)
            shown = self._state.draft_for_message(request.chat_id, request.reply_to)
            if target is not None and target.project not in request.projects:
                target = None
            elif target is None and shown is not None and shown[0].project in request.projects:
                ref = shown[0]
        else:
            target = self._state.latest_active_review(datetime.now() - CONTINUE_WINDOW, scope)
            waiting = self._state.pending_drafts(scope)
            if target is None and len(waiting) == 1:
                ref = waiting[0][0]
        if target is None and ref is not None:
            target = self._state.latest_review(ref)
        if target is not None:
            project = target.project
        elif ref is not None:
            project = ref.project
        elif len(scope) == 1:
            project = scope[0]
        else:
            return None
        return project, target, ref

    async def _answer(self, request: _ChatRequest) -> None:
        """One turn of a conversation, *request* being narrowed to its project."""
        assert self._loop is not None
        found = self._conversation_target(request)
        assert found is not None
        project, target, ref = found
        drafts = self._state.pending_drafts([project])
        archive = [
            review
            for review in self._state.find_reviews(
                project,
                [
                    int(number) for name, number in _MR_REF_RE.findall(request.text)
                    if not name or name.casefold() == project.casefold()
                ],
                find_task_keys(self.config.task_key_pattern, request.text),
                ARCHIVE_LIMIT,
            )
            if target is None or review.id != target.id
        ]
        resume = target is not None
        if target is None and ref is not None:
            target = await self._review_without_session(ref)
        elif target is None:
            target = self._state.start_review(
                project=project,
                iid=None,
                title="",
                web_url="",
                task_keys=find_task_keys(self.config.task_key_pattern, request.text),
                kind="chat",
                session_id=str(uuid.uuid4()),
                head_sha="",
            )
        self._state.add_event(target.id, "human", request.text)
        people: list[str] = [target.author] if target.author else []
        authors = self._profiled(project, [*people, *mentioned_usernames(request.text)])
        reports_dir = self._folder(self.config.reports_dir, project)
        if reports_dir:
            Path(reports_dir).expanduser().mkdir(parents=True, exist_ok=True)
        prompt = chat_prompt(
            request.text,
            target=self._describe_review(target) if target.ref is not None else "",
            draft=self._current_draft_text(target),
            pending=[self._describe_draft(waiting_ref, version) for waiting_ref, version in drafts],
            archive=[
                self._state.render_review(review)[:ARCHIVE_ENTRY_CHARS] for review in archive
            ],
            archive_dir=str(self._state.archive_of(project)),
            people=self._people_for(authors),
            authors=authors,
            attachments_dir=self._folder(self.config.attachments_dir, project),
            reports_dir=reports_dir,
            iid=target.iid,
        )
        pending = _PendingRun(
            self._loop.create_future(),
            target.head_sha,
            target.title,
            target.web_url,
            kind="chat",
            awaited=True,
            review_id=target.id,
            project=project,
            ref=target.ref,
            user_text=request.text,
            authors=tuple(authors),
        )
        chat_id = (
            self.config.review_chat_id(target.ref)
            if target.ref is not None
            else f"{self.config.chat_id}:chat-{target.id}"
        )
        finished = await self._ask_agent(
            chat_id, prompt, pending, session=target.session_id, resume=resume
        )
        if not finished:
            await self._tell(request.chat_id, ["Ответ не уложился в отведённое время и остановлен."])

    async def _review_without_session(self, ref: MrRef) -> ReviewRecord:
        """An archive entry for a draft whose review left none behind.

        The conversation then starts a fresh session; the draft in the prompt
        is all the agent knows of the review.
        """
        info = await self._merge_request(ref)
        stored = self._state.load_draft(ref)
        return self._state.start_review(
            project=ref.project,
            iid=ref.iid,
            title=info.title,
            web_url=info.web_url,
            task_keys=find_task_keys(self.config.task_key_pattern, info.title, info.description),
            kind="review",
            session_id=str(uuid.uuid4()),
            head_sha=stored.head_sha if stored is not None else info.head_sha,
            author=info.author or "",
        )

    def _describe_review(self, review: ReviewRecord) -> str:
        parts = [f"MR {review.ref} «{review.title}»", f"started {review.started_at}", review.status]
        if review.task_keys:
            parts.append("tasks " + ", ".join(review.task_keys))
        if review.web_url:
            parts.append(review.web_url)
        return "; ".join(parts)

    def _current_draft_text(self, review: ReviewRecord) -> str:
        if review.ref is None:
            return ""
        stored = self._state.load_draft(review.ref)
        if stored is None:
            return ""
        lines = [f"Draft {review.ref}/{stored.version}:"]
        for number, action in enumerate(stored.actions, start=1):
            lines.append(f"{number}. [{action.label()}] {action.body}".rstrip())
        return "\n".join(lines)

    async def _bind_draft(self, iid: int | None, pending: _PendingRun) -> str:
        """Tie a draft from a conversation to its MR; return why not, or ``""``."""
        if pending.ref is not None:
            if iid is None or iid == pending.ref.iid:
                return ""
            return f"Черновик назван для !{iid}, а разговор о {self._label(pending.ref)}. Не сохранён — уточните MR."
        if iid is None:
            return "Предложенные действия не сохранены: не указан MR. Напишите, к какому MR они относятся."
        ref = MrRef(pending.project, iid)
        info = await self._merge_request(ref)
        if pending.review_id is not None:
            self._state.bind_review(
                pending.review_id,
                iid=iid,
                title=info.title,
                web_url=info.web_url,
                head_sha=info.head_sha,
                author=info.author or "",
            )
        pending.ref = ref
        pending.head_sha = info.head_sha
        pending.title = info.title
        pending.web_url = info.web_url
        pending.task = await self._task_line(info)
        return ""

    async def _deliver_chat(self, answer: str, pending: _PendingRun) -> None:
        """Show the agent's reply; turn a revised draft or a decision into action."""
        chat = self._chat(pending.project)
        parsed = parse_chat_answer(
            answer, pending.project, pending.ref.iid if pending.ref is not None else None
        )
        problem = await self._bind_draft(parsed.draft_iid, pending) if parsed.draft is not None else ""
        text, files = extract_media(parsed.text) if self.config.reports_dir else (parsed.text, [])
        message_ids = await self._tell(chat, render_chat(
            self._label(pending.ref) if pending.ref is not None else None, text
        )) if text or not files else []
        for name in files:
            message_ids += await self._send_report(pending.project, name)
        if pending.review_id is not None:
            self._state.record_review_messages(pending.review_id, chat, message_ids)
            self._state.add_event(pending.review_id, "reviewer", parsed.text)
        if problem:
            await self._tell(chat, [problem])
            parsed = ChatAnswer(parsed.text, None, parsed.decision)
        if parsed.draft is not None and pending.ref is not None:
            if parsed.draft.actions:
                revised = self._state.load_draft(pending.ref) is not None
                await self._send_draft(
                    pending.ref,
                    ReviewDraft(
                        "Исправленный черновик." if revised else "Черновик из разговора.",
                        parsed.draft.actions,
                        parsed.draft.errors,
                    ),
                    pending,
                )
            elif self._state.load_draft(pending.ref) is not None:
                self._state.delete_draft(pending.ref)
                if pending.review_id is not None:
                    self._state.set_review_status(pending.review_id, "draft withdrawn")
                await self._tell(chat, [f"{self._label(pending.ref)}: черновик снят, публиковать нечего."])

        decision = parsed.decision
        if decision is None:
            return
        if parsed.draft is not None:
            await self._tell(chat, [
                f"{self._label(decision.ref)}: сначала посмотрите новую версию черновика, потом ответьте на неё."
            ])
            return
        if decision.version is None:
            stored = self._state.load_draft(decision.ref)
            if stored is not None:
                decision = ApprovalCommand(
                    decision.publish, decision.ref, decision.items, stored.version
                )
        action = "публикую" if decision.publish else "отменяю"
        await self._tell(chat, [f"{self._label(decision.ref)}: {action} по вашему «{pending.user_text[:200]}»."])
        await self.apply_command(decision)

    async def publish(self, command: ApprovalCommand) -> None:
        """Publish approved actions, refusing if the branch moved since the review."""
        chat = self._chat(command.ref.project)
        stored = self._state.load_draft(command.ref)
        if stored is None:
            await self._tell(chat, [f"{self._label(command.ref)}: нет черновика для публикации."])
            return
        current = f"{command.ref}/{stored.version}"
        if command.version is not None and command.version != stored.version:
            await self._tell(chat, [
                f"{self._label(command.ref)}: черновик {command.ref}/{command.version} уже заменён, "
                f"актуальный — {current}. Ничего не опубликовано."
            ])
            return
        if command.version is None and stored.replaced:
            await self._tell(chat, [
                f"{self._label(command.ref)}: черновик обновлялся. Укажите версию: «публикуй {current}»."
            ])
            return
        reviewed_sha, actions = stored.head_sha, stored.actions
        selected = self._select(actions, command.items)
        if isinstance(selected, str):
            await self._tell(chat, [f"{self._label(command.ref)}: {selected}"])
            return

        info = await self._merge_request(command.ref)
        if not info.open:
            await self._withdraw_draft(
                command.ref,
                f"{self._label(command.ref)}: MR уже {info.state_label}. Черновик снят, ничего не опубликовано.",
                f"draft withdrawn: MR {info.state}",
            )
            return
        moved = info.head_sha != reviewed_sha
        review = self._state.latest_review(command.ref)
        if moved and all(action.type in _TIED_TO_CODE for _, action in selected):
            await self._withdraw_draft(
                command.ref,
                f"{self._label(command.ref)}: ветка изменилась после ревью "
                f"({reviewed_sha[:10]} → {info.head_sha[:10]}). "
                "Черновик снят, ничего не опубликовано.",
                "draft withdrawn: branch moved",
            )
            return

        report: list[str] = []
        published = 0
        failed: list[ProposedAction] = []
        approval_blocker: str | None = None
        if any(action.type == "approve" for _, action in selected):
            try:
                approval_blocker = await self._approval_blocker(info, tuple(action for _, action in selected))
            except GitLabApiError as exc:
                approval_blocker = f"не удалось проверить треды — {exc}"
        for number, action in selected:
            if action.type == "approve" and self.config.is_reviewer(info.author):
                report.append(f"{number}. {action.label()}: пропущено — это ваш MR")
                continue
            if moved and action.type in _TIED_TO_CODE:
                report.append(f"{number}. {action.label()}: пропущено — ветка изменилась после ревью")
                continue
            if action.type == "approve" and approval_blocker is not None:
                report.append(f"{number}. {action.label()}: пропущено — {approval_blocker}")
                continue
            try:
                outcome = await self._publish_action(info, action)
            except GitLabApiError as exc:
                failed.append(action)
                report.append(f"{number}. {action.label()}: ошибка — {exc}")
            else:
                published += 1
                report.append(f"{number}. {action.label()}: {outcome}")
        self._state.delete_draft(command.ref)
        if failed:
            version = self._state.next_draft_version(command.ref)
            self._state.save_draft(command.ref, reviewed_sha, tuple(failed), version)
            report.append(
                f"Неопубликованное осталось в черновике {command.ref}/{version} — "
                f"повторить: «публикуй {command.ref}/{version}»."
            )
        if len(selected) < len(actions):
            report.append("Остальные пункты черновика сняты.")
        summary = f"{self._label(command.ref)}:\n" + "\n".join(report)
        if review is not None:
            self._state.add_event(review.id, "system", summary)
            self._state.add_published(review.id, published)
            self._state.set_review_status(review.id, f"published (draft {current})")
        message_ids = await self._tell(chat, [summary])
        if review is not None:
            self._state.record_review_messages(review.id, chat, message_ids)

    async def _withdraw_draft(self, ref: MrRef, notice: str, status: str) -> None:
        self._state.delete_draft(ref)
        review = self._state.latest_review(ref)
        if review is not None:
            self._state.add_event(review.id, "system", notice)
            self._state.set_review_status(review.id, status)
        message_ids = await self._tell(self._chat(ref.project), [notice])
        if review is not None:
            self._state.record_review_messages(review.id, self._chat(ref.project), message_ids)

    async def _drop_draft_of_closed(self, ref: MrRef) -> None:
        """Withdraw the draft of a merge request that was merged or closed."""
        if self._state.load_draft(ref) is None:
            return
        info = await self._merge_request(ref)
        if info.open:
            return
        await self._withdraw_draft(
            ref,
            f"{self._label(ref)}: MR {info.state_label}, черновик снят — публиковать в него нечего.",
            f"draft withdrawn: MR {info.state}",
        )

    @staticmethod
    def _select(
        actions: tuple[ProposedAction, ...], items: tuple[int, ...]
    ) -> list[tuple[int, ProposedAction]] | str:
        numbered = list(enumerate(actions, start=1))
        if not items:
            return numbered
        wrong = [item for item in items if item < 1 or item > len(actions)]
        if wrong:
            return f"нет пунктов {', '.join(map(str, wrong))}; в черновике {len(actions)}."
        wanted = set(items)
        return [(number, action) for number, action in numbered if number in wanted]

    async def _publish_action(self, info: _MergeRequestInfo, action: ProposedAction) -> str:
        """Post one approved action; return how it went out."""
        gitlab, iid = self._gitlab[info.ref.project], info.ref.iid
        if action.type == "discussion":
            refs = info.diff_refs
            position: dict[str, Any] = {
                "base_sha": refs.get("base_sha"),
                "start_sha": refs.get("start_sha"),
                "head_sha": refs.get("head_sha"),
                "new_path": action.path,
                "old_path": action.path,
            }
            if action.line is not None:
                position["new_line"] = action.line
            if action.old_line is not None:
                position["old_line"] = action.old_line
            try:
                await gitlab.create_discussion(iid, action.body, position)
            except GitLabApiError as exc:
                if exc.status != 400 or "line_code" not in str(exc):
                    raise
                line = action.line if action.line is not None else action.old_line
                await gitlab.create_note(iid, f"`{action.path}:{line}`\n\n{action.body}")
                return "опубликовано общим комментарием — GitLab не показывает эту строку в диффе"
        elif action.type == "reply":
            assert action.discussion_id
            await gitlab.reply(iid, action.discussion_id, action.body)
            discussion = await gitlab.get_discussion(iid, action.discussion_id)
            if not self._opened_by_reviewer(discussion, info):
                return "опубликовано"
            if action.awaits_author and _resolved(discussion):
                await gitlab.set_thread_resolved(iid, action.discussion_id, False)
                return "опубликовано, тред открыт заново"
            if not action.awaits_author and _unresolved(discussion):
                await gitlab.set_thread_resolved(iid, action.discussion_id, True)
                return "опубликовано, тред закрыт"
        elif action.type == "approve":
            await gitlab.approve(iid, info.head_sha)
        else:
            await gitlab.create_note(iid, action.body)
        return "опубликовано"

    async def _merge_request(self, ref: MrRef) -> _MergeRequestInfo:
        mr = await self._gitlab[ref.project].get_merge_request(ref.iid)
        author = mr.get("author")
        username: object = (
            cast("dict[str, Any]", author).get("username") if isinstance(author, dict) else None
        )
        refs = mr.get("diff_refs")
        return _MergeRequestInfo(
            ref=ref,
            title=str(mr.get("title") or ""),
            web_url=str(mr.get("web_url") or ""),
            head_sha=str(mr.get("sha") or ""),
            author=username if isinstance(username, str) else None,
            open=mr.get("state") == "opened",
            draft=is_draft(mr),
            diff_refs=cast("dict[str, Any]", refs) if isinstance(refs, dict) else {},
            description=str(mr.get("description") or ""),
            state=str(mr.get("state") or ""),
            has_conflicts=mr.get("has_conflicts") is True,
        )

    async def _tell(self, chat_id: str, chunks: list[str]) -> list[int]:
        assert self._telegram is not None
        message_ids: list[int] = []
        for chunk in chunks:
            message_id = await self._telegram.send_message(chat_id, chunk)
            if message_id is not None:
                message_ids.append(message_id)
        return message_ids

    async def _send_report(self, project: str, name: str) -> list[int]:
        """Send one file of the reports folder to the approver, or say why it was not sent."""
        assert self._telegram is not None
        chat = self._chat(project)
        folder = Path(self._folder(self.config.reports_dir, project)).expanduser().resolve()
        path = Path(name).expanduser().resolve()
        if not path.is_relative_to(folder):
            return await self._tell(chat, [f"Файл {name} не отправлен: он не из папки {folder}."])
        if not path.is_file():
            return await self._tell(chat, [f"Файл {name} не отправлен: его нет на диске."])
        try:
            message_id = await self._telegram.send_document(chat, path)
        except (OSError, TelegramApiError) as exc:
            self.logger.warning("Report {} not sent: {}", path.name, exc)
            return await self._tell(chat, [f"Файл {path.name} не отправлен: {exc}"])
        return [message_id] if message_id is not None else []

    async def _tell_safe(self, chat_id: str, chunks: list[str]) -> None:
        try:
            await self._tell(chat_id, chunks)
        except Exception:
            self.logger.exception("Telegram notification failed")

    def _read_body(self, handler: BaseHTTPRequestHandler) -> bytes:
        raw_length = handler.headers.get("Content-Length")
        try:
            length = int(raw_length or "")
        except ValueError as exc:
            raise GitLabWebhookError("invalid content length") from exc
        if length <= 0:
            raise GitLabWebhookError("invalid content length")
        if length > MAX_WEBHOOK_BYTES:
            raise GitLabWebhookError("payload too large", status=413)
        raw = handler.rfile.read(length)
        if not raw:
            raise GitLabWebhookError("empty payload")
        return raw

    def _verify_token(self, handler: BaseHTTPRequestHandler) -> None:
        presented = handler.headers.get("X-Gitlab-Token", "")
        expected = self.config.webhook_secret_token
        if not presented or not hmac.compare_digest(presented, expected):
            raise GitLabWebhookError("invalid token", status=401)

    def _decode(self, raw: bytes) -> dict[str, Any]:
        try:
            value: object = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise GitLabWebhookError("invalid JSON") from exc
        if not isinstance(value, dict):
            raise GitLabWebhookError("webhook body must be an object")
        return cast("dict[str, Any]", value)

    def _delivery_key(self, handler: BaseHTTPRequestHandler, raw: bytes) -> str:
        event_uuid = handler.headers.get("X-Gitlab-Event-UUID", "").strip()
        if event_uuid:
            return event_uuid
        return "sha256:" + hashlib.sha256(raw).hexdigest()


def _local_time(value: object) -> str:
    """GitLab's UTC timestamp as local time, comparable with the channel's own records."""
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return ""
    if moment.tzinfo is not None:
        moment = moment.astimezone().replace(tzinfo=None)
    return moment.isoformat(timespec="seconds")


def _note_author(note: dict[str, Any]) -> str | None:
    author = note.get("author")
    username = cast("dict[str, Any]", author).get("username") if isinstance(author, dict) else None
    return username if isinstance(username, str) else None


__all__ = ["GitLabReviewChannel", "GitLabWebhookError"]
