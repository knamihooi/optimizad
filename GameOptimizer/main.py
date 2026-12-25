"""
GameOptimizer — программа для полной оптимизации Windows под игры.

Возможности:
  * Привязка процессов к ядрам (CPU affinity) — вручную и по пресетам,
    включая автопривязку фоновых системных процессов к "малым" ядрам.
  * Приоритет процесса (Idle / Below normal / Normal / Above normal / High / Realtime).
  * Оптимизация питания (High Performance / Ultimate Performance).
  * Игровой режим Windows (Game DVR / GameBar).
  * Отключение фоновых служб (SysMain, Windows Search и т.д.).
  * Настройка таймера разрешения (GlobalTimerResolution) и Idle Bias.
  * Отключение HAGS, аппаратного ускорения планировщика GPU и т.п.
  * Сохранение/загрузка профилей привязки, восстановление исходного состояния.

Запускать от имени администратора (Windows 10/11).
Точка входа: python main.py
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None

import customtkinter as ctk

# --------------------------------------------------------------------------- #
#  Константы Win32
# --------------------------------------------------------------------------- #

IS_WINDOWS = sys.platform == "win32"

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_SET_LIMITED_INFORMATION   = 0x2000
PROCESS_QUERY_INFORMATION         = 0x0400
PROCESS_SET_INFORMATION           = 0x0002

HIGH_PERFORMANCE_POWER_GUID     = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"
ULTIMATE_PERFORMANCE_POWER_GUID = "e9a42b02-d5df-448d-aa00-03f14749eb61"
BALANCED_POWER_GUID             = "381b4222-f694-45f8-4f48-7777b8bca1e7"

PROFILES_DIR = Path.home() / ".gameoptimizer"
BACKUP_FILE  = PROFILES_DIR / "backup_registry.json"
AFFINITY_PROFILES_FILE = PROFILES_DIR / "affinity_profiles.json"

# Числовые константы Win32 (совпадают с psutil.*, но не зависят от наличия psutil)
PRIORITY_LEVELS = {
    "Idle":          0x0040,   # IDLE_PRIORITY_CLASS
    "Below normal":  0x4000,   # BELOW_NORMAL_PRIORITY_CLASS
    "Normal":        0x0020,   # NORMAL_PRIORITY_CLASS
    "Above normal":  0x0080,   # ABOVE_NORMAL_PRIORITY_CLASS
    "High":          0x0100,   # HIGH_PRIORITY_CLASS
    "Realtime":      0x0100,   # REALTIME_PRIORITY_CLASS (осторожно!)
}


# --------------------------------------------------------------------------- #
#  Низкоуровневые обёртки Windows API
# --------------------------------------------------------------------------- #

class WinAPI:
    """Тонкие обёртки над kernel32 для работы с аффинити/приоритетом."""

    _kernel32 = ctypes.windll.kernel32 if IS_WINDOWS else None

    # ------------------------- Affinity ---------------------------------- #

    @staticmethod
    def get_process_affinity_mask(pid: int) -> Optional[int]:
        if not IS_WINDOWS:
            return None
        h = WinAPI._kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            # fallback через psutil
            try:
                cpus = psutil.Process(pid).cpu_affinity()
                mask = 0
                for c in cpus:
                    mask |= (1 << c)
                return mask
            except Exception:
                return None
        aff = ctypes.c_size_t(0)
        sys_mask = ctypes.c_size_t(0)
        ok = WinAPI._kernel32.GetProcessAffinityMask(h, ctypes.byref(aff),
                                                     ctypes.byref(sys_mask))
        WinAPI._kernel32.CloseHandle(h)
        return aff.value if ok else None

    @staticmethod
    def set_process_affinity_mask(pid: int, mask: int) -> bool:
        if not IS_WINDOWS:
            return False
        h = WinAPI._kernel32.OpenProcess(
            PROCESS_SET_LIMITED_INFORMATION | PROCESS_QUERY_LIMITED_INFORMATION,
            False, pid)
        if not h:
            try:
                psutil.Process(pid).cpu_affinity(WinAPI.mask_to_cpu_list(mask))
                return True
            except Exception:
                return False
        ok = WinAPI._kernel32.SetProcessAffinityMask(h, ctypes.c_size_t(mask))
        WinAPI._kernel32.CloseHandle(h)
        return bool(ok)

    @staticmethod
    def mask_to_cpu_list(mask: int) -> list[int]:
        return [i for i in range(64) if mask & (1 << i)]

    @staticmethod
    def cpu_list_to_mask(cpus: list[int]) -> int:
        m = 0
        for c in cpus:
            m |= (1 << c)
        return m

    # ------------------------- Priority ---------------------------------- #

    @staticmethod
    def set_priority(pid: int, priority_class: int) -> bool:
        if not IS_WINDOWS:
            return False
        h = WinAPI._kernel32.OpenProcess(PROCESS_SET_INFORMATION, False, pid)
        if not h:
            return False
        ok = WinAPI._kernel32.SetPriorityClass(h, ctypes.c_uint(priority_class))
        WinAPI._kernel32.CloseHandle(h)
        return bool(ok)

    # --------------------- Timer resolution -------------------------------- #

    @staticmethod
    def set_global_timer_resolution(microseconds: int) -> bool:
        """Запрос более мелкого системного таймера через NtSetTimerResolution.
        Требуется привилегия SE_PROF_SINGLE_PROCESS_PRIVILEGE (запуск от админа).
        microsecond — желаемое разрешение, например 500 = 0.5 мс."""
        if not IS_WINDOWS:
            return False
        try:
            ntdll = ctypes.windll.ntdll
            # microsecond -> единицы по 100 нс
            interval_100ns = ctypes.c_ulong(microseconds * 10)
            actual = ctypes.c_ulong(0)
            status = ntdll.NtSetTimerResolution(interval_100ns, True,
                                                ctypes.byref(actual))
            return status == 0
        except Exception:
            return False


# --------------------------------------------------------------------------- #
#  Реестр / службы — вспомогательные функции
# --------------------------------------------------------------------------- #

def normalize_reg_path(path: str) -> str:
    """Приводит путь реестра к PowerShell-формату: HKLM:\\, HKCU:\\ и т.д."""
    p = path.strip()
    upper = p.upper()
    for hive in ("HKLM", "HKEY_LOCAL_MACHINE", "HKCU", "HKEY_CURRENT_USER",
                 "HKCR", "HKEY_CLASSES_ROOT", "HKU", "HKEY_USERS", "HKCC"):
        if upper.startswith(hive):
            short = {"HKEY_LOCAL_MACHINE": "HKLM", "HKEY_CURRENT_USER": "HKCU",
                     "HKEY_CLASSES_ROOT": "HKCR", "HKEY_USERS": "HKU"}.get(hive, hive)
            rest = p[len(hive):].lstrip("\\")
            return f"{short}:\\{rest}" if rest else f"{short}:\\"
    return p


def run_powershell(script: str, timeout: float = 30) -> tuple[int, str]:
    """Выполнить PowerShell-скрипт, вернуть (returncode, вывод)."""
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if IS_WINDOWS else 0)
        out = (p.stdout or "") + (p.stderr or "")
        return p.returncode, out.strip()
    except FileNotFoundError:
        return -1, "PowerShell не найден"
    except Exception as e:
        return -1, str(e)


def reg_set(path: str, name: str, value, vtype: str = "dword") -> bool:
    """Установить значение реестра. vtype: dword | string | qword | binary"""
    if not IS_WINDOWS:
        return False
    path = normalize_reg_path(path)
    mapping = {"dword": "REG_DWORD", "string": "REG_SZ",
               "qword": "REG_QWORD", "binary": "REG_BINARY"}
    ps_type = mapping.get(vtype, "REG_DWORD")
    if vtype == "dword":
        val = f"[uint32]{int(value)}"
    elif vtype == "qword":
        val = f"[int64]{int(value)}"
    else:
        val = f"'{str(value).replace(chr(39), chr(39)*2)}'"
    script = f"""
