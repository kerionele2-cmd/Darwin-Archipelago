"""Desktop update controls. Workers exchange plain values through a queue."""
from __future__ import annotations

from pathlib import Path
import queue
import threading
import time
from tkinter import BooleanVar, StringVar, ttk

import actualizador


CHECK_INTERVAL_SECONDS = 3600.0


def _check_worker(project: Path, results: queue.Queue) -> None:
    try:
        result = actualizador.check_and_stage(project)
    except Exception:
        result = {"status": "error", "message": "No se pudo comprobar la actualización. Puedes volver a intentarlo."}
    results.put(("check", result))


def _connect_worker(project: Path, results: queue.Queue) -> None:
    try:
        message = actualizador.connect_github(project)
        result = {"status": "connected", "message": message}
    except actualizador.UpdateError as exc:
        # These messages are curated by the updater. Do not replace a missing
        # Git/GCM, cancelled login, network or repository-access error with the
        # same generic warning. Unexpected exceptions remain hidden below.
        result = {"status": "auth_required", "message": str(exc)}
    except Exception:
        result = {"status": "auth_required", "message": (
            "No se pudo completar la conexión con GitHub. Cierra y vuelve a abrir Darwin "
            "e inténtalo otra vez."
        )}
    results.put(("connect", result))


class UpdatesTab:
    def __init__(self, parent, project: Path, *, can_install, install):
        self.project = project
        self.can_install = can_install
        self.install = install
        self.results: queue.Queue = queue.Queue()
        self.busy = False
        self.pending = False
        self.closed = False
        self.next_check = time.monotonic() + 1.0

        frame = ttk.Frame(parent, padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Actualizaciones de Darwin", font=("Segoe UI", 16, "bold")).pack(anchor="w")
        try:
            version = actualizador.current_version(project)
            automatic = actualizador.preferences(project).get("automatic", True)
            result = actualizador.last_result(project)
            pending = actualizador.pending_info(project)
        except Exception:
            version, automatic, pending = "desconocida", False, None
            result = {"message": "No se pudieron preparar las actualizaciones en esta carpeta. Puedes seguir usando Darwin."}
        self.installed = StringVar(value=f"Versión instalada: {version}")
        ttk.Label(frame, textvariable=self.installed).pack(anchor="w", pady=(12, 8))
        self.installation_issue = result.get("status") in {"error", "busy", "rolled_back", "recovery_required", "incompatible"}
        self.installation_error = StringVar(value=(
            "Último intento de instalación: " + str(result.get("message", "No se pudo completar."))[:1000]
            if self.installation_issue else ""
        ))
        # Checking/downloading again must not hide why the previous install
        # failed and leave the user looking at the same old version silently.
        ttk.Label(frame, textvariable=self.installation_error, foreground="#b03a2e",
                  wraplength=700).pack(anchor="w", pady=(0, 8))
        self.automatic = BooleanVar(value=automatic)
        ttk.Checkbutton(
            frame, text="Buscar y descargar actualizaciones automáticamente",
            variable=self.automatic, command=self.save_preference,
        ).pack(anchor="w", pady=(0, 8))
        ttk.Label(
            frame,
            text="Se instalan al volver a abrir Darwin, con el bot apagado. "
                 "Las partidas en curso continúan hasta que tú apagues el bot. "
                 "Tus sesiones, archivos, permisos y configuración se conservan.",
            wraplength=700,
        ).pack(anchor="w", pady=(0, 18))

        row = ttk.Frame(frame)
        row.pack(anchor="w")
        self.check_button = ttk.Button(row, text="Buscar ahora", command=self.check)
        self.check_button.pack(side="left")
        self.install_button = ttk.Button(row, text="Instalar y abrir el panel", command=self.install_now)
        self.install_button.pack(side="left", padx=8)
        self.connect_button = ttk.Button(row, text="Conectar GitHub", command=self.connect)
        self.connect_button.pack(side="left")

        self.status = StringVar(value="Lista para buscar actualizaciones.")
        ttk.Label(frame, textvariable=self.status, wraplength=700).pack(anchor="w", pady=(18, 8))
        self.notes = StringVar(value="")
        ttk.Label(frame, textvariable=self.notes, wraplength=700).pack(anchor="w", pady=(0, 12))
        ttk.Label(
            frame,
            text="El repositorio es privado. Conecta GitHub una vez y completa el inicio "
                 "de sesión en el navegador si Git lo solicita. Darwin utiliza el acceso "
                 "guardado por Git en este PC.",
            wraplength=700,
        ).pack(anchor="w", pady=(10, 0))
        if result.get("message"):
            self.status.set(str(result["message"])[:1000])
        if pending:
            self.pending = True
            self.status.set(f"Versión {pending['version']} descargada. Se puede instalar con el bot apagado.")
            self.notes.set(str(pending.get("notes", ""))[:2000])
        self.render()

    def render(self):
        self.check_button.configure(state="disabled" if self.busy else "normal")
        self.connect_button.configure(state="disabled" if self.busy else "normal")
        self.install_button.configure(state=(
            "normal" if self.pending and not self.busy and self.can_install() else "disabled"
        ))

    def save_preference(self):
        try:
            actualizador.set_automatic(self.project, bool(self.automatic.get()))
            self.next_check = time.monotonic() + 1.0
        except Exception:
            self.status.set("No se pudo guardar la preferencia de actualizaciones.")

    def check(self):
        if self.closed or self.busy:
            return
        self.busy = True
        self.next_check = time.monotonic() + CHECK_INTERVAL_SECONDS
        self.status.set("Buscando una versión nueva y preparando la descarga…")
        self.render()
        threading.Thread(target=_check_worker, args=(self.project, self.results), daemon=True).start()

    def connect(self):
        if self.closed or self.busy:
            return
        self.busy = True
        self.next_check = time.monotonic() + CHECK_INTERVAL_SECONDS
        self.status.set("Conectando GitHub. Completa el inicio de sesión si se abre el navegador…")
        self.render()
        threading.Thread(target=_connect_worker, args=(self.project, self.results), daemon=True).start()

    def install_now(self):
        if self.closed or self.busy or not self.pending:
            return
        if not self.can_install():
            self.status.set("Apaga el bot antes de instalar la actualización.")
            return
        self.install()

    def tick(self):
        if self.closed:
            return
        connected = False
        while True:
            try:
                kind, result = self.results.get_nowait()
            except queue.Empty:
                break
            self.busy = False
            self.status.set(str(result.get("message", ""))[:1000])
            if result.get("status") == "ready":
                self.pending = True
                self.notes.set(str(result.get("notes", ""))[:2000])
            elif result.get("status") in {"current", "incompatible"}:
                try:
                    self.pending = actualizador.pending_info(self.project) is not None
                except Exception:
                    self.pending = False
            if kind == "connect" and result.get("status") == "connected":
                connected = True
        if connected:
            self.check()
        elif self.automatic.get() and not self.busy and time.monotonic() >= self.next_check:
            self.check()
        self.render()
