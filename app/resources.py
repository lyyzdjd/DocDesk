"""Limit concurrent heavy engines across DocDesk workers and processes; keep inference off busy GPUs."""
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import ctypes
import os
from pathlib import Path
import subprocess
import time
from readers import APP, HIDDEN


RAM_DOCLING_MIB = 2200
RAM_MINERU_MIB = 1700
RAM_RESERVE_MIB = 800
RAM_FALLBACK_MIB = 4400
RAM_MIN_SINGLE_MIB = max(RAM_DOCLING_MIB, RAM_MINERU_MIB)
RAM_MIN_JOINT_MIB = RAM_DOCLING_MIB + RAM_MINERU_MIB
_ACTIVE_DEVICE = ContextVar("docdesk_active_device", default=None)


@contextmanager
def model_slot(stopped, slots=1, group="model"):
    """Reserve one of ``slots`` slots in an engine pool across threads and processes.

    ``group`` names the pool. Docling and MinerU use separate lock files so the
    two engines can parse different files at the same time. The default group
    keeps the original exclusive ``.jobs/model.lock`` used by health checks.
    """
    slots = max(1, int(slots))
    prefix = "model" if group == "model" else "model-" + str(group)
    folder = APP.parent / ".jobs"
    folder.mkdir(exist_ok=True)
    while True:
        if stopped():
            raise InterruptedError()
        for index in range(slots):
            path = folder / (f"{prefix}.lock" if index == 0 else f"{prefix}.{index}.lock")
            with path.open("a+b") as f:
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
                try:
                    acquire()
                except OSError:
                    continue
                yield  # Closing the descriptor releases the lock even on exceptions.
                return
        time.sleep(.25)


@contextmanager
def model_slots(stopped, gates):
    """Acquire several cross-process physical resource gates in a fixed order.

    Batch worker counts are enforced by the caller's thread pool. These gates
    only describe shared physical resources: ``heavy`` serializes low-memory
    batches and ``cuda`` reserves a GPU-capable heavy slot. A task that could
    use CUDA takes both when it also needs low-memory serialization. Sorting
    the gates prevents two batches from deadlocking while holding one each.
    """
    order = {"heavy": 0, "cuda": 1}
    merged = {}
    for group, slots in gates:
        group, slots = str(group), max(1, int(slots))
        # Conflicting duplicate gates in one call use the most restrictive size.
        merged[group] = min(slots, merged[group]) if group in merged else slots
    with ExitStack() as stack:
        for group, slots in sorted(merged.items(), key=lambda item: order.get(item[0], 2)):
            stack.enter_context(model_slot(stopped, slots, group))
        yield


@contextmanager
def local_slots(stopped, engine, limits):
    """Enforce one batch's in-process concurrency caps before physical gates.

    These semaphores are per batch (``options["_local_limits"]``); they are not
    cross-process resource limits and are never serialized into the manifest.
    Limiting them locally keeps workers=3 from bypassing a per-engine RAM cap
    while still allowing the process-wide physical gates to serialize GPU work
    from other batches, health checks and sample tests.
    """
    if not limits:
        yield
        return
    names = []
    for name in ("heavy", "cuda", engine):
        if name in limits and name not in names:
            names.append(name)
    acquired = []
    try:
        for name in names:
            semaphore = limits[name]
            while not semaphore.acquire(timeout=0.05):
                if stopped():
                    raise InterruptedError()
            acquired.append(semaphore)
            if stopped():
                raise InterruptedError()
        yield
    finally:
        for semaphore in reversed(acquired):
            semaphore.release()


def heavy_slots(workers=1, device="auto"):
    """Size of the old single shared heavy pool, kept for older callers.

    New batches use :func:`engine_slots`, which gives Docling and MinerU
    separate pools. ``DOCDESK_HEAVY_WORKERS`` overrides the policy and is still
    capped by workers.
    """
    try:
        requested = int(os.getenv("DOCDESK_HEAVY_WORKERS", "").strip() or 0)
    except ValueError:
        requested = 0
    if requested < 1:
        requested = 2 if device == "cpu" else 1
    return max(1, min(int(workers), requested))