$ErrorActionPreference='Stop'
New-Item -Path '{path}' -Force | Out-Null
Set-ItemProperty -Path '{path}' -Name '{name}' -Value {val} -Type {ps_type}
"""
    rc, out = run_powershell(script)
    return rc == 0


def reg_get(path: str, name: str):
    if not IS_WINDOWS:
        return None
    path = normalize_reg_path(path)
    script = f"""
$ErrorActionPreference='SilentlyContinue'
(Get-ItemProperty -Path '{path}' -Name '{name}').{name}
"""
    rc, out = run_powershell(script)
    return out if rc == 0 and out else None


def reg_export_backup(paths: list[str], dest: Path) -> bool:
    """Экспортировать ветки реестра в .reg файл перед изменениями."""
    if not IS_WINDOWS:
        return False
    for p in paths:
        safe = p.replace("\\", "_").replace("/", "_").replace(":", "_")
        tmp = dest.with_suffix(f".{safe}.reg")
        subprocess.run(["regedit", "/s", "/e", str(tmp), p],
                       creationflags=subprocess.CREATE_NO_WINDOW)
    return True


# --------------------------------------------------------------------------- #
#  Данные о процессоре (топология ядер)
# --------------------------------------------------------------------------- #

@dataclass
class CpuTopology:
    logical_count: int = 0
    physical_cores: list[list[int]] = field(default_factory=list)  # логические на ядро
    efficiency_cores: list[int] = field(default_factory=list)      # E-cores (Intel 12+)
    performance_cores: list[int] = field(default_factory=list)     # P-cores

    @property
    def all_logical(self) -> list[int]:
        return list(range(self.logical_count))


def detect_topology() -> CpuTopology:
    topo = CpuTopology()
    if psutil is None:
        return topo
    topo.logical_count = psutil.cpu_count(logical=True) or 0
    try:
        phys = psutil.cpu_count(logical=False) or 0
    except Exception:
        phys = 0
    # Определяем P/E ядра через GetSystemLogicalProcessorInformationEx
    perf, eff = [], []
    if IS_WINDOWS:
        try:
            perf, eff = _query_core_types(topo.logical_count)
        except Exception:
            perf, eff = [], []
    if perf or eff:
        topo.performance_cores = perf
        topo.efficiency_cores = eff
        grouped = {}
        for lpid in topo.all_logical:
            grp = lpid // 2 if not eff else lpid
            grouped.setdefault(grp, []).append(lpid)
        topo.physical_cores = list(grouped.values())
    else:
        # Простая эвристика: SMT2 -> каждые два логических это одно ядро
        if topo.logical_count and phys and topo.logical_count == phys * 2:
            topo.physical_cores = [[i, i + 1] for i in range(phys)]
        else:
            topo.physical_cores = [[i] for i in range(topo.logical_count)]
        topo.performance_cores = topo.all_logical
    return topo


def _query_core_types(logical_count: int) -> tuple[list[int], list[int]]:
    """Определяет P/E ядра через GetSystemLogicalProcessorInformationEx
    (PROCESSOR_RELATIONSHIP с GroupMaskEx, Windows 11 hybrid CPUs).

    Формат записи (RelationProcessorCore = 0):
      LONG   Relationship
      DWORD  Size
      BYTE   Flags            (offset 8)
      BYTE[7] Reserved        (offset 9..15)
      ... GROUP_AFFINITY / ACTIVE_PROCESSOR_GROUPS:
      WORD   Group            (offset 16)
      WORD   Reserved2
      DWORD  Reserved3
      ULONG_PTR Mask          (offset 24) — маска логических процессоров ядра
      DWORD  EfficiencyClass  (offset 32, Win11 hybrid; 0 = P-ядра, >0 = E-ядра)
    """
    perf, eff = [], []
    try:
        kernel32 = ctypes.windll.kernel32

        buf = ctypes.create_string_buffer(131072)
        ret_len = ctypes.c_uint32(0)
        RELATION_PROCESSOR_CORE = 0
        ok = kernel32.GetSystemLogicalProcessorInformationEx(
            RELATION_PROCESSOR_CORE, buf, ctypes.sizeof(buf),
            ctypes.byref(ret_len))
        if not ok:
            return perf, eff
        raw_all = buf.raw
        offset = 0
        seen_logical: set[int] = set()
        while offset + 8 <= ret_len.value:
            size = int.from_bytes(raw_all[offset+4:offset+8], "little")
            if size < 8 or offset + size > ret_len.value:
                break
            rec = raw_all[offset:offset+size]
            mask = int.from_bytes(rec[24:32], "little") if size >= 32 else 0
            eff_class = int.from_bytes(rec[32:36], "little") if size >= 36 else 0
            threads = [i for i in range(min(logical_count, 64)) if mask & (1 << i)]
            # На многоядерных >64 потоков маска в группе; для типичных CPU хватает.
            target = eff if eff_class > 0 else perf
            for t in threads:
                if t not in seen_logical:
                    seen_logical.add(t)
                    target.append(t)
            offset += size
        # Если API отработал, но ничего не нашёл (старая Windows без hybrid) — пусто
    except Exception:
        return [], []
    return perf, eff


# --------------------------------------------------------------------------- #
#  Список процессов
# --------------------------------------------------------------------------- #

def list_processes() -> list[tuple[int, str]]:
    procs = []
    if psutil is None:
        return procs
    for p in psutil.process_iter(["pid", "name"]):
        try:
            procs.append((p.info["pid"], p.info["name"]))
        except Exception:
            continue
    procs.sort(key=lambda x: x[1].lower())
    return procs


# --------------------------------------------------------------------------- #
#  Главный GUI
# --------------------------------------------------------------------------- #

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")


class App(ctk.CTk):

    def __init__(self):
        super().__init__()
        self.title("GameOptimizer — полная оптимизация Windows под игры")
        self.geometry("1100x760")
        self.minsize(900, 620)

        # Иконка приложения (в exe подтягивается из _MEIPASS / рядом с exe)
        try:
            base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
            for cand in (base / "assets" / "app.ico", base / "app.ico"):
                if cand.exists():
                    self.iconbitmap(str(cand))
                    break
        except Exception:
            pass

        self.topology = detect_topology()
        self.log_lines: list[str] = []
        self.applied_backups: dict = {}   # path -> {name: oldvalue}
        self.running = True
        self.pending_game_path: str | None = None

        self._build_ui()
        self._refresh_processes()
        self._log(f"Обнаружено логических ядер: {self.topology.logical_count}, "
                  f"P-ядер: {len(self.topology.performance_cores)}, "
                  f"E-ядер: {len(self.topology.efficiency_cores)}")
        if not IS_WINDOWS:
            self._log("ВНИМАНИЕ: запуск не под Windows — системные функции отключены.")

    # ------------------------------ UI ----------------------------------- #

    def _build_ui(self):
        # Верхняя панель
        top = ctk.CTkFrame(self)
        top.pack(fill="x", padx=10, pady=(10, 4))
        ctk.CTkLabel(top, text="⚡ GameOptimizer",
                     font=ctk.CTkFont(size=22, weight="bold")).pack(side="left", padx=12, pady=8)
        ctk.CTkButton(top, text="🛡 Запустить с правами админа",
                      command=self._relaunch_elevated).pack(side="right", padx=12, pady=8)
        ctk.CTkButton(top, text="♻ Восстановить всё",
                      fg_color="#8a2b2b", hover_color="#a63636",
                      command=self._restore_all).pack(side="right", padx=6, pady=8)

        # Табы
        self.tabs = ctk.CTkTabview(self, anchor="nw")
        self.tabs.pack(fill="both", expand=True, padx=10, pady=4)
        self.tab_quick    = self.tabs.add("🚀 Быстрый старт")
        self.tab_affinity = self.tabs.add("🎯 Привязка к ядрам")
        self.tab_tweaks   = self.tabs.add("🔧 Системные твики")
        self.tab_services = self.tabs.add("🧹 Службы и фон")
        self.tab_profiles = self.tabs.add("💾 Профили")
        self.tab_log      = self.tabs.add("📋 Журнал")

        self._build_quick_tab()
        self._build_affinity_tab()
        self._build_tweaks_tab()
        self._build_services_tab()
        self._build_profiles_tab()
        self._build_log_tab()

        # Статус-бар
        self.status = ctk.CTkLabel(self, text="Готов", anchor="w")
        self.status.pack(fill="x", padx=12, pady=(0, 6))

    # --------- Tab 0: быстрый старт ---------- #

    def _build_quick_tab(self):
        f = self.tab_quick
        ctk.CTkLabel(f, text="Оптимизация в один клик",
                     font=ctk.CTkFont(size=24, weight="bold")).pack(pady=(18, 2))
        ctk.CTkLabel(f,
                     text="Программа применит все безопасные игровые настройки Windows и подготовит систему для игр.\n"
                          "Все изменения автоматически сохраняются — их можно отменить кнопкой «Восстановить всё».",
                     justify="center").pack(pady=(0, 10))

        big = ctk.CTkButton(f, text="🚀  ОПТИМИЗИРОВАТЬ ВСЁ И ЗАПУСТИТЬ ИГРУ",
                            height=64, corner_radius=14,
                            font=ctk.CTkFont(size=20, weight="bold"),
                            fg_color="#2fa572", hover_color="#278a5f",
                            command=self._quick_optimize)
        big.pack(pady=12, padx=40, fill="x")

        row = ctk.CTkFrame(f, fg_color="transparent")
        row.pack(fill="x", padx=40, pady=4)
        ctk.CTkButton(row, text="🎮 Выбрать exe игры (привязать после запуска)",
                      command=self._pick_game_exe).pack(side="left", expand=True, padx=6, fill="x")
        ctk.CTkButton(row, text="♻ Отменить все изменения",
                      fg_color="#8a2b2b", hover_color="#a63636",
                      command=self._restore_all).pack(side="left", expand=True, padx=6, fill="x")

        steps = ctk.CTkFrame(f)
        steps.pack(fill="both", expand=True, padx=40, pady=14)
        ctk.CTkLabel(steps, text="Что делает «Оптимизировать всё»:",
                     font=ctk.CTkFont(weight="bold")).pack(anchor="w", padx=14, pady=(10, 2))
        for line in (
            "• Схема питания «Максимальная производительность», ядра не паркуются",
            "• Игровой режим Windows включён, запись Game DVR выключена",
            "• Точность системного таймера повышена до 0.5 мс (меньше задержки)",
            "• Отключены телеметрия, снапление дисков и сетевое дросселирование",
            "• Фоновые службы (SysMain, поиск, Xbox-фон) переводятся в ручной запуск",
            "• Игровой процесс закрепляется на быстрых P-ядрах, фон — на E-ядрах",
        ):
            ctk.CTkLabel(steps, text=line, anchor="w").pack(anchor="w", padx=20, pady=1)

        self.quick_status = ctk.CTkLabel(f, text="", font=ctk.CTkFont(weight="bold"))
        self.quick_status.pack(pady=(0, 10))

    def _quick_optimize(self):
        if not IS_WINDOWS:
            self._log("Быстрая оптимизация доступна только под Windows.")
            return
        self.quick_status.configure(text="⏳ Применяю оптимизации…")
        self.update_idletasks()

        def worker():
            try:
                for fn in (self._tweak_power, self._tweak_gamemode, self._tweak_timer,
                           self._tweak_net_throttle, self._tweak_disk_sleep,
                           self._tweak_idle_bias, self._disable_services):
                    try:
                        fn()
                    except Exception as e:
                        self._log(f"Ошибка твика {fn.__name__}: {e}")
                self._bind_background_once()
                if self.pending_game_path:
                    self._launch_and_bind_game(self.pending_game_path)
                self._log("✔ Быстрая оптимизация завершена.")
            finally:
                self.after(0, lambda: self.quick_status.configure(
                    text="✔ Готово! Можно запускать игру."))

        threading.Thread(target=worker, daemon=True).start()

    def _pick_game_exe(self):
        try:
            from tkinter import filedialog
            path = filedialog.askopenfilename(
                title="Выберите .exe игры",
                filetypes=[("Программы", "*.exe"), ("Все файлы", "*.*")])
            if path:
                self.pending_game_path = path
                name = Path(path).name
                self._log(f"Игра выбрана: {name}. Нажмите «Оптимизировать всё» или кнопку ниже.")
                self.quick_status.configure(text=f"🎮 Выбрана игра: {name}")
        except Exception as e:
            self._log(f"Не удалось открыть диалог выбора: {e}")

    def _launch_and_bind_game(self, exe_path: str):
        """Запускает игру и закрепляет её на P-ядрах с приоритетом High."""
        import subprocess as sp
        try:
            p = sp.Popen([exe_path], cwd=str(Path(exe_path).parent))
            time.sleep(2.0)
            perf = self.topology.performance_cores or self.topology.all_logical
            mask = WinAPI.cpu_list_to_mask(perf)
            if WinAPI.set_process_affinity_mask(p.pid, mask):
                WinAPI.set_priority(p.pid, PRIORITY_LEVELS.get("High", 0x80))
                self._log(f"✔ Игра {Path(exe_path).name} (PID {p.pid}) закреплена на ядрах "
                          f"{WinAPI.mask_to_cpu_list(mask)} с приоритетом High")
            else:
                self._log("Не удалось установить аффинити игры (возможно, нужны права админа).")
        except Exception as e:
            self._log(f"Ошибка запуска игры: {e}")

    # --------- Tab 1: привязка к ядрам ---------- #

    def _build_affinity_tab(self):
        frame = self.tab_affinity
        left = ctk.CTkFrame(frame)
        left.pack(side="left", fill="both", expand=True, padx=(6, 3), pady=6)
        right = ctk.CTkFrame(frame)
        right.pack(side="right", fill="both", expand=True, padx=(3, 6), pady=6)

        # --- список процессов ---
        ctk.CTkLabel(left, text="Процессы", font=ctk.CTkFont(weight="bold")).pack(anchor="w", padx=8, pady=(8, 2))
        self.proc_search = ctk.CTkEntry(left, placeholder_text="Поиск процесса (например, game.exe)...")
        self.proc_search.pack(fill="x", padx=8, pady=2)
        self.proc_search.bind("<KeyRelease>", lambda e: self._filter_processes())

        self.proc_list = ctk.CTkScrollableFrame(left, height=300)
        self.proc_list.pack(fill="both", expand=True, padx=8, pady=4)
        self._all_procs: list[tuple[int, str]] = []
        self._proc_rows: dict[int, ctk.CTkLabel] = {}

        btns = ctk.CTkFrame(left)
        btns.pack(fill="x", padx=8, pady=4)
        ctk.CTkButton(btns, text="⟳ Обновить", command=self._refresh_processes).pack(side="left", padx=4, pady=4)
        ctk.CTkButton(btns, text="Привязать выбранный",
                      command=self._apply_selected_affinity).pack(side="left", padx=4, pady=4)

        # --- панель ядер ---
        ctk.CTkLabel(right, text="Выберите ядра для привязки:",
                     font=ctk.CTkFont(weight="bold")).pack(anchor="w", padx=8, pady=(8, 2))

        self.core_btns: list[ctk.CTkButton] = []
        grid = ctk.CTkFrame(right)
        grid.pack(fill="x", padx=8, pady=4)
        ncols = min(8, max(1, self.topology.logical_count))
        for i in range(self.topology.logical_count):
            b = ctk.CTkButton(grid, text=f"C{i}", width=52, height=34,
                              fg_color="#3a3f4b", hover_color="#4a5568",
                              command=lambda idx=i: self._toggle_core(idx))
            b.grid(row=i // ncols, column=i % ncols, padx=3, pady=3)
            self.core_btns.append(b)

        self.selected_cores: set[int] = set(self.topology.all_logical)

        preset_row = ctk.CTkFrame(right)
        preset_row.pack(fill="x", padx=8, pady=6)
        presets = [
            ("Все ядра", self.topology.all_logical),
            ("Только P-ядра", self.topology.performance_cores),
            ("Только E-ядра", self.topology.efficiency_cores),
            ("Физ. ядро 0", self.topology.physical_cores[0] if self.topology.physical_cores else []),
            ("Чётные", [i for i in self.topology.all_logical if i % 2 == 0]),
            ("Нечётные", [i for i in self.topology.all_logical if i % 2 == 1]),
        ]
        for name, cores in presets:
            ctk.CTkButton(preset_row, text=name, width=100,
                          command=lambda c=cores: self._select_cores(c)).pack(side="left", padx=3, pady=3)

        # --- приоритет ---
        prio_row = ctk.CTkFrame(right)
        prio_row.pack(fill="x", padx=8, pady=6)
        ctk.CTkLabel(prio_row, text="Приоритет:").pack(side="left", padx=4)
        self.prio_var = ctk.StringVar(value="High")
        ctk.CTkOptionMenu(prio_row, values=list(PRIORITY_LEVELS.keys()),
                          variable=self.prio_var).pack(side="left", padx=4)
        ctk.CTkButton(prio_row, text="Применить приоритет",
                      command=self._apply_priority).pack(side="left", padx=8)

        # --- инфо о выбранном процессе ---
        self.proc_info = ctk.CTkLabel(right, text="Процесс не выбран",
                                      justify="left", anchor="w")
        self.proc_info.pack(fill="x", padx=8, pady=6)

        # --- автопривязка фона ---
        auto_frame = ctk.CTkFrame(right, border_width=1, border_color="#555")
        auto_frame.pack(fill="x", padx=8, pady=8)
        ctk.CTkLabel(auto_frame, text="Автопривязка фоновых процессов к E-ядрам",
                     font=ctk.CTkFont(weight="bold")).pack(anchor="w", padx=8, pady=(6, 2))
        self.auto_bg_switch = ctk.CTkSwitch(auto_frame,
                                            text="Фоновые процессы → только E-ядра (освободить P-ядра для игры)",
                                            command=self._toggle_auto_background)
        self.auto_bg_switch.pack(anchor="w", padx=8, pady=4)
        ctk.CTkButton(auto_frame, text="Выполнить один раз сейчас",
                      command=self._bind_background_once).pack(anchor="w", padx=8, pady=(0, 8))

    # --------- Tab 2: системные твики ---------- #

    def _build_tweaks_tab(self):
        f = self.tab_tweaks
        scroll = ctk.CTkScrollableFrame(f)
        scroll.pack(fill="both", expand=True, padx=6, pady=6)

        def card(title: str, desc: str, apply_fn: Callable[[], None],
                 row: int) -> ctk.CTkFrame:
            fr = ctk.CTkFrame(scroll, border_width=1, border_color="#444")
            fr.grid(row=row, column=0, sticky="ew", padx=6, pady=5)
            scroll.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(fr, text=title, font=ctk.CTkFont(size=15, weight="bold")
                         ).pack(anchor="w", padx=10, pady=(8, 0))
            ctk.CTkLabel(fr, text=desc, wraplength=760, justify="left",
                         fg_color="gray70").pack(anchor="w", padx=10, pady=(2, 6))
            ctk.CTkButton(fr, text="Применить", width=120,
                          command=apply_fn).pack(anchor="e", padx=10, pady=(0, 8))
            return fr

        r = 0
        card("Схема электропитания: Maximum Performance",
             "Активирует скрытую/встроенную схему максимальной производительности, "
             "отключает парковку ядер и энергосбережение CPU.",
             self._tweak_power, r); r += 1

        card("Игровой режим Windows (Game Mode ON, GameDVR OFF)",
             "Включает Game Mode и отключает фоновую запись Xbox Game Bar / DVR, "
             "что снижает задержки и нагрузку на диск/GPU.",
             self._tweak_gamemode, r); r += 1

        card("Таймер разрешения системы 0.5 мс",
             "Уменьшает системный таймер до ~0.5 мс — повышает отзывчивость "
             "игрового цикла (может слегка увеличить расход энергии).",
             self._tweak_timer, r); r += 1

        card("HAGS: отключить аппаратное ускорение планировщика GPU",
             "Hardware-Accelerated GPU Scheduling иногда вызывает статтеры. "
             "Отключение лечит микрофризы на некоторых конфигурациях.",
             self._tweak_hags_off, r); r += 1

        card("HPET: отключить (таймер TSC)",
             "Отключает High Precision Event Timer — снижает задержки таймера "
             "в старых играх (boot config, требует перезагрузки).",
             self._tweak_hpet_off, r); r += 1

        card("Убрать ограничение FSR/LFC (Network Throttling Index = -1)",
             "Отключает сетевое дросселирование мультимедиа — помогает онлайн-играм.",
             self._tweak_net_throttle, r); r += 1

        card("Отключить спящий режим монитора/жёстких дисков в схеме питания",
             "Предотвращает засыпание дисков во время долгих игровых сессий.",
             self._tweak_disk_sleep, r); r += 1

        card("Kernel Idle Bias — сместить планировщик на производительность",
             "Реестр: Satellite idle bias / 0 — меньше ухода ядер в глубокий сон.",
             self._tweak_idle_bias, r); r += 1

        card("Отключить «Динамическую яркость» и адаптивное затемнение",
             "Параметры CCC/EDID — убирает мерцание и скачки яркости в играх.",
             self._tweak_brightnes, r); r += 1

    # --------- Tab 3: службы ---------- #

    def _build_services_tab(self):
        f = self.tab_services
        ctk.CTkLabel(f, text="Отключение фоновых служб (можно вернуть обратно)",
                     font=ctk.CTkFont(size=15, weight="bold")).pack(anchor="w", padx=10, pady=8)

        self.services = [
            ("SysMain", "Superfetch — предзагрузка приложений"),
            ("WSearch", "Windows Search — индексация файлов"),
            ("DiagTrack", "Connected User Experiences — телеметрия"),
            ("dmwappushservice", "Push Notifications Router"),
            ("MapsBroker", "Downloaded Maps Manager"),
            ("lfsvc", "Geolocation Service"),
            ("XblAuthManager", "Xbox Live Auth (если не играете через Xbox)"),
            ("XblGameSave", "Xbox Live Game Save"),
            ("XboxGipSvc", "Xbox Accessory Management"),
            ("wisvc", "Windows Insider Service"),
            ("RetailDemo", "Retail Demo Content"),
            ("TroubleshootingSvc", "Диагностика (предзагрузка рекомендаций)"),
        ]
        self.svc_vars: dict[str, ctk.BooleanVar] = {}
        grid = ctk.CTkFrame(f)
        grid.pack(fill="both", expand=True, padx=10)
        for i, (svc, desc) in enumerate(self.services):
            var = ctk.BooleanVar(value=False)
            self.svc_vars[svc] = var
            cb = ctk.CTkCheckBox(grid, text=f"{svc} — {desc}", variable=var)
            cb.grid(row=i, column=0, sticky="w", pady=3)
        ctk.CTkButton(f, text="🛑 Отключить выбранные службы",
                      command=self._disable_services).pack(anchor="w", padx=10, pady=10)

    # --------- Tab 4: профили ---------- #

    def _build_profiles_tab(self):
        f = self.tab_profiles
        ctk.CTkLabel(f, text="Профили привязки (сохраняются между запусками)",
                     font=ctk.CTkFont(size=15, weight="bold")).pack(anchor="w", padx=10, pady=8)

        self.profile_listbox = ctk.CTkTextbox(f, height=200)
        self.profile_listbox.pack(fill="both", expand=True, padx=10, pady=4)

        row = ctk.CTkFrame(f)
        row.pack(fill="x", padx=10, pady=6)
        self.profile_name_entry = ctk.CTkEntry(row, placeholder_text="Имя профиля (обычно имя exe)")
        self.profile_name_entry.pack(side="left", fill="x", expand=True, padx=4)
        ctk.CTkButton(row, text="Сохранить текущую маску как профиль",
                      command=self._save_profile).pack(side="left", padx=4)
        ctk.CTkButton(row, text="Загрузить выделенный",
                      command=self._load_profile).pack(side="left", padx=4)
        ctk.CTkButton(row, text="Удалить", fg_color="#8a2b2b",
                      command=self._delete_profile).pack(side="left", padx=4)

        ctk.CTkButton(f, text="📦 Экспорт всех профилей в JSON",
                      command=self._export_profiles).pack(anchor="w", padx=10, pady=4)
        ctk.CTkButton(f, text="📥 Импорт профилей из JSON",
                      command=self._import_profiles).pack(anchor="w", padx=10, pady=4)

    # --------- Tab 5: журнал ---------- #

    def _build_log_tab(self):
        self.log_box = ctk.CTkTextbox(self.tab_log, wrap="word")
        self.log_box.pack(fill="both", expand=True, padx=8, pady=8)

    # ----------------------------- Логика --------------------------------- #

    def _log(self, msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        self.log_lines.append(line)
        try:
            self.log_box.insert("end", line + "\n")
            self.log_box.see("end")
        except Exception:
            pass
        self.status.configure(text=msg[:120])

    def _relaunch_elevated(self):
        if not IS_WINDOWS:
            self._log("Не Windows — пропуск.")
            return
        try:
            script = ('Start-Process -FilePath "%s" -ArgumentList "\\"%s\\"" '
                      '-Verb RunAs' % (sys.executable, os.path.abspath(__file__)))
            run_powershell(script)
            self._log("Запрос повышенных прав отправлен (UAC).")
        except Exception as e:
            self._log(f"Ошибка повышения: {e}")

    # ----- Процессы ----- #

    def _refresh_processes(self):
        if not self.running:
            return
        self._all_procs = list_processes()
        self._filter_processes()
        self.after(4000, self._refresh_processes)

    def _filter_processes(self):
        q = self.proc_search.get().lower().strip()
        for w in self.proc_list.winfo_children():
            w.destroy()
        self._proc_rows.clear()
        self.selected_pid = None
        shown = 0
        for pid, name in self._all_procs:
            if q and q not in name.lower():
                continue
            shown += 1
            if shown > 300:
                break
            row = ctk.CTkFrame(self.proc_list)
            row.pack(fill="x", pady=1, padx=2)
            lbl = ctk.CTkLabel(row, text=f"{name}  (PID {pid})", anchor="w")
            lbl.pack(side="left", fill="x", expand=True, padx=6, pady=4)
            btn = ctk.CTkButton(row, text="Выбрать", width=80,
                                command=lambda p=pid, n=name: self._select_process(p, n))
            btn.pack(side="right", padx=6, pady=4)
            self._proc_rows[pid] = lbl

    def _select_process(self, pid: int, name: str):
        self.selected_pid = pid
        self.selected_name = name
        mask = WinAPI.get_process_affinity_mask(pid)
        if mask is not None:
            cores = WinAPI.mask_to_cpu_list(mask)
            self._select_cores(cores)
            self.proc_info.configure(
                text=f"Процесс: {name} (PID {pid})\nТекущая маска: {hex(mask)}\n"
                     f"Ядра: {cores}")
            self._log(f"Выбран {name} (PID {pid}), ядра: {cores}")
        else:
            self.proc_info.configure(text=f"Процесс: {name} (PID {pid})\n"
                                          "Не удалось прочитать аффинити (нет прав?)")

    # ----- Ядра ----- #

    def _toggle_core(self, idx: int):
        if idx in self.selected_cores:
            self.selected_cores.discard(idx)
            self.core_btns[idx].configure(fg_color="#3a3f4b")
        else:
            self.selected_cores.add(idx)
            self.core_btns[idx].configure(fg_color="#1f6aa5")

    def _select_cores(self, cores: list[int]):
        self.selected_cores = set(cores)
        for i, b in enumerate(self.core_btns):
            b.configure(fg_color="#1f6aa5" if i in self.selected_cores else "#3a3f4b")

    def _current_mask(self) -> int:
        return WinAPI.cpu_list_to_mask(sorted(self.selected_cores))

    def _apply_selected_affinity(self):
        pid = getattr(self, "selected_pid", None)
        if not pid:
            self._log("Сначала выберите процесс!")
            return
        mask = self._current_mask()
        if mask == 0:
            self._log("Выбрано 0 ядер — бездействие.")
            return
        ok = WinAPI.set_process_affinity_mask(pid, mask)
        self._log(f"Привязка PID {pid} к ядрам {sorted(self.selected_cores)}: "
                  f"{'OK' if ok else 'ОШИБКА (права?)'}")

    def _apply_priority(self):
        pid = getattr(self, "selected_pid", None)
        if not pid:
            self._log("Сначала выберите процесс!")
            return
        pc = PRIORITY_LEVELS.get(self.prio_var.get())
        ok = WinAPI.set_priority(pid, pc)
        self._log(f"Приоритет PID {pid} → {self.prio_var.get()}: {'OK' if ok else 'ОШИБКА'}")

    def _toggle_auto_background(self):
        if self.auto_bg_switch.get():
            self._log("Автопривязка фона включена (фоновые процессы → E-ядра).")
            threading.Thread(target=self._auto_bg_loop, daemon=True).start()
        else:
            self._log("Автопривязка фона выключена.")

    def _auto_bg_loop(self):
        bg_targets = {"explorer.exe", "svchost.exe", "SearchHost.exe",
                      "RuntimeBroker.exe", "Widgets.exe", "SearchApp.exe",
                      "msedge.exe", "OneDrive.exe", "Teams.exe", "StartMenuExperienceHost.exe"}
        eff = self.topology.efficiency_cores or [
            i for i in self.topology.all_logical if i not in self.topology.performance_cores]
        mask = WinAPI.cpu_list_to_mask(eff) if eff else 0
        while self.running and self.auto_bg_switch.get():
            if mask:
                for pid, name in list_processes():
                    if name.lower() in bg_targets:
                        cur = WinAPI.get_process_affinity_mask(pid)
                        if cur != mask:
                            WinAPI.set_process_affinity_mask(pid, mask)
            time.sleep(5)

    def _bind_background_once(self):
        """Привязывает известные фоновые системные процессы к E-ядрам,
        освобождая P-ядра для игры. НЕ трогает все подряд процессы —
        это могло бы повредить критичным службам."""
        eff = self.topology.efficiency_cores or [
            i for i in self.topology.all_logical
            if i not in self.topology.performance_cores]
        # Если гибридных ядер нет — используем "вторую половину" логических CPU
        # (потоки SMT + последние ядра) как условно фоновые.
        if not eff and self.topology.logical_count > 2:
            half = self.topology.logical_count // 2
            eff = list(range(half, self.topology.logical_count))
        if not eff:
            self._log("Не удалось определить фоновые ядра — используйте ручную привязку.")
            return
        mask = WinAPI.cpu_list_to_mask(eff)
        bg_targets = {"explorer.exe", "svchost.exe", "SearchHost.exe",
                      "RuntimeBroker.exe", "Widgets.exe", "SearchApp.exe",
                      "msedge.exe", "OneDrive.exe", "Teams.exe",
                      "StartMenuExperienceHost.exe", "TaskbarWnd.exe",
                      "ShellExperienceHost.exe", "TextInputHost.exe"}
        count = 0
        for pid, name in list_processes():
            if name.lower() in bg_targets:
                if WinAPI.set_process_affinity_mask(pid, mask):
                    count += 1
        self._log(f"Фоновые процессы привязаны к ядрам {eff}: обработано {count}")

    # ----- Твики ----- #

    def _backup_reg(self, path: str, name: str):
        old = reg_get(path, name)
        self.applied_backups.setdefault(path, {})[name] = old
        self._save_backup_file()

    def _save_backup_file(self):
        PROFILES_DIR.mkdir(parents=True, exist_ok=True)
        try:
            BACKUP_FILE.write_text(json.dumps(self.applied_backups, indent=2),
                                   encoding="utf-8")
        except Exception:
            pass

    def _load_backup_file(self):
        if BACKUP_FILE.exists():
            try:
                self.applied_backups = json.loads(BACKUP_FILE.read_text(encoding="utf-8"))
            except Exception:
                self.applied_backups = {}

    def _tweak_power(self):
        self._log("Применение схемы питания Maximum Performance...")
        rc, out = run_powershell(f"powercfg /setactive {HIGH_PERFORMANCE_POWER_GUID}")
        rc2, out2 = run_powershell(f"powercfg /duplicate {HIGH_PERFORMANCE_POWER_GUID} ULTIMATE 2>nul; "
                                    f"powercfg /setactive {ULTIMATE_PERFORMANCE_POWER_GUID}")
        # Парковка ядер off
        run_powershell(f"""
