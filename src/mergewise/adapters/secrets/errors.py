from mergewise.application.ports.secrets import SecretUnavailable


class SecretStoreError(SecretUnavailable):
    """A secret could not be stored or read. The message names the connection and kind, never the value."""
