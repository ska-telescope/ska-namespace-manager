import datetime
import errno
import fcntl
import os
import tempfile
import time
from unittest.mock import patch

import filelock
import pytest

from ska_ser_namespace_manager.controller.leader_lock import LeaderLock


@pytest.fixture()
def with_temp_dir():
    with tempfile.TemporaryDirectory() as tmpdirname:
        yield tmpdirname


TIMEOUT = 0.1
LEASE_TTL = 0.5


class TestLeaderLock:
    def test_lock_acquire_renew_release(self, with_temp_dir):
        lock_file_path = os.path.join(with_temp_dir, "lock")
        lock = LeaderLock(
            lock_path=lock_file_path,
            lease_path=os.path.join(with_temp_dir, "lease"),
            lease_ttl=datetime.timedelta(seconds=LEASE_TTL),
            timeout=TIMEOUT,
        )

        lock.acquire_lease()
        stat_before = os.stat(lock_file_path)

        assert lock.is_leader()

        time.sleep(LEASE_TTL)

        lock.renew_lease()
        stat_after = os.stat(lock_file_path)

        assert lock.is_leader()
        assert stat_after.st_atime > stat_before.st_atime

        lock.release()

        assert not lock.is_leader()

    def test_lock_multiple_acquire_renew_release(self, with_temp_dir):
        lock_file_path = os.path.join(with_temp_dir, "lock")
        lease_file_path = os.path.join(with_temp_dir, "lease")
        lock1 = LeaderLock(
            lock_path=lock_file_path,
            lease_path=lease_file_path,
            lease_ttl=datetime.timedelta(seconds=LEASE_TTL),
            timeout=TIMEOUT,
        )
        lock2 = LeaderLock(
            lock_path=lock_file_path,
            lease_path=lease_file_path,
            lease_ttl=datetime.timedelta(seconds=LEASE_TTL),
            timeout=TIMEOUT,
        )

        lock1.acquire_lease()
        lock2.acquire_lease()

        assert lock1.is_leader()
        assert not lock2.is_leader()

        lock2.acquire_lease()
        lock1.acquire_lease()

        assert lock1.is_leader()
        assert not lock2.is_leader()

        lock1.release()
        lock2.release()

        assert not lock1.is_leader()
        assert not lock2.is_leader()

        lock2.acquire_lease()
        lock1.acquire_lease()

        assert lock2.is_leader()
        assert not lock1.is_leader()

        lock1.release()
        lock2.release()

        assert not lock1.is_leader()
        assert not lock2.is_leader()

    def test_lock_stale(self, with_temp_dir):
        lock_file_path = os.path.join(with_temp_dir, "lock")
        lease_file_path = os.path.join(with_temp_dir, "lease")
        lock1 = LeaderLock(
            lock_path=lock_file_path,
            lease_path=lease_file_path,
            lease_ttl=datetime.timedelta(seconds=LEASE_TTL),
            timeout=TIMEOUT,
        )
        lock2 = LeaderLock(
            lock_path=lock_file_path,
            lease_path=lease_file_path,
            lease_ttl=datetime.timedelta(seconds=LEASE_TTL),
            timeout=TIMEOUT,
        )

        lock1.acquire_lease()
        lock2.acquire_lease()

        assert lock1.is_leader()
        assert not lock2.is_leader()

        time.sleep(LEASE_TTL)

        lock2.acquire_lease()
        lock1.acquire_lease()

        assert not lock2.is_leader()
        assert lock1.is_leader()

        time.sleep(LEASE_TTL * 2)

        lock2.acquire_lease()
        lock1.acquire_lease()

        assert lock2.is_leader()
        assert not lock1.is_leader()

        lock1.release()
        lock2.release()

        assert not lock1.is_leader()
        assert not lock2.is_leader()

    def test_fail_lock_stale(self, with_temp_dir):
        lock_file_path = os.path.join(with_temp_dir, "lock")
        lease_file_path = os.path.join(with_temp_dir, "lease")
        lock1 = LeaderLock(
            lock_path=lock_file_path,
            lease_path=lease_file_path,
            lease_ttl=datetime.timedelta(seconds=LEASE_TTL),
            timeout=TIMEOUT,
            rethrow_exception=True,
        )
        lock2 = LeaderLock(
            lock_path=lock_file_path,
            lease_path=lease_file_path,
            lease_ttl=datetime.timedelta(seconds=LEASE_TTL),
            timeout=TIMEOUT,
            rethrow_exception=True,
        )

        lock1.acquire_lease()
        lock2.acquire_lease()

        assert lock1.is_leader()
        assert not lock2.is_leader()

        time.sleep(LEASE_TTL * 2)

        lock1.lease_lock.acquire(timeout=-1)
        with pytest.raises(filelock._error.Timeout):
            lock2.acquire_lease()

        lock1.lease_lock.release()
        lock1.acquire_lease()

        assert lock1.is_leader()
        assert not lock2.is_leader()

        lock1.release()
        lock2.release()

        assert not lock1.is_leader()
        assert not lock2.is_leader()