def available_ram():
    """Available physical memory in MiB, or None when it cannot be measured."""
    try:
        if os.name == "nt":
            from ctypes import wintypes
            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            status = _MemoryStatusEx()
            status.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return int(status.ullAvailPhys // (1024 * 1024))
        else:
            for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return None


def cuda_pool_available():
    """Both engines can share the CUDA reservation when Docling's torch has CUDA."""
    lib = APP.parent / "engines/docling/Lib/site-packages/torch/lib"
    return (lib / "torch_cuda.dll").is_file()


def _ram_budget(ram):
    """Nominal heavy-engine memory budget (MiB) for one batch.

    Measured RAM keeps ``RAM_RESERVE_MIB`` free for the system. There is no
    fixed floor above available memory; if the budget cannot fit one slot of
    each engine, :func:`engine_plan` serializes them in a shared pool.
    """
    if ram is None:
        return RAM_FALLBACK_MIB
    return max(0, int(ram) - RAM_RESERVE_MIB)


def _fit_slots(workers, docling_cap, mineru_cap, budget):
    """Pick engine caps that jointly fit one RAM budget when pools are separate."""
    docling_cap = max(1, min(int(docling_cap), workers))
    mineru_cap = max(1, min(int(mineru_cap), workers))
    if workers == 1:
        # engine_plan routes this case to a shared one-slot heavy pool.
        return 1, 1
    best = None
    for docling in range(1, min(docling_cap, workers - 1) + 1):
        for mineru in range(1, min(mineru_cap, workers - docling) + 1):
            used = docling * RAM_DOCLING_MIB + mineru * RAM_MINERU_MIB
            if used > budget:
                continue
            key = (docling + mineru, used)
            if best is None or key > best[0]:
                best = (key, docling, mineru)
    if best is None:
        # engine_plan routes budgets below one slot per engine to a shared pool.
        return 1, 1
    return best[1], best[2]


def _gpu_capacity(free):
    """Number of ~4.5 GiB heavy GPU reservations that fit in available VRAM."""
    return 1 if free is None else max(1, (int(free) - 1500) // 4500)


def engine_gates(engine, options):
    """Return the ordered physical resource gates for one heavy engine task.

    The batch's ``engine_slots``/thread count controls how many files one
    batch may run. These gates control resources shared by all processes:

    * ``heavy`` is the one-slot low-memory serialization gate for workers=1
      or a RAM budget that cannot fit both heavy engines.
    * ``cuda`` is shared by every heavy task that may use the same GPU,
      including workers=1 and low-memory batches. It is sized from VRAM only;
      the batch's worker count does not create a second, separate GPU pool.
      MinerU can use CUDA independently of Docling's CUDA runtime DLL, so in
      auto mode it always joins the CUDA gate whenever VRAM is usable. Docling
      only joins when its own CUDA runtime is actually installed; a CPU-only
      Docling keeps its parallel pool and does not reserve GPU capacity.
    * ``docling`` and ``mineru`` are independent CPU-only pools.

    Older options without ``engine_group`` retain the previous fallback.
    """
    limits = options.get("engine_slots", {})
    slots = max(1, int(limits.get(engine, options.get("heavy_slots", 1))))
    if engine not in ("docling", "mineru"):
        return ()
    group = options.get("engine_group")
    device = options.get("device", "auto")
    gpu_slots = max(0, int(options.get("gpu_slots", 0) or 0))
    explicit_gpu = "gpu_slots" in options
    if group == "cuda":
        # A legacy caller without ``gpu_slots`` still gets the old CUDA pool.
        # New batch plans explicitly pass 0 when the VRAM policy selected CPU;
        # in that case do not resurrect a GPU reservation from CPU-only work.
        gpu_capable = not explicit_gpu or gpu_slots > 0
    elif device == "auto":
        if engine == "mineru":
            # MinerU ships its own CUDA runtime; do not infer GPU capability
            # from Docling's torch_cuda.dll. Batch plans explicitly carry the
            # shared VRAM capacity (0 when the policy selected CPU).
            gpu_capable = (gpu_slots > 0 if explicit_gpu
                           else group == "heavy" or cuda_pool_available())
        else:
            # A CPU-only Docling installation must stay parallel on CPU even
            # when another process/engine has reserved the GPU.
            gpu_capable = cuda_pool_available() and (gpu_slots > 0 or not explicit_gpu)
    else:
        gpu_capable = False
    gates = []
    if group == "heavy":
        gates.append(("heavy", 1))
    if gpu_capable:
        if not gpu_slots:
            if group == "cuda":
                gpu_slots = max(1, min(slots, int(limits.get("mineru", 1)),
                                       int(limits.get("docling", 1))))
            else:
                gpu_slots = 1
        if gpu_slots:
            gates.append(("cuda", gpu_slots))
    if group is None:
        # Independent CPU pools still cap cross-process RAM use. A MinerU
        # auto task with GPU access keeps this cap alongside the CUDA gate.
        gates.append((engine, slots))
    if gates:
        return tuple(gates)
    return ((engine, slots),)


def engine_pool(engine, options):
    """Return the main physical ``(pool group, slots)`` for legacy callers.

    New callers must use :func:`engine_gates`: a low-memory CUDA task needs
    both the ``heavy`` and ``cuda`` gates, and returning only one of them
    would reopen the cross-process GPU race. For compatibility this returns
    the CUDA gate when present, otherwise the heavy or independent engine
    pool. Options created by older callers without
    ``engine_group`` still share a CUDA pool when auto mode can use CUDA.
    """
    if engine not in ("docling", "mineru"):
        limits = options.get("engine_slots", {})
        return engine, max(1, int(limits.get(engine, options.get("heavy_slots", 1))))
    if options.get("engine_group") == "heavy":
        return "heavy", 1
    gates = engine_gates(engine, options)
    return next((gate for gate in gates if gate[0] == "cuda"), gates[-1])


def locked_device_policy(engine, options, gates=None):
    """Resolve the device only after the task has acquired its physical gates.

    A batch may start while VRAM is low (``gpu_slots == 0``) and later be
    re-evaluated after VRAM recovers.  If this task did not reserve a shared
    ``cuda`` gate it must stay on CPU for its entire lifetime; otherwise two
    GPU engines could run at once when only one slot was initially available.
    Tasks that hold the CUDA gate may safely re-check current VRAM.
    """
    request = options.get("device", "auto")
    if request == "cpu":
        return {"mode": "cpu", "free_mib": None, "reason": "仅 CPU"}
    if request == "auto":
        gates = engine_gates(engine, options) if gates is None else gates
        if not any(group == "cuda" for group, _ in gates):
            return {"mode": "cpu", "free_mib": None,
                    "reason": "未取得显存并发槽位，自动模式强制 CPU"}
    return device_policy(request)


def active_device_mode():
    """Device mode forced by the innermost :func:`engine_slot`, if any."""
    return _ACTIVE_DEVICE.get()


def batch_plan(workers=1, device="auto"):
    """Return ``(slots, engine_group, gpu_slots)`` for one batch.

    ``slots`` are the per-engine batch concurrency caps, ``engine_group`` is
    ``"cuda"``, ``"heavy"`` or ``None`` for compatibility, and ``gpu_slots``
    is the shared physical CUDA capacity. Keep the physical gate independent
    from ``slots`` so workers=1 or a small RAM budget cannot bypass GPUs.
    ``gpu_slots`` is nonzero in auto mode whenever MinerU could use the GPU,
    even if Docling's CUDA DLL is absent; :func:`engine_gates` uses it only for
    engines that can actually use the GPU.
    """
    workers = max(1, int(workers))
    try:
        override = int(os.getenv("DOCDESK_HEAVY_WORKERS", "").strip() or 0)
    except ValueError:
        override = 0
    cap = max(1, min(workers, override)) if override > 0 else workers
    ram = available_ram()
    if ram is None:
        docling = min(cap, 2)
        mineru_ram = min(cap, 2)
    else:
        docling = min(cap, max(1, (ram - RAM_RESERVE_MIB) // RAM_DOCLING_MIB))
        mineru_ram = min(cap, max(1, (ram - 512) // RAM_MINERU_MIB))
    policy = device_policy(device)
    free = policy.get("free_mib")
    if policy["mode"] == "cpu":
        mineru = mineru_ram
    else:
        mineru = min(mineru_ram, _gpu_capacity(free))
    shared_cuda = device == "auto" and cuda_pool_available()
    gpu_slots = (_gpu_capacity(free)
                 if device == "auto" and policy["mode"] != "cpu" else 0)
    budget = _ram_budget(ram)
    if workers == 1 or budget < RAM_MIN_JOINT_MIB:
        # Keep the low-memory/heavy serialization gate. If CUDA is available,
        # the task also acquires the shared cuda gate in engine_gates().
        return {"docling": 1, "mineru": 1}, "heavy", gpu_slots
    if shared_cuda and gpu_slots:
        # Both engines share the global CUDA gate. The per-engine caps keep
        # one batch's memory bounded; engine_gates uses the global GPU size.
        return {"docling": max(1, docling), "mineru": max(1, mineru)}, "cuda", gpu_slots
    docling, mineru = _fit_slots(workers, max(1, docling), max(1, mineru), budget)
    return {"docling": docling, "mineru": mineru}, None, gpu_slots


def engine_plan(workers=1, device="auto"):
    """Return ``(slots, engine_group)`` bounds for one batch.

    ``slots`` holds per-engine caps. ``engine_group`` is ``"cuda"`` when both
    engines can share one GPU pool in auto mode, ``"heavy"`` when workers is 1
    or the RAM budget cannot fit one slot of each engine, and ``None`` for
    independent pools. In the ``"heavy"`` case both engines use one one-slot
    pool, so only one heavy file runs at a time even though ``slots`` keeps a
    cap per engine. Below ``RAM_MIN_SINGLE_MIB`` even one engine may be tight;
    serializing then avoids adding a second heavy process to the pressure.

    Docling's CPU pool is sized by available RAM (~2.2 GiB per instance).
    MinerU runs on the GPU in auto mode; measured loads peak at ~4.5 GiB VRAM
    (two at once nearly filled an 8 GiB card), so its pool is sized by free
    VRAM with headroom and by RAM. When the engines cannot share a CUDA pool,
    :func:`_fit_slots` makes two independent caps jointly fit one RAM budget
    (measured RAM minus ``RAM_RESERVE_MIB``) and the worker count.
    ``DOCDESK_HEAVY_WORKERS`` only lowers the per-engine caps; it cannot push
    the joint pools beyond that budget.
    """
    slots, group, _ = batch_plan(workers, device)
    return slots, group


@contextmanager
def engine_slot(engine, stopped, workers=1, device="auto"):
    """Reserve the same physical gates for a health check or sample parse.

    Installer model integrity checks and sample conversions invoke heavy
    engines directly, so they must not bypass the locks used by parse batches.
    """
    slots, group, gpu_slots = batch_plan(workers, device)
    options = {"device": device, "engine_slots": slots, "engine_group": group,
               "gpu_slots": gpu_slots}
    gates = engine_gates(engine, options)
    with model_slots(stopped, gates):
        # Decide only after waiting for the physical gates: VRAM observed
        # before queueing may be stale by the time this task actually starts.
        mode = locked_device_policy(engine, options, gates)["mode"]
        token = _ACTIVE_DEVICE.set(mode)
        try:
            yield
        finally:
            _ACTIVE_DEVICE.reset(token)


def engine_slots(workers=1, device="auto"):
    """Per-engine caps for one batch; see :func:`engine_plan` for pool sharing.

    When workers is 1 or the RAM budget cannot fit one slot of each engine,
    both caps are 1 and both engines share a one-slot ``"heavy"`` pool.
    Independent pool caps that fit together are returned only when workers is
    greater than 1 and the joint budget fits.
    """
    return engine_plan(workers, device)[0]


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
