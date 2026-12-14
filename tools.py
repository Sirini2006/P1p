"""Read-only, allow-listed system inspection tools.

Safety model:
  * The LLM only picks a tool *name* from a fixed registry. It never supplies a command, path or argument.
  * Every command is a hard-coded argv list run with shell=False, a timeout and a C locale.
  * Privileged data (dmidecode) is tried via `sudo -n` (never prompts, never stores a password);
    if unavailable the tool returns status "needs_root" instead of guessing.
Each tool returns a uniform envelope: {status, source, data, note}.
"""
import glob, json, os, platform, re, shlex, shutil, subprocess

OK, MISSING, NEEDS_ROOT, ERROR = "ok", "unavailable", "needs_root", "error"

COMMANDS = {                       # the complete allow-list
    "lscpu":      ["lscpu", "-J"],
    "lsblk":      ["lsblk", "-J", "-b", "-o", "NAME,TYPE,SIZE,ROTA,TRAN,MODEL,RM"],
    "lspci":      ["lspci", "-mm"],
    "dmi_memory": ["dmidecode", "-t", "memory"],          # needs root
    "nvidia_smi": ["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"],
}
NEEDS_PRIV = {"dmi_memory"}
BIN_DIRS = ("/usr/bin", "/usr/sbin", "/bin", "/sbin")   # fixed locations: a hostile $PATH can't substitute a binary
SYS_ALLOWED_ROOTS = ("/proc/meminfo", "/etc/os-release", "/sys/class/dmi/id/", "/sys/class/power_supply/", "/sys/class/net/")


def resolve_bin(name):
    for d in BIN_DIRS:
        p = os.path.join(d, name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


class Executor:
    """Runs allow-listed commands / reads allow-listed files. Tests and --demo swap in a fake."""
    def run(self, key):
        argv = list(COMMANDS[key])                              # KeyError => not allow-listed
        path = resolve_bin(argv[0])
        if not path:
            return None, MISSING, f"{argv[0]} is not installed"
        argv[0] = path                                          # execve on an absolute, fixed path
        if key in NEEDS_PRIV and os.geteuid() != 0:
            sudo = resolve_bin("sudo")
            if not sudo:
                return None, NEEDS_ROOT, "root required and sudo not available"
            argv = [sudo, "-n"] + argv                          # matches a scoped sudoers rule exactly
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=8, env={**os.environ, "LC_ALL": "C"})
        except subprocess.TimeoutExpired:
            return None, ERROR, "command timed out"
        if p.returncode != 0:
            if key in NEEDS_PRIV:
                return None, NEEDS_ROOT, "run once with sudo (or allow passwordless `sudo dmidecode`) to read this"
            return None, ERROR, p.stderr.strip()[:200]
        return p.stdout, OK, ""

    def read(self, path):
        if not path.startswith(SYS_ALLOWED_ROOTS):
            raise PermissionError(path)
        try:
            with open(path) as f:
                return f.read().strip()
        except OSError:
            return None

    def glob(self, pattern):
        if not pattern.startswith(SYS_ALLOWED_ROOTS):
            raise PermissionError(pattern)
        return sorted(glob.glob(pattern))


def env(status, source, data=None, note=""):
    return {"status": status, "source": source, "data": data, "note": note}


def gb(n_bytes):
    return round(n_bytes / 1024 ** 3, 1)


# ---------------- parsers (pure functions: easy to unit-test) ----------------
def parse_meminfo(text):
    kb = {m.group(1): int(m.group(2)) for m in re.finditer(r"^(\w+):\s+(\d+) kB", text, re.M)}
    return {"total_gb": gb(kb["MemTotal"] * 1024), "available_gb": gb(kb["MemAvailable"] * 1024),
            "swap_gb": gb(kb.get("SwapTotal", 0) * 1024)}


def parse_lscpu(text):
    f = {e["field"].rstrip(":"): e["data"] for e in json.loads(text)["lscpu"]}
    return {"model": f.get("Model name"), "architecture": f.get("Architecture"),
            "sockets": int(f.get("Socket(s)", 1)), "cores_per_socket": int(f.get("Core(s) per socket", 0)),
            "threads_total": int(f.get("CPU(s)", 0)), "threads_per_core": int(f.get("Thread(s) per core", 1)),
            "max_mhz": float(f["CPU max MHz"]) if f.get("CPU max MHz") else None,
            "virtualization": f.get("Virtualization")}


