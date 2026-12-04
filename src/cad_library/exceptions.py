"""Shared exception types defined by the public interface protocol."""


class CadLibraryError(Exception):
    """Base failure raised at the library boundary."""


class ModelNotFoundError(CadLibraryError):
    """The requested model record does not exist."""


class DuplicateModelError(CadLibraryError):
    """A model with the same content already exists."""

    def __init__(self, existing_id: int) -> None:
        self.existing_id = existing_id
        super().__init__(f"A model with the same content already exists (ID {existing_id}).")


class ValidationError(CadLibraryError):
    """A file or argument failed validation."""


class StorageError(CadLibraryError):
    """An operation on managed files failed."""


class RepositoryError(CadLibraryError):
    """An operation on persisted records failed."""


class CadParseError(CadLibraryError):
    """A CAD file could not be processed."""


class VersionControlError(CadLibraryError):
    """A P6 service failure with a machine-readable code and display message."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)
