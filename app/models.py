from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ProviderName = Literal["gmail", "outlook"]
EmailSource = Literal["gmail", "outlook", "other"]


class Address(BaseModel):
    """A mailbox with an optional display name."""

    name: str = ""
    email: str = Field(min_length=1)


class EmailMessage(BaseModel):
    """One message in the thread, including fields the reply path will need."""

    model_config = ConfigDict(populate_by_name=True)

    message_id: str | None = None
    internet_message_id: str | None = None
    in_reply_to: str | None = None
    references: list[str] = []
    from_address: Address = Field(alias="from")
    sender: Address | None = None
    to: list[Address] = []
    cc: list[Address] = []
    bcc: list[Address] = []
    reply_to: list[Address] = []
    sent_at: datetime | None = None
    received_at: datetime | None = None
    body_text: str = Field(min_length=1)
    body_html: str | None = None
    auto_submitted: str | None = None
    precedence: str | None = None
    list_id: str | None = None

    def to_tag_request(self) -> dict:
        return self.model_dump(
            by_alias=True,
            mode="json",
            exclude={
                "in_reply_to",
                "references",
                "auto_submitted",
                "precedence",
                "list_id",
            },
        )


class CanonicalEmail(BaseModel):
    """Normalized email passed to the tagging service and, later, auto-reply."""

    namespace: str
    account_id: str
    source: EmailSource
    mailbox: str
    message_id: str
    thread_id: str | None = None
    subject: str = ""
    messages: list[EmailMessage] = Field(min_length=1)

    def to_tag_request(self) -> dict:
        return {
            "namespace": self.namespace,
            "source": self.source,
            "mailbox": self.mailbox,
            "message_id": self.message_id,
            "thread_id": self.thread_id,
            "subject": self.subject,
            "messages": [message.to_tag_request() for message in self.messages],
        }


class Tag(BaseModel):
    tag: str = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)


class TagResponse(BaseModel):
    run_id: str
    tags: list[Tag]


class AccountRequest(BaseModel):
    namespace: str = Field(min_length=1)
    provider: ProviderName


class AccountIdRequest(BaseModel):
    account_id: str = Field(min_length=1)
