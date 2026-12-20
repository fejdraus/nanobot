"""Configuration for the GitLab review webhook channel."""

from __future__ import annotations

import re

from pydantic import Field, field_validator, model_validator

from nanobot.channels.gitlab_review.refs import PROJECT_NAME, MrRef, parse_ref
from nanobot.config_base import Base

DEFAULT_PORT = 3980
DEFAULT_WEBHOOK_PATH = "/gitlab/webhook"
DEFAULT_CHAT_ID = "gitlab-review"


def _is_approver(chat: str, user_ids: list[str], chat_id: str, sender_id: str) -> bool:
    """Only the configured chat, and in it only its owner or a listed user."""
    chat = chat.strip()
    if not chat or chat_id != chat or not sender_id:
        return False
    if sender_id in user_ids:
        return True
    return not chat.startswith("-") and sender_id == chat


class GitLabReviewProject(Base):
    """One GitLab project the reviewer serves.

    ``name`` is the short name people type (``публикуй motors!6308``) and the
    key of the project's records, so it must not change once reviews exist.

    Drafts go to ``telegramChatId``, the project's team lead. Without it the
    project uses the channel's own chat together with its ``telegramUserIds``;
    a project with a chat of its own never inherits approvers from there.
    ``autoApprove`` and ``autoPublish`` fall back to the channel's values.

    ``displayName`` is what messages call the project (``Astana Motors !6308``);
    commands accept it as well as ``name``.

    ``creatio`` turns on the check of Creatio packages for a stale
    ModifiedOnUtc, ``schemaTitles`` the check of the titles of their schemas.

    ``profiles`` set to false keeps the project out of the developer profiles:
    nothing is noted about its people and no profile is put into its prompts.

    ``manualOnly`` lists MRs reviewed only when a person asks for it; replies
    in the threads of such a review are still checked.
    """

    name: str
    display_name: str = ""
    path: str
    repo_dir: str
    skill: str = "review-gitlab-mrs"
    lessons_dir: str = ""
    telegram_chat_id: str = ""
    telegram_user_ids: list[str] = Field(default_factory=list)
    auto_approve: bool | None = None
    auto_publish: bool | None = None
    creatio: bool = False
    schema_titles: bool = False
    profiles: bool = True
    manual_only: list[int] = Field(default_factory=list[int])

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        name = value.strip()
        if re.fullmatch(PROJECT_NAME, name) is None:
            raise ValueError("project name may hold only latin letters, digits, '-' and '_'")
        return name

    @field_validator("display_name")
    @classmethod
    def validate_display_name(cls, value: str) -> str:
        name = " ".join(value.split())
        if "!" in name:
            raise ValueError("display name must not contain '!'")
        return name

    @field_validator("path")
    @classmethod
    def validate_project_path(cls, value: str) -> str:
        path = value.strip()
        if "/" not in path or not all(path.split("/")):
            raise ValueError("project path must look like 'group/project'")
        return path

    @field_validator("repo_dir", "skill")
    @classmethod
    def validate_not_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()

    @field_validator("telegram_user_ids")
    @classmethod
    def normalize_names(cls, value: list[str]) -> list[str]:
        return [str(name).strip() for name in value if str(name).strip()]

    def is_approver(self, chat_id: str, sender_id: str) -> bool:
        return _is_approver(self.telegram_chat_id, self.telegram_user_ids, chat_id, sender_id)

    @property
    def title(self) -> str:
        """What messages call the project."""
        return self.display_name or self.name


