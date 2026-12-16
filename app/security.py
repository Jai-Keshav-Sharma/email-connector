from cryptography.fernet import Fernet

from app.settings import settings

_fernet = Fernet(settings.token_encryption_key.encode())


def encrypt(value: str | None) -> str | None:
    if value is None:
        return None
    return _fernet.encrypt(value.encode()).decode()


def decrypt(value: str | None) -> str | None:
    if value is None:
        return None
    return _fernet.decrypt(value.encode()).decode()
