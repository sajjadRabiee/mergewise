class SecretStoreError(Exception):
    """A secret could not be stored or read. The message names the connection and kind, never the value."""
