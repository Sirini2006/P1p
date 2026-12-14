"""A sample 'Dell XPS' used by --demo and by the tests, so everything runs on any machine."""
import json
from .tools import Executor, OK, NEEDS_ROOT, MISSING

LSCPU = json.dumps({"lscpu": [
    {"field": "Architecture:", "data": "x86_64"}, {"field": "CPU(s):", "data": "16"},
    {"field": "Model name:", "data": "12th Gen Intel(R) Core(TM) i7-1260P"}, {"field": "Thread(s) per core:", "data": "2"},
    {"field": "Core(s) per socket:", "data": "12"}, {"field": "Socket(s):", "data": "1"}, {"field": "CPU max MHz:", "data": "4700.0000"}]})
LSBLK = json.dumps({"blockdevices": [
    {"name": "nvme0n1", "type": "disk", "size": 512110190592, "rota": False, "tran": "nvme", "model": "SAMSUNG MZVL2512HCJQ", "rm": False},
    {"name": "loop0", "type": "loop", "size": 1000, "rota": False, "tran": None, "model": None, "rm": False}]})
LSPCI = '''00:02.0 "VGA compatible controller" "Intel Corporation" "Alder Lake-P GT2 [Iris Xe Graphics]" -r0c -p00 "Dell" "Device 0a5b"
01:00.0 "3D controller" "NVIDIA Corporation" "GA107M [GeForce RTX 3050 Mobile]" -ra1 -p00 "Dell" "Device 0b1c"
72:00.0 "Network controller" "Intel Corporation" "Alder Lake PCH CNVi WiFi" -r01 -p00 "Intel" "Device 0094"
'''
DMI = """Physical Memory Array
\tLocation: System Board Or Motherboard
\tMaximum Capacity: 64 GB
\tNumber Of Devices: 2

Memory Device
\tSize: 16 GB
\tForm Factor: SODIMM
\tLocator: DIMM A
\tType: DDR5
\tConfigured Memory Speed: 4800 MT/s

Memory Device
\tSize: No Module Installed
\tForm Factor: SODIMM
\tLocator: DIMM B
\tType: Unknown
"""
FILES = {
    "/proc/meminfo": "MemTotal:       16102400 kB\nMemAvailable:    9400000 kB\nSwapTotal:       8388604 kB\n",
    "/etc/os-release": 'PRETTY_NAME="Ubuntu 24.04 LTS"\nID=ubuntu\n',
    "/sys/class/dmi/id/sys_vendor": "Dell Inc.", "/sys/class/dmi/id/product_name": "XPS 13 9320",
    "/sys/class/dmi/id/bios_version": "2.14.0",
    "/sys/class/power_supply/BAT0/status": "Discharging", "/sys/class/power_supply/BAT0/capacity": "71",
    "/sys/class/power_supply/BAT0/energy_full": "46000000", "/sys/class/power_supply/BAT0/energy_full_design": "51000000",
}


class FakeExecutor(Executor):
    def __init__(self, root=True, missing=()):
        self.root, self.missing = root, set(missing)

    def run(self, key):
        if key in self.missing or key == "nvidia_smi":
            return None, MISSING, f"{key} not installed"
        if key == "dmi_memory" and not self.root:
            return None, NEEDS_ROOT, "run once with sudo to read this"
        return {"lscpu": LSCPU, "lsblk": LSBLK, "lspci": LSPCI, "dmi_memory": DMI}[key], OK, ""

    def read(self, path):
        return FILES.get(path)

    def glob(self, pattern):
        return ["/sys/class/power_supply/BAT0"] if "BAT" in pattern else []
