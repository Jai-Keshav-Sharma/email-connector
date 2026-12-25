from datetime import datetime
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator

ProviderName = Literal["gmail", "outlook"]
EmailSource = Literal["gmail", "outlook", "other"]


class Address(BaseModel):
    """A mailbox with an optional display name."""

    name: str = ""
    email: str = Field(min_length=1)


class EmailMessage(BaseModel):
    """One message in the thread, including headers used by reply delivery."""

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
    """Normalized email passed to the tagging and drafting services."""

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

    def to_draft_request(self, tags: list[Tag]) -> dict:
        return {
            **self.to_tag_request(),
            "tags": [tag.model_dump() for tag in tags],
        }


class Tag(BaseModel):
    tag: str = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)


class TagResponse(BaseModel):
    run_id: str
    tags: list[Tag]


DraftAction = Literal["draft", "send", "none"]
DraftMode = Literal["template", "free_form", "fallback", "none"]
DraftFormat = Literal["text", "html"]
FallbackReason = Literal["no_match", "unfilled_placeholders", "llm_error"]


class DraftResponse(BaseModel):
    run_id: str
    action: DraftAction
    mode: DraftMode
    format: DraftFormat
    template_id: str | None = None
    body: str | None = None
    missing_placeholders: list[str] = []
    fallback_reason: FallbackReason | None = None


class AccountRequest(BaseModel):
    namespace: str = Field(min_length=1)
    provider: ProviderName


class AccountIdRequest(BaseModel):
    account_id: str = Field(min_length=1)


class AccountTogglesRequest(BaseModel):
    """Per-mailbox processing toggles; at least one must be present."""

    account_id: str = Field(min_length=1)
    tagging_enabled: bool | None = None
    drafting_enabled: bool | None = None


class MessageGetRequest(BaseModel):
    account_id: str = Field(min_length=1)
    message_id: str = Field(min_length=1)


class ThreadGetRequest(BaseModel):
    account_id: str = Field(min_length=1)
    thread_id: str = Field(min_length=1)


class TenantSettingsRequest(BaseModel):
    """Per-tenant endpoint overrides.

    ``tagging_url`` / ``drafting_url`` are full http(s) endpoints. Fields
    present in the request replace the stored value, ``null`` clears it, and
    omitted fields are preserved (checked via ``model_fields_set``).
    """

    namespace: str = Field(min_length=1)
    tagging_url: str | None = None
    drafting_url: str | None = None

    @field_validator("tagging_url", "drafting_url")
    @classmethod
    def validate_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("must be an absolute http(s) URL")
        return value
