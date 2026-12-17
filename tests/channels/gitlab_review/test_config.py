from typing import Any

import pytest

from nanobot.channels.gitlab_review.config import GitLabReviewConfig
from nanobot.channels.gitlab_review.refs import MrRef
from nanobot.channels.gitlab_review.validation import validate

FULL: dict[str, Any] = {
    "enabled": True,
    "webhookSecretToken": "tok",
    "projects": [{"name": "motors", "path": "astana-group/astana-motors", "repoDir": "/srv/motors"}],
    "gitlabMcpCommand": ["bun", "/srv/gitlab-mcp/dist/server.js"],
    "reviewerUsernames": ["a.tyra"],
    "telegramBotToken": "123:abc",
    "telegramChatId": "49816954",
}


def test_config_accepts_camel_case_keys() -> None:
    config = GitLabReviewConfig.model_validate({**FULL, "webhookPath": "/hook"})

    assert config.webhook_secret_token == "tok"
    assert config.reviewer_usernames == ["a.tyra"]
    assert config.webhook_path == "/hook"
    assert config.gitlab_mcp_command == ["bun", "/srv/gitlab-mcp/dist/server.js"]


@pytest.mark.parametrize(
    "missing",
    ["webhookSecretToken", "projects", "gitlabMcpCommand", "telegramBotToken", "telegramChatId"],
)
def test_enabled_requires_every_setting(missing: str) -> None:
    values = {**FULL}
    values.pop(missing)
    with pytest.raises(ValueError, match=missing):
        GitLabReviewConfig.model_validate(values)


def test_enabled_requires_reviewer_usernames() -> None:
    """Without them the bot's own comments would wake it again, forever."""
    with pytest.raises(ValueError, match="reviewerUsernames"):
        GitLabReviewConfig.model_validate({**FULL, "reviewerUsernames": ["  "]})


def _project(**values: Any) -> dict[str, Any]:
    return {"name": "bank", "path": "group/sub/bank", "repoDir": "/srv/bank", **values}


@pytest.mark.parametrize(
    "values",
    [{"path": "nogroup"}, {"path": "/x"}, {"path": "x/"}, {"name": "a b"}, {"name": "a!1"}, {"displayName": "A!1"}, {"repoDir": " "}],
)
def test_malformed_project_is_rejected(values: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        GitLabReviewConfig.model_validate({**FULL, "projects": [_project(**values)]})


@pytest.mark.parametrize("repeated", [{"name": "Motors"}, {"displayName": "Motors"}, {"path": "astana-group/astana-motors"}])
def test_projects_must_differ(repeated: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="unique"):
        GitLabReviewConfig.model_validate({**FULL, "projects": [*FULL["projects"], _project(**repeated)]})


def test_project_falls_back_to_the_channel_settings() -> None:
    config = GitLabReviewConfig.model_validate({
        **FULL,
        "telegramUserIds": ["7"],
        "autoPublish": True,
        "projects": [*FULL["projects"], _project(telegramChatId="555", autoPublish=False)],
    })
    motors, bank = config.projects

    assert (motors.telegram_chat_id, motors.telegram_user_ids, motors.auto_publish) == ("49816954", ["7"], True)
    assert (bank.telegram_chat_id, bank.telegram_user_ids, bank.auto_publish) == ("555", [], False)
    assert [project.name for project in config.projects_of("49816954", "49816954")] == ["motors"]
    assert [project.name for project in config.projects_of("555", "555")] == ["bank"]
    assert config.projects_of("555", "7") == []


def test_group_chat_of_a_project_needs_its_own_approvers() -> None:
    with pytest.raises(ValueError, match="telegramUserIds of project bank"):
        GitLabReviewConfig.model_validate({
            **FULL, "telegramUserIds": ["7"], "projects": [_project(telegramChatId="-100")],
        })


@pytest.mark.parametrize("path", ["relative", "with?query", "with#frag"])
def test_malformed_webhook_path_is_rejected(path: str) -> None:
    with pytest.raises(ValueError):
        GitLabReviewConfig.model_validate({**FULL, "webhookPath": path})


def test_reviewer_match_is_case_insensitive() -> None:
    config = GitLabReviewConfig.model_validate(FULL)

    assert config.is_reviewer("A.Tyra")
    assert not config.is_reviewer("someone")
    assert not config.is_reviewer(None)


def test_chat_id_round_trip() -> None:
    config = GitLabReviewConfig.model_validate(FULL)

    assert config.ref_from_chat_id(config.review_chat_id(MrRef("motors", 6260))) == MrRef("motors", 6260)
    assert config.ref_from_chat_id("telegram:1") is None


def test_validation_reports_missing_settings() -> None:
    result = validate({"webhookSecretToken": "tok"}, None)  # type: ignore[arg-type]

    assert "gitlabMcpCommand" in str(result)

