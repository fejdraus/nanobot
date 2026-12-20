import asyncio
import json
import socket
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from nanobot.bus.events import InboundMessage, OutboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.channels.gitlab_review.config import GitLabReviewConfig
from nanobot.channels.gitlab_review.events import ReviewCandidate
from nanobot.channels.gitlab_review.gitlab_api import GitLabApiError
from nanobot.channels.gitlab_review.proposals import ACTIONS_FENCE, ProposedAction
from nanobot.channels.gitlab_review.refs import MrRef
from nanobot.channels.gitlab_review.runtime import (
    GitLabReviewChannel,
    _check_bot_commands,
    _PendingRun,
)
from nanobot.channels.gitlab_review.telegram_api import TelegramApiError, TelegramMessage

SECRET = "s3cret-token"
PROJECT = "astana-group/astana-motors"
CHAT = "49816954"
REPO = str(Path("/srv/motors"))
SHA = "a" * 40

Payload = dict[str, Any]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _motors(**overrides: Any) -> dict[str, Any]:
    return {"name": "motors", "path": PROJECT, "repo_dir": "/srv/motors", "creatio": True, "schema_titles": True, **overrides}


def _config(port: int, **overrides: Any) -> GitLabReviewConfig:
    values: dict[str, Any] = {
        "enabled": True,
        "webhook_secret_token": SECRET,
        "host": "127.0.0.1",
        "port": port,
        "projects": [_motors()],
        "gitlab_mcp_command": ["gitlab-mcp"],
        "reviewer_usernames": ["a.tyra"],
        "telegram_bot_token": "1:abc",
        "telegram_chat_id": CHAT,
        "debounce_seconds": 0.05,
        "thread_debounce_seconds": 0.05,
        "review_timeout_s": 5,
    }
    values.update(overrides)
    return GitLabReviewConfig(**values)


class FakeGitLab:
    def __init__(self) -> None:
        self.mr: dict[str, Any] = {
            "iid": 42,
            "title": "feat: thing",
            "web_url": "https://gitlab.example.com/mr/42",
            "sha": SHA,
            "state": "opened",
            "draft": False,
            "author": {"username": "author"},
            "source_branch": "AMCRM-99999",
            "description": "Closes AMCRM-16127, AMCRM-16130",
            "diff_refs": {"base_sha": "b", "start_sha": "s", "head_sha": SHA},
        }
        self.discussions: dict[str, list[dict[str, Any]]] = {}
        self.writes: list[tuple[str, Any]] = []
        self.fail_writes = False
        self.reject_lines = False
        self.commits: list[str] = ["feat: thing"]
        self.open_mrs: list[dict[str, Any]] = []
        self.changes_by_iid: dict[int, list[dict[str, Any]]] = {}
        self.raw_by_iid: dict[int, str] = {}
        self.changes_by_sha: dict[str, list[dict[str, Any]]] = {}
        self.fail_changes = False
        self.changes: list[dict[str, Any]] = [
            {
                "new_path": "Pkg/AMLead/Schemas/LeadPage/LeadPage.js",
                "old_path": "Pkg/AMLead/Schemas/LeadPage/LeadPage.js",
                "diff": '@@ -1 +1 @@\n-old\n+this.set("X", 1, {silent: true});',
            },
        ]

    async def get_merge_request(self, iid: int) -> dict[str, Any]:
        return dict(self.mr, iid=iid)

    async def get_changes(self, iid: int) -> list[dict[str, Any]]:
        if self.fail_changes:
            raise GitLabApiError("diffs down", 502)
        return self.changes_by_iid.get(iid, self.changes)

    async def get_raw_diff(self, iid: int) -> str:
        return self.raw_by_iid.get(iid, "")

    async def get_commit(self, sha: str) -> dict[str, Any]:
        return {"id": sha, "parent_ids": ["p" * 40]}

    async def compare(self, base: str, head: str) -> list[dict[str, Any]]:
        return self.changes_by_sha.get(head, [])

    async def get_discussion(self, iid: int, discussion_id: str) -> dict[str, Any]:
        return {"id": discussion_id, "notes": self.discussions.get(discussion_id, [])}

    async def list_open_merge_requests(self, updated_after: str) -> list[dict[str, Any]]:
        return self.open_mrs

    async def get_commits(self, iid: int) -> list[dict[str, Any]]:
        return [{"message": message} for message in self.commits]

    async def list_discussions(self, iid: int) -> list[dict[str, Any]]:
        return [{"id": key, "notes": notes} for key, notes in self.discussions.items()]

    async def _write(self, kind: str, data: Any) -> dict[str, Any]:
        if self.fail_writes:
            raise GitLabApiError("boom", 500)
        self.writes.append((kind, data))
        return {}

    async def create_discussion(self, iid: int, body: str, position: dict[str, Any]) -> dict[str, Any]:
        if self.reject_lines:
            raise GitLabApiError(
                'GitLab 400: {"message":"400 Bad request - Note {:line_code=>[\\"can\'t be blank\\"]}"}', 400
            )
        return await self._write("discussion", (body, position))

    async def create_note(self, iid: int, body: str) -> dict[str, Any]:
        return await self._write("note", body)

    async def reply(self, iid: int, discussion_id: str, body: str) -> dict[str, Any]:
        return await self._write("reply", (discussion_id, body))

    async def set_thread_resolved(self, iid: int, discussion_id: str, resolved: bool) -> dict[str, Any]:
        return await self._write("resolve" if resolved else "reopen", discussion_id)

    async def approve(self, iid: int, sha: str) -> dict[str, Any]:
        return await self._write("approve", sha)

    async def aclose(self) -> None:
        return None


class FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.commands: list[tuple[str, str]] = []
        self.documents: list[tuple[str, str]] = []
        self.typing: list[str] = []
        self.reject_documents = False

    async def send_document(self, chat_id: str, path: Path) -> int:
        if self.reject_documents:
            raise TelegramApiError("Telegram 413: too large")
        self.documents.append((chat_id, path.name))
        return 5000 + len(self.documents)

    async def set_commands(self, commands: list[tuple[str, str]]) -> None:
        self.commands = commands

    async def send_message(self, chat_id: str, text: str) -> int:
        self.sent.append((chat_id, text))
        return 1000 + len(self.sent)

    async def send_typing(self, chat_id: str) -> None:
        self.typing.append(chat_id)

    async def get_updates(self, offset: int | None, timeout_s: int = 30) -> list[TelegramMessage]:
        await asyncio.sleep(3600)
        return []

    async def aclose(self) -> None:
        return None

    def text(self) -> str:
        return "\n".join(text for _, text in self.sent)


class FakeTasks:
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def lookup(self, key: str) -> Any:
        from nanobot.channels.gitlab_review.tasks import TaskInfo

        self.asked.append(key)
        return TaskInfo(key, "Доработать интеграцию", f"https://app.clickup.com/t/{key}")

    async def aclose(self) -> None:
        return None


class Harness:
    def __init__(self, tmp_path: Path, **overrides: Any) -> None:
        self.bus = MessageBus()
        self.inbound: list[InboundMessage] = []
        self.gitlab = FakeGitLab()
        self.telegram = FakeTelegram()
        self.tasks = FakeTasks()
        self.port = _free_port()

        async def capture(message: InboundMessage) -> None:
            self.inbound.append(message)

        self.bus.publish_inbound = capture  # type: ignore[method-assign]
        self.channel = GitLabReviewChannel(
            _config(self.port, **overrides),
            self.bus,
            state_path=tmp_path / "state.sqlite3",
            gitlab_apis={"motors": self.gitlab},  # type: ignore[dict-item]
            telegram_api=self.telegram,  # type: ignore[arg-type]
            task_lookup=self.tasks,  # type: ignore[arg-type]
        )

    async def __aenter__(self) -> "Harness":
        await self.channel.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.channel.stop()

    def expect(self, iid: int) -> None:
        chat_id = f"gitlab-review:motors!{iid}"
        if chat_id not in self.channel._pending:
            future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self.channel._pending[chat_id] = _PendingRun(
                future, str(self.gitlab.mr["sha"]), str(self.gitlab.mr["title"]), "", project="motors", ref=MrRef("motors", iid)
            )

    async def answer(
        self, iid: int, actions: list[dict[str, Any]], summary: str = "Сводка", *, waiting: bool = True
    ) -> None:
        if waiting:
            self.expect(iid)
        content = f"{summary}\n\n```{ACTIONS_FENCE}\n{json.dumps({'actions': actions})}\n```"
        await self.channel.send(
            OutboundMessage(channel="gitlab_review", chat_id=f"gitlab-review:motors!{iid}", content=content)
        )
        self.channel._pending.pop(f"gitlab-review:motors!{iid}", None)

    async def review(self, iid: int, actions: list[dict[str, Any]], summary: str = "Сводка") -> InboundMessage:
        """Run a real review of MR *iid* and answer it with *actions*."""
        before = len(self.inbound)
        task = asyncio.create_task(self.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", iid))))
        await _until(lambda: len(self.inbound) > before)
        await self.reply_as_agent(f"gitlab-review:motors!{iid}", _answer(summary, actions))
        await task
        return self.inbound[before]

    async def say(self, update_id: int, text: str, *, reply_to: int | None = None) -> InboundMessage:
        """Send the approver's message and wait for the agent turn it starts."""
        before = len(self.inbound)
        await self.channel.handle_telegram(_tg(update_id, text, reply_to=reply_to))
        await _until(lambda: len(self.inbound) > before)
        return self.inbound[-1]

    async def reply_as_agent(self, chat_id: str, content: str) -> None:
        await _until(lambda: chat_id in self.channel._pending)
        await self.channel.send(OutboundMessage(channel="gitlab_review", chat_id=chat_id, content=content))
        await _until(lambda: chat_id not in self.channel._pending)


def _answer(summary: str, actions: list[dict[str, Any]] | None = None, decision: dict[str, Any] | None = None) -> str:
    content = summary
    if actions is not None:
        content += f"\n\n```{ACTIONS_FENCE}\n{json.dumps({'actions': actions})}\n```"
    if decision is not None:
        content += f"\n\n```gitlab-review-decision\n{json.dumps(decision)}\n```"
    return content


def _tg(
    update_id: int, text: str, *, chat: str = CHAT, sender: str = CHAT, reply_to: int | None = None
) -> TelegramMessage:
    return TelegramMessage(update_id, chat, text, sender, reply_to)


def _post(
    port: int,
    payload: Payload,
    *,
    token: str | None = SECRET,
    event: str = "Merge Request Hook",
    event_uuid: str = "uuid-1",
    path: str = "/gitlab/webhook",
) -> int:
    headers = {"Content-Type": "application/json", "X-Gitlab-Event": event, "X-Gitlab-Event-UUID": event_uuid}
    if token is not None:
        headers["X-Gitlab-Token"] = token
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=json.dumps(payload).encode(), method="POST", headers=headers
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def _mr_payload(iid: int = 42) -> Payload:
    return {
        "project": {"path_with_namespace": PROJECT},
        "object_attributes": {"iid": iid, "action": "open", "author_id": 7},
    }


def _note_payload(discussion_id: str = "d1", username: str = "author") -> Payload:
    return {
        "project": {"path_with_namespace": PROJECT},
        "object_attributes": {
            "id": 5,
            "noteable_type": "MergeRequest",
            "discussion_id": discussion_id,
            "system": False,
        },
        "merge_request": {"iid": 42, "state": "opened", "author_id": 7},
        "user": {"username": username},
    }


def _note(username: str, body: str = "text") -> dict[str, Any]:
    return {"id": 1, "author": {"username": username}, "body": body, "system": False}


async def _until(predicate: Any, timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_webhook_rejects_wrong_token_and_path(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        assert await asyncio.to_thread(_post, h.port, _mr_payload(), token="nope") == 401
        assert await asyncio.to_thread(_post, h.port, _mr_payload(), token=None) == 401
        assert await asyncio.to_thread(_post, h.port, _mr_payload(), path="/other") == 404
    assert h.inbound == []


@pytest.mark.asyncio
async def test_opened_mr_runs_one_review_and_drafts_go_to_telegram(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        assert await asyncio.to_thread(_post, h.port, _mr_payload()) == 200
        assert await asyncio.to_thread(_post, h.port, _mr_payload()) == 200
        await _until(lambda: len(h.inbound) == 1)
        assert h.inbound[0].chat_id == "gitlab-review:motors!42"
        assert not h.inbound[0].content.startswith("/")
        assert "review-gitlab-mrs" in h.inbound[0].content
        assert "Draft mode" in h.inbound[0].content

        await h.answer(42, [{"type": "note", "body": "замечание"}])

        assert "замечание" in h.telegram.text()
        assert "Ответьте на это сообщение" in h.telegram.text()
        assert "публикуй motors!42/1" in h.telegram.text()
        assert h.gitlab.writes == []


@pytest.mark.asyncio
async def test_mr_by_reviewer_is_not_reviewed(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        h.gitlab.mr["author"] = {"username": "A.Tyra"}
        await h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42)))
    assert h.inbound == []


@pytest.mark.asyncio
async def test_draft_or_closed_mr_is_not_reviewed(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        h.gitlab.mr["draft"] = True
        await h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42)))
        h.gitlab.mr["draft"] = False
        h.gitlab.mr["state"] = "merged"
        await h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42)))
    assert h.inbound == []


