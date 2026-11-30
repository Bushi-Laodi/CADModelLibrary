"""Worktree-local storage for model files and generated thumbnails."""

from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import file_digest
import logging
from pathlib import Path, PurePosixPath
from shutil import copyfileobj, rmtree
from tempfile import mkdtemp
from uuid import uuid4

from PIL import Image

from cad_library.config import LibraryConfig
from cad_library.exceptions import StorageError, ValidationError

_LOG = logging.getLogger(__name__)


class FileStorage:
    def __init__(self, config: LibraryConfig) -> None:
        self._config = config

    def path_for(self, relative: str) -> Path:
        path = PurePosixPath(relative)
        if (
            len(path.parts) < 2
            or path.parts[0] not in ("models", "thumbnails", "staging")
            or ":" in relative
            or "\\" in relative
            or "\0" in relative
            or any(part in ("", ".", "..") for part in relative.split("/"))
        ):
            raise StorageError("Invalid relative storage path.")
        candidate = self._config.data_root.joinpath(*path.parts)
        try:
            if candidate.resolve() != candidate:
                raise StorageError("Storage paths cannot use symbolic links.")
        except (OSError, RuntimeError) as exc:
            raise StorageError("Could not resolve the storage path.") from exc
        return candidate

    def existing(self, relative: str) -> Path:
        path = self.path_for(relative)
        try:
            if path.is_file():
                return path
        except OSError as exc:
            raise StorageError("Could not access the managed file.") from exc
        raise StorageError("The managed file is missing.")

    @contextmanager
    def stage_copy(self, source: Path, suffix: str) -> Iterator[Path]:
        try:
            if not source.is_file():
                raise ValidationError("The input must be a readable file.")
            if source.stat().st_size == 0:
                raise ValidationError("The input file is empty.")
        except OSError as exc:
            raise ValidationError("The input file could not be accessed.") from exc
        try:
            work = self.path_for("staging/work")
            work.mkdir(parents=True, exist_ok=True)
            directory = Path(mkdtemp(prefix="op-", dir=work))
        except OSError as exc:
            raise StorageError("Could not create the staging directory.") from exc
        try:
            staged = directory / f"payload{suffix}"
            try:
                incoming = source.open("rb")
            except OSError as exc:
                raise ValidationError("The input file could not be opened.") from exc
            try:
                with incoming, staged.open("xb") as output:
                    copyfileobj(incoming, output)
                if staged.stat().st_size == 0:
                    raise ValidationError("The input file is empty.")
            except OSError as exc:
                raise StorageError("Could not copy the input to staging.") from exc
            yield staged
        finally:
            try:
                rmtree(directory)
            except OSError:
                _LOG.warning("Could not clean a private staging directory.")

    @staticmethod
    def digest(staged: Path) -> tuple[str, int]:
        try:
            with staged.open("rb") as source:
                return file_digest(source, "sha256").hexdigest(), staged.stat().st_size
        except OSError as exc:
            raise StorageError("Could not read the staged model.") from exc

    @staticmethod
    def validate_png(staged: Path) -> None:
        try:
            with Image.open(staged, formats=["PNG"]) as image:
                image.verify()
            with Image.open(staged, formats=["PNG"]) as image:
                image.load()
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
            raise ValidationError("The thumbnail must be a valid PNG file.") from exc

    @staticmethod
    def new_path(folder: str, suffix: str) -> str:
        return f"{folder}/{uuid4().hex}{suffix}"

    def publish(self, staged: Path, relative: str) -> None:
        target = self.path_for(relative)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                raise StorageError("The managed destination already exists.")
            staged.rename(target)
        except OSError as exc:
            raise StorageError("Could not publish a managed file.") from exc

    def remove(self, relative: str) -> None:
        try:
            self.path_for(relative).unlink(missing_ok=True)
        except OSError as exc:
            raise StorageError("Could not remove a managed file.") from exc

    def export(self, relative: str, destination: Path) -> Path:
        source = self.existing(relative)
        created = False
        try:
            with source.open("rb") as incoming, destination.open("xb") as output:
                created = True
                copyfileobj(incoming, output)
        except OSError as exc:
            if created:
                try:
                    destination.unlink(missing_ok=True)
                except OSError:
                    _LOG.warning("Could not remove an incomplete export.")
            if isinstance(exc, FileExistsError) and not created:
                raise StorageError("The export destination already exists.") from exc
            raise StorageError("Could not export the model.") from exc
        return destination.absolute()
