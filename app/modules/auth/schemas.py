from typing import FrozenSet


class Principal:
    """The authenticated API-key holder."""
    def __init__(self, key_id: str, name: str, scopes: FrozenSet[str]):
        self.key_id, self.name, self.scopes = key_id, name, scopes
