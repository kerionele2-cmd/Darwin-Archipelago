"""Darwin Panel: ventana para encender y apagar el bot (sin tocar la consola).

- ENCENDER: arranca bot.py en segundo plano y muestra su registro aquí.
- APAGAR: lo apaga con calma y avisa "apagado" en el canal del lobby.
- Cerrar la ventana con el bot encendido: pregunta, lo apaga y avisa igual.
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path

try:
    import tkinter as tk
    from tkinter import messagebox, scrolledtext
except ImportError:  # Python sin Tcl/Tk
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.user32.MessageBoxW(
            0, "Este Python no trae tkinter. Reinstala Python 3.12 dejando marcada la opción 'tcl/tk and IDLE'.",
            "Darwin Panel", 0x10)
    else:
        print("Falta tkinter.")
    sys.exit(1)

from bot_runner import CONFLICT_EXIT_CODE, BotRunner, RunnerError
from status_panel import release_panel

ROOT = Path(__file__).resolve().parent
MAX_LOG_LINES = 1500
STATES = {
    "off": ("APAGADO", "#c0392b", "Darwin está apagado"),
    "starting": ("ENCENDIENDO…", "#d68910", "Arrancando, espera unos segundos"),
    "on": ("ENCENDIDO", "#27ae60", "Darwin está funcionando"),
    "stopping": ("APAGANDO…", "#d68910", "Apagando y avisando en Discord"),
}


class App:
    def __init__(self) -> None:
        self.runner = BotRunner(ROOT)
        self.env = self.runner.environment
        self.stopping = False
        self.root = tk.Tk()
        self.root.title("Darwin Panel")
        self.root.geometry("640x520")
        self.root.minsize(520, 380)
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

        self.info = tk.Label(self.root, font=("Segoe UI", 9), fg="#555", text=self._info_text())
        self.info.pack()
        self.log = scrolledtext.ScrolledText(self.root, height=14, font=("Consolas", 9), bg="#111", fg="#ddd",
                                             insertbackground="#ddd", state="disabled")
        self.log.pack(fill="both", expand=True, padx=10, pady=10)
        self.render()
        self.root.after(300, self.tick)

    # ---- utilidades ----
    def _info_text(self) -> str:
        operator = self.env.get("OPERATOR_NAME") or "este PC"
        lobby = "panel de estado activo" if self.env.get("ARCHIPELAGO_LOBBY_CHANNEL_ID") else \
            "sin canal de lobby: no se avisará en Discord"
        return f"Operador: {operator}  ·  {lobby}"

    def write(self, text: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        extra = int(self.log.index("end-1c").split(".")[0]) - MAX_LOG_LINES
        if extra > 0:
            self.log.delete("1.0", f"{extra + 1}.0")
        self.log.see("end")
        self.log.configure(state="disabled")

    def render(self) -> None:
        state = "stopping" if self.stopping else self.runner.state
        label, color, sub = STATES[state]
        self.badge.configure(text=label, bg=color)
        self.subtitle.configure(text=sub)
        self.btn_on.configure(state="normal" if state == "off" else "disabled")
        self.btn_off.configure(state="normal" if state in {"on", "starting"} else "disabled")

    # ---- acciones ----
    def turn_on(self) -> None:
        try:
            self.runner.start()
            self.env = self.runner.environment
            self.info.configure(text=self._info_text())
            self.write("— Encendiendo Darwin —")
        except RunnerError as exc:
            messagebox.showerror("Darwin Panel", str(exc))
        self.render()

    def turn_off(self) -> None:
        if self.stopping or not self.runner.running:
            return
        self.stopping = True
        self.render()
        self.write("— Apagando Darwin —")
        threading.Thread(target=self._stop_worker, daemon=True).start()

    def _stop_worker(self) -> None:
        stopped = self.runner.stop()
        result = self._announce_off() if stopped else "el proceso sigue activo"
        self.root.after(0, lambda: self._after_stop(result, stopped))

    def _announce_off(self) -> str:
        """Garantiza el aviso 🔴 aunque el bot haya muerto sin avisar (no pisa el panel de otra copia)."""
        channel = self.env.get("ARCHIPELAGO_LOBBY_CHANNEL_ID", "")
        data_dir = self.runner.data_dir
        return release_panel(
            token=self.env.get("DISCORD_TOKEN", ""),
            channel_id=int(channel) if channel.isdigit() else None,
            state_path=data_dir / "status_panel.json",
            operator=self.env.get("OPERATOR_NAME") or "este PC",
        )

    def _after_stop(self, result: str, stopped: bool = True) -> None:
        self.stopping = False
        if stopped:
            self.write(f"— Darwin apagado ({result}) —")
        else:
            self.write(f"— No pude apagar Darwin: {result}. Puedes volver a intentarlo. —")
        self.render()

    def tick(self) -> None:
        for line in self.runner.tick():
            self.write(line)
        if not self.stopping and self.runner.state == "off" and self.runner.exit_code is not None:
            code, self.runner.exit_code = self.runner.exit_code, None
            if code == CONFLICT_EXIT_CODE:
                messagebox.showwarning(
                    "Darwin ya está encendido",
                    "Otra copia de Darwin ya está encendida (otro PC, o se apagó hace menos de 3 minutos).\n\n"
                    "Pídele que la apague y vuelve a intentar. Si se cayó, espera 3 minutos.")
            elif code not in (0, None):
                self.write(f"— Darwin se detuvo con código {code}. Revisa el registro de arriba. —")
        self.render()
        self.root.after(300, self.tick)

    def on_close(self) -> None:
        if self.runner.running:
            if not messagebox.askyesno("Darwin Panel", "Darwin está encendido.\n¿Apagarlo y cerrar la ventana?"):
                return
            self.badge.configure(text="APAGANDO…", bg="#d68910")
            self.root.update()
            if not self.runner.stop():
                messagebox.showerror("Darwin Panel", "No pude detener el proceso del bot. La ventana seguirá abierta para intentarlo otra vez.")
                self.render()
                return
            self._announce_off()
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


if __name__ == "__main__":
    App().run()
