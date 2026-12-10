"""Farol Panel: ventana para encender y apagar el bot en modo local.

- ENCENDER: arranca bot.py en segundo plano y muestra su registro aquí.
- APAGAR: lo apaga con calma.
- Cerrar la ventana: apaga el bot automáticamente; el supervisor cubre cierres forzados.
- Pestaña Sesiones: enlaces de sala/seed/tracker, consola de administrador directa y acceso de dueño para el navegador.
"""
from __future__ import annotations

if __name__ == "__main__":
    # Enter through recovery and its installation lease before importing any
    # app dependencies, including when an older BAT opens this script directly.
    from iniciar_darwin import main
    raise SystemExit(main(["--panel"]))

import asyncio
import json
import queue
import sys
import threading
import time
from types import SimpleNamespace
import webbrowser
from pathlib import Path

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk
except ImportError:  # Python sin Tcl/Tk
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.user32.MessageBoxW(
            0, "Este Python no trae tkinter. Reinstala Python 3.12 dejando marcada la opción 'tcl/tk and IDLE'.",
            "Farol Panel", 0x10)
    else:
        print("Falta tkinter.")
    sys.exit(1)

from bot_runner import CONFLICT_EXIT_CODE, BotRunner, RunnerError
from app_icon import apply_window_icon, set_taskbar_identity
from session_actions import read_result, submit_action
from session_overview import SessionFile, SessionOverview, SessionSnapshot, read_session_snapshot

try:
    from status_panel import release_panel
except ImportError:
    release_panel = None

ROOT = Path(__file__).resolve().parent
MAX_LOG_LINES = 1500
SESSION_REFRESH_SECONDS = 3.0
SESSION_ACTION_COLORS = {
    "delete_session": ("#b42318", "#912018"),
    "remove_input": ("#b45309", "#92400e"),
    "reset_session": ("#1d4ed8", "#1e40af"),
}
DISABLED_ACTION_BACKGROUND = "#e5e7eb"
DISABLED_ACTION_FOREGROUND = "#6b7280"
STATES = {
    "off": ("APAGADO", "#c0392b", "Farol está apagado"),
    "starting": ("ENCENDIENDO…", "#d68910", "Arrancando, espera unos segundos"),
    "on": ("ENCENDIDO", "#27ae60", "Farol está funcionando"),
    "stopping": ("APAGANDO…", "#d68910", "Deteniendo el bot…"),
}


def _read_owner_session_cookie(data_dir: Path) -> str | None:
    """Read the Archipelago WebHost owner session cookie stored locally by Farol."""
    cookie_file = Path(data_dir) / ".archipelago-webhost-session.json"
    if not cookie_file.is_file():
        return None
    try:
        payload = json.loads(cookie_file.read_text(encoding="utf-8-sig"))
        cookies = payload.get("cookies") if isinstance(payload, dict) else None
        raw = cookies.get("session") if isinstance(cookies, dict) else None
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    return None