class GitLabReviewConfig(Base):
    """GitLab webhook listener that drafts reviews and publishes them on approval.

    GitLab authenticates webhooks with a shared secret in the ``X-Gitlab-Token``
    header, not a body signature, so that token is the whole trust boundary of
    the listener.

    ``reviewOwnMergeRequests`` also reviews merge requests the reviewer
    authored; approving them is never proposed or published.

    ``autoApprove`` lets the channel approve on its own when the review's only
    proposal is the approval, after checking in code that the MR is open, not
    a draft, not the reviewer's, unchanged since the review, free of conflicts
    and without an unresolved thread the reviewer opened. Otherwise the draft
    goes to Telegram as usual, with the reason.

    ``autoPublish`` publishes every fresh review draft right after showing it,
    through the same path and guards as «публикуй». Drafts of the reviewer's
    own MRs, drafts with unparsed actions and drafts written in a conversation
    still wait for a human.

    ``projects`` lists the GitLab projects served; events of any other project
    are ignored. The channel's own Telegram chat belongs to its owner: it gets
    what concerns the whole reviewer (VPN, developer profiles) and the drafts
    of the projects that name no chat.

    A project's ``lessonsDir`` points at the reviewer's memory notes; lessons tagged with
    ``applies_to``/``keywords`` that match the merge request are put into the
    prompt by code (see :mod:`lessons`).

    The channel holds no GitLab or ClickUp credentials. It starts the MCP
    servers named by ``gitlabMcpCommand`` and ``clickupMcpCommand`` (command
    and arguments) and reaches both services only through them; the servers
    read their tokens from their own ``.env``.

    Every message names the tracker tasks of the MR (keys from its title and
    description): name and link from ClickUp when ``clickupMcpCommand`` is set,
    otherwise a link under ``jiraUrl``.

    Unless ``autoApprove`` or ``autoPublish`` says otherwise, the reviewer
    never publishes on its own. Drafts go to one Telegram chat; only an
    approval sent from that chat makes the channel post to GitLab. The
    comments appear under the GitLab MCP server's account, a real person, so
    every guard that keeps the bot quiet lives in code here rather than in the
    prompt.
    """

    enabled: bool = False
    webhook_secret_token: str = ""
    host: str = "127.0.0.1"
    port: int = Field(default=DEFAULT_PORT, ge=1, le=65535)
    webhook_path: str = DEFAULT_WEBHOOK_PATH
    projects: list[GitLabReviewProject] = Field(default_factory=list[GitLabReviewProject])
    chat_id: str = DEFAULT_CHAT_ID

    gitlab_mcp_command: list[str] = Field(default_factory=list)
    reviewer_usernames: list[str] = Field(default_factory=list)
    review_own_merge_requests: bool = False
    auto_approve: bool = False
    auto_publish: bool = False
    clickup_mcp_command: list[str] = Field(default_factory=list)
    jira_url: str = ""
    task_key_pattern: str = r"[A-Z][A-Z0-9]+-\d+"
    lessons_budget_chars: int = Field(default=40000, ge=0)
    people_dir: str = ""
    people_budget_chars: int = Field(default=6000, ge=0)
    people_excluded: list[str] = Field(default_factory=list)
    people_profile_chars: int = Field(default=3000, ge=500)
    people_dream_hour: int = Field(default=4, ge=0, le=23)
    people_history_days: int = Field(default=90, ge=7)
    catch_up_days: int = Field(default=3, ge=0)
    attachments_dir: str = ""
    reports_dir: str = ""
    jev_api_key: str = ""
    jev_keep_min: float = Field(default=0.3, ge=0, le=1)
    jev_add_min: float = Field(default=0.75, ge=0, le=1)
    vpn_control: str = ""
    vpn_check_interval_s: float = Field(default=60.0, gt=0)
    vpn_reconnect_after_s: float = Field(default=300.0, gt=0)

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_user_ids: list[str] = Field(default_factory=list)

    debounce_seconds: float = Field(default=90.0, ge=0)
    thread_debounce_seconds: float = Field(default=300.0, ge=0)
    max_runs_per_mr_per_hour: int = Field(default=6, ge=1)
    review_timeout_s: float = Field(default=3900.0, gt=0)

    @field_validator("webhook_path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        path = value.strip()
        if not path.startswith("/") or "?" in path or "#" in path:
            raise ValueError("must be an absolute URL path without a query or fragment")
        return path.rstrip("/") or "/"

    @field_validator("projects")
    @classmethod
    def validate_projects(cls, value: list[GitLabReviewProject]) -> list[GitLabReviewProject]:
        names = [name for project in value for name in {project.name.casefold(), project.title.casefold()}]
        if len(set(names)) != len(names):
            raise ValueError("project names must be unique")
        paths = [project.path.casefold() for project in value]
        if len(set(paths)) != len(paths):
            raise ValueError("project paths must be unique")
        return value

    @field_validator(
        "reviewer_usernames", "telegram_user_ids", "people_excluded", "gitlab_mcp_command", "clickup_mcp_command"
    )
    @classmethod
    def normalize_names(cls, value: list[str]) -> list[str]:
        return [str(name).strip() for name in value if str(name).strip()]

    @model_validator(mode="after")
    def validate_enabled(self) -> GitLabReviewConfig:
        self.telegram_chat_id = self.telegram_chat_id.strip()
        for project in self.projects:
            project.telegram_chat_id = project.telegram_chat_id.strip()
            if not project.telegram_chat_id:
                project.telegram_chat_id = self.telegram_chat_id
                project.telegram_user_ids = list(self.telegram_user_ids)
            if project.auto_approve is None:
                project.auto_approve = self.auto_approve
            if project.auto_publish is None:
                project.auto_publish = self.auto_publish
        if self.enabled:
            self.validate_runtime()
        return self

    def missing_settings(self) -> list[str]:
        """Settings without which the channel would review unsafely or uselessly.

        ``reviewerUsernames`` is required because it is what stops the bot from
        answering its own published comments in an endless loop. A group chat
        needs ``telegramUserIds``: there the chat id says nothing about who
        sent the approval.
        """
        required = {
            "webhookSecretToken": self.webhook_secret_token,
            "telegramBotToken": self.telegram_bot_token,
            "telegramChatId": self.telegram_chat_id,
        }
        missing = [name for name, value in required.items() if not str(value).strip()]
        if not self.gitlab_mcp_command:
            missing.append("gitlabMcpCommand")
        if not self.reviewer_usernames:
            missing.append("reviewerUsernames")
        if self.telegram_chat_id.strip().startswith("-") and not self.telegram_user_ids:
            missing.append("telegramUserIds")
        if not self.projects:
            missing.append("projects")
        missing += [
            f"telegramUserIds of project {project.name}"
            for project in self.projects
            if project.telegram_chat_id.strip().startswith("-") and not project.telegram_user_ids
        ]
        return missing

    def validate_runtime(self) -> None:
        missing = self.missing_settings()
        if missing:
            raise ValueError("Missing GitLab review settings: " + ", ".join(missing))

    def project(self, name: str) -> GitLabReviewProject:
        found = self.find_project(name)
        if found is None:
            raise ValueError(f"проекта {name} нет в настройках ревьюера")
        return found

    def find_project(self, name: str) -> GitLabReviewProject | None:
        return next((item for item in self.projects if item.name.casefold() == name.casefold()), None)

    def project_at(self, path: str) -> GitLabReviewProject | None:
        return next((item for item in self.projects if item.path.casefold() == path.casefold()), None)

    def review_chat_id(self, ref: MrRef) -> str:
        """Give every merge request its own agent session."""
        return f"{self.chat_id}:{ref}"

    def ref_from_chat_id(self, chat_id: str) -> MrRef | None:
        prefix = f"{self.chat_id}:"
        return parse_ref(chat_id[len(prefix):]) if chat_id.startswith(prefix) else None

    def is_owner(self, chat_id: str, sender_id: str) -> bool:
        """Whether the message comes from the owner of the whole reviewer."""
        return _is_approver(self.telegram_chat_id, self.telegram_user_ids, chat_id, sender_id)

    def projects_of(self, chat_id: str, sender_id: str) -> list[GitLabReviewProject]:
        """The projects this sender may decide about from this chat."""
        return [project for project in self.projects if project.is_approver(chat_id, sender_id)]

    def may_profile(self, username: str) -> bool:
        """Whether observations about *username* may be kept: not for those who opted out."""
        excluded = {name.casefold() for name in self.people_excluded}
        return bool(username) and username.casefold() not in excluded

    def is_reviewer(self, username: str | None) -> bool:
        if not username:
            return False
        folded = username.casefold()
        return any(folded == name.casefold() for name in self.reviewer_usernames)