def parse_lsblk(text):
    disks = []
    for d in json.loads(text)["blockdevices"]:
        if d.get("type") != "disk" or d["name"].startswith(("loop", "zram", "ram")):
            continue
        tran = d.get("tran")
        nvme = d["name"].startswith("nvme") or tran == "nvme"
        rota = str(d.get("rota")).lower() in ("1", "true")
        disks.append({"name": d["name"], "model": (d.get("model") or "").strip() or None, "size_gb": gb(int(d["size"])),
                      "type": "NVMe SSD" if nvme else ("HDD" if rota else "SSD"), "is_nvme": nvme,
                      "interface": tran or ("nvme" if nvme else None), "removable": str(d.get("rm")).lower() in ("1", "true")})
    return disks


def parse_lspci_gpus(text):
    gpus = []
    for line in text.splitlines():
        parts = shlex.split(line)
        if len(parts) >= 4 and any(k in parts[1] for k in ("VGA", "3D controller", "Display controller")):
            gpus.append({"vendor": parts[2], "device": parts[3], "class": parts[1]})
    return gpus


def parse_lspci_class(text, keywords):
    out = []
    for line in text.splitlines():
        parts = shlex.split(line)
        if len(parts) >= 4 and any(k in parts[1] for k in keywords):
            out.append({"vendor": parts[2], "device": parts[3]})
    return out


def _size_gb(s):
    m = re.match(r"(\d+)\s*(MB|GB|TB)", s or "")
    if not m:
        return None
    n = int(m.group(1))
    return n / 1024 if m.group(2) == "MB" else n * (1024 if m.group(2) == "TB" else 1)


def parse_dmi_memory(text):
    """dmidecode -t memory -> slots + max capacity."""
    arrays, devices = [], []
    for block in re.split(r"\n\s*\n", text):
        lines = [l for l in block.splitlines() if l.strip()]
        if not lines:
            continue
        kv = {k.strip(): v.strip() for k, v in (l.split(":", 1) for l in lines if ":" in l)}
        if "Physical Memory Array" in block and "Maximum Capacity" in kv:
            arrays.append({"max_gb": _size_gb(kv["Maximum Capacity"]), "slots": int(kv.get("Number Of Devices", 0) or 0)})
        elif lines[0].strip() == "Memory Device":
            size = _size_gb(kv.get("Size"))
            devices.append({"slot": kv.get("Locator"), "size_gb": size, "type": kv.get("Type"),
                            "speed_mts": kv.get("Configured Memory Speed") or kv.get("Speed"),
                            "form_factor": kv.get("Form Factor")})
    populated = [d for d in devices if d["size_gb"]]
    empty = [d["slot"] for d in devices if not d["size_gb"]]
    total_slots = sum(a["slots"] for a in arrays) or len(devices)
    return {"max_capacity_gb": sum(a["max_gb"] or 0 for a in arrays) or None, "slots_total": total_slots,
            "slots_used": len(populated), "slots_free": total_slots - len(populated),
            "installed_gb": sum(d["size_gb"] for d in populated), "modules": populated, "empty_slots": empty}


def parse_os_release(text):
    kv = dict(l.split("=", 1) for l in text.splitlines() if "=" in l)
    return kv.get("PRETTY_NAME", "").strip('"')


# ---------------- tools ----------------
def _cmd(ex, key, parser, note=""):
    out, status, msg = ex.run(key)
    if status != OK:
        return env(status, key, None, msg)
    try:
        return env(OK, key, parser(out), note)
    except Exception as e:                                    # parsing failures are reported, never papered over
        return env(ERROR, key, None, f"could not parse {key} output: {e}")


def memory_usage(ex):
    t = ex.read("/proc/meminfo")
    return env(OK, "/proc/meminfo", parse_meminfo(t)) if t else env(MISSING, "/proc/meminfo", None, "unreadable")


def memory_slots(ex, include_empty_slots=True):
    def parse(t):
        d = parse_dmi_memory(t)
        if not include_empty_slots:
            d.pop("empty_slots")
        return d
    return _cmd(ex, "dmi_memory", parse,
                "Max capacity is what firmware reports; some vendors under/over-state it. Check the laptop's spec sheet before buying.")


def cpu_info(ex):
    return _cmd(ex, "lscpu", parse_lscpu)