def _read_room_links(data_dir: Path, key: str, webhost_url: str) -> dict[str, str]:
    """Read room_url, seed_url, address and tracker_url for a session locally."""
    info = {"room_url": "", "seed_url": "", "address": "", "tracker_url": ""}
    session_dir = Path(data_dir) / "sessions" / key

    loaded_room = None
    try:
        from archipelago_webhost import ArchipelagoWebHost
        cfg = SimpleNamespace(
            data_dir=Path(data_dir),
            archipelago_webhost_url=(webhost_url or "https://archipelago.gg").strip().rstrip("/"),
            archipelago_webhost_timeout_seconds=15,
            archipelago_room_startup_timeout_seconds=60,
            archipelago_upload_max_bytes=63 * 1024 * 1024,
            archipelago_host_cooldown_seconds=10,
        )
        loaded_room = ArchipelagoWebHost(cfg).load_room(key)
    except Exception:
        loaded_room = None

    if loaded_room is not None:
        info["room_url"] = str(getattr(loaded_room, "room_url", "") or "").strip()
        info["seed_url"] = str(getattr(loaded_room, "seed_url", "") or "").strip()
        info["address"] = str(getattr(loaded_room, "address", "") or "").strip()
    else:
        room_file = session_dir / "hosted-room.json"
        if room_file.is_file():
            try:
                raw = json.loads(room_file.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    info["room_url"] = str(raw.get("room_url") or "").strip()
                    info["seed_url"] = str(raw.get("seed_url") or "").strip()
                    info["address"] = str(raw.get("address") or "").strip()
            except (OSError, ValueError, TypeError):
                pass

    state_file = session_dir / "state.json"
    if state_file.is_file():
        try:
            state = json.loads(state_file.read_text(encoding="utf-8-sig"))
            ui = state.get("ui") if isinstance(state, dict) else None
            if isinstance(ui, dict):
                info["tracker_url"] = str(ui.get("tracker_url") or "").strip()
        except (OSError, ValueError, TypeError):
            pass

    return info


class App:
    def __init__(self) -> None:
        self.runner = BotRunner(ROOT)
        self.env = self.runner.environment
        self.stopping = False
        self._closing = False
        self._session_updates: queue.Queue[tuple[Path, SessionSnapshot]] = queue.Queue()
        self._sessions_loading = False
        self._next_session_refresh = 0.0
        self._session_snapshot: SessionSnapshot | None = None
        self._sessions_by_key: dict[str, SessionOverview] = {}
        self._current_room_links: dict[str, str] = {"room_url": "", "seed_url": "", "address": "", "tracker_url": ""}
        self._configuring = False
        self._pending_action: dict | None = None
        self._action_updates: queue.Queue[dict] = queue.Queue()
        self._action_worker_running = False
        self._next_action_poll = 0.0
        self._console_cmd_busy = False
        self._console_cmd_updates: queue.Queue[tuple[bool, str]] = queue.Queue()

        set_taskbar_identity()
        self.root = tk.Tk()
        apply_window_icon(self.root)
        self.root.title("Farol")
        self.root.geometry("980x760")
        self.root.minsize(780, 620)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        self.badge = tk.Label(self.root, font=("Segoe UI", 26, "bold"), fg="white", pady=14)
        self.badge.pack(fill="x")
        self.subtitle = tk.Label(self.root, font=("Segoe UI", 10), pady=4)
        self.subtitle.pack()

        row = tk.Frame(self.root)
        row.pack(pady=8)
        self.btn_on = tk.Button(row, text="ENCENDER", width=14, font=("Segoe UI", 13, "bold"),
                                bg="#27ae60", fg="white", activebackground="#1e8449", command=self.turn_on)
        self.btn_off = tk.Button(row, text="APAGAR", width=14, font=("Segoe UI", 13, "bold"),
                                 bg="#c0392b", fg="white", activebackground="#922b21", command=self.turn_off)
        self.btn_on.grid(row=0, column=0, padx=8)
        self.btn_off.grid(row=0, column=1, padx=8)
        self.btn_settings = tk.Button(row, text="Configuración", width=14, font=("Segoe UI", 11),
                                      command=self.configure_installation)
        self.btn_settings.grid(row=0, column=2, padx=8)

        self.info = tk.Label(self.root, font=("Segoe UI", 9), fg="#555", text=self._info_text())
        self.info.pack()
        self.tabs = ttk.Notebook(self.root)
        self.tabs.pack(fill="both", expand=True, padx=10, pady=10)
        self.sessions_tab = ttk.Frame(self.tabs, padding=8)
        self.log_tab = ttk.Frame(self.tabs)
        self.tabs.add(self.sessions_tab, text="Sesiones")
        self.tabs.add(self.log_tab, text="CMD / Consola")
        self._build_sessions_tab()

        console_actions = ttk.Frame(self.log_tab, padding=6)
        console_actions.pack(fill="x")
        ttk.Label(console_actions, text="Salida del bot y de la generación").pack(side="left")
        ttk.Button(console_actions, text="Guardar…", command=self.save_console).pack(side="right", padx=(4, 0))
        ttk.Button(console_actions, text="Copiar", command=self.copy_console).pack(side="right", padx=4)
        ttk.Button(console_actions, text="Limpiar vista", command=self.clear_console).pack(side="right", padx=4)
        self.log = scrolledtext.ScrolledText(self.log_tab, height=14, font=("Consolas", 9), bg="#111", fg="#ddd",
                                             insertbackground="#ddd", state="disabled")
        self.log.pack(fill="both", expand=True)

        from protection_tab import ProtectionTab
        self.protection_page = ttk.Frame(self.tabs)
        self.tabs.add(self.protection_page, text="Protección")
        self.protection = ProtectionTab(self.protection_page, data_dir=lambda: self.runner.data_dir,
                                        can_restore=self.can_restore_data)

        self.render()
        self.root.after(300, self.tick)
        self._request_sessions_refresh(force=True)

    # ---- utilidades ----
    def _build_sessions_tab(self) -> None:
        self.action_status = ttk.Label(
            self.sessions_tab,
            text="Selecciona un archivo o una sesión. El bot debe estar encendido para editar archivos o sesiones.",
            wraplength=860,
        )
        self.action_status.pack(side="bottom", fill="x", pady=(5, 0))

        actions = ttk.Frame(self.sessions_tab)
        actions.pack(side="bottom", fill="x", pady=(8, 0))

        def action_button(text, command, action):
            return tk.Button(
                actions, text=text, command=command, state="disabled",
                font=("Segoe UI", 9, "bold"), padx=10, pady=7,
                bg=DISABLED_ACTION_BACKGROUND, fg="white",
                disabledforeground=DISABLED_ACTION_FOREGROUND,
                activebackground=SESSION_ACTION_COLORS[action][1], activeforeground="white",
                relief="flat", borderwidth=0, highlightthickness=1,
                highlightbackground=DISABLED_ACTION_BACKGROUND, highlightcolor="#111827",
            )

        self.btn_remove_session = action_button("Eliminar sesión seleccionada", self.remove_selected_session, "delete_session")
        self.btn_remove_session.pack(side="left")
        self.btn_remove_file = action_button("Eliminar archivo seleccionado", self.remove_selected_file, "remove_input")
        self.btn_remove_file.pack(side="left", padx=8)
        self.btn_reset_session = action_button("Volver a preparación", self.reset_selected_session, "reset_session")
        self.btn_reset_session.pack(side="left")

        # Panel de enlaces de Archipelago y consola de administrador
        admin_box = ttk.LabelFrame(self.sessions_tab, text="Sala de Archipelago (acceso de administrador)", padding=8)
        admin_box.pack(side="bottom", fill="x", pady=(8, 0))

        self.room_links_label = ttk.Label(
            admin_box,
            text="Selecciona una sesión con sala generada para abrir sus enlaces o enviar comandos de administrador.",
            wraplength=880,
        )
        self.room_links_label.pack(fill="x", pady=(0, 6))

        links_row = ttk.Frame(admin_box)
        links_row.pack(fill="x", pady=(0, 6))
        self.btn_open_room = ttk.Button(links_row, text="Abrir sala", command=self.open_selected_room, state="disabled")
        self.btn_open_room.pack(side="left")
        self.btn_copy_room = ttk.Button(links_row, text="Copiar sala", command=self.copy_selected_room, state="disabled")
        self.btn_copy_room.pack(side="left", padx=(6, 0))
        self.btn_open_seed = ttk.Button(links_row, text="Abrir seed", command=self.open_selected_seed, state="disabled")
        self.btn_open_seed.pack(side="left", padx=(10, 0))
        self.btn_copy_seed = ttk.Button(links_row, text="Copiar seed", command=self.copy_selected_seed, state="disabled")
        self.btn_copy_seed.pack(side="left", padx=(6, 0))
        self.btn_open_tracker = ttk.Button(links_row, text="Abrir tracker", command=self.open_selected_tracker, state="disabled")
        self.btn_open_tracker.pack(side="left", padx=(10, 0))
        self.btn_browser_admin = ttk.Button(links_row, text="Admin en navegador (cookie)", command=self.show_browser_admin_help)
        self.btn_browser_admin.pack(side="right")

        cmd_row = ttk.Frame(admin_box)
        cmd_row.pack(fill="x")
        ttk.Label(cmd_row, text="Consola admin:").pack(side="left", padx=(0, 6))
        self.admin_cmd_var = tk.StringVar()
        self.admin_cmd_entry = ttk.Entry(cmd_row, textvariable=self.admin_cmd_var)
        self.admin_cmd_entry.pack(side="left", fill="x", expand=True)
        self.admin_cmd_entry.bind("<Return>", lambda _event: self.send_admin_console_command())
        self.btn_send_admin_cmd = ttk.Button(cmd_row, text="Enviar comando", command=self.send_admin_console_command, state="disabled")
        self.btn_send_admin_cmd.pack(side="left", padx=(6, 0))

        header = ttk.Frame(self.sessions_tab)
        header.pack(fill="x", pady=(0, 6))
        self.session_summary = ttk.Label(header, text="Leyendo sesiones…")
        self.session_summary.pack(side="left")
        ttk.Button(header, text="Actualizar", command=lambda: self._request_sessions_refresh(force=True)).pack(side="right")

        self.sessions_tree = self._make_tree(
            self.sessions_tab,
            (("name", "Partida", 310), ("status", "Estado", 140),
             ("yaml", "YAML", 90), ("apworld", "APWorld", 90)), height=5,
        )
        self.sessions_tree.bind("<<TreeviewSelect>>", self._show_selected_session)
        ttk.Label(
            self.sessions_tab,
            text="Sesiones guardadas y sus archivos. «Sala creada» no verifica la conexión de la sala.",
            wraplength=860,
        ).pack(fill="x", pady=(4, 8))
        self.session_detail = ttk.Label(self.sessions_tab, text="Selecciona una partida para ver sus archivos.")
        self.session_detail.pack(fill="x", pady=(0, 5))
        self.files_tree = self._make_tree(
            self.sessions_tab,
            (("kind", "Tipo", 80), ("filename", "Archivo", 240),
             ("present", "Detectado", 100), ("slots", "Jugador / slot", 150),
             ("games", "Juego", 210)), height=6,
        )
        self.files_tree.tag_configure("missing", foreground="#b03a2e")
        self.files_tree.tag_configure("found", foreground="#196f3d")
        self.files_tree.bind("<<TreeviewSelect>>", lambda _event: self._update_action_controls())

    @staticmethod
    def _make_tree(parent, columns, *, height):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        tree = ttk.Treeview(frame, columns=tuple(c[0] for c in columns), show="headings", height=height, selectmode="browse")
        for name, title, width in columns:
            tree.heading(name, text=title)
            tree.column(name, width=width, minwidth=60, stretch=True)
        vertical = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        tree.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        return tree

    def _copy_to_clipboard(self, value: str, label: str) -> None:
        if not value:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(value)
        self.action_status.configure(text=f"✓ {label} copiado al portapapeles.")

    def _refresh_room_links_ui(self, session: SessionOverview | None) -> None:
        if not hasattr(self, "room_links_label"):
            return
        if session is None:
            self._current_room_links = {"room_url": "", "seed_url": "", "address": "", "tracker_url": ""}
            self.room_links_label.configure(
                text="Selecciona una sesión con sala generada para abrir sus enlaces o enviar comandos de administrador."
            )
        else:
            webhost_url = self.env.get("ARCHIPELAGO_WEBHOST_URL", "https://archipelago.gg")
            self._current_room_links = _read_room_links(self.runner.data_dir, session.key, webhost_url)
            room_url = self._current_room_links["room_url"]
            seed_url = self._current_room_links["seed_url"]
            address = self._current_room_links["address"]
            if room_url:
                parts = [f"Sala: {room_url}"]
                if address:
                    parts.append(f"Servidor: {address}")
                if seed_url:
                    parts.append(f"Seed: {seed_url}")
                self.room_links_label.configure(text="  ·  ".join(parts))
            else:
                self.room_links_label.configure(
                    text=f"«{session.name}» todavía no tiene sala alojada en archipelago.gg."
                )
        self._update_room_controls()

    def _update_room_controls(self) -> None:
        if not hasattr(self, "btn_open_room"):
            return
        room_url = self._current_room_links.get("room_url", "")
        seed_url = self._current_room_links.get("seed_url", "")
        tracker_url = self._current_room_links.get("tracker_url", "")
        has_room = bool(room_url)
        self.btn_open_room.configure(state="normal" if has_room else "disabled")
        self.btn_copy_room.configure(state="normal" if has_room else "disabled")
        self.btn_open_seed.configure(state="normal" if seed_url else "disabled")
        self.btn_copy_seed.configure(state="normal" if seed_url else "disabled")
        self.btn_open_tracker.configure(state="normal" if tracker_url else "disabled")
        can_send = has_room and not self._console_cmd_busy and not self._configuring
        self.admin_cmd_entry.configure(state="normal" if can_send else "disabled")
        self.btn_send_admin_cmd.configure(state="normal" if can_send else "disabled")

    def open_selected_room(self) -> None:
        url = self._current_room_links.get("room_url", "")
        if url:
            webbrowser.open(url)

    def copy_selected_room(self) -> None:
        self._copy_to_clipboard(self._current_room_links.get("room_url", ""), "Enlace de la sala")

    def open_selected_seed(self) -> None:
        url = self._current_room_links.get("seed_url", "")
        if url:
            webbrowser.open(url)

    def copy_selected_seed(self) -> None:
        self._copy_to_clipboard(self._current_room_links.get("seed_url", ""), "Enlace de la seed")

    def open_selected_tracker(self) -> None:
        url = self._current_room_links.get("tracker_url", "")
        if url:
            webbrowser.open(url)

    def show_browser_admin_help(self) -> None:
        cookie = _read_owner_session_cookie(self.runner.data_dir)
        base_url = (self.env.get("ARCHIPELAGO_WEBHOST_URL") or "https://archipelago.gg").strip().rstrip("/")

        dialog = tk.Toplevel(self.root)
        apply_window_icon(dialog)
        dialog.title("Acceso de administrador en archipelago.gg")
        dialog.geometry("620x380")
        dialog.minsize(560, 340)
        dialog.transient(self.root)
        dialog.grab_set()

        frame = ttk.Frame(dialog, padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Ver las salas de Farol como administrador", font=("Segoe UI", 14, "bold")).pack(anchor="w")

        explanation = (
            "En archipelago.gg el enlace de la sala es el mismo para todos los jugadores. "
            "Lo que activa la vista y consola de administrador es la cookie «session» del creador (Farol).\n\n"
            "Cómo activarlo en tu navegador (se hace 1 sola vez):\n"
            f"1. Abre {base_url} en tu navegador (Chrome, Edge, Opera o Firefox).\n"
            "2. Pulsa F12 → pestaña Application (Aplicación) o Storage (Almacenamiento) → Cookies → archipelago.gg.\n"
            "3. Pulsa «Copiar cookie de dueño» abajo, crea o edita la cookie llamada exactamente «session», pega el valor y recarga la página.\n\n"
            "⚠ No compartas esa cookie con nadie: da control de administrador sobre todas las salas creadas por Farol."
        )
        ttk.Label(frame, text=explanation, wraplength=570, justify="left").pack(anchor="w", pady=(10, 14))

        status_var = tk.StringVar(
            value="Cookie de dueño detectada en data/.archipelago-webhost-session.json."
            if cookie else "Todavía no existe la cookie de dueño (se crea automáticamente al alojar la primera sala)."
        )
        ttk.Label(frame, textvariable=status_var, wraplength=570, foreground="#196f3d" if cookie else "#b03a2e").pack(anchor="w", pady=(0, 12))

        btns = ttk.Frame(frame)
        btns.pack(fill="x", side="bottom")

        def copy_cookie() -> None:
            latest = _read_owner_session_cookie(self.runner.data_dir)
            if not latest:
                messagebox.showwarning(
                    "Sin cookie de dueño",
                    "Todavía no hay una sesión guardada de archipelago.gg. Genera y aloja una sala primero.",
                    parent=dialog,
                )
                return
            self.root.clipboard_clear()
            self.root.clipboard_append(latest)
            status_var.set("✓ Cookie «session» copiada al portapapeles. Pégala en Cookies de archipelago.gg y recarga.")

        ttk.Button(btns, text="Copiar cookie de dueño", command=copy_cookie, state="normal" if cookie else "disabled").pack(side="left")
        ttk.Button(btns, text="Abrir archipelago.gg", command=lambda: webbrowser.open(self._current_room_links.get("room_url") or base_url)).pack(side="left", padx=8)
        ttk.Button(btns, text="Cerrar", command=dialog.destroy).pack(side="right")

    def send_admin_console_command(self) -> None:
        if self._console_cmd_busy:
            return
        session = self._selected_session()
        if session is None or not self._current_room_links.get("room_url"):
            return
        raw = self.admin_cmd_var.get().strip()
        if not raw:
            return
        if "\n" in raw or "\r" in raw:
            messagebox.showerror("Consola admin", "El comando debe ir en una sola línea.")
            return
        if raw.startswith("!"):
            messagebox.showerror("Consola admin", "La consola de administrador usa comandos de servidor (/...), no comandos de cliente (!...).")
            return
        command = raw if raw.startswith("/") else "/" + raw

        self._console_cmd_busy = True
        self._update_room_controls()
        self.action_status.configure(text=f"Enviando comando de administrador «{command}»…")

        data_dir = self.runner.data_dir
        webhost_url = (self.env.get("ARCHIPELAGO_WEBHOST_URL") or "https://archipelago.gg").strip().rstrip("/")
        key = session.key
        session_name = session.name

        def worker() -> None:
            try:
                from archipelago_webhost import ArchipelagoWebHost
                cfg = SimpleNamespace(
                    data_dir=data_dir,
                    archipelago_webhost_url=webhost_url,
                    archipelago_webhost_timeout_seconds=30,
                    archipelago_room_startup_timeout_seconds=60,
                    archipelago_upload_max_bytes=63 * 1024 * 1024,
                    archipelago_host_cooldown_seconds=10,
                )
                client = ArchipelagoWebHost(cfg)
                asyncio.run(client.send_room_command(key, command))
                self._console_cmd_updates.put((True, f"Comando enviado a «{session_name}»: {command}"))
            except Exception as exc:
                self._console_cmd_updates.put((False, f"No se pudo enviar «{command}»: {exc}"))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_console_cmd_updates(self) -> None:
        while True:
            try:
                ok, message = self._console_cmd_updates.get_nowait()
            except queue.Empty:
                return
            self._console_cmd_busy = False
            if ok:
                self.admin_cmd_var.set("")
            self.action_status.configure(text=("✓ " if ok else "⚠ ") + message)
            self.write(("— [Consola admin] " if ok else "— [Consola admin ERROR] ") + message)
            self._update_room_controls()

    def _request_sessions_refresh(self, *, force: bool = False) -> None:
        if getattr(self, "_configuring", False):
            return
        if self._sessions_loading or (not force and time.monotonic() < self._next_session_refresh):
            return
        self._sessions_loading = True
        self._next_session_refresh = time.monotonic() + SESSION_REFRESH_SECONDS
        data_dir = self.runner.data_dir

        def read() -> None:
            try:
                snapshot = read_session_snapshot(data_dir)
            except Exception:
                snapshot = SessionSnapshot(error="No se pudieron actualizar las sesiones.")
            self._session_updates.put((data_dir, snapshot))

        threading.Thread(target=read, daemon=True).start()

    def _apply_session_updates(self) -> None:
        while True:
            try:
                data_dir, snapshot = self._session_updates.get_nowait()
            except queue.Empty:
                return
            self._sessions_loading = False
            if data_dir != self.runner.data_dir:
                self._next_session_refresh = 0.0
                continue
            if snapshot == self._session_snapshot:
                self._refresh_room_links_ui(self._selected_session())
                continue
            selected = self.sessions_tree.selection()
            selected_key = selected[0] if selected else None
            self._session_snapshot = snapshot
            self._sessions_by_key = {session.key: session for session in snapshot.sessions}
            for row in self.sessions_tree.get_children():
                self.sessions_tree.delete(row)
            for session in snapshot.sessions:
                yaml_count = f"{sum(file.present for file in session.yamls)} / {len(session.yamls)}"
                apworld_count = f"{sum(file.present for file in session.apworlds)} / {len(session.apworlds)}"
                self.sessions_tree.insert("", "end", iid=session.key, values=(
                    session.name, session.status, yaml_count, apworld_count,
                ))
            text = f"{len(snapshot.sessions)} sesión(es) guardada(s)"
            if not snapshot.sessions:
                text = "Todavía no hay sesiones guardadas en la carpeta de datos activa."
            if snapshot.unreadable:
                text += f" · No se pudo leer {snapshot.unreadable} sesión(es); sus archivos se conservan."
            self.session_summary.configure(text=snapshot.error or text)
            if selected_key not in self._sessions_by_key:
                selected_key = snapshot.sessions[0].key if snapshot.sessions else None
            if selected_key is not None:
                self.sessions_tree.selection_set(selected_key)
                self.sessions_tree.focus(selected_key)
            self._show_selected_session()

    def _show_selected_session(self, _event=None) -> None:
        old_file = self._selected_file()
        old_key = getattr(self, "_displayed_session_key", None)
        selected = self.sessions_tree.selection()
        session = self._sessions_by_key.get(selected[0]) if selected else None
        self._displayed_session_key = session.key if session else None
        self._displayed_files: dict[str, SessionFile] = {}
        for row in self.files_tree.get_children():
            self.files_tree.delete(row)
        if session is None:
            self.session_detail.configure(text="Selecciona una partida para ver sus archivos.")
            self._refresh_room_links_ui(None)
            self._update_action_controls()
            return
        self.session_detail.configure(text=f"{session.name} · {session.status}")
        if not session.files:
            self.session_detail.configure(text=f"{session.name} · Todavía no se han detectado YAMLs ni APWorlds.")
        for index, file in enumerate(session.files):
            self._displayed_files[str(index)] = file
            self.files_tree.insert("", "end", iid=str(index), values=(
                file.kind, file.filename, "✓ Sí" if file.present else "⚠ Falta",
                ", ".join(file.slots) or "—", ", ".join(file.games) or "—",
            ), tags=("found" if file.present else "missing",))
            if old_key == session.key and old_file is not None and (old_file.kind, old_file.stored_filename) == (file.kind, file.stored_filename):
                self.files_tree.selection_set(str(index))
        self._refresh_room_links_ui(session)
        self._update_action_controls()

    def _selected_session(self) -> SessionOverview | None:
        selected = self.sessions_tree.selection()
        return self._sessions_by_key.get(selected[0]) if selected else None

    def _selected_file(self) -> SessionFile | None:
        session = self._selected_session()
        selected = self.files_tree.selection()
        if session is None or not selected:
            return None
        displayed = getattr(self, "_displayed_files", None)
        if displayed is not None:
            return displayed.get(selected[0])
        try:
            index = int(selected[0])
            return session.files[index] if 0 <= index < len(session.files) else None
        except (ValueError, IndexError):
            return None

    def _update_action_controls(self) -> None:
        if not hasattr(self, "btn_remove_file"):
            return
        enabled = (self.runner.running and self.runner.state == "on" and not self.stopping
                   and self._pending_action is None and not self._configuring)
        self._set_session_action_state(self.btn_remove_file, enabled and self._selected_file(), "remove_input")
        self._set_session_action_state(self.btn_remove_session, enabled and self._selected_session(), "delete_session")
        if hasattr(self, "btn_reset_session"):
            session = self._selected_session()
            self._set_session_action_state(self.btn_reset_session, enabled and session and session.status != "Preparando", "reset_session")
        self._update_room_controls()

    @staticmethod
    def _set_session_action_state(button, enabled, action: str) -> None:
        background = SESSION_ACTION_COLORS[action][0] if enabled else DISABLED_ACTION_BACKGROUND
        button.configure(
            state="normal" if enabled else "disabled", background=background,
            foreground="white" if enabled else DISABLED_ACTION_FOREGROUND,
            highlightbackground=background, cursor="hand2" if enabled else "arrow",
        )

    def _can_manage_sessions(self) -> bool:
        if self._pending_action is not None:
            return False
        if not self.runner.running or self.runner.state != "on" or self.stopping:
            messagebox.showinfo("Gestión de sesiones", "Enciende el bot y espera a que esté listo para realizar esta acción.")
            return False
        return True

    def remove_selected_file(self) -> None:
        if not self._can_manage_sessions():
            return
        session, file = self._selected_session(), self._selected_file()
        if session is None or file is None:
            return
        if not messagebox.askyesno(
            "Eliminar archivo",
            f"¿Eliminar {file.kind} «{file.filename}» de «{session.name}»?\n\n"
            "Se quitará su copia guardada en Farol. Si la sesión ya fue generada, tendrás que generar de nuevo. "
            "La sala alojada en Archipelago no se borrará.",
        ):
            return
        self._submit_session_action(
            "remove_input", session.key, kind="yaml" if file.kind == "YAML" else "apworld",
            filename=file.stored_filename or file.filename, expected_sha256=file.sha256,
        )

    def remove_selected_session(self) -> None:
        if not self._can_manage_sessions():
            return
        session = self._selected_session()
        if session is None:
            return
        if not messagebox.askyesno(
            "Eliminar sesión",
            f"¿Eliminar la sesión «{session.name}»?\n\n"
            "Se detendrán sus tareas y se borrarán sus YAML, APWorld, resultados y datos locales. "
            "Farol dejará de gestionar esta partida. El hilo de Discord y la sala de Archipelago se conservarán.",
        ):
            return
        self._submit_session_action("delete_session", session.key)

    def reset_selected_session(self) -> None:
        if not self._can_manage_sessions():
            return
        session = self._selected_session()
        if session is None or session.status == "Preparando":
            return
        if not messagebox.askyesno(
            "Volver a preparación",
            f"¿Volver a preparar «{session.name}» con los mismos archivos?\n\n"
            "Se borrarán la seed local, el progreso, los hints y los datos de la sala anterior. "
            "Se retirarán los avisos de sala de Farol en el hilo.\n\n"
            "Se conservan los YAML, APWorld, jugadores y ajustes para generar otra partida.\n\n"
            "La sala anterior seguirá existiendo en archipelago.gg: su servicio no ofrece borrado desde el bot.",
        ):
            return
        self._submit_session_action("reset_session", session.key)

    def _submit_session_action(self, action: str, key: str, **options) -> None:
        data_dir = self.runner.data_dir
        self._pending_action = {"data_dir": data_dir, "request_id": None, "started": time.monotonic()}
        self.action_status.configure(text="Enviando solicitud al bot…")
        self._action_worker_running = True
        self._update_action_controls()

        def send() -> None:
            try:
                request_id = submit_action(data_dir, action, key, **options)
                self._action_updates.put({"request_id": request_id})
            except Exception as exc:
                self._action_updates.put({"result": {"ok": False, "message": f"No se pudo enviar la solicitud: {exc}"}})

        threading.Thread(target=send, daemon=True).start()

    def _poll_session_action(self) -> None:
        pending = self._pending_action
        if (pending is None or pending["request_id"] is None or self._action_worker_running
                or time.monotonic() < self._next_action_poll):
            return
        self._next_action_poll = time.monotonic() + 1.0
        self._action_worker_running = True
        data_dir, request_id = pending["data_dir"], pending["request_id"]

        def read() -> None:
            try:
                result = read_result(data_dir, request_id)
                self._action_updates.put({"result": result})
            except Exception as exc:
                self._action_updates.put({"read_error": str(exc)})

        threading.Thread(target=read, daemon=True).start()

    def _apply_action_updates(self) -> None:
        while True:
            try:
                update = self._action_updates.get_nowait()
            except queue.Empty:
                break
            self._action_worker_running = False
            pending = self._pending_action
            if pending is None:
                continue
            if "request_id" in update:
                pending["request_id"] = update["request_id"]
                self.action_status.configure(text="Solicitud enviada. Esperando confirmación del bot…")
                continue
            result = update.get("result")
            if result is None:
                if "read_error" in update:
                    self.action_status.configure(text="No se pudo leer la confirmación. Se volverá a consultar; no repitas la acción.")
                elif time.monotonic() - pending["started"] > 15:
                    self.action_status.configure(text="El bot aún no confirma la acción. La solicitud sigue pendiente; revisa CMD / Consola.")
                continue
            message = str(result.get("message") or "El bot no devolvió detalles.")
            success = result.get("ok") is True
            self.action_status.configure(text=("✓ " if success else "⚠ ") + message)
            self.write(("— " if success else "— No se completó la acción: ") + message)
            self._pending_action = None
            self._next_session_refresh = 0.0
            self._request_sessions_refresh(force=True)
            self._update_action_controls()

    def _info_text(self) -> str:
        return "Modo local privado · Apaga el bot para cambiar el token en Configuración"

    def write(self, text: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        extra = int(self.log.index("end-1c").split(".")[0]) - MAX_LOG_LINES
        if extra > 0:
            self.log.delete("1.0", f"{extra + 1}.0")
        self.log.see("end")
        self.log.configure(state="disabled")

    def clear_console(self) -> None:
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    def copy_console(self) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(self.log.get("1.0", "end-1c"))

    def save_console(self) -> None:
        destination = filedialog.asksaveasfilename(
            parent=self.root, title="Guardar consola", defaultextension=".log",
            initialfile="farol_consola.log", filetypes=(("Registro de texto", "*.log"), ("Todos los archivos", "*.*")),
        )
        if not destination:
            return
        try:
            Path(destination).write_text(self.log.get("1.0", "end-1c"), encoding="utf-8")
        except OSError as exc:
            messagebox.showerror("Guardar consola", f"No se pudo guardar: {exc}")

    def render(self) -> None:
        state = "stopping" if self.stopping else self.runner.state
        repairing = getattr(getattr(self, "protection", None), "repairing", False)
        label, color, sub = STATES[state]
        self.badge.configure(text=label, bg=color)
        self.subtitle.configure(text=sub)
        self.btn_on.configure(state="normal" if state == "off" and not repairing else "disabled")
        self.btn_off.configure(state="normal" if state in {"on", "starting"} else "disabled")
        self.btn_settings.configure(state="normal" if state == "off" and self._pending_action is None and not repairing else "disabled")
        self._update_action_controls()

    # ---- acciones ----
    def configure_installation(self) -> None:
        if getattr(getattr(self, "protection", None), "repairing", False):
            return
        if self.runner.running or self.stopping or self._pending_action is not None:
            messagebox.showinfo("Configuración", "Apaga el bot antes de cambiar su configuración.")
            return
        from iniciar_darwin import configurar
        self._configuring = True
        try:
            configured = configurar(ROOT, self.root, force=True)
        finally:
            import gc
            gc.collect()
            self._configuring = False
        if configured:
            self.runner = BotRunner(ROOT)
            self.env = self.runner.environment
            self.info.configure(text=self._info_text())
            self._next_session_refresh = 0.0
            self._request_sessions_refresh(force=True)

    def turn_on(self) -> None:
        if getattr(getattr(self, "protection", None), "repairing", False):
            return
        try:
            self.runner.start()
            self.env = self.runner.environment
            self.info.configure(text=self._info_text())
            self._next_session_refresh = 0.0
            self.write("— Encendiendo Farol —")
        except RunnerError as exc:
            messagebox.showerror("Farol Panel", str(exc))
        self.render()

    def turn_off(self) -> None:
        if self.stopping or not self.runner.running:
            return
        self.stopping = True
        self.render()
        self.write("— Apagando Farol —")
        threading.Thread(target=self._stop_worker, daemon=True).start()

    def _stop_worker(self) -> None:
        stopped = self.runner.stop()
        result = self._announce_off() if stopped else "el proceso sigue activo"
        try:
            self.root.after(0, lambda: self._after_stop(result, stopped))
        except (RuntimeError, tk.TclError):
            pass

    def _announce_off(self, *, environment=None, data_dir=None, expected_instance=None) -> str:
        if release_panel is None:
            return "detenido"
        environment = self.env if environment is None else environment
        channel = environment.get("ARCHIPELAGO_LOBBY_CHANNEL_ID", "")
        data_dir = self.runner.data_dir if data_dir is None else data_dir
        return release_panel(
            token=environment.get("DISCORD_TOKEN", ""),
            channel_id=int(channel) if channel.isdigit() else None,
            state_path=data_dir / "status_panel.json",
            operator=environment.get("OPERATOR_NAME") or "este PC",
            expected_instance=expected_instance or getattr(self.runner, "instance_id", None),
        )

    def _after_stop(self, result: str, stopped: bool = True) -> None:
        self.stopping = False
        if stopped:
            self.write(f"— Farol apagado ({result}) —")
        else:
            self.write(f"— No pude apagar Farol: {result}. Puedes volver a intentarlo. —")
        self.render()

    def tick(self) -> None:
        if hasattr(self, "protection"):
            self.protection.tick()
        self._apply_console_cmd_updates()
        self._apply_action_updates()
        self._poll_session_action()
        self._apply_session_updates()
        self._request_sessions_refresh()
        for line in self.runner.tick():
            self.write(line)
        if not self.stopping and self.runner.state == "off" and self.runner.exit_code is not None:
            code, self.runner.exit_code = self.runner.exit_code, None
            if code == CONFLICT_EXIT_CODE:
                messagebox.showwarning(
                    "Farol ya está encendido",
                    "Ya hay otra copia de Farol activa.\n\n"
                    "Ciérrala primero o espera unos momentos antes de volver a intentarlo.")
            elif code not in (0, None):
                self.write(f"— Farol se detuvo con código {code}. Revisa el registro de arriba. —")
            if code != CONFLICT_EXIT_CODE and getattr(self.runner, "instance_id", None):
                threading.Thread(target=self._announce_off, kwargs={
                    "environment": dict(self.env), "data_dir": self.runner.data_dir,
                    "expected_instance": self.runner.instance_id,
                }, daemon=True).start()
        self.render()
        self.root.after(300, self.tick)

    def can_restore_data(self) -> bool:
        return (not self.runner.running and not self.stopping
                and not getattr(getattr(self, "protection", None), "repairing", False)
                and self._pending_action is None and not self._configuring
                and not self._closing)

    def on_close(self) -> None:
        if getattr(self, "_closing", False):
            return
        self._closing = True
        if self.runner.running:
            self.badge.configure(text="APAGANDO…", bg="#d68910")
            self.root.update_idletasks()
            if not self.runner.stop():
                self._closing = False
                messagebox.showerror("Farol Panel", "No pude detener el proceso del bot. La ventana seguirá abierta para intentarlo otra vez.")
                self.render()
                return
            self._announce_off()
        self.root.destroy()

    def run(self) -> None:
        try:
            self.root.mainloop()
        finally:
            if self.runner.running and self.runner.stop():
                self._announce_off()