@pytest.fixture(name="make_lock")
def make_lock_fixture(with_temp_dir):
    """Build locks that share one directory, as the replicas do."""

    def make_lock():
        """Build the lock of one more replica."""
        return LeaderLock(
            lock_path=os.path.join(with_temp_dir, "lock"),
            lease_path=os.path.join(with_temp_dir, "lease"),
            lease_ttl=datetime.timedelta(seconds=5),
            timeout=0,
        )

    return make_lock


def expire(path):
    """Age a file well past the point where its lock counts as stale."""
    old = time.time() - 60
    os.utime(path, (old, old))


def held_fd(lock):
    """Get the file descriptor that a lock holds, None if it holds none."""
    return lock.file_lock._context.lock_file_fd


def stale_fstat(lock):
    """Make os.fstat fail with ESTALE for as long as a lock keeps its handle."""
    context = lock.file_lock._context
    real_fstat = os.fstat

    def fstat(fd):
        """Fail for the stale handle only."""
        if fd == context.lock_file_fd:
            raise OSError(errno.ESTALE, os.strerror(errno.ESTALE))

        return real_fstat(fd)

    return patch("os.fstat", side_effect=fstat)


class TestStaleHandle:
    """A replica that loses its lock file must stop leading and recover."""

    def test_is_leader_is_false_on_stale_handle(self, make_lock):
        """ESTALE means that this replica does not lead."""
        lock = make_lock()
        lock.acquire_lease()
        assert lock.is_leader()

        with stale_fstat(lock):
            assert lock.is_leader() is False

    def test_is_leader_is_false_when_lock_file_is_missing(self, make_lock):
        """A deleted lock file is free for any replica to create again."""
        lock = make_lock()
        lock.acquire_lease()
        os.remove(lock.lock_path)

        assert lock.is_leader() is False

        lock.acquire_lease()
        assert lock.is_leader()

    def test_is_leader_is_false_when_handle_is_dropped_meanwhile(self, make_lock):
        """A descriptor number reused by another thread proves nothing."""
        lock = make_lock()
        lock.acquire_lease()
        fd = held_fd(lock)
        real_fstat = os.fstat

        def drop_then_fstat(checked_fd):
            """Drop the handle and reuse its number for the same file."""
            if checked_fd == fd and held_fd(lock) == fd:
                lock.file_lock = lock._drop_handle(lock.file_lock)
                reopened = os.open(lock.lock_path, os.O_RDWR)
                os.dup2(reopened, fd)
                if reopened != fd:
                    os.close(reopened)

            return real_fstat(checked_fd)

        with patch("os.fstat", side_effect=drop_then_fstat):
            assert lock.is_leader() is False
        os.close(fd)

    def test_is_leader_is_false_when_open_returns_replaced_file(self, make_lock):
        """An NFS client may open the old file for a name it has cached."""
        old_leader, new_leader = make_lock(), make_lock()
        old_leader.acquire_lease()
        fd = held_fd(old_leader)
        os.remove(old_leader.lock_path)
        new_leader.acquire_lease()
        real_open = os.open

        def cached_open(path, *args, **kwargs):
            """Give the lock file that was replaced."""
            if path == old_leader.lock_path:
                return os.dup(fd)

            return real_open(path, *args, **kwargs)

        with patch("os.open", side_effect=cached_open):
            assert old_leader.is_leader() is False
            assert new_leader.is_leader()

    def test_lock_lost_by_storage_ends_leadership(self, make_lock):
        """Two replicas must not share a file whose first lock got lost."""
        old_leader, new_leader = make_lock(), make_lock()
        old_leader.acquire_lease()
        fcntl.flock(held_fd(old_leader), fcntl.LOCK_UN)
        new_leader.acquire_lease()
        assert new_leader.is_leader()

        old_leader.acquire_lease()
        new_leader.acquire_lease()

        assert new_leader.is_leader()
        assert not old_leader.is_leader()

    def test_acquire_lease_recovers_from_stale_handle(self, make_lock):
        """The bad handle is dropped and a free lock is acquired again."""
        lock = make_lock()
        lock.acquire_lease()
        stale_lock = lock.file_lock

        with stale_fstat(lock):
            lock.acquire_lease()

        assert not stale_lock.is_locked
        assert lock.is_leader()

    def test_acquire_lease_recovers_when_closing_fails(self, make_lock):
        """Errors while dropping the bad handle do not stop the recovery."""
        lock = make_lock()
        lock.acquire_lease()
        fd = held_fd(lock)
        real_flock, real_close = fcntl.flock, os.close
        failures = {"unlock", "close"}

        def flock(locked_fd, operation):
            """Fail to unlock the stale handle."""
            if operation == fcntl.LOCK_UN and "unlock" in failures:
                failures.remove("unlock")
                raise OSError(errno.ESTALE, os.strerror(errno.ESTALE))

            return real_flock(locked_fd, operation)

        def close(closed_fd):
            """Close the stale handle but report an error, as NFS can do."""
            real_close(closed_fd)
            if closed_fd == fd and "unlock" not in failures and "close" in failures:
                failures.remove("close")
                raise OSError(errno.EIO, os.strerror(errno.EIO))

        with (
            stale_fstat(lock),
            patch("fcntl.flock", side_effect=flock),
            patch("os.close", side_effect=close),
        ):
            lock.acquire_lease()

        assert not failures
        assert lock.is_leader()

    def test_stale_handle_does_not_disturb_new_leader(self, make_lock):
        """A replica that lost its lock file leaves the new leader alone."""
        old_leader, new_leader = make_lock(), make_lock()
        old_leader.acquire_lease()
        os.remove(old_leader.lock_path)
        new_leader.acquire_lease()
        inode = os.stat(new_leader.lock_path).st_ino

        with stale_fstat(old_leader):
            assert not old_leader.is_leader()
            old_leader.acquire_lease()

        assert new_leader.is_leader()
        assert not old_leader.is_leader()
        assert os.stat(new_leader.lock_path).st_ino == inode

    def test_release_with_stale_handle(self, make_lock):
        """Shutdown closes a stale handle without raising."""
        lock = make_lock()
        lock.acquire_lease()
        fd = held_fd(lock)

        with stale_fstat(lock):
            lock.release()

        assert held_fd(lock) is None
        with pytest.raises(OSError):
            os.fstat(fd)

    def test_release_survives_unlock_error(self, make_lock):
        """Shutdown closes the handle even if unlocking it fails."""
        lock = make_lock()
        lock.acquire_lease()
        fd = held_fd(lock)

        with patch("fcntl.flock", side_effect=OSError(errno.ESTALE, "stale")):
            lock.release()

        assert held_fd(lock) is None
        with pytest.raises(OSError):
            os.fstat(fd)