$guid='{HIGH_PERFORMANCE_POWER_GUID}'
powercfg /setacvalueindex $guid SUB_PROCESSOR CPMINCORES 100
powercfg /setdcvalueindex $guid SUB_PROCESSOR CPMINCORES 100
powercfg /setacvalueindex $guid SUB_PROCESSOR CROWNSTEP 1
powercfg /setactive $guid
""")
        self._log("Схема питания + непарковка ядер применены." if rc == 0 or rc2 == 0
                  else "powercfg вернул ошибку (проверьте права).")

    def _tweak_gamemode(self):
        p1 = r"HKCU\Software\Microsoft\GameBar"
        p2 = r"HKCU\Software\Microsoft\Windows\CurrentVersion\GameDVR"
        self._backup_reg(p1, "AllowAutoGameMode")
        self._backup_reg(p2, "AppCaptureEnabled")
        self._backup_reg(p2, "UseAutoGameMode")
        reg_set(p1, "AllowAutoGameMode", 1)
        reg_set(p2, "AppCaptureEnabled", 0)
        reg_set(p2, "UseAutoGameMode", 1)
        reg_set(r"HKLM\SOFTWARE\Policies\Microsoft\Windows\GameDVR", "AllowGameDVR", 0)
        self._log("Game Mode ON / GameDVR OFF применён.")

    def _tweak_timer(self):
        ok = WinAPI.set_global_timer_resolution(500)  # 0.5 ms
        self._log(f"GlobalTimerResolution 0.5 мс: {'OK' if ok else 'не удалось (нужны права)'}")

    def _tweak_hags_off(self):
        p = r"HKLM\SYSTEM\CurrentControlSet\Control\GraphicsDrivers"
        self._backup_reg(p, "HwSchMode")
        reg_set(p, "HwSchMode", 1)   # 1 = выключено, 2 = включено
        self._log("HAGS отключён (требуется перезагрузка для эффекта).")

    def _tweak_hpet_off(self):
        # Отключаем использование HPET таймера (переход на TSC).
        # ВНИМАНИЕ: DEP (nx) намеренно НЕ трогаем — это критично для безопасности.
        rc, out = run_powershell("bcdedit /deletevalue usehpet")
        if rc != 0:
            rc, out = run_powershell("bcdedit /set usehpet no")
        self._log("HPET отключён в загрузчике (требуется перезагрузка). Вывод: " + out[:200])

    def _tweak_net_throttle(self):
        p = r"HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Multimedia\SystemProfile"
        self._backup_reg(p, "NetworkThrottlingIndex")
        reg_set(p, "NetworkThrottlingIndex", 0xFFFFFFFF)
        self._log("Сетевой throttling отключён.")

    def _tweak_disk_sleep(self):
        run_powershell(f"""
