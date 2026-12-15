"""Dependency-free management contract for the GitLab review channel."""

from nanobot.channels._manifest import field, required_fields
from nanobot.channels.contracts import ChannelSetupSpec
from nanobot.channels.gitlab_review.validation import validate
from nanobot.channels.plugin import ChannelPlugin

SETUP_SPEC = ChannelSetupSpec(
    fields={
        "webhookSecretToken": field("secret"),
        "host": field(default="127.0.0.1"),
        "port": field("int", default=3980),
        "webhookPath": field(default="/gitlab/webhook"),
        "projectPath": field(default="astana-group/astana-motors"),
        "chatId": field(default="gitlab-review"),
        "gitlabMcpCommand": field("list"),
        "reviewerUsernames": field("list"),
        "reviewOwnMergeRequests": field("bool", default=False),
        "autoApprove": field("bool", default=False),
        "autoPublish": field("bool", default=False),
        "lessonsDir": field(),
        "clickupMcpCommand": field("list"),
        "jiraUrl": field(),
        "taskKeyPattern": field(default="[A-Z][A-Z0-9]+-\\d+"),
        "lessonsBudgetChars": field("int", default=40000),
        "peopleDir": field(),
        "peopleBudgetChars": field("int", default=6000),
        "peopleExcluded": field("list"),
        "peopleProfileChars": field("int", default=3000),
        "peopleDreamHour": field("int", default=4),
        "peopleHistoryDays": field("int", default=90),
        "catchUpDays": field("int", default=3),
        "attachmentsDir": field(),
        "reportsDir": field(),
        "jevApiKey": field("secret"),
        "jevKeepMin": field("float", default=0.3),
        "jevAddMin": field("float", default=0.75),
        "vpnControl": field(),
        "vpnCheckIntervalS": field("float", default=60.0),
        "vpnReconnectAfterS": field("float", default=300.0),
        "telegramBotToken": field("secret"),
        "telegramChatId": field(),
        "telegramUserIds": field("list"),
        "debounceSeconds": field("float", default=90.0),
        "threadDebounceSeconds": field("float", default=300.0),
        "maxRunsPerMrPerHour": field("int", default=6),
        "reviewTimeoutS": field("float", default=3900.0),
    },
    required=required_fields(
        "webhookSecretToken",
        "gitlabMcpCommand",
        "reviewerUsernames",
        "telegramBotToken",
        "telegramChatId",
    ),
    validator=validate,
)

PLUGIN = ChannelPlugin(
    name="gitlab_review",
    display_name="GitLab Review",
    runtime=f"{__package__}.runtime:GitLabReviewChannel",
    setup=SETUP_SPEC,
)