@pytest.mark.asyncio
async def test_reply_in_reviewer_thread_runs_scoped_review(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        h.gitlab.discussions["d1"] = [_note("a.tyra", "issue"), _note("author", "fixed it")]
        assert await asyncio.to_thread(_post, h.port, _note_payload(), event="Note Hook") == 200
        await _until(lambda: len(h.inbound) == 1)
        assert "d1" in h.inbound[0].content
        assert "fixed it" in h.inbound[0].content
        await h.answer(42, [])


@pytest.mark.asyncio
async def test_reply_in_reviewer_thread_brings_the_earlier_review_of_the_mr(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.review(42, [{"type": "note", "body": "флаг не учитывает отменённые"}], summary="Проверил фильтр по статусу")
        await h.review(43, [{"type": "note", "body": "чужое замечание"}])
        h.gitlab.discussions["d1"] = [_note("a.tyra", "issue"), _note("author", "fixed it")]
        before = len(h.inbound)
        assert await asyncio.to_thread(_post, h.port, _note_payload(), event="Note Hook") == 200
        await _until(lambda: len(h.inbound) > before)
        turn = h.inbound[before]
        await h.answer(42, [])
    assert "Your earlier reviews of this merge request" in turn.content
    assert "Проверил фильтр по статусу" in turn.content
    assert "флаг не учитывает отменённые" in turn.content
    assert "чужое замечание" not in turn.content


@pytest.mark.asyncio
async def test_notes_in_one_thread_are_debounced_into_one_run(tmp_path: Path) -> None:
    async with Harness(tmp_path, thread_debounce_seconds=0.3) as h:
        h.gitlab.discussions["d1"] = [_note("a.tyra"), _note("author", "img"), _note("author", "text")]
        for uuid in ("u1", "u2", "u3"):
            await asyncio.to_thread(_post, h.port, _note_payload(), event="Note Hook", event_uuid=uuid)
        await _until(lambda: len(h.inbound) == 1)
        await asyncio.sleep(0.5)
        assert len(h.inbound) == 1
        await h.answer(42, [])


@pytest.mark.asyncio
async def test_foreign_thread_does_not_start_a_run(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        h.gitlab.discussions["d1"] = [_note("lead", "nit"), _note("author", "done")]
        await h.channel.process(ReviewCandidate(kind="note", ref=MrRef("motors", 42), discussion_id="d1"))
    assert h.inbound == []
    assert h.telegram.sent == []


@pytest.mark.asyncio
async def test_mention_in_foreign_thread_only_notifies(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        h.gitlab.discussions["d1"] = [_note("lead", "nit"), _note("author", "@a.tyra look")]
        await h.channel.process(ReviewCandidate(kind="note", ref=MrRef("motors", 42), discussion_id="d1"))
    assert h.inbound == []
    assert "@a.tyra look" in h.telegram.text()


@pytest.mark.asyncio
async def test_replies_in_several_threads_are_checked_in_one_run(tmp_path: Path) -> None:
    async with Harness(tmp_path, thread_debounce_seconds=0.3) as h:
        h.gitlab.discussions["d1"] = [_note("a.tyra", "q1"), _note("author", "answer one")]
        h.gitlab.discussions["d2"] = [_note("a.tyra", "q2"), _note("author", "answer two")]
        h.gitlab.discussions["d3"] = [dict(_note("a.tyra", "q3"), resolvable=True, resolved=False)]
        for uuid, thread in (("u1", "d1"), ("u2", "d2")):
            await asyncio.to_thread(_post, h.port, _note_payload(thread), event="Note Hook", event_uuid=uuid)
        await _until(lambda: len(h.inbound) == 1)
        await asyncio.sleep(0.5)
        assert len(h.inbound) == 1
        prompt = h.inbound[0].content
        assert "answer one" in prompt and "answer two" in prompt
        await h.answer(42, [])


@pytest.mark.asyncio
async def test_a_thread_deleted_before_the_check_is_skipped_and_the_rest_is_checked(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        h.gitlab.discussions["d1"] = [_note("a.tyra", "q1"), _note("author", "answer one")]
        h.gitlab.discussions["d3"] = [dict(_note("a.tyra", "q3"), resolvable=True, resolved=False)]
        found = h.gitlab.get_discussion

        async def get_discussion(iid: int, discussion_id: str) -> dict[str, Any]:
            if discussion_id == "gone":
                raise GitLabApiError("GitLab 404 Not Found: 404 Discussion Not Found", status=404)
            return await found(iid, discussion_id)
        h.gitlab.get_discussion = get_discussion  # type: ignore[method-assign]
        h.channel._answered_threads[MrRef("motors", 42)] = ["gone"]
        task = asyncio.create_task(h.channel.process(ReviewCandidate(kind="note", ref=MrRef("motors", 42), discussion_id="d1")))
        await _until(lambda: len(h.inbound) == 1)
        assert "answer one" in h.inbound[0].content
        await h.reply_as_agent("gitlab-review:motors!42", _answer("Проверил", []))
        await task
    assert "Ревью не выполнено" not in h.telegram.text()


@pytest.mark.asyncio
async def test_hourly_limit_postpones_the_run_and_says_so_once(tmp_path: Path) -> None:
    async with Harness(tmp_path, max_runs_per_mr_per_hour=1) as h:
        await h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42)))
        await h.answer(42, [])
    async with Harness(tmp_path, max_runs_per_mr_per_hour=1) as h2:
        h2.gitlab.discussions["d1"] = [_note("a.tyra", "q1"), _note("author", "answer one")]
        h2.gitlab.discussions["d2"] = [_note("a.tyra", "q2"), _note("author", "answer two")]
        await h2.channel.process(ReviewCandidate(kind="note", ref=MrRef("motors", 42), discussion_id="d1"))
        h2.channel._schedule(ReviewCandidate(kind="note", ref=MrRef("motors", 42), discussion_id="d2"))
        await h2.channel.process(ReviewCandidate(kind="note", ref=MrRef("motors", 42), discussion_id="d2"))
        assert h2.inbound == []
        assert h2.telegram.text().count("Проверю в") == 1
        assert (MrRef("motors", 42), "notes") in h2.channel._deferred
        assert h2.channel._answered_threads[MrRef("motors", 42)] == ["d1", "d2"]


@pytest.mark.asyncio
async def test_publish_posts_only_approved_items(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.answer(
            42,
            [
                {"type": "discussion", "path": "a.cs", "line": 10, "body": "inline"},
                {"type": "note", "body": "general"},
                {"type": "reply", "discussion_id": "d1", "body": "answer"},
            ],
        )
        await h.channel.handle_telegram(_tg(1, "публикуй motors!42 1,3"))

    kinds = [kind for kind, _ in h.gitlab.writes]
    assert kinds == ["discussion", "reply"]
    body, position = h.gitlab.writes[0][1]
    assert body == "inline"
    assert position["new_line"] == 10 and position["head_sha"] == SHA


@pytest.mark.asyncio
async def test_publish_refused_when_branch_moved(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.answer(42, [{"type": "approve"}])
        h.gitlab.mr["sha"] = "b" * 40
        await h.channel.handle_telegram(_tg(1, "публикуй motors!42"))
    assert h.gitlab.writes == []
    assert "ветка изменилась" in h.telegram.text()


@pytest.mark.asyncio
async def test_other_chats_cannot_approve(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.answer(42, [{"type": "note", "body": "general"}])
        sent_before = len(h.telegram.sent)
        await h.channel.handle_telegram(_tg(1, "публикуй motors!42", chat="999", sender="999"))
    assert h.gitlab.writes == []
    assert len(h.telegram.sent) == sent_before


@pytest.mark.asyncio
async def test_cancel_drops_the_draft(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.answer(42, [{"type": "note", "body": "general"}])
        await h.channel.handle_telegram(_tg(1, "отмена motors!42"))
        await h.channel.handle_telegram(_tg(2, "публикуй motors!42"))
    assert h.gitlab.writes == []
    assert "нет черновика" in h.telegram.text()


@pytest.mark.asyncio
async def test_publish_reports_errors(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.answer(42, [{"type": "note", "body": "general"}])
        h.gitlab.fail_writes = True
        await h.channel.handle_telegram(_tg(1, "публикуй motors!42"))
    assert "ошибка" in h.telegram.text()


@pytest.mark.asyncio
async def test_progress_messages_are_not_drafts(tmp_path: Path) -> None:
    from nanobot.events import RetryWaitEvent

    async with Harness(tmp_path) as h:
        await h.channel.send(
            OutboundMessage(
                channel="gitlab_review",
                chat_id="gitlab-review:motors!42",
                content="retrying",
                event=RetryWaitEvent.__new__(RetryWaitEvent),
            )
        )
    assert h.telegram.sent == []


@pytest.mark.asyncio
async def test_answer_after_timeout_is_not_turned_into_a_draft(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.answer(42, [{"type": "approve"}], waiting=False)
        await h.channel.handle_telegram(_tg(1, "публикуй motors!42"))
    assert h.gitlab.writes == []
    assert "после таймаута" in h.telegram.text()


@pytest.mark.asyncio
async def test_timeout_stops_the_agent_turn(tmp_path: Path) -> None:
    async with Harness(tmp_path, review_timeout_s=0.05) as h:
        await h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42)))
    assert [message.content for message in h.inbound][-1] == "/stop"
    assert h.inbound[-1].chat_id == "gitlab-review:motors!42"
    assert "остановлено" in h.telegram.text()


@pytest.mark.asyncio
async def test_replaced_draft_needs_its_version(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.answer(42, [{"type": "note", "body": "first"}])
        await h.answer(42, [{"type": "note", "body": "second"}])
        await h.channel.handle_telegram(_tg(1, "публикуй motors!42"))
        await h.channel.handle_telegram(_tg(2, "публикуй motors!42/1"))
        assert h.gitlab.writes == []
        await h.channel.handle_telegram(_tg(3, "публикуй motors!42/2"))
    assert h.gitlab.writes == [("note", "second")]
    assert "Укажите версию" in h.telegram.text()
    assert "уже заменён" in h.telegram.text()


@pytest.mark.asyncio
async def test_group_chat_accepts_only_listed_senders(tmp_path: Path) -> None:
    group = "-100123"
    async with Harness(tmp_path, telegram_chat_id=group, telegram_user_ids=["49816954"]) as h:
        await h.answer(42, [{"type": "note", "body": "general"}])
        await h.channel.handle_telegram(_tg(1, "публикуй motors!42", chat=group, sender="777"))
        assert h.gitlab.writes == []
        await h.channel.handle_telegram(_tg(2, "публикуй motors!42", chat=group, sender="49816954"))
    assert h.gitlab.writes == [("note", "general")]


def test_group_chat_without_listed_senders_is_rejected() -> None:
    with pytest.raises(ValueError, match="telegramUserIds"):
        _config(3980, telegram_chat_id="-100123")


@pytest.mark.asyncio
async def test_failed_command_does_not_stop_polling(tmp_path: Path) -> None:
    class OneShotTelegram(FakeTelegram):
        def __init__(self) -> None:
            super().__init__()
            self.batches = [[_tg(1, "публикуй motors!42")], [_tg(2, "отмена motors!42")]]

        async def get_updates(self, offset: int | None, timeout_s: int = 30) -> list[TelegramMessage]:
            if self.batches:
                return self.batches.pop(0)
            await asyncio.sleep(3600)
            return []

    h = Harness(tmp_path)
    h.telegram = OneShotTelegram()
    h.channel._telegram = h.telegram  # type: ignore[assignment]
    h.expect(42)
    await h.answer(42, [{"type": "note", "body": "general"}])

    async def broken(iid: int) -> Any:
        raise GitLabApiError("gitlab down", 502)

    h.channel._merge_request = broken  # type: ignore[method-assign]
    async with h:
        await _until(lambda: "черновик отменён" in h.telegram.text())
    assert "Команда не выполнена" in h.telegram.text()


@pytest.mark.asyncio
async def test_own_mr_is_reviewed_when_enabled(tmp_path: Path) -> None:
    async with Harness(tmp_path, review_own_merge_requests=True, review_timeout_s=0.05) as h:
        h.gitlab.mr["author"] = {"username": "a.tyra"}
        await h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42)))
    prompt = h.inbound[0].content
    assert "review-gitlab-mrs" in prompt
    assert "reviewer's own merge request" in prompt


@pytest.mark.asyncio
async def test_own_mr_author_answer_to_the_bot_runs_thread_review(tmp_path: Path) -> None:
    async with Harness(tmp_path, review_own_merge_requests=True, review_timeout_s=0.05) as h:
        h.gitlab.mr["author"] = {"username": "a.tyra"}
        h.gitlab.discussions["d1"] = [_note("a.tyra", "🤖 issue"), _note("a.tyra", "fixed it")]
        await h.channel.process(ReviewCandidate(kind="note", ref=MrRef("motors", 42), discussion_id="d1"))
    assert "fixed it" in h.inbound[0].content


@pytest.mark.asyncio
async def test_approval_of_own_mr_is_never_drafted_or_published(tmp_path: Path) -> None:
    async with Harness(tmp_path, review_own_merge_requests=True) as h:
        h.gitlab.mr["author"] = {"username": "a.tyra"}
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        h.channel._pending["gitlab-review:motors!42"] = _PendingRun(future, SHA, "feat: thing", "", own=True, project="motors", ref=MrRef("motors", 42))
        await h.answer(42, [{"type": "note", "body": "general"}, {"type": "approve"}], waiting=False)
        assert "аппрув своего MR снят" in h.telegram.text()
        h.channel._state.save_draft(MrRef("motors", 42), SHA, (ProposedAction("approve"),), 9)
        await h.channel.handle_telegram(_tg(1, "публикуй motors!42/9"))
    assert ("approve", SHA) not in h.gitlab.writes
    assert "это ваш MR" in h.telegram.text()


def _write_lessons(directory: Path) -> None:
    directory.mkdir()
    for name, glob, body in (
        ("lead.md", "Pkg/AMLead/**", "Урок про лиды."),
        ("cs.md", "**/*.cs", "Урок про C#."),
    ):
        (directory / name).write_text(
            f'---\nname: {name}\ndescription: "x"\napplies_to: ["{glob}"]\nkeywords: []\n---\n\n{body}\n',
            encoding="utf-8",
        )


@pytest.mark.asyncio
async def test_matching_lessons_go_into_the_review_prompt(tmp_path: Path) -> None:
    _write_lessons(tmp_path / "memory")
    async with Harness(tmp_path, projects=[_motors(lessons_dir=str(tmp_path / "memory"))], review_timeout_s=0.05) as h:
        await h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42)))
    prompt = h.inbound[0].content
    assert "Урок про лиды." in prompt
    assert "Урок про C#." not in prompt


