"""leader_lock implements a filelock based leader election lock"""

import datetime
import fcntl
import os
import traceback
from contextlib import suppress
from pathlib import Path

from filelock import FileLock, Timeout

from ska_ser_namespace_manager.core.logging import logging


class LeaderLock:
    """
    LeaderLock implements a dead-lock safe leader lock by
    using a long-lived lock and a short-lived lock to override
    stale locks from other clients

    A client leads only while the file it locked is the one that
    lock_path names. Replacing that file takes the leadership away
    from a client that stopped renewing it, so it needs the
    short-lived lock
    """

    # Refusals in a row of the short-lived lock before it counts as
    # abandoned. With a renewal every lease_ttl / 2 they span 2 * lease_ttl
    MAX_LEASE_REFUSALS: int = 5

    lock_path: str
    lease_path: str
    lease_ttl: datetime.timedelta
    file_lock: FileLock
    timeout: float

    def __init__(
        self,
        lock_path: str,
        lease_path: str,
        lease_ttl: datetime.timedelta,
        timeout: float = 1,
        rethrow_exception: bool = False,
    ) -> None:
        self.lock_path = lock_path
        self.lease_path = lease_path
        self.lease_ttl = lease_ttl
        self.file_lock = FileLock(lock_path, thread_local=False)
        self.lease_lock = FileLock(lease_path, thread_local=False)
        self.timeout = timeout
        self.rethrow_exception = rethrow_exception
        # Takeovers in a row that were refused the short-lived lock
        self._lease_refusals = 0

    @staticmethod
    def _get_held_fd(file_lock: FileLock) -> int | None:
        """
        File descriptor of the file we locked, None if we did not
        """
        return file_lock._context.lock_file_fd  # pylint: disable=protected-access  # noqa: E501

    @staticmethod
    def _drop_handle(file_lock: FileLock) -> FileLock:
        """
        Unlocks and closes the local file descriptor of a lock without
        unlinking the current shared path. A stale descriptor can fail
        both, so errors are ignored. Returns the lock to use from now on.
        """
        context = (
            file_lock._context  # pylint: disable=protected-access  # noqa: E501
        )
        fd = context.lock_file_fd
        if fd is None:
            return file_lock

        context.lock_file_fd = None
        context.lock_counter = 0
        with suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with suppress(OSError):
            os.close(fd)

        return FileLock(file_lock.lock_file, thread_local=False)

    @staticmethod
    def _stat_shared_file(path: str) -> os.stat_result:
        """
        Stats the file that a shared path names now. An NFS client may
        answer os.stat from a cache that hides a replaced or renewed file.
        Opening the directory and the file refreshes that cache, but the
        opened file itself can still be the replaced one.
        """
        for opened in (os.path.dirname(path) or os.curdir, path):
            os.close(os.open(opened, os.O_RDONLY))

        return os.stat(path)

    @classmethod
    def _holds_current_file(cls, file_lock: FileLock) -> bool:
        """
        Tells if the file we locked is the one that its path names now. If
        that cannot be checked, for instance because the handle is stale,
        it is not
        """
        fd = cls._get_held_fd(file_lock)
        if fd is None:
            return False

        try:
            current = cls._stat_shared_file(file_lock.lock_file)
            is_current = os.path.samestat(current, os.fstat(fd))
        except OSError as exc:
            logging.warning(
                "Failed to check the held lock '%s': %s", file_lock.lock_file, exc
            )
            return False

        # The handle may have been dropped by another thread meanwhile. Its
        # number can then belong to a file that we opened but did not lock.
        return is_current and cls._get_held_fd(file_lock) == fd

    def _is_lock_stale(self) -> bool:
        """
        Tells if the shared lock exists but its holder stopped renewing it
        """
        try:
            stat = self._stat_shared_file(self.lock_path)
        except FileNotFoundError:
            return False

        lease_time = datetime.datetime.fromtimestamp(stat.st_atime)

        return (datetime.datetime.now() - lease_time) > 2 * self.lease_ttl

    def _confirm_lock(self) -> bool:
        """
        Locks the file we hold again. This changes nothing while we hold
        it, but fails if the shared storage lost our lock and another
        client got it, which the file itself does not show.
        """
        try:
            fcntl.flock(
                self._get_held_fd(self.file_lock), fcntl.LOCK_EX | fcntl.LOCK_NB
            )
        except OSError as exc:
            logging.warning("Lost the leader lock: %s", exc)
            return False

        return True

    def _acquire_lock(self, timeout: float, blocking: bool = True) -> None:
        """
        Acquires the long-lived lock and renews it at once, as a lock file
        left by a previous leader would otherwise still look stale
        """
        self.file_lock.acquire(timeout=timeout, blocking=blocking)
        self._lease_refusals = 0
        self.renew_lease()
        logging.info("Acquired leader lock")

    def _replace_stale_lock(self) -> None:
        """
        Replaces the lock file of a client that stopped renewing it. Only
        the holder of the short-lived lock may call this
        """
        # Another client may have replaced the stale lock before we got the
        # short-lived lock, and removing its lock would depose it.
        if not self._is_lock_stale():
            logging.info("Another client already replaced the stale lock")
            return

        # If we were paused for long, another client may have removed our
        # lease as abandoned and taken over since the check above.
        if not self._holds_current_file(self.lease_lock):
            logging.warning("Lost the lease during the takeover, giving up")
            return

        # We can still delete a new lock if we are paused after this check, as
        # shared storage cannot check and remove in one step, or if the storage
        # lost our lease but kept its file. The holder of the new lock then
        # stops leading at its next check, but its running tasks may overlap
        # with ours.
        Path(self.lock_path).unlink(missing_ok=True)
        self._acquire_lock(timeout=-1, blocking=False)

    def acquire_lease(self):
        """
        Attempts to acquire lease and in case of failure, tries to
        force acquire it if it deems the lease to be stale

        :return:
        """
        try:
            logging.debug("Attempting to acquire lock ...")
            if self.is_leader() and self._confirm_lock():
                self.renew_lease()
            else:
                # Drop the stale local handle before trying the
                # current shared lock path again.
                if self.file_lock.is_locked:
                    logging.warning("Dropping stale lock handle ...")
                    self.file_lock = self._drop_handle(self.file_lock)

                self._acquire_lock(timeout=self.timeout)
        except Timeout:
            logging.debug("Failed to acquire leader lock")
            self.force_acquire_lease()

    def force_acquire_lease(self):
        """
        Force acquires the lock lease if it is stale. This is to
        prevent a dead lock by a client that never releases the lock

        :return:
        """
        # Anything but one more refusal below ends the run of refusals
        refusals, self._lease_refusals = self._lease_refusals, 0
        if not self._is_lock_stale():
            return

        logging.warning("Detected stale lease. Attempting to acquire stale lock ...")
        try:
            try:
                self.lease_lock.acquire(timeout=-1, blocking=False)
            except Timeout:
                self._lease_refusals = refusals + 1
                raise

            # The lease file stays in place afterwards: removing it would let
            # another client lock a new file while this one is still in use.
            try:
                self._replace_stale_lock()
            finally:
                self.lease_lock = self._drop_handle(self.lease_lock)

        except Timeout as exc:
            logging.error("Failed to force-acquire leader lock")
            traceback.print_exception(exc)
            if self._lease_refusals >= self.MAX_LEASE_REFUSALS:
                # Its holder died and the shared storage kept the lock, which
                # would block every takeover from now on.
                logging.warning("Removing abandoned lease file ...")
                self._lease_refusals = 0
                Path(self.lease_path).unlink(missing_ok=True)

            if self.rethrow_exception:
                raise exc

    def renew_lease(self) -> None:
        """
        Renews the lock lease by touching the lock file

        :return:
        """
        logging.debug("Renewing lock lease ...")
        Path(self.lock_path).touch()

    def is_leader(self):
        """
        Tells if this is the leader. Also it checks that the lock we
        hold is on the file that the lock path names now, as another
        client may have replaced it. If that cannot be checked, for
        instance because the handle is stale, this is not the leader

        :return: True if it is the leader, False otherwise
        """
        return self._holds_current_file(self.file_lock)

    def release(self):
        """
        Releases the lock

        :return:
        """
        self.file_lock = self._drop_handle(self.file_lock)
