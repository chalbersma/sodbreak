"""The per project secret store.

An owner sets a Jira token, a forge token, or a model key for their project, and nobody reads
it back. The value is encrypted with Fernet before it reaches the record store, and it is
decrypted in memory for the length of the one call that needs it: building the project's
settings, or wiring a sandbox.

**The key comes from the environment and nowhere else.** ``SODBREAK_SECRETS_KEY`` holds one
Fernet key, or several joined by a comma with the newest first. :class:`cryptography.fernet
.MultiFernet` encrypts with the first and decrypts with any, which is how a rotation works:
add the new key at the front, run :meth:`SecretStore.rotate`, drop the old key.

A store with no key refuses every write and every read of a value. It still lists names, so a
page can show what a project holds and say why the values are unreachable.

:var KEY_SEPARATOR: What joins several keys in the one variable.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from sodbreak.logging import get_logger
from sodbreak.models.project import ProjectSecret, SecretKind, SecretUse
from sodbreak.storage.base import Record, RecordKind
from sodbreak.storage.keys import project_secret_key, project_secret_prefix

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Collection

    from sodbreak.storage.base import RecordStore

__all__ = [
    "KEY_SEPARATOR",
    "SecretStore",
    "SecretStoreError",
    "generate_key",
    "secret_record",
]

LOGGER = get_logger(__name__)

#: What joins several keys in ``SODBREAK_SECRETS_KEY``. The newest key goes first.
KEY_SEPARATOR = ","


class SecretStoreError(Exception):
    """A secret could not be written or read.

    The message says why in one sentence and never carries a value.
    """


def generate_key() -> str:
    """Return a new Fernet key, as the text a shell exports.

    ``sodbreak secret new-key`` prints this.

    :returns: The key.
    """
    return Fernet.generate_key().decode()


def secret_record(secret: ProjectSecret, *, version: int = 0) -> Record:
    """Build the record one secret travels in.

    The record carries no status, so the status index never holds a secret.

    :param secret: The secret, already encrypted.
    :param version: The version to write.
    :returns: The record.
    """
    pk, sk = project_secret_key(secret.project_id, secret.name)
    return Record(
        pk=pk,
        sk=sk,
        kind=RecordKind.SECRET,
        data=secret.model_dump(mode="json"),
        version=version,
    )


@dataclass(slots=True)
class SecretStore:
    """Read and write one project's secrets.

    :ivar records: The record store.
    :ivar project_id: Which project's secrets this store reads.
    :ivar key: The Fernet key, or several joined by :data:`KEY_SEPARATOR`. ``None`` means
        the environment set none, and every value is unreachable.
    """

    records: RecordStore
    project_id: str
    key: str | None = field(default=None, repr=False)

    def has_key(self) -> bool:
        """Report whether this store can encrypt and decrypt.

        :returns: True when a key is set.
        """
        return bool(self.key and self.key.strip())

    def names(self) -> list[ProjectSecret]:
        """List every secret this project holds, by name.

        The result carries the ciphertext, because that is what the record holds. A page
        reads the name, the kind, and the note, and nothing on it decrypts.

        :returns: The secrets, in name order.
        """
        pk, _ = project_secret_key(self.project_id, "")
        found = self.records.query(pk, sk_prefix=project_secret_prefix())
        return [ProjectSecret.model_validate(record.data) for record in found]

    def get(self, name: str) -> ProjectSecret | None:
        """Read one secret's record, without decrypting it.

        :param name: The secret name.
        :returns: The record, or ``None`` when the project holds no such secret.
        """
        pk, sk = project_secret_key(self.project_id, name)
        found = self.records.get(pk, sk)
        return None if found is None else ProjectSecret.model_validate(found.data)

    def set(
        self,
        name: str,
        value: str,
        *,
        by: str,
        kind: SecretKind = SecretKind.OTHER,
        expose_to_sandbox: bool = False,
        note: str = "",
        uses: Collection[SecretUse | str] | None = None,
    ) -> ProjectSecret:
        """Write one secret, replacing any value under the same name.

        :param name: The secret name, shaped like an environment variable.
        :param value: The plain value. It is encrypted here and held nowhere else.
        :param by: Who set it.
        :param kind: What it is for.
        :param expose_to_sandbox: Let an Act sandbox read it as an environment variable.
        :param note: What it is for, in one line.
        :param uses: Which kinds of run may read it in their sandbox. ``None`` means every
            kind. See :class:`~sodbreak.models.project.SecretUse`.
        :raises SecretStoreError: No key is set, the value is empty, or another writer won.
        :returns: The stored record.
        """
        if not value:
            raise SecretStoreError(f"a secret needs a value. {name} got an empty one")
        token = self._fernet().encrypt(value.encode()).decode()
        now = dt.datetime.now(tz=dt.UTC)
        pk, sk = project_secret_key(self.project_id, name)
        found = self.records.get(pk, sk)
        created_at = now
        if found is not None:
            created_at = ProjectSecret.model_validate(found.data).created_at or now
        secret = ProjectSecret(
            project_id=self.project_id,
            name=name,
            ciphertext=token,
            kind=kind,
            expose_to_sandbox=expose_to_sandbox,
            uses=sorted({SecretUse(use) for use in uses}) if uses is not None else list(SecretUse),
            note=note,
            set_by=by,
            created_at=created_at,
            updated_at=now,
        )
        version = 0 if found is None else found.version + 1
        expected = None if found is None else found.version
        if not self.records.put_if_unchanged(secret_record(secret, version=version), expected):
            raise SecretStoreError(f"another writer changed {name}. Reload and try again")
        LOGGER.info(
            "a person set a project secret",
            extra={"project": self.project_id, "secret": name, "by": by},
        )
        return secret

    def delete(self, name: str, *, by: str) -> bool:
        """Remove one secret.

        :param name: The secret name.
        :param by: Who removed it.
        :returns: True when a secret was there to remove.
        """
        pk, sk = project_secret_key(self.project_id, name)
        removed = self.records.delete(pk, sk)
        if removed:
            LOGGER.info(
                "a person removed a project secret",
                extra={"project": self.project_id, "secret": name, "by": by},
            )
        return removed

    def reveal(self, name: str) -> str | None:
        """Decrypt one value, for the one call that needs it.

        Nothing logs the result and no page renders it. The two callers are the settings
        builder and the sandbox wiring.

        :param name: The secret name.
        :raises SecretStoreError: No key is set, or no configured key decrypts the value.
        :returns: The plain value, or ``None`` when the project holds no such secret.
        """
        secret = self.get(name)
        if secret is None:
            return None
        return self._decrypt(secret)

    def reveal_all(self, *, sandbox_only: bool = False) -> dict[str, str]:
        """Decrypt every value, by name.

        :param sandbox_only: Return only the secrets marked for the sandbox.
        :raises SecretStoreError: No key is set, or no configured key decrypts a value.
        :returns: The plain values, by name.
        """
        return {
            secret.name: self._decrypt(secret)
            for secret in self.names()
            if not sandbox_only or secret.expose_to_sandbox
        }

    def rotate(self) -> int:
        """Re-encrypt every secret with the first configured key.

        Run this after adding a new key at the front of ``SODBREAK_SECRETS_KEY``. Afterwards
        the old key can leave the variable. A value the old key encrypted and this did not
        reach stays readable only while the old key stays configured.

        :raises SecretStoreError: No key is set, or a value decrypts under no configured key.
        :returns: How many secrets were rewritten.
        """
        fernet = self._fernet()
        rewritten = 0
        for secret in self.names():
            try:
                token = fernet.rotate(secret.ciphertext.encode()).decode()
            except InvalidToken as exc:
                raise SecretStoreError(
                    f"no configured key decrypts {secret.name}. Add the key that wrote it "
                    "to SODBREAK_SECRETS_KEY before rotating"
                ) from exc
            rotated = secret.model_copy(
                update={"ciphertext": token, "updated_at": dt.datetime.now(tz=dt.UTC)}
            )
            pk, sk = project_secret_key(self.project_id, secret.name)
            found = self.records.get(pk, sk)
            version = 0 if found is None else found.version + 1
            self.records.put(secret_record(rotated, version=version))
            rewritten += 1
        LOGGER.info(
            "the project secrets were re-encrypted",
            extra={"project": self.project_id, "count": rewritten},
        )
        return rewritten

    def _decrypt(self, secret: ProjectSecret) -> str:
        """Decrypt one record.

        :param secret: The record.
        :raises SecretStoreError: No key is set, or no configured key decrypts the value.
        :returns: The plain value.
        """
        try:
            return self._fernet().decrypt(secret.ciphertext.encode()).decode()
        except InvalidToken as exc:
            raise SecretStoreError(
                f"no configured key decrypts {secret.name}. The key that wrote it is not in "
                "SODBREAK_SECRETS_KEY"
            ) from exc

    def _fernet(self) -> MultiFernet:
        """Build the cipher from the configured keys.

        :raises SecretStoreError: No key is set, or a key is not a Fernet key.
        :returns: The cipher. The first key encrypts, and every key decrypts.
        """
        if not self.has_key():
            raise SecretStoreError(
                "SODBREAK_SECRETS_KEY is not set, so this process can neither write nor read "
                "a project secret. Generate one with sodbreak secret new-key"
            )
        assert self.key is not None  # has_key() said so; this narrows the type.
        keys = [part.strip() for part in self.key.split(KEY_SEPARATOR) if part.strip()]
        try:
            return MultiFernet([Fernet(part.encode()) for part in keys])
        except (ValueError, TypeError) as exc:
            raise SecretStoreError(
                "SODBREAK_SECRETS_KEY holds a value that is not a Fernet key. Generate one "
                "with sodbreak secret new-key"
            ) from exc