def storage_info(ex, device=None):
    def parse(t):
        disks = parse_lsblk(t)
        return [d for d in disks if d["name"] == device] if device else disks
    return _cmd(ex, "lsblk", parse)


def gpu_info(ex):
    r = _cmd(ex, "lspci", parse_lspci_gpus)
    if r["status"] == OK:
        out, st, _ = ex.run("nvidia_smi")
        if st == OK:
            r["data"] = {"devices": r["data"], "nvidia_smi": out.strip().splitlines()}
        else:
            r["data"] = {"devices": r["data"]}
    return r


def network_adapters(ex):
    return _cmd(ex, "lspci", lambda t: parse_lspci_class(t, ("Network controller", "Ethernet controller")))


def system_info(ex):
    d = {"os": parse_os_release(ex.read("/etc/os-release") or ""), "kernel": platform.release() if isinstance(ex, Executor) else None}
    for k in ("sys_vendor", "product_name", "bios_version"):     # no serial numbers / UUIDs: privacy
        d[k] = ex.read(f"/sys/class/dmi/id/{k}")
    return env(OK, "/etc/os-release,/sys/class/dmi", d)


def battery(ex):
    bats = [p for p in ex.glob("/sys/class/power_supply/BAT*")]
    if not bats:
        return env(MISSING, "/sys/class/power_supply", None, "no battery found (desktop?)")
    out = []
    for b in bats:
        g = lambda f: ex.read(f"{b}/{f}")
        full, design = g("energy_full") or g("charge_full"), g("energy_full_design") or g("charge_full_design")
        out.append({"name": os.path.basename(b), "status": g("status"), "percent": int(g("capacity") or 0),
                    "health_percent": round(100 * int(full) / int(design)) if full and design else None})
    return env(OK, "/sys/class/power_supply", out)


TOOLS = {
    "memory_usage":     (memory_usage,     "Total/available RAM and swap right now."),
    "memory_slots":     (memory_slots,     "RAM slots: how many exist, how many are used, installed modules, max supported capacity. Needs root."),
    "cpu_info":         (cpu_info,         "CPU model, cores, threads, architecture, max clock."),
    "storage_info":     (storage_info,     "Physical disks: size, SSD/HDD/NVMe, interface."),
    "gpu_info":         (gpu_info,         "Graphics adapters (integrated and discrete)."),
    "network_adapters": (network_adapters, "Wi-Fi and Ethernet adapters."),
    "system_info":      (system_info,      "Laptop vendor/model, OS, kernel, BIOS version."),
    "battery":          (battery,          "Battery charge and health."),
}


# Strictly typed parameters: booleans, or strings that must match a regex. Nothing else gets through.
PARAMS = {
    "memory_slots": {"include_empty_slots": {"type": "boolean", "description": "also list empty slots (default true)"}},
    "storage_info": {"device": {"type": "string", "pattern": r"^(nvme\d+n\d+|sd[a-z]+|vd[a-z]+|mmcblk\d+)$",
                                "description": "only this disk, e.g. nvme0n1"}},
}


def validate_args(name, args):
    args, spec = dict(args or {}), PARAMS.get(name, {})
    for k, v in args.items():
        if k not in spec:
            raise ValueError(f"unexpected argument '{k}'")
        if spec[k]["type"] == "boolean" and not isinstance(v, bool):
            raise ValueError(f"'{k}' must be a boolean")
        if spec[k]["type"] == "string" and not (isinstance(v, str) and re.fullmatch(spec[k]["pattern"], v)):
            raise ValueError(f"'{k}' has an invalid value")
    return args


def tool_schemas():
    return [{"name": n, "description": d, "parameters": {"type": "object", "properties": PARAMS.get(n, {}), "additionalProperties": False}}
            for n, (_, d) in TOOLS.items()]


def call_tool(name, ex=None, args=None):
    """Single choke point for execution: unknown tools and invalid arguments are rejected before anything runs."""
    if name not in TOOLS:
        return env(ERROR, name, None, f"unknown tool '{name}'")
    try:
        return TOOLS[name][0](ex or Executor(), **validate_args(name, args))
    except ValueError as e:
        return env(ERROR, name, None, f"rejected: {e}")
    except Exception as e:
        return env(ERROR, name, None, f"{type(e).__name__}: {e}")