@pytest.mark.asyncio
async def test_lesson_failure_does_not_block_the_review(tmp_path: Path) -> None:
    _write_lessons(tmp_path / "memory")
    async with Harness(tmp_path, projects=[_motors(lessons_dir=str(tmp_path / "memory"))], review_timeout_s=0.05) as h:
        h.gitlab.fail_changes = True
        await h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42)))
    assert "review-gitlab-mrs" in h.inbound[0].content
    assert "Lessons from the review memory" not in h.inbound[0].content
    assert "ModifiedOnUtc" not in h.inbound[0].content


@pytest.mark.asyncio
async def test_changed_element_with_old_modified_date_goes_into_the_review_prompt(tmp_path: Path) -> None:
    async with Harness(tmp_path, review_timeout_s=0.05) as h:
        await h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42)))
    assert "- Pkg/AMLead/Schemas/LeadPage/descriptor.json" in h.inbound[0].content


@pytest.mark.asyncio
async def test_english_title_in_cyrillic_goes_into_the_review_prompt(tmp_path: Path) -> None:
    async with Harness(tmp_path, review_timeout_s=0.05) as h:
        h.gitlab.changes.append({
            "new_path": "Pkg/AMLead/Resources/LeadPage.ClientUnit/resource.en-US.xml",
            "diff": '@@ -0,0 +1 @@\n+<Item Name="Caption" Value="Страница лида" />',
        })
        await h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42)))
    assert 'resource.en-US.xml: "Страница лида" — Cyrillic text in en-US' in h.inbound[0].content


