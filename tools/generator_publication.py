"""Publish coupled generator outputs with rollback on a reported failure."""
import fcntl
import os
from pathlib import Path
import shutil
import sys
import tempfile


def publish_outputs(root, outputs):
    # Serialize writers without leaving a lock file in the checkout.
    lock = os.open(root, os.O_RDONLY)
    workdirs = []
    staged = []
    keep = set()
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        outputs = [(destination.resolve(), content) for destination, content in outputs]
        if len({destination for destination, _ in outputs}) != len(outputs):
            raise ValueError('generator outputs must use distinct paths')
        for destination, content in outputs:
            destination.parent.mkdir(parents=True, exist_ok=True)
            workdir = Path(tempfile.mkdtemp(prefix=f'.{destination.name}-', dir=destination.parent))
            workdirs.append(workdir)
            candidate = workdir / 'new'
            candidate.write_text(content, encoding='utf-8')
            backup = workdir / 'previous'
            try:
                shutil.copy2(destination, backup)
            except FileNotFoundError:
                backup = None
            else:
                shutil.copymode(backup, candidate)
            staged.append((candidate, destination, backup))

        try:
            for candidate, destination, _ in staged:
                os.replace(candidate, destination)
        except BaseException as error:
            for candidate, destination, backup in reversed(staged):
                if candidate.exists():
                    continue
                try:
                    if backup is None:
                        destination.unlink(missing_ok=True)
                    else:
                        os.replace(backup, destination)
                except OSError as rollback_error:
                    keep.add(candidate.parent)
                    error.add_note(
                        f'Could not restore {destination}: {rollback_error}; '
                        f'recovery directory: {candidate.parent}'
                    )
            raise
    finally:
        try:
            error = sys.exc_info()[1]
            for workdir in workdirs:
                if workdir in keep:
                    continue
                try:
                    shutil.rmtree(workdir)
                except OSError as cleanup_error:
                    message = f'Could not remove {workdir}: {cleanup_error}'
                    if error is not None:
                        error.add_note(message)
                    else:
                        print(f'warning: {message}', file=sys.stderr)
        finally:
            os.close(lock)