class TestTakeOver:
    """Only one replica may replace an abandoned lock, and only once."""

    def test_racing_contenders_do_not_delete_fresh_lock(self, make_lock):
        """The slower contender keeps the lock that the faster one created."""
        dead_leader, winner, loser = make_lock(), make_lock(), make_lock()
        dead_leader.acquire_lease()
        expire(dead_leader.lock_path)
        real_acquire = loser.lease_lock.acquire

        def take_over_first(*args, **kwargs):
            """Let the winner finish after the loser saw the stale lock."""
            winner.force_acquire_lease()
            assert winner.is_leader()

            return real_acquire(*args, **kwargs)

        with patch.object(
            loser.lease_lock, "acquire", side_effect=take_over_first
        ) as lease_acquire:
            loser.force_acquire_lease()

        lease_acquire.assert_called_once()
        assert winner.is_leader()
        assert not loser.is_leader()
        assert not dead_leader.is_leader()

    @pytest.mark.parametrize("expired", [True, False])
    def test_contender_keeps_lease_of_another_replica(self, make_lock, expired):
        """A lease file in use stays, or a third replica could lock a new one."""
        leader, holder, contender = make_lock(), make_lock(), make_lock()
        leader.acquire_lease()
        if expired:
            expire(leader.lock_path)

        with holder.lease_lock.acquire(blocking=False):
            inode = os.stat(holder.lease_path).st_ino
            contender.force_acquire_lease()

            assert os.stat(holder.lease_path).st_ino == inode
        assert leader.is_leader()
        assert not contender.is_leader()

    def test_lease_file_stays_after_takeover(self, make_lock):
        """Contenders that opened the lease file must keep sharing it."""
        dead_leader, winner = make_lock(), make_lock()
        dead_leader.acquire_lease()
        expire(dead_leader.lock_path)
        with winner.lease_lock.acquire(blocking=False):
            inode = os.stat(winner.lease_path).st_ino

        winner.force_acquire_lease()

        assert winner.is_leader()
        assert os.stat(winner.lease_path).st_ino == inode

    def test_failed_lease_release_does_not_keep_lease(self, make_lock):
        """A lease that fails to unlock is given back and refused as usual."""
        dead_leader, winner, holder = make_lock(), make_lock(), make_lock()
        dead_leader.acquire_lease()
        expire(dead_leader.lock_path)
        real_flock = fcntl.flock
        failures = [OSError(errno.ESTALE, os.strerror(errno.ESTALE))]

        def flock(fd, operation):
            """Fail the first unlock, which is the one of the lease."""
            if operation == fcntl.LOCK_UN and failures:
                raise failures.pop()

            return real_flock(fd, operation)

        with patch("fcntl.flock", side_effect=flock):
            winner.force_acquire_lease()

        assert not failures
        assert winner.is_leader()
        with holder.lease_lock.acquire(blocking=False):
            with pytest.raises(filelock.Timeout):
                winner.lease_lock.acquire(blocking=False)

    def test_abandoned_lease_is_removed(self, make_lock):
        """A lease that is never given back must not block takeovers forever."""
        dead_leader, dead_holder, contender = make_lock(), make_lock(), make_lock()
        dead_leader.acquire_lease()
        expire(dead_leader.lock_path)

        with dead_holder.lease_lock.acquire(blocking=False):
            for _ in range(LeaderLock.MAX_LEASE_REFUSALS):
                assert os.path.exists(contender.lease_path)
                contender.force_acquire_lease()
                assert not contender.is_leader()

            contender.force_acquire_lease()

        assert contender.is_leader()

    def test_paused_lease_holder_does_not_delete_fresh_lock(self, make_lock):
        """A holder that lost its lease during a pause gives up."""
        dead_leader, paused, new_leader = make_lock(), make_lock(), make_lock()
        dead_leader.acquire_lease()
        expire(dead_leader.lock_path)
        real_check = paused._is_lock_stale

        def pause_after_check():
            """Hold the lease until another replica removed it and took over."""
            stale = real_check()
            if paused.lease_lock.is_locked:
                for _ in range(LeaderLock.MAX_LEASE_REFUSALS + 1):
                    new_leader.force_acquire_lease()
                assert new_leader.is_leader()

            return stale

        with patch.object(paused, "_is_lock_stale", side_effect=pause_after_check):
            paused.force_acquire_lease()

        assert new_leader.is_leader()
        assert not paused.is_leader()

        paused.acquire_lease()
        assert new_leader.is_leader()
        assert not paused.is_leader()

    @pytest.mark.parametrize("interruption", ["renewed", "led"])
    def test_only_refusals_in_a_row_condemn_a_lease(self, make_lock, interruption):
        """Refusals by different holders do not add up."""
        leader, holder, contender = make_lock(), make_lock(), make_lock()
        leader.acquire_lease()

        def refuse():
            """Refuse the lease one time less than it takes to condemn it."""
            expire(leader.lock_path)
            with holder.lease_lock.acquire(blocking=False):
                for _ in range(LeaderLock.MAX_LEASE_REFUSALS - 1):
                    contender.acquire_lease()

        refuse()
        if interruption == "renewed":
            leader.acquire_lease()
            contender.acquire_lease()
        else:
            leader.release()
            contender.acquire_lease()
            contender.release()
            leader.acquire_lease()

        inode = os.stat(holder.lease_path).st_ino
        refuse()

        assert os.stat(holder.lease_path).st_ino == inode
        assert leader.is_leader()

    def test_acquiring_leftover_lock_file_renews_it(self, make_lock):
        """An old lock file does not make its new holder look dead."""
        previous, leader, contender = make_lock(), make_lock(), make_lock()
        previous.acquire_lease()
        previous.release()
        expire(previous.lock_path)

        leader.acquire_lease()
        contender.acquire_lease()

        assert leader.is_leader()
        assert not contender.is_leader()

    def test_missing_lock_is_not_taken_by_force(self, make_lock):
        """There is nothing to take over when no lock file exists."""
        contender = make_lock()

        contender.force_acquire_lease()

        assert not contender.is_leader()
        assert not os.path.exists(contender.lock_path)