@pytest.mark.asyncio
async def test_reply_to_draft_publishes_that_draft(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.answer(42, [{"type": "note", "body": "first"}, {"type": "note", "body": "second"}])
        draft_message = 1000 + len(h.telegram.sent)
        await h.answer(43, [{"type": "note", "body": "other mr"}])
        await h.channel.handle_telegram(_tg(1, "публикуй 2", reply_to=draft_message))
        await h.channel.handle_telegram(_tg(2, "публикуй 1,3", reply_to=draft_message))
    assert h.gitlab.writes == [("note", "second")]
    assert "нет черновика для публикации" in h.telegram.text()


@pytest.mark.asyncio
async def test_reply_to_replaced_draft_is_refused(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.answer(42, [{"type": "note", "body": "old"}])
        old_message = 1000 + len(h.telegram.sent)
        await h.answer(42, [{"type": "note", "body": "new"}])
        await h.channel.handle_telegram(_tg(1, "публикуй", reply_to=old_message))
        await h.channel.handle_telegram(_tg(2, "отмена", reply_to=old_message))
    assert h.gitlab.writes == []
    assert "уже заменён" in h.telegram.text()
    assert "Ничего не отменено" in h.telegram.text()


@pytest.mark.asyncio
async def test_reply_cancel_drops_the_draft(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.answer(42, [{"type": "note", "body": "general"}])
        message = 1000 + len(h.telegram.sent)
        await h.channel.handle_telegram(_tg(1, "отмена", reply_to=message))
        await h.channel.handle_telegram(_tg(2, "публикуй motors!42"))
    assert h.gitlab.writes == []
    assert "черновик отменён" in h.telegram.text()


@pytest.mark.asyncio
async def test_bare_publish_applies_to_the_only_waiting_draft(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.answer(42, [{"type": "note", "body": "general"}])
        await h.channel.handle_telegram(_tg(1, "Публикуй"))
    assert h.gitlab.writes == [("note", "general")]


@pytest.mark.asyncio
async def test_bare_publish_with_several_drafts_asks_which(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.answer(42, [{"type": "note", "body": "first"}])
        await h.answer(43, [{"type": "note", "body": "second"}])
        await h.channel.handle_telegram(_tg(1, "публикуй"))
        await h.channel.handle_telegram(_tg(2, "отмена"))
    assert h.gitlab.writes == []
    assert "Черновиков несколько" in h.telegram.text()
    assert "motors!42/1" in h.telegram.text() and "motors!43/1" in h.telegram.text()


@pytest.mark.asyncio
async def test_draft_names_the_task(tmp_path: Path) -> None:
    async with Harness(tmp_path, review_timeout_s=0.5) as h:
        task = asyncio.create_task(h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42))))
        await _until(lambda: len(h.inbound) == 1)
        await h.channel.send(
            OutboundMessage(channel="gitlab_review", chat_id="gitlab-review:motors!42",
                            content=f"S\n\n```{ACTIONS_FENCE}\n{{\"actions\": []}}\n```")
        )
        await task
    text = h.telegram.text()
    assert "Задача: AMCRM-16127 — Доработать интеграцию" in text
    assert "https://app.clickup.com/t/AMCRM-16127" in text
    assert h.tasks.asked == ["AMCRM-16127", "AMCRM-16130"]
    assert "AMCRM-99999" not in text


@pytest.mark.asyncio
async def test_each_review_starts_its_own_claude_session(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        first = await h.review(42, [{"type": "note", "body": "a"}])
        h.gitlab.mr["sha"] = "f" * 40
        second = await h.review(42, [{"type": "note", "body": "b"}])
    sessions = [message.metadata["claude_cli"] for message in (first, second)]
    assert sessions[0]["session_id"] != sessions[1]["session_id"]
    assert not sessions[0]["resume"] and not sessions[1]["resume"]


@pytest.mark.asyncio
async def test_question_about_a_draft_continues_its_review_session(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        review = await h.review(42, [{"type": "note", "body": "флаг не сбрасывается"}])
        draft_message = 1000 + len(h.telegram.sent)
        turn = await h.say(1, "почему флаг не сбрасывается?", reply_to=draft_message)
        assert turn.metadata["claude_cli"] == {
            "session_id": review.metadata["claude_cli"]["session_id"], "resume": True, "cwd": REPO,
        }
        assert "почему флаг не сбрасывается?" in turn.content
        assert "1. [общий комментарий] флаг не сбрасывается" in turn.content
        await h.reply_as_agent("gitlab-review:motors!42", "Потому что присваивается только true.")
        answer_message = 1000 + len(h.telegram.sent)
        assert h.telegram.sent[-1][1] == "motors!42 · Потому что присваивается только true."

        follow_up = await h.say(2, "а в C#?", reply_to=answer_message)
        assert follow_up.metadata["claude_cli"]["session_id"] == review.metadata["claude_cli"]["session_id"]
        await h.reply_as_agent("gitlab-review:motors!42", "Тоже нет.")
    assert h.gitlab.writes == []


@pytest.mark.asyncio
async def test_question_without_reply_goes_to_the_only_waiting_draft(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        review = await h.review(42, [{"type": "note", "body": "a"}])
        turn = await h.say(1, "уточни второе замечание")
        await h.reply_as_agent("gitlab-review:motors!42", "Уточняю.")
    assert turn.metadata["claude_cli"]["session_id"] == review.metadata["claude_cli"]["session_id"]


@pytest.mark.asyncio
async def test_revised_draft_becomes_a_new_version(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.review(42, [{"type": "note", "body": "old"}, {"type": "note", "body": "keep"}])
        await h.say(1, "убери первое замечание")
        await h.reply_as_agent("gitlab-review:motors!42", _answer("Убрал.", [{"type": "note", "body": "keep"}]))
        assert "Черновик motors!42/2" in h.telegram.text()
        await h.channel.handle_telegram(_tg(2, "публикуй motors!42/1"))
        assert h.gitlab.writes == []
        await h.channel.handle_telegram(_tg(3, "публикуй motors!42/2"))
    assert h.gitlab.writes == [("note", "keep")]


@pytest.mark.asyncio
async def test_agent_decision_publishes_on_the_humans_own_words(tmp_path: Path) -> None:
    decision = {"decision": "publish", "iid": 42, "items": [2]}
    async with Harness(tmp_path) as h:
        await h.review(42, [{"type": "note", "body": "one"}, {"type": "note", "body": "two"}])
        await h.say(1, "выкатывай второе")
        await h.reply_as_agent("gitlab-review:motors!42", _answer("Понял.", decision=decision))
    assert h.gitlab.writes == [("note", "two")]
    assert "motors!42: публикую по вашему «выкатывай второе»." in h.telegram.text()


@pytest.mark.asyncio
async def test_decision_next_to_a_revised_draft_is_not_executed(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.review(42, [{"type": "note", "body": "one"}])
        await h.say(1, "перепиши и публикуй")
        await h.reply_as_agent(
            "gitlab-review:motors!42",
            _answer("Готово.", [{"type": "note", "body": "new"}], {"decision": "publish", "iid": 42}),
        )
    assert h.gitlab.writes == []
    assert "сначала посмотрите новую версию" in h.telegram.text()


@pytest.mark.asyncio
async def test_question_about_an_earlier_review_brings_its_archive_entry(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.review(42, [{"type": "note", "body": "старое замечание про флаг"}])
        await h.channel.handle_telegram(_tg(1, "публикуй motors!42"))
        h.gitlab.mr["description"] = "Closes AMCRM-20000"
        await h.review(43, [{"type": "note", "body": "новое"}])
        turn = await h.say(2, "что было в ревью по AMCRM-16127?", reply_to=1000 + len(h.telegram.sent))
        await h.reply_as_agent("gitlab-review:motors!43", "Там был флаг.")
    assert "From the archive" in turn.content
    assert "старое замечание про флаг" in turn.content
    assert "опубликовано" in turn.content
    entries = sorted((tmp_path / "archive" / "motors").glob("*.md"))
    assert [entry.name for entry in entries] == ["00001-mr42.md", "00002-mr43.md"]
    assert "AMCRM-16127" in entries[0].read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_talk_without_any_review_gets_its_own_session(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        turn = await h.say(1, "что ты умеешь?")
        chat_id = turn.chat_id
        assert chat_id.startswith("gitlab-review:chat-")
        assert turn.metadata["claude_cli"]["resume"] is False
        await h.reply_as_agent(chat_id, "Ревьюить MR.")
        follow_up = await h.say(2, "а ещё?", reply_to=1000 + len(h.telegram.sent))
        await h.reply_as_agent(chat_id, "Всё.")
    assert follow_up.metadata["claude_cli"] == {
        "session_id": turn.metadata["claude_cli"]["session_id"], "resume": True, "cwd": REPO,
    }


@pytest.mark.asyncio
async def test_cancel_without_a_draft_says_so(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.channel.handle_telegram(_tg(1, "отмена motors!42"))
    assert "нет черновика для отмены" in h.telegram.text()


@pytest.mark.asyncio
async def test_question_about_a_draft_without_archive_entry_starts_one(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.answer(42, [{"type": "note", "body": "old draft"}])
        turn = await h.say(1, "почему так?", reply_to=1000 + len(h.telegram.sent))
        await h.reply_as_agent("gitlab-review:motors!42", "Потому что.")
    assert turn.metadata["claude_cli"]["resume"] is False
    assert "old draft" in turn.content
    assert "MR motors!42" in turn.content
    assert h.channel._state.latest_review(MrRef("motors", 42)) is not None


@pytest.mark.asyncio
async def test_slash_message_is_talked_about_like_any_other(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        turn = await h.say(1, "/start")
        await h.reply_as_agent(turn.chat_id, "Я ревьюер.")
    assert not turn.content.startswith("/")
    assert "> /start" in turn.content
    assert h.telegram.sent[-1][1] == "Я ревьюер."


def _people(body: str) -> str:
    return f"\n\n```gitlab-review-people\n{body}\n```"


def _profile(*lines: str) -> str:
    body = "\n".join(lines)
    return f"Готово.\n\n```gitlab-review-profile\n{body}\n```"


@pytest.mark.asyncio
async def test_notes_after_a_review_are_evidence_not_a_profile(tmp_path: Path) -> None:
    people = tmp_path / "people"
    async with Harness(tmp_path, people_dir=str(people)) as h:
        first = await h.review(42, [{"type": "note", "body": "a"}])
        assert "You may write only about: author" in first.content
        before = len(h.inbound)
        h.gitlab.mr["sha"] = "f" * 40
        task = asyncio.create_task(h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42))))
        await _until(lambda: len(h.inbound) > before)
        await h.reply_as_agent(
            "gitlab-review:motors!42",
            _answer("S", [])
            + _people('{"people": [{"username": "author", "notes": ["отвечает скрином"]},'
                      ' {"username": "stranger", "notes": ["что-то"]}]}'),
        )
        await task
        evidence = h.channel._state.evidence_for("author", datetime.now() - timedelta(days=1))
        stranger = h.channel._state.evidence_users(datetime.now() - timedelta(days=1))
    assert [(iid, text) for _, iid, text in evidence] == [(MrRef("motors", 42), "отвечает скрином")]
    assert stranger == ["author"]
    assert not (people / "author.md").exists()
    assert "отвечает скрином" not in h.telegram.text()
    assert "```gitlab-review-people" not in h.telegram.text()


@pytest.mark.asyncio
async def test_daily_consolidation_builds_the_profile_from_evidence_and_own_words(tmp_path: Path) -> None:
    people = tmp_path / "people"
    async with Harness(tmp_path, people_dir=str(people)) as h:
        await h.review(42, [{"type": "note", "body": "a"}])
        h.channel._state.add_evidence("author", "motors", 42, "отвечает скрином переписки")
        h.gitlab.discussions["d1"] = [
            _note("a.tyra", "вопрос"),
            dict(_note("author", "Відповідальний аналітик дав обгрунтовну відповідь"), created_at="2026-10-02T07:30:29Z"),
        ]
        h.gitlab.discussions["d2"] = [_note("author", "чужой тред"), _note("other", "не наш")]
        task = asyncio.create_task(h.channel.dream())
        await _until(lambda: "gitlab-review:dream-author" in h.channel._pending)
        prompt = h.inbound[-1].content
        assert "отвечает скрином переписки" in prompt
        assert "motors!42: Відповідальний аналітик дав обгрунтовну відповідь" in prompt
        assert "не наш" not in prompt
        await h.reply_as_agent(
            "gitlab-review:dream-author",
            _profile(
                "## Communication",
                "- Пишет по-украински, коротко; на вопрос отвечает скрином переписки (motors!42)",
                "## Code habits",
                "## Strengths and areas",
            ),
        )
        await task
    profile = (people / "author.md").read_text(encoding="utf-8")
    assert "## Communication\n- Пишет по-украински" in profile
    assert "author: +1 −0\n+ Пишет по-украински" in h.telegram.text()
    assert "ночная сводка" in h.telegram.text()


@pytest.mark.asyncio
async def test_profile_that_breaks_the_rules_is_not_written(tmp_path: Path) -> None:
    people = tmp_path / "people"
    async with Harness(tmp_path, people_dir=str(people)) as h:
        await h.review(42, [])
        h.channel._state.add_evidence("author", "motors", 42, "x")
        task = asyncio.create_task(h.channel.dream())
        await h.reply_as_agent("gitlab-review:dream-author", _profile("## Communication", "- ленивый (motors!42)"))
        await task
    assert not (people / "author.md").exists()
    assert "профиль не обновлён" in h.telegram.text()


@pytest.mark.asyncio
async def test_profile_goes_into_the_next_review(tmp_path: Path) -> None:
    people = tmp_path / "people"
    people.mkdir()
    (people / "author.md").write_text(
        "---\nname: dev_author\n---\n\n# author\n\n## Communication\n- Пишет по-украински (motors!1)\n"
        "## Code habits\n## Strengths and areas\n",
        encoding="utf-8",
    )
    async with Harness(tmp_path, people_dir=str(people)) as h:
        review = await h.review(42, [])
    assert "### author" in review.content
    assert "## Communication\n- Пишет по-украински (motors!1)" in review.content
    assert "name: dev_author" not in review.content


@pytest.mark.asyncio
async def test_human_can_ask_to_remember_a_mentioned_developer(tmp_path: Path) -> None:
    people = tmp_path / "people"
    async with Harness(tmp_path, people_dir=str(people)) as h:
        await h.review(42, [{"type": "note", "body": "a"}])
        turn = await h.say(1, "запомни: @i.petrov просит пример кода к замечанию")
        assert "i.petrov" in turn.content and "author" in turn.content
        await h.reply_as_agent(
            "gitlab-review:motors!42",
            "Запомнил." + _people('{"people": [{"username": "i.petrov", "notes": ["просит пример кода"]}]}'),
        )
        evidence = h.channel._state.evidence_for("i.petrov", datetime.now() - timedelta(days=1))
    assert [text for _, _, text in evidence] == ["просит пример кода"]


@pytest.mark.asyncio
async def test_without_a_people_directory_nothing_is_asked_or_filed(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        review = await h.review(42, [])
    assert "gitlab-review-people" not in review.content


@pytest.mark.asyncio
async def test_excluded_developer_is_never_profiled(tmp_path: Path) -> None:
    people = tmp_path / "people"
    people.mkdir()
    (people / "author.md").write_text("# author\n## Communication\n- старое\n", encoding="utf-8")
    async with Harness(tmp_path, people_dir=str(people), people_excluded=["Author"]) as h:
        review = await h.review(42, [])
        assert "gitlab-review-people" not in review.content
        assert "старое" not in review.content
        before = len(h.inbound)
        h.gitlab.mr["sha"] = "f" * 40
        task = asyncio.create_task(h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42))))
        await _until(lambda: len(h.inbound) > before)
        await h.reply_as_agent(
            "gitlab-review:motors!42",
            _answer("S", []) + _people('{"people": [{"username": "author", "notes": ["новое"]}]}'),
        )
        await task
        h.channel._state.add_evidence("author", "motors", 42, "подложено")
        inbound = len(h.inbound)
        await h.channel.dream()
        evidence = h.channel._state.evidence_for("author", datetime.now() - timedelta(days=1))
    assert [text for _, _, text in evidence] == ["подложено"]
    assert len(h.inbound) == inbound


@pytest.mark.asyncio
async def test_plain_message_continues_the_latest_conversation(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        first = await h.say(1, "есть ещё MR без ревью?")
        await h.reply_as_agent(first.chat_id, "Разобрать ответ в motors!42?")
        second = await h.say(2, "Да")
        await h.reply_as_agent(second.chat_id, "Разобрал.")
    assert second.chat_id == first.chat_id
    assert second.metadata["claude_cli"] == {
        "session_id": first.metadata["claude_cli"]["session_id"], "resume": True, "cwd": REPO,
    }


@pytest.mark.asyncio
async def test_draft_from_a_conversation_names_its_mr_and_can_be_published(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        turn = await h.say(1, "разбери ответ в треде motors!42")
        await h.reply_as_agent(
            turn.chat_id,
            "Предлагаю ответить так:\n\n```gitlab-review-actions\n"
            '{"iid": 42, "actions": [{"type": "reply", "discussion_id": "d1", "body": "Принято"}]}\n```',
        )
        assert "Черновик motors!42/1" in h.telegram.text()
        assert "Черновик из разговора." in h.telegram.text()
        assert "motors!42 · Предлагаю ответить так:\n\n(черновик — следующим сообщением)" in h.telegram.text()
        assert "Принято" in h.telegram.text()
        await h.channel.handle_telegram(_tg(2, "публикуй", reply_to=1000 + len(h.telegram.sent)))
        review = h.channel._state.latest_review(MrRef("motors", 42))
    assert h.gitlab.writes == [("reply", ("d1", "Принято"))]
    assert review is not None and review.kind == "conversation"


@pytest.mark.asyncio
async def test_draft_without_an_mr_is_not_dropped_silently(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        turn = await h.say(1, "что ответить?")
        await h.reply_as_agent(
            turn.chat_id,
            'Так:\n\n```gitlab-review-actions\n{"actions": [{"type": "note", "body": "x"}]}\n```',
        )
    assert "не указан MR" in h.telegram.text()
    assert h.channel._state.pending_drafts(["motors"]) == []


ENGLISH = (
    "The revert is exact. Excluding the CI scripts, the branch matches the commit before the merge "
    "with no differences, and nothing references the removed code anymore."
)


@pytest.mark.asyncio
async def test_english_summary_is_asked_again_in_russian_in_the_same_session(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        task = asyncio.create_task(h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42))))
        await _until(lambda: len(h.inbound) == 1)
        session = h.inbound[0].metadata["claude_cli"]["session_id"]
        await h.channel.send(OutboundMessage(channel="gitlab_review", chat_id="gitlab-review:motors!42",
                                             content=_answer(ENGLISH, [{"type": "note", "body": "Ревёрт точный"}])))
        await _until(lambda: len(h.inbound) == 2)
        assert h.inbound[1].metadata["claude_cli"] == {"session_id": session, "resume": True, "cwd": REPO}
        assert "in Russian" in h.inbound[1].content
        assert h.telegram.sent == []
        await h.channel.send(OutboundMessage(channel="gitlab_review", chat_id="gitlab-review:motors!42",
                                             content=_answer("Ревёрт точный, замечаний нет.", [{"type": "note", "body": "Ревёрт точный"}])))
        await task
    assert "Ревёрт точный, замечаний нет." in h.telegram.text()
    assert "The revert is exact" not in h.telegram.text()


@pytest.mark.asyncio
async def test_english_twice_is_delivered_rather_than_looping(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        task = asyncio.create_task(h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42))))
        await _until(lambda: len(h.inbound) == 1)
        for expected in (2, 2):
            await h.channel.send(OutboundMessage(channel="gitlab_review", chat_id="gitlab-review:motors!42",
                                                 content=_answer(ENGLISH, [])))
            await _until(lambda: len(h.inbound) == expected)
        await task
    assert "The revert is exact" in h.telegram.text()


def test_russian_prose_with_code_is_not_english() -> None:
    from nanobot.channels.gitlab_review.proposals import written_in_english

    text = "Флаг `BnzIsHideSendForImplementationButton` нигде не сбрасывается в `false`, см. https://gitlab.example.com/a/b"
    assert not written_in_english(text)
    assert written_in_english(ENGLISH)


def _change(path: str, diff: str) -> dict[str, Any]:
    return {"old_path": path, "new_path": path, "diff": diff}


SHA_B = "ab" * 20


def _revert_setup(h: Harness, revert_diff: str) -> None:
    h.gitlab.commits = [
        'Revert "Merge branch \'AMDEV-310\'"\n\nThis reverts merge request !5937',
        f'Revert "fix"\n\nThis reverts commit {SHA_B}.',
    ]
    h.gitlab.raw_by_iid[5937] = _raw("a.cs", "@@ -1 +1,2 @@\n-old\n+new\n+added")
    h.gitlab.changes_by_sha[SHA_B] = [_change("b.js", "@@ -1 +1 @@\n-x\n+y")]
    h.gitlab.raw_by_iid[42] = _raw("a.cs", revert_diff) + _raw("b.js", "@@ -1 +1 @@\n-y\n+x")


def _raw(path: str, hunks: str) -> str:
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{hunks}\n"


@pytest.mark.asyncio
async def test_exact_revert_is_skipped_with_a_notice(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        _revert_setup(h, "@@ -1,2 +1 @@\n-new\n-added\n+old")
        await h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42)))
    assert h.inbound == []
    assert "motors!42 — ревёрт !5937, abababab, ревью пропущено. Проверить всё же: «проверь motors!42»." in h.telegram.text()


@pytest.mark.asyncio
async def test_revert_that_changes_anything_else_is_reviewed(tmp_path: Path) -> None:
    async with Harness(tmp_path, review_timeout_s=0.05) as h:
        _revert_setup(h, "@@ -1,2 +1 @@\n-new\n-added\n+old\n+sneaked in")
        await h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42)))
    assert "review-gitlab-mrs" in h.inbound[0].content


@pytest.mark.asyncio
async def test_revert_mixed_with_new_commits_is_reviewed(tmp_path: Path) -> None:
    async with Harness(tmp_path, review_timeout_s=0.05) as h:
        _revert_setup(h, "@@ -1,2 +1 @@\n-new\n-added\n+old")
        h.gitlab.commits.append("fix: new code")
        await h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42)))
    assert "review-gitlab-mrs" in h.inbound[0].content


