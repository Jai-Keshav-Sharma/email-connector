from app.providers.base import Provider
from app.providers.gmail import GmailProvider
from app.providers.outlook import OutlookProvider

PROVIDERS: dict[str, Provider] = {
    "gmail": GmailProvider(),
    "outlook": OutlookProvider(),
}


def get_provider(name: str) -> Provider:
    try:
        return PROVIDERS[name]
    except KeyError:
        raise ValueError(f"Unknown provider: {name}") from None
