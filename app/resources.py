"""One heavy engine at a time across DocDesk workers; limit inference on busy GPUs."""
from contextlib import contextmanager
import os
import subprocess
import time
from readers import APP, HIDDEN


@contextmanager
def model_slot(stopped):
    lock = APP.parent / ".jobs"
    lock.mkdir(exist_ok=True)
    with (lock/"model.lock").open("a+b") as f:
        if not f.tell():
            f.write(b"0")
            f.flush()
        f.seek(0)
        if os.name=="nt":
            import msvcrt
            acquire = lambda: msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            acquire = lambda: fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        while True:
            if stopped():
                raise InterruptedError()
            try:
                acquire()
                break
            except (PermissionError,BlockingIOError):
                time.sleep(.25)
        yield  # Closing the descriptor releases the lock even on exceptions.


def free_vram():
    try:
        p = subprocess.run(["nvidia-smi","--query-gpu=memory.free","--format=csv,noheader,nounits"],
                           capture_output=True,timeout=4,creationflags=HIDDEN)
        return int(p.stdout.splitlines()[0]) if not p.returncode else None
    except (OSError,IndexError,ValueError,subprocess.TimeoutExpired):
        return None


def device_policy(request):
    free = free_vram() if request=="auto" else None
    cpu = request=="cpu" or (free is not None and free<3072)
    return {"mode":"cpu" if cpu else "auto","free_mib":free,
            "reason":"可用显存不足 3 GiB，优先 CPU" if request=="auto" and cpu else
                     "仅 CPU" if cpu else "由引擎选择可用设备"}