@pytest.mark.asyncio
async def test_requested_review_runs_even_for_a_revert(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        h.gitlab.commits = ["Revert \"x\"\n\nThis reverts merge request !1"]
        await h.channel.handle_telegram(_tg(1, "Проверь motors!42"))
        await _until(lambda: len(h.inbound) == 1)
        assert "review-gitlab-mrs" in h.inbound[0].content
        assert "motors!42: запускаю ревью." in h.telegram.text()
        await h.reply_as_agent("gitlab-review:motors!42", _answer("Ревёрт точный.", []))


async def _vpn_control(answers: dict[str, str]) -> tuple[asyncio.AbstractServer, str, list[str]]:
    seen: list[str] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line = (await reader.readline()).decode().strip()
        seen.append(line)
        writer.write((answers.get(line.split()[0], "error: ?") + "\n").encode())
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, f"127.0.0.1:{server.sockets[0].getsockname()[1]}", seen


@pytest.mark.asyncio
async def test_vpn_waiting_for_a_code_asks_once_and_takes_the_reply(tmp_path: Path) -> None:
    server, endpoint, seen = await _vpn_control({"status": "needs_code", "code": "ok"})
    async with server:
        async with Harness(tmp_path, vpn_control=endpoint, vpn_check_interval_s=0.02) as h:
            await _until(lambda: "ждёт код подтверждения" in h.telegram.text())
            await asyncio.sleep(0.1)
            assert h.telegram.text().count("ждёт код подтверждения") == 1
            await h.channel.handle_telegram(_tg(1, "123456"))
    assert "code 123456" in seen
    assert "код принят, Jira доступна" in h.telegram.text()
    assert h.inbound == []


@pytest.mark.asyncio
async def test_rejected_vpn_code_asks_for_another(tmp_path: Path) -> None:
    server, endpoint, _ = await _vpn_control({"status": "ok", "code": "error: Kerio did not accept the code"})
    async with server:
        async with Harness(tmp_path, vpn_control=endpoint, vpn_check_interval_s=10) as h:
            await h.channel.handle_telegram(_tg(1, "654321"))
    assert "код не принят (Kerio did not accept the code). Пришлите новый." in h.telegram.text()


@pytest.mark.asyncio
async def test_six_digits_are_a_question_without_a_vpn(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        turn = await h.say(1, "123456")
        await h.reply_as_agent(turn.chat_id, "Это не MR.")
    assert "> 123456" in turn.content


@pytest.mark.asyncio
async def test_vpn_down_for_a_while_is_reconnected_on_its_own(tmp_path: Path) -> None:
    server, endpoint, seen = await _vpn_control({"status": "down", "reconnect": "ok"})
    async with server:
        async with Harness(tmp_path, vpn_control=endpoint, vpn_check_interval_s=0.02, vpn_reconnect_after_s=0.05) as h:
            await _until(lambda: seen.count("reconnect") >= 3)
    assert h.telegram.text().count("Kerio VPN не подключён") == 1
    assert "Переподключаю сам" in h.telegram.text()


@pytest.mark.asyncio
async def test_jira_down_behind_a_working_vpn_is_reported_once_and_not_reconnected(tmp_path: Path) -> None:
    server, endpoint, seen = await _vpn_control({"status": "jira_down", "reconnect": "ok"})
    async with server:
        async with Harness(tmp_path, vpn_control=endpoint, vpn_check_interval_s=0.01, vpn_reconnect_after_s=0.02) as h:
            await _until(lambda: seen.count("status") >= 10)
    assert "reconnect" not in seen
    assert h.telegram.text().count("Jira не отвечает") == 1
    assert "ждёт код" not in h.telegram.text()


@pytest.mark.asyncio
async def test_vpn_waiting_for_a_code_is_not_repeated_until_it_works_again(tmp_path: Path) -> None:
    answers = {"status": "needs_code"}
    server, endpoint, seen = await _vpn_control(answers)
    async with server:
        async with Harness(tmp_path, vpn_control=endpoint, vpn_check_interval_s=0.01) as h:
            await _until(lambda: seen.count("status") >= 5)
            assert h.telegram.text().count("ждёт код подтверждения") == 1
            answers["status"] = "ok"
            await _until(lambda: seen.count("status") >= 8)
            answers["status"] = "needs_code"
            await _until(lambda: h.telegram.text().count("ждёт код подтверждения") == 2)


@pytest.mark.asyncio
async def test_bot_commands_fill_the_menu_and_stay_clear_of_nanobot_commands(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        assert [name for name, _ in h.telegram.commands] == ["queue", "review", "drafts", "state", "vpn"]
    _check_bot_commands()


@pytest.mark.asyncio
async def test_menu_commands_queue_reviews_and_report(tmp_path: Path) -> None:
    async with Harness(tmp_path, auto_publish=True) as h:
        await h.channel.handle_telegram(_tg(1, "/review@MyReviewerBot motors!42"))
        await h.channel.handle_telegram(_tg(2, "/review"))
        await h.channel.handle_telegram(_tg(3, "/drafts"))
        await h.channel.handle_telegram(_tg(4, "/state"))
        await h.channel.handle_telegram(_tg(5, "/queue"))
        assert "motors!42: запускаю ревью" in h.telegram.text()
        assert "Укажите проект и номер MR" in h.telegram.text()
        assert "Нет черновиков, ждущих решения." in h.telegram.text()
        assert "motors: автоапрув выключен, автопубликация включена" in h.telegram.text()
        assert "Ищу MR без ревью" in h.telegram.text()
        await _until(lambda: len(h.inbound) == 1)
        await h.answer(42, [])
    assert not any(m.content.startswith("/") for m in h.inbound)


@pytest.mark.asyncio
async def test_human_can_ask_to_reconnect_the_vpn(tmp_path: Path) -> None:
    server, endpoint, seen = await _vpn_control({"status": "ok", "reconnect": "ok"})
    async with server:
        async with Harness(tmp_path, vpn_control=endpoint, vpn_check_interval_s=10) as h:
            await h.channel.handle_telegram(_tg(1, "Переподключи VPN"))
    assert "reconnect" in seen
    assert "Kerio VPN: переподключаю (по вашей просьбе)." in h.telegram.text()
    assert h.inbound == []


@pytest.mark.asyncio
async def test_nothing_is_published_into_a_merged_mr_even_with_the_branch_unchanged(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.answer(42, [{"type": "discussion", "path": "a.cs", "line": 10, "body": "inline"}, {"type": "approve"}])
        h.gitlab.mr["state"] = "merged"
        await h.channel.handle_telegram(_tg(1, "публикуй motors!42"))
        await h.channel.handle_telegram(_tg(2, "публикуй motors!42"))
    assert h.gitlab.writes == []
    assert "motors!42: MR уже смёржен. Черновик снят, ничего не опубликовано." in h.telegram.text()
    assert "нет черновика" in h.telegram.text()


@pytest.mark.asyncio
async def test_merge_webhook_withdraws_the_waiting_draft(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.answer(42, [{"type": "note", "body": "general"}])
        h.gitlab.mr["state"] = "merged"
        await h.channel.process(ReviewCandidate(kind="closed", ref=MrRef("motors", 42)))
        await h.channel.handle_telegram(_tg(1, "публикуй motors!42"))
    assert h.gitlab.writes == []
    assert "motors!42: MR смёржен, черновик снят — публиковать в него нечего." in h.telegram.text()
    assert "нет черновика" in h.telegram.text()


@pytest.mark.asyncio
async def test_close_webhook_keeps_the_draft_of_a_reopened_mr(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.answer(42, [{"type": "note", "body": "general"}])
        await h.channel.process(ReviewCandidate(kind="closed", ref=MrRef("motors", 42)))
        await h.channel.handle_telegram(_tg(1, "публикуй motors!42"))
    assert h.gitlab.writes == [("note", "general")]




@pytest.mark.asyncio
async def test_comment_on_a_line_gitlab_cannot_show_goes_out_as_a_general_note(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.answer(42, [{"type": "discussion", "path": "bundle.js", "line": 275478, "body": "замечание"}])
        h.gitlab.reject_lines = True
        await h.channel.handle_telegram(_tg(1, "публикуй motors!42"))
    assert h.gitlab.writes == [("note", "`bundle.js:275478`\n\nзамечание")]
    assert "опубликовано общим комментарием" in h.telegram.text()


@pytest.mark.asyncio
async def test_failed_items_stay_in_a_new_draft_to_retry(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.answer(42, [{"type": "note", "body": "one"}])
        h.gitlab.fail_writes = True
        await h.channel.handle_telegram(_tg(1, "публикуй motors!42"))
        assert "повторить: «публикуй motors!42/2»" in h.telegram.text()
        h.gitlab.fail_writes = False
        await h.channel.handle_telegram(_tg(2, "публикуй motors!42/2"))
    assert h.gitlab.writes == [("note", "one")]


@pytest.mark.asyncio
async def test_new_commits_do_not_hold_back_a_thread_reply(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.answer(
            42,
            [
                {"type": "reply", "discussion_id": "d1", "body": "Потому что так короче"},
                {"type": "discussion", "path": "a.cs", "line": 3, "body": "inline"},
                {"type": "approve"},
            ],
        )
        h.gitlab.mr["sha"] = "b" * 40
        await h.channel.handle_telegram(_tg(1, "публикуй motors!42"))
    assert h.gitlab.writes == [("reply", ("d1", "Потому что так короче"))]
    assert "2. инлайн a.cs:3: пропущено — ветка изменилась после ревью" in h.telegram.text()
    assert "3. аппрув MR: пропущено — ветка изменилась после ревью" in h.telegram.text()


def _open_mr(iid: int, sha: str, **extra: Any) -> dict[str, Any]:
    return {"iid": iid, "sha": sha, "title": f"feat {iid}", "author": {"username": "author"}, "draft": False, **extra}


@pytest.mark.asyncio
async def test_catch_up_queues_only_mrs_without_a_finished_review(tmp_path: Path) -> None:
    async with Harness(tmp_path, catch_up_days=0, review_timeout_s=0.05) as h:
        await h.review(42, [])
        h.gitlab.open_mrs = [
            _open_mr(42, SHA),
            _open_mr(43, "c" * 40),
            _open_mr(44, "d" * 40, draft=True),
            _open_mr(45, "e" * 40, author={"username": "a.tyra"}),
        ]
        h.gitlab.mr["sha"] = "c" * 40
        before = len(h.inbound)
        await h.channel.handle_telegram(_tg(1, "проверь новые"))
        await _until(lambda: len(h.inbound) > before)
    assert "Нашёл MR без ревью текущей версии (за 3 дн.), ставлю в очередь:\nmotors!43 feat 43" in h.telegram.text()
    assert "motors!42 feat 42" not in h.telegram.text() and "motors!44" not in h.telegram.text() and "motors!45" not in h.telegram.text()
    assert "Run the review-gitlab-mrs skill for merge request !43" in h.inbound[before].content


@pytest.mark.asyncio
async def test_interrupted_review_is_caught_up(tmp_path: Path) -> None:
    async with Harness(tmp_path, catch_up_days=0) as h:
        h.channel._state.start_review(
            project="motors", iid=42, title="t", web_url="", task_keys=[], kind="review", session_id="s", head_sha=SHA,
        )
        assert not h.channel._state.reviewed_head(MrRef("motors", 42), SHA)
        h.gitlab.open_mrs = [_open_mr(42, SHA)]
        await h.channel.catch_up(asked=True)
    assert "motors!42 feat 42" in h.telegram.text()


@pytest.mark.asyncio
async def test_nothing_new_is_said_only_when_asked(tmp_path: Path) -> None:
    async with Harness(tmp_path, catch_up_days=0) as h:
        await h.channel.catch_up()
        assert h.telegram.sent == []
        await h.channel.catch_up(asked=True)
    assert "motors: открытых MR без ревью за последние 3 дн. нет." in h.telegram.text()


@pytest.mark.asyncio
async def test_the_same_commit_is_not_reviewed_twice_from_webhooks(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.review(42, [])
        before = len(h.inbound)
        await h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42)))
    assert len(h.inbound) == before


@pytest.mark.asyncio
async def test_attachments_go_to_a_readable_folder_per_mr(tmp_path: Path) -> None:
    async with Harness(tmp_path, attachments_dir="/home/u/review-attachments/") as h:
        review = await h.review(42, [])
        turn = await h.say(1, "посмотри скриншот в задаче")
        await h.reply_as_agent(turn.chat_id, "Посмотрел.")
    for prompt in (review.content, turn.content):
        assert "download them into /home/u/review-attachments/motors/42" in prompt
        assert "Never open any other file in its place" in prompt


@pytest.mark.asyncio
async def test_without_an_attachments_folder_nothing_is_said(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        review = await h.review(42, [])
    assert "Attachments (screenshots" not in review.content


@pytest.mark.asyncio
async def test_a_report_is_sent_as_a_document(tmp_path: Path) -> None:
    reports = tmp_path / "reports" / "motors"
    reports.mkdir(parents=True)
    report = reports / "Характеристики команды.docx"
    report.write_bytes(b"docx")
    async with Harness(tmp_path, reports_dir=str(tmp_path / "reports")) as h:
        await h.review(42, [])
        turn = await h.say(1, "пришли файл в word")
        assert f"MEDIA:{tmp_path / 'reports'}/motors/<file name>" in turn.content
        await h.reply_as_agent(turn.chat_id, f"Готово, файл ниже.\n\nMEDIA:{report}")
        follow_up = await h.say(2, "добавь выводы", reply_to=5001)
        await h.reply_as_agent(follow_up.chat_id, "Добавил.")
    assert h.telegram.documents == [(h.channel.config.telegram_chat_id, report.name)]
    assert "Готово, файл ниже." in h.telegram.text()
    assert "MEDIA:" not in h.telegram.text()
    assert follow_up.chat_id == turn.chat_id


@pytest.mark.asyncio
async def test_only_files_of_the_reports_folder_are_sent(tmp_path: Path) -> None:
    reports = tmp_path / "reports" / "motors"
    reports.mkdir(parents=True)
    secret = tmp_path / "reviewer.env"
    secret.write_text("token", encoding="utf-8")
    async with Harness(tmp_path, reports_dir=str(tmp_path / "reports")) as h:
        await h.review(42, [])
        turn = await h.say(1, "пришли файл")
        await h.reply_as_agent(
            turn.chat_id,
            f"Вот файлы.\nMEDIA:{secret}\nMEDIA:{reports}/../reviewer.env\nMEDIA:{reports}/missing.docx",
        )
    assert h.telegram.documents == []
    assert h.telegram.text().count("он не из папки") == 2
    assert "его нет на диске" in h.telegram.text()


@pytest.mark.asyncio
async def test_a_failed_report_upload_is_reported(tmp_path: Path) -> None:
    reports = tmp_path / "reports" / "motors"
    reports.mkdir(parents=True)
    (reports / "r.docx").write_bytes(b"docx")
    async with Harness(tmp_path, reports_dir=str(tmp_path / "reports")) as h:
        h.telegram.reject_documents = True
        await h.review(42, [])
        turn = await h.say(1, "пришли файл")
        await h.reply_as_agent(turn.chat_id, f"MEDIA:{reports}/r.docx")
    assert "Файл r.docx не отправлен: Telegram 413: too large" in h.telegram.text()


class FakeJev:
    def __init__(self, scores: dict[str, float] | None) -> None:
        self.scores = scores
        self.asked: list[str] = []
        self.checked: list[str] = []

    async def score(
        self, parts: list[str], matched: list[tuple[str, str]], others: list[tuple[str, str]]
    ) -> dict[str, float] | None:
        self.asked.extend(parts)
        return self.scores

    async def ask(self, state: Any, questions: dict[str, Any]) -> dict[str, float | None]:
        self.checked.append(state["path"])
        return {key: 0.1 for key in questions}

    async def aclose(self) -> None:
        return None


def _write_mixed_notes(directory: Path) -> None:
    directory.mkdir()
    for name, front, body in (
        ("lead.md", 'applies_to: ["Pkg/AMLead/**"]', "Урок про лиды."),
        ("broad.md", 'applies_to: ["Pkg/**"]', "Общее правило."),
        ("untagged.md", "", "Урок без тегов."),
    ):
        (directory / name).write_text(
            f'---\nname: {name}\ndescription: "{body}"\n{front}\n---\n\n{body}\n', encoding="utf-8"
        )


def _harness_with_jev(tmp_path: Path, scores: dict[str, float] | None) -> tuple[Harness, FakeJev]:
    _write_mixed_notes(tmp_path / "memory")
    h = Harness(tmp_path, projects=[_motors(lessons_dir=str(tmp_path / "memory"))], review_timeout_s=0.05)
    jev = FakeJev(scores)
    h.channel._relevance = jev  # type: ignore[assignment]
    return h, jev


@pytest.mark.asyncio
async def test_jev_drops_irrelevant_tagged_lessons_and_adds_relevant_untagged(tmp_path: Path) -> None:
    h, jev = _harness_with_jev(tmp_path, {"lead.md": 0.6, "broad.md": 0.1, "untagged.md": 0.9})
    async with h:
        await h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42)))
    prompt = h.inbound[0].content
    assert "Урок про лиды." in prompt and "Урок без тегов." in prompt
    assert "Общее правило." not in prompt
    assert prompt.index("Урок без тегов.") < prompt.index("Урок про лиды.")
    assert "Merge request motors!42: feat: thing" in jev.asked[0]


@pytest.mark.asyncio
async def test_lessons_fall_back_to_tags_when_jev_fails(tmp_path: Path) -> None:
    h, _ = _harness_with_jev(tmp_path, None)
    async with h:
        await h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42)))
    prompt = h.inbound[0].content
    assert "Урок про лиды." in prompt and "Общее правило." in prompt
    assert "Урок без тегов." not in prompt



@pytest.mark.asyncio
async def test_a_clean_review_is_approved_without_asking(tmp_path: Path) -> None:
    async with Harness(tmp_path, auto_approve=True) as h:
        await h.answer(42, [{"type": "approve"}], "Замечаний нет")
    assert h.gitlab.writes == [("approve", SHA)]
    assert "апрув поставлен автоматически" in h.telegram.text()
    assert h.channel._state.load_draft(MrRef("motors", 42)) is None


@pytest.mark.asyncio
async def test_an_open_thread_of_the_reviewer_keeps_the_approval_for_a_human(tmp_path: Path) -> None:
    async with Harness(tmp_path, auto_approve=True) as h:
        h.gitlab.discussions["d1"] = [{"author": {"username": "a.tyra"}, "resolvable": True, "resolved": False}]
        await h.answer(42, [{"type": "approve"}])
    assert h.gitlab.writes == []
    assert "сам не аппрувлю: не закрыто ваших тредов: 1" in h.telegram.text()
    assert h.channel._state.load_draft(MrRef("motors", 42)) is not None


@pytest.mark.asyncio
async def test_someone_elses_open_thread_does_not_hold_back_the_approval(tmp_path: Path) -> None:
    async with Harness(tmp_path, auto_approve=True) as h:
        h.gitlab.discussions["d1"] = [{"author": {"username": "qa"}, "resolvable": True, "resolved": False}]
        await h.answer(42, [{"type": "approve"}])
    assert h.gitlab.writes == [("approve", SHA)]


@pytest.mark.asyncio
async def test_a_branch_moved_after_the_review_is_not_approved_unattended(tmp_path: Path) -> None:
    async with Harness(tmp_path, auto_approve=True) as h:
        h.expect(42)
        h.gitlab.mr["sha"] = "f" * 40
        await h.answer(42, [{"type": "approve"}], waiting=False)
    assert h.gitlab.writes == []
    assert "ветка изменилась после ревью" in h.telegram.text()


@pytest.mark.asyncio
async def test_a_remark_beside_the_approval_waits_for_a_human(tmp_path: Path) -> None:
    async with Harness(tmp_path, auto_approve=True) as h:
        await h.answer(42, [{"type": "note", "body": "мелочь"}, {"type": "approve"}])
    assert h.gitlab.writes == []
    assert "публикуй" in h.telegram.text()


@pytest.mark.asyncio
async def test_approval_beside_a_remark_of_the_same_draft_is_held_back(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.answer(42, [{"type": "discussion", "path": "a.cs", "line": 3, "body": "вопрос"}, {"type": "approve"}])
        await h.channel.handle_telegram(_tg(1, "публикуй motors!42"))
    assert [kind for kind, _ in h.gitlab.writes] == ["discussion"]
    assert "2. аппрув MR: пропущено — в этом же черновике замечание" in h.telegram.text()


@pytest.mark.asyncio
async def test_approval_waits_while_a_thread_of_the_reviewer_is_unresolved(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        h.gitlab.discussions["d1"] = [{"author": {"username": "a.tyra"}, "resolvable": True, "resolved": False}]
        await h.answer(42, [{"type": "approve"}])
        await h.channel.handle_telegram(_tg(1, "публикуй motors!42"))
    assert h.gitlab.writes == []
    assert "1. аппрув MR: пропущено — не закрыто ваших тредов: 1" in h.telegram.text()


@pytest.mark.asyncio
async def test_auto_publish_posts_a_fresh_draft_without_asking(tmp_path: Path) -> None:
    async with Harness(tmp_path, auto_publish=True) as h:
        await h.answer(42, [{"type": "discussion", "path": "a.cs", "line": 3, "body": "вопрос"}, {"type": "note", "body": "мелочь"}])
    assert [kind for kind, _ in h.gitlab.writes] == ["discussion", "note"]
    assert "публикую сам" in h.telegram.text()
    assert h.channel._state.load_draft(MrRef("motors", 42)) is None


@pytest.mark.asyncio
async def test_auto_publish_keeps_the_branch_guard(tmp_path: Path) -> None:
    async with Harness(tmp_path, auto_publish=True) as h:
        h.expect(42)
        h.gitlab.mr["sha"] = "f" * 40
        await h.answer(42, [{"type": "discussion", "path": "a.cs", "line": 3, "body": "вопрос"}], waiting=False)
    assert h.gitlab.writes == []
    assert "ветка изменилась после ревью" in h.telegram.text()


@pytest.mark.asyncio
async def test_auto_publish_leaves_the_reviewers_own_mr_to_a_human(tmp_path: Path) -> None:
    async with Harness(tmp_path, review_own_merge_requests=True, auto_publish=True) as h:
        h.gitlab.mr["author"] = {"username": "a.tyra"}
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        h.channel._pending["gitlab-review:motors!42"] = _PendingRun(future, SHA, "feat: thing", "", own=True, project="motors", ref=MrRef("motors", 42))
        await h.answer(42, [{"type": "note", "body": "general"}], waiting=False)
    assert h.gitlab.writes == []
    assert h.channel._state.load_draft(MrRef("motors", 42)) is not None


def _thread(*notes: dict[str, Any], resolved: bool = False) -> list[dict[str, Any]]:
    return [dict(note, id=n, resolvable=True, resolved=resolved) for n, note in enumerate(notes, start=1)]


async def _thread_run(h: Harness, discussion_id: str) -> InboundMessage:
    before = len(h.inbound)
    task = asyncio.create_task(h.channel.process(ReviewCandidate(kind="note", ref=MrRef("motors", 42), discussion_id=discussion_id)))
    await _until(lambda: len(h.inbound) > before)
    await h.reply_as_agent("gitlab-review:motors!42", _answer("Проверил", [{"type": "approve"}]))
    await task
    return h.inbound[before]


@pytest.mark.asyncio
async def test_a_reply_waiting_for_the_author_reopens_a_closed_thread(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        h.gitlab.discussions["d1"] = _thread(_note("a.tyra", "вопрос"), _note("author", "Не надо"), resolved=True)
        h.gitlab.discussions["d2"] = _thread(_note("a.tyra", "вопрос 2"), _note("author", "Почему?"))
        await h.answer(42, [
            {"type": "reply", "discussion_id": "d1", "body": "Надо: ошибка остаётся", "awaits_author": True},
            {"type": "reply", "discussion_id": "d2", "body": "Потому что"},
        ])
        await h.channel.handle_telegram(_tg(1, "публикуй motors!42"))
    assert [kind for kind, _ in h.gitlab.writes] == ["reply", "reopen", "reply"]
    assert ("reopen", "d1") in h.gitlab.writes
    assert "тред открыт заново" in h.telegram.text()


@pytest.mark.asyncio
async def test_a_reply_that_settles_the_question_resolves_only_the_reviewers_thread(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        h.gitlab.discussions["d1"] = _thread(_note("a.tyra", "вопрос"), _note("author", "Так задумано"))
        h.gitlab.discussions["d2"] = _thread(_note("qa", "баг?"), _note("author", "Нет"))
        await h.answer(42, [
            {"type": "reply", "discussion_id": "d1", "body": "Понял, тогда верно", "awaits_author": False},
            {"type": "reply", "discussion_id": "d2", "body": "Подтверждаю", "awaits_author": False},
        ])
        assert "закрывает тред" in h.telegram.text()
        await h.channel.handle_telegram(_tg(1, "публикуй motors!42"))
    assert [kind for kind, _ in h.gitlab.writes] == ["reply", "resolve", "reply"]
    assert ("resolve", "d1") in h.gitlab.writes
    assert "тред закрыт" in h.telegram.text()


@pytest.mark.asyncio
async def test_last_answered_thread_leads_to_one_recheck_of_all_and_an_approval(tmp_path: Path) -> None:
    async with Harness(tmp_path, auto_approve=True) as h:
        h.gitlab.discussions["d1"] = _thread(_note("a.tyra", "вопрос 1"), _note("author", "Исправил"), resolved=True)
        h.gitlab.discussions["d2"] = _thread(_note("a.tyra", "вопрос 2"), _note("author", "Добавил"), resolved=True)
        run = await _thread_run(h, "d2")
        await h.channel.process(ReviewCandidate(kind="note", ref=MrRef("motors", 42), discussion_id="d1"))
    assert "Every thread the reviewer started" in run.content and "d1, d2" in run.content
    assert h.gitlab.writes == [("approve", SHA)]
    assert len([m for m in h.inbound if "Run the review-gitlab-mrs" in m.content]) == 1


@pytest.mark.asyncio
async def test_while_a_thread_still_waits_only_the_replied_one_is_checked(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        h.gitlab.discussions["d1"] = _thread(_note("a.tyra", "вопрос 1"), _note("author", "Исправил"))
        h.gitlab.discussions["d2"] = _thread(_note("a.tyra", "вопрос 2"))
        run = await _thread_run(h, "d1")
    assert "Work only with this thread" in run.content


LEAD = "555"
MOTORS, BANK = MrRef("motors", 42), MrRef("bank", 42)
NOTE = (ProposedAction("note", "замечание"),)


def _two(tmp_path: Path, **bank: Any) -> tuple[Harness, FakeGitLab]:
    h = Harness(
        tmp_path,
        projects=[_motors(), {"name": "bank", "path": "group/sub/bank", "repo_dir": "/srv/bank", **bank}],
    )
    other = FakeGitLab()
    h.channel._gitlab["bank"] = other  # type: ignore[assignment]
    for ref in (MOTORS, BANK):
        h.channel._state.save_draft(ref, SHA, NOTE, 1)
    return h, other


def _from(chat: str, text: str, reply_to: int | None = None) -> TelegramMessage:
    return TelegramMessage(1, chat, text, chat, reply_to)


@pytest.mark.asyncio
async def test_one_lead_of_two_projects_must_name_the_project(tmp_path: Path) -> None:
    h, bank = _two(tmp_path)
    async with h:
        await h.channel.handle_telegram(_from(CHAT, "публикуй !42"))
        assert "Укажите проект: «публикуй motors!42» или «публикуй bank!42»." in h.telegram.text()
        await h.channel.handle_telegram(_from(CHAT, "публикуй"))
        assert "Черновиков несколько" in h.telegram.text()
        assert h.gitlab.writes == [] and bank.writes == []

        await h.channel.handle_telegram(_from(CHAT, "публикуй Bank!42"))
        assert [kind for kind, _ in bank.writes] == ["note"] and h.gitlab.writes == []
        assert h.channel._state.load_draft(MOTORS) is not None


@pytest.mark.asyncio
async def test_a_lead_reaches_only_their_own_project(tmp_path: Path) -> None:
    h, bank = _two(tmp_path, telegram_chat_id=LEAD)
    async with h:
        for text in ("публикуй motors!42", "отмена motors!42", "проверь motors!42", "/review motors!42"):
            await h.channel.handle_telegram(_from(LEAD, text))
        await h.channel.handle_telegram(_from(LEAD, "/drafts"))
        await h.channel.handle_telegram(_from(LEAD, "/state"))
        assert h.gitlab.writes == [] and h.inbound == []
        assert h.channel._state.load_draft(MOTORS) is not None
        sent = [text for chat, text in h.telegram.sent if chat == LEAD]
        assert len(sent) == 6 == len(h.telegram.sent)
        assert all(text == "Проекта motors нет среди ваших: bank." for text in sent[:4])
        assert not any("motors" in text for text in sent[4:])

        await h.channel.handle_telegram(_from(LEAD, "публикуй"))
        assert [kind for kind, _ in bank.writes] == ["note"]
        await h.channel.handle_telegram(_from("777", "публикуй motors!42"))
        assert h.gitlab.writes == []


@pytest.mark.asyncio
async def test_a_message_id_of_another_chat_does_not_name_its_draft(tmp_path: Path) -> None:
    """Telegram numbers messages per chat, so equal ids are different messages."""
    h, bank = _two(tmp_path, telegram_chat_id=LEAD)
    h.channel._state.record_draft_messages(MOTORS, 1, CHAT, [900])
    h.channel._state.record_draft_messages(BANK, 1, LEAD, [900])
    async with h:
        await h.channel.handle_telegram(_from(LEAD, "публикуй", reply_to=900))
        assert bank.writes and h.gitlab.writes == []


@pytest.mark.asyncio
async def test_webhook_review_runs_in_its_project_and_reports_to_its_lead(tmp_path: Path) -> None:
    h, bank = _two(tmp_path, telegram_chat_id=LEAD, skill="review-bank")
    payload = {
        "project": {"path_with_namespace": "group/sub/bank"},
        "object_attributes": {"iid": 42, "action": "open", "author_id": 7},
    }
    async with h:
        assert await asyncio.to_thread(_post, h.port, payload) == 200
        await _until(lambda: len(h.inbound) == 1)
        turn = h.inbound[0]
        assert turn.chat_id == "gitlab-review:bank!42"
        assert turn.metadata["claude_cli"]["cwd"] == str(Path("/srv/bank"))
        assert turn.metadata["gitlab"] == {"iid": 42, "project": "group/sub/bank"}
        assert turn.content.startswith("Run the review-bank skill for merge request !42 of the GitLab project group/sub/bank.")
        assert "ModifiedOnUtc" not in turn.content
        await h.reply_as_agent(turn.chat_id, "Замечаний нет.")
    assert {chat for chat, _ in h.telegram.sent} == {LEAD}
    assert list((tmp_path / "archive" / "bank").glob("*-mr42.md"))


@pytest.mark.asyncio
async def test_conversation_needs_a_project_when_several_fit(tmp_path: Path) -> None:
    h, _ = _two(tmp_path)
    async with h:
        await h.channel.handle_telegram(_from(CHAT, "что там с ревью?"))
        await _until(lambda: "Не понял, о каком проекте речь" in h.telegram.text())
        assert h.inbound == []
        await h.channel.handle_telegram(_from(CHAT, "что там с ревью в bank?"))
        await _until(lambda: len(h.inbound) == 1)
        assert h.inbound[0].metadata["claude_cli"]["cwd"] == str(Path("/srv/bank"))
        assert "bank!42/1" in h.inbound[0].content and "motors!42" not in h.inbound[0].content


@pytest.mark.asyncio
async def test_catch_up_of_one_project_survives_the_failure_of_another(tmp_path: Path) -> None:
    h, bank = _two(tmp_path, telegram_chat_id=LEAD)

    async def broken(updated_after: str) -> list[dict[str, Any]]:
        raise RuntimeError("down")

    h.gitlab.list_open_merge_requests = broken  # type: ignore[method-assign]
    bank.open_mrs = [_open_mr(43, SHA)]
    async with h:
        await _until(lambda: "bank!43" in h.telegram.text())
    assert h.telegram.sent[0][0] == LEAD


def _single_project_database(path: Path) -> None:
    with sqlite3.connect(path) as conn:
        conn.executescript(
            f"""
            CREATE TABLE review_runs (mr_iid INTEGER NOT NULL, started_at TEXT NOT NULL);
            CREATE TABLE review_drafts (mr_iid INTEGER PRIMARY KEY, head_sha TEXT, actions TEXT,
                created_at TEXT, version INTEGER, replaced INTEGER);
            CREATE TABLE draft_messages (message_id INTEGER PRIMARY KEY, mr_iid INTEGER, version INTEGER, created_at TEXT);
            CREATE TABLE draft_versions (mr_iid INTEGER PRIMARY KEY, last_version INTEGER);
            CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE reviews (id INTEGER PRIMARY KEY AUTOINCREMENT, mr_iid INTEGER, title TEXT, web_url TEXT,
                task_keys TEXT, kind TEXT, session_id TEXT, head_sha TEXT, started_at TEXT, status TEXT,
                author TEXT, published INTEGER);
            CREATE TABLE review_events (review_id INTEGER, at TEXT, who TEXT, text TEXT);
            CREATE TABLE review_messages (message_id INTEGER PRIMARY KEY, review_id INTEGER);
            CREATE TABLE person_evidence (username TEXT, at TEXT, mr_iid INTEGER, text TEXT);
            INSERT INTO review_drafts VALUES (42, '{SHA}', '[{{"type": "note", "body": "n"}}]', '2026-12-01', 3, 0);
            INSERT INTO draft_messages VALUES (900, 42, 3, '2026-12-01');
            INSERT INTO draft_versions VALUES (42, 3);
            INSERT INTO kv VALUES ('telegram_offset', '17'), ('recheck:42', 'x:1');
            INSERT INTO reviews VALUES (9, 42, 't', 'u', 'A-1', 'review', 's', '{SHA}', '2026-12-01', 'done', 'dev', 1);
            INSERT INTO review_events VALUES (9, '2026-12-01T10:00:00', 'human', 'hi');
            INSERT INTO review_messages VALUES (901, 9);
            INSERT INTO person_evidence VALUES ('dev', '2026-12-01T10:00:00', 42, 'e');
            """
        )


def test_single_project_records_are_copied_once_to_the_first_project(tmp_path: Path) -> None:
    source = tmp_path / "state.sqlite3"
    _single_project_database(source)
    (tmp_path / "archive").mkdir()
    (tmp_path / "archive" / "00009-mr42.md").write_text("old", encoding="utf-8")
    before = source.read_bytes()

    def channel() -> GitLabReviewChannel:
        return GitLabReviewChannel(_config(1), bus=None, state_path=tmp_path / "projects.sqlite3")  # type: ignore[arg-type]

    state = channel()._state
    draft = state.load_draft(MOTORS)
    assert draft is not None and draft.version == 3
    assert state.draft_for_message(CHAT, 900) == (MOTORS, 3)
    assert state.next_draft_version(MOTORS) == 4
    assert state.reviewed_head(MOTORS, SHA)
    review = state.review_for_message(CHAT, 901)
    assert review is not None and (review.id, review.ref) == (9, MOTORS)
    assert [event.text for event in state.events(9)] == ["hi"]
    assert state.get_value("telegram_offset") == "17" and state.get_value("recheck:motors!42") == "x:1"
    assert (tmp_path / "archive" / "motors" / "00009-mr42.md").read_text(encoding="utf-8") == "old"
    assert source.read_bytes() == before and (tmp_path / "archive" / "00009-mr42.md").exists()

    state.delete_draft(MOTORS)
    assert channel()._state.load_draft(MOTORS) is None


@pytest.mark.asyncio
async def test_runs_of_equal_numbers_have_separate_budgets(tmp_path: Path) -> None:
    h, _ = _two(tmp_path)
    for _ in range(6):
        assert h.channel._state.try_start_run(MOTORS, 6)
    assert not h.channel._state.try_start_run(MOTORS, 6)
    assert h.channel._state.try_start_run(BANK, 6)
    assert ReviewCandidate("note", MOTORS, discussion_id="d").debounce_key != ReviewCandidate(
        "note", BANK, discussion_id="d"
    ).debounce_key


@pytest.mark.asyncio
async def test_messages_use_the_display_name_and_commands_accept_both(tmp_path: Path) -> None:
    async with Harness(tmp_path, projects=[_motors(display_name="Astana Motors")]) as h:
        await h.review(42, [{"type": "note", "body": "замечание"}])
        assert h.telegram.text().startswith("Astana Motors !42 feat: thing")
        assert "Черновик Astana Motors !42/1" in h.telegram.text()
        assert "«публикуй motors!42/1»" in h.telegram.text()
        await h.channel.handle_telegram(_from(CHAT, "отмена motors!42/9"))
        await h.channel.handle_telegram(_from(CHAT, "публикуй astana motors !42/1"))
        assert [kind for kind, _ in h.gitlab.writes] == ["note"]
        assert "Astana Motors !42:\n1. общий комментарий: опубликовано" in h.telegram.text()

        await h.channel.handle_telegram(_from(CHAT, "/review Astana Motors!42"))
        assert "Astana Motors !42: запускаю ревью" in h.telegram.text()


@pytest.mark.asyncio
async def test_display_name_alone_tells_the_project_of_a_question(tmp_path: Path) -> None:
    h, _ = _two(tmp_path, display_name="Мой банк")
    async with h:
        await h.channel.handle_telegram(_from(CHAT, "что ждёт решения в мой банк?"))
        await _until(lambda: len(h.inbound) == 1)
        assert h.inbound[0].metadata["claude_cli"]["cwd"] == str(Path("/srv/bank"))


@pytest.mark.asyncio
async def test_jev_sees_the_whole_change_and_an_unanswered_lesson_stays(tmp_path: Path) -> None:
    h, jev = _harness_with_jev(tmp_path, {})
    jev.scores = {"lead.md": None}  # type: ignore[dict-item]
    h.gitlab.changes[0]["diff"] = "@@ -0,0 +1,2 @@\n+" + "a" * 20000 + "\n+the very end"
    async with h:
        await h.channel.process(ReviewCandidate(kind="merge_request", ref=MrRef("motors", 42)))
    assert len(jev.asked) == 2 and jev.asked[-1].endswith("the very end")
    assert "lead.md" in h.inbound[0].content


CHECK_NOTE = """---
name: no_silent
description: "silent set"
applies_to: ["Pkg/**/*.js"]
check: "no silent set"
---

Why.
"""


@pytest.mark.asyncio
async def test_signals_reach_the_reviewer_and_the_verdicts_are_kept(tmp_path: Path) -> None:
    h, jev = _harness_with_jev(tmp_path, None)
    (tmp_path / "memory" / "no_silent.md").write_text(CHECK_NOTE, encoding="utf-8")
    place = "Pkg/AMLead/Schemas/LeadPage/LeadPage.js:1"
    async with h:
        task = asyncio.create_task(h.channel.process(ReviewCandidate(kind="merge_request", ref=MOTORS)))
        await _until(lambda: len(h.inbound) == 1)
        assert f'1. "no silent set" — {place} (90%; note no_silent.md)' in h.inbound[0].content
        verdicts = {"checks": [{"id": 1, "confirmed": False, "why": "так и задумано"}, {"id": 7, "confirmed": True}]}
        await h.reply_as_agent(
            h.inbound[0].chat_id, _answer("Сводка", []) + f"\n\n```gitlab-review-checks\n{json.dumps(verdicts)}\n```"
        )
        await task
        assert "gitlab-review-checks" not in h.telegram.text() and "Сводка" in h.telegram.text()
        assert h.channel._state.check_record("motors", "no_silent.md") == (0, 1)
        review = h.channel._state.latest_review(MOTORS)
        assert review is not None
        assert any(f"dismissed: no silent set — {place}: так и задумано" in e.text for e in h.channel._state.events(review.id))


@pytest.mark.asyncio
async def test_a_requirement_always_dismissed_is_no_longer_asked(tmp_path: Path) -> None:
    h, jev = _harness_with_jev(tmp_path, None)
    (tmp_path / "memory" / "no_silent.md").write_text(CHECK_NOTE, encoding="utf-8")
    for _ in range(10):
        h.channel._state.add_check_verdict(MOTORS, "no_silent.md", "a:1", 0.9, confirmed=False, why="")
    async with h:
        await h.channel.process(ReviewCandidate(kind="merge_request", ref=MOTORS))
    assert jev.checked == [] and "no silent set" not in h.inbound[0].content


@pytest.mark.asyncio
async def test_a_manual_only_mr_waits_for_a_request(tmp_path: Path) -> None:
    async with Harness(tmp_path, projects=[_motors(manual_only=[42])]) as h:
        h.gitlab.open_mrs = [_open_mr(42, SHA)]
        await h.channel.catch_up(asked=True)
        await h.channel.process(ReviewCandidate(kind="merge_request", ref=MOTORS))
        assert h.inbound == []
        await h.channel.handle_telegram(_from(CHAT, "проверь motors!42"))
        await _until(lambda: len(h.inbound) == 1)


@pytest.mark.asyncio
async def test_typing_is_shown_while_a_person_waits_for_the_review(tmp_path: Path) -> None:
    async with Harness(tmp_path) as h:
        await h.review(42, [])
        assert h.telegram.typing == []
        await h.channel.handle_telegram(_from(CHAT, "проверь motors!42"))
        await _until(lambda: h.telegram.typing == [CHAT])
        await h.reply_as_agent("gitlab-review:motors!42", _answer("Сводка", []))


@pytest.mark.asyncio
async def test_a_project_can_stay_out_of_the_developer_profiles(tmp_path: Path) -> None:
    people = tmp_path / "people"
    people.mkdir()
    (people / "author.md").write_text("# author\n\n## Communication\n- Пишет по-украински (!1)\n", encoding="utf-8")
    block = {"people": [{"username": "author", "notes": ["отвечает скрином"]}]}
    async with Harness(tmp_path, people_dir=str(people), projects=[_motors(profiles=False)]) as h:
        task = asyncio.create_task(h.channel.process(ReviewCandidate(kind="merge_request", ref=MOTORS)))
        await _until(lambda: len(h.inbound) == 1)
        assert "gitlab-review-people" not in h.inbound[0].content
        assert "Пишет по-украински" not in h.inbound[0].content
        await h.reply_as_agent(
            h.inbound[0].chat_id, _answer("Сводка", []) + f"\n\n```gitlab-review-people\n{json.dumps(block)}\n```"
        )
        await task
        assert h.channel._state.evidence_users(datetime.now() - timedelta(days=1)) == []
        h.gitlab.discussions["d1"] = [_note("a.tyra"), dict(_note("author"), created_at="2026-12-20T10:00:00Z")]
        assert await h.channel._thread_messages(datetime.now() - timedelta(days=1)) == {}


@pytest.mark.asyncio
async def test_projects_are_reviewed_side_by_side_and_one_project_in_turn(tmp_path: Path) -> None:
    h, _ = _two(tmp_path)
    async with h:
        for text in ("проверь motors!42", "проверь motors!43", "проверь bank!42"):
            await h.channel.handle_telegram(_from(CHAT, text))
            await asyncio.sleep(0.05)
        await _until(lambda: len(h.inbound) == 2)
        assert {m.chat_id for m in h.inbound} == {"gitlab-review:motors!42", "gitlab-review:bank!42"}
        assert "motors!43: запускаю ревью после текущей работы." in h.telegram.text()
        assert "bank!42: запускаю ревью." in h.telegram.text()
        await h.channel.handle_telegram(_from(CHAT, "/state"))
        assert "В очереди: 1" in h.telegram.text()
        await h.reply_as_agent("gitlab-review:motors!42", _answer("Сводка", []))
        await _until(lambda: len(h.inbound) == 3)
        assert h.inbound[2].chat_id == "gitlab-review:motors!43"