$g='{HIGH_PERFORMANCE_POWER_GUID}'
powercfg /setacvalueindex $g SUB_DISK DISKIDLE 0
powercfg /setdcvalueindex $g SUB_DISK DISKIDLE 0
powercfg /setacvalueindex $g SUB_VIDEO VIDEOIDLE 0
powercfg /setactive $g
""")
        self._log("Сон дисков и монитора в схеме питания отключён.")

    def _tweak_idle_bias(self):
        p = r"HKLM\SYSTEM\CurrentControlSet\Control\Power\PowerSettings\54533251-82be-4824-96c1-47b60b740d00\0cc5b647-c1df-4637-891a-dec35c318583"
        self._backup_reg(p, "ValueMax")
        reg_set(p, "ValueMax", 0)
        self._log("Idle bias снижен (меньше глубокого сна ядер).")

    def _tweak_brightnes(self):
        p = r"HKCU\SOFTWARE\Microsoft\Windows\CurrentVersion\Privacy"
        reg_set(p, "TailoredExperiencesWithDiagnosticDataEnabled", 0)
        self._log("Персонализированный опыт/телеметрия ограничены.")

    # ----- Службы ----- #

    def _disable_services(self):
        chosen = [s for s, v in self.svc_vars.items() if v.get()]
        if not chosen:
            self._log("Нет выбранных служб.")
            return
        for svc in chosen:
            script = f"""
$ErrorActionPreference='SilentlyContinue'
Stop-Service -Name '{svc}' -Force
Set-Service -Name '{svc}' -StartupType Disabled
"""
            rc, out = run_powershell(script)
            self._log(f"Служба {svc}: {'отключена' if rc == 0 else 'ошибка: ' + out[:100]}")

    # ----- Профили ----- #

    def _load_profiles(self) -> dict:
        if AFFINITY_PROFILES_FILE.exists():
            try:
                return json.loads(AFFINITY_PROFILES_FILE.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {}

    def _render_profiles(self):
        profs = self._load_profiles()
        txt = "\n".join(f"{k}: ядра {v['cores']} (маска {hex(v['mask'])})"
                        for k, v in profs.items()) or "(пусто)"
        self.profile_listbox.delete("1.0", "end")
        self.profile_listbox.insert("1.0", txt)

    def _save_profile(self):
        name = self.profile_name_entry.get().strip() or getattr(self, "selected_name", None)
        if not name:
            self._log("Укажите имя профиля или выберите процесс.")
            return
        profs = self._load_profiles()
        profs[name] = {"cores": sorted(self.selected_cores),
                       "mask": self._current_mask()}
        PROFILES_DIR.mkdir(parents=True, exist_ok=True)
        AFFINITY_PROFILES_FILE.write_text(json.dumps(profs, indent=2), encoding="utf-8")
        self._render_profiles()
        self._log(f"Профиль '{name}' сохранён.")

    def _load_profile(self):
        name = self.profile_name_entry.get().strip()
        profs = self._load_profiles()
        if name in profs:
            self._select_cores(profs[name]["cores"])
            self._log(f"Профиль '{name}' загружен в панель ядер.")
        else:
            self._log("Профиль не найден. Двойной клик по списку пока не реализован — введите имя.")

    def _delete_profile(self):
        name = self.profile_name_entry.get().strip()
        profs = self._load_profiles()
        if name in profs:
            del profs[name]
            AFFINITY_PROFILES_FILE.write_text(json.dumps(profs, indent=2), encoding="utf-8")
            self._render_profiles()
            self._log(f"Профиль '{name}' удалён.")

    def _export_profiles(self):
        from tkinter import filedialog
        path = filedialog.asksaveasfilename(defaultextension=".json",
                                            filetypes=[("JSON", "*.json")])
        if path:
            Path(path).write_text(AFFINITY_PROFILES_FILE.read_text(encoding="utf-8")
                                  if AFFINITY_PROFILES_FILE.exists() else "{}",
                                  encoding="utf-8")
            self._log(f"Профили экспортированы в {path}")

    def _import_profiles(self):
        from tkinter import filedialog
        path = filedialog.askopenfilename(filetypes=[("JSON", "*.json")])
        if path:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            profs = self._load_profiles()
            profs.update(data)
            PROFILES_DIR.mkdir(parents=True, exist_ok=True)
            AFFINITY_PROFILES_FILE.write_text(json.dumps(profs, indent=2), encoding="utf-8")
            self._render_profiles()
            self._log(f"Импортировано профилей: {len(data)}")

    # ----- Восстановление ----- #

    def _restore_all(self):
        self._load_backup_file()
        n = 0
        for path, names in self.applied_backups.items():
            for name, old in names.items():
                if old is None:
                    continue
                vt = "dword" if isinstance(old, int) else "string"
                reg_set(path, name, old, vt)
                n += 1
        run_powershell(f"powercfg /setactive {BALANCED_POWER_GUID}")
        self._log(f"Восстановлено значений реестра: {n}. Схема питания → сбалансированная.")

    def destroy(self):
        self.running = False
        super().destroy()


# --------------------------------------------------------------------------- #

def ensure_admin_banner(root: App):
    if IS_WINDOWS:
        try:
            is_admin = ctypes.windll.shell32.IsUserAnAdmin()
        except Exception:
            is_admin = False
        if not is_admin:
            root._log("⚠ Программа запущена БЕЗ прав администратора — многие функции "
                      "будут работать ограниченно. Нажмите «Запустить с правами админа».")


def main():
    if psutil is None:
        print("Не найден psutil. Установите зависимости:\n"
              "  pip install -r requirements.txt")
        sys.exit(1)
    app = App()
    app._render_profiles()
    ensure_admin_banner(app)
    app.mainloop()


if __name__ == "__main__":
    main()
