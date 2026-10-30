"""Desktop controls for isolated local generation stress tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
from tkinter import StringVar, messagebox, ttk

from bot_runner import BotRunner, RunnerError
from stress_runner import DEFAULT_STAGES, create_run, save_report


STATUS_LABELS = {'running': 'Generando', 'ok': 'Completada', 'completed': 'Prueba completada',
                 'generation_error': 'Error del generador', 'memory_limit': 'Límite de RAM',
                 'timeout': 'Límite de tiempo', 'cancelled': 'Detenida', 'error': 'Error', 'interrupted': 'Interrumpida'}
STATUS_LABELS['disk_limit'] = 'Poco espacio en disco'


def _stop_worker(runner, results):
    # Do not retain Tk widgets in a worker thread during window destruction.
    results.put(runner.stop(grace_seconds=5))


class StressTab:
    def __init__(self, parent, project: Path, *, sessions, can_start, data_dir, write_console):
        self.project, self.sessions, self.can_start = project, sessions, can_start
        self.data_dir, self.write_console = data_dir, write_console
        self.runner: BotRunner | None = None
        self.run_dir: Path | None = None
        self.stopping = False
        self.closed = False
        self.results = queue.Queue()
        self.next_report = 0.0
        self._last_report = None
        self._startup_error = ''
        self._choices = {}
        frame = ttk.Frame(parent, padding=12)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='Prueba de estrés del generador', font=('Segoe UI', 13, 'bold')).pack(anchor='w')
        ttk.Label(frame, text='Con el bot apagado, usa copias de una sesión para repetir su mezcla de juegos. '
                  'Cada copia recibe un nombre único. Las partidas originales se conservan; no se crean salas ni se conecta a Discord.',
                  wraplength=700).pack(anchor='w', pady=(4, 10))
        options = ttk.Frame(frame)
        options.pack(fill='x')
        options.columnconfigure(1, weight=1)
        ttk.Label(options, text='Sesión de plantilla:').grid(row=0, column=0, sticky='w')
        self.selection = StringVar(value='')
        self.combo = ttk.Combobox(options, textvariable=self.selection, state='readonly')
        self.combo.grid(row=0, column=1, sticky='ew', padx=(8, 0), pady=3)
        ttk.Label(options, text='Slots por etapa:').grid(row=1, column=0, sticky='w')
        self.stages = StringVar(value=DEFAULT_STAGES)
        self.stages_entry = ttk.Entry(options, textvariable=self.stages)
        self.stages_entry.grid(row=1, column=1, sticky='ew', padx=(8, 0), pady=3)
        limits = ttk.Frame(options)
        limits.grid(row=2, column=0, columnspan=2, sticky='w', pady=5)
        ttk.Label(limits, text='Detener al usar RAM total (%):').pack(side='left')
        self.ram = StringVar(value='85')
        self.ram_entry = ttk.Spinbox(limits, from_=50, to=95, textvariable=self.ram, width=4)
        self.ram_entry.pack(side='left', padx=6)
        ttk.Label(limits, text='Minutos máximos por etapa:').pack(side='left', padx=(12, 0))
        self.minutes = StringVar(value='20')
        self.minutes_entry = ttk.Spinbox(limits, from_=1, to=120, textvariable=self.minutes, width=4)
        self.minutes_entry.pack(side='left', padx=6)
        self.status = StringVar(value='Selecciona una sesión con los juegos que quieras probar y apaga el bot.')
        ttk.Label(frame, textvariable=self.status, wraplength=700).pack(side='bottom', fill='x', pady=(5, 0))
        actions = ttk.Frame(frame)
        actions.pack(side='bottom', fill='x', pady=(8, 0))
        self.start_button = ttk.Button(actions, text='Iniciar prueba', command=self.start)
        self.start_button.pack(side='left')
        self.stop_button = ttk.Button(actions, text='Detener prueba', command=self.stop)
        self.stop_button.pack(side='left', padx=8)
        self.report_button = ttk.Button(actions, text='Abrir carpeta del informe', command=self.open_report)
        self.report_button.pack(side='left')
        table_frame = ttk.Frame(frame)
        table_frame.pack(fill='both', expand=True, pady=(6, 0))
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        self.table = ttk.Treeview(table_frame, columns=('slots', 'status', 'seconds', 'ram', 'free'), show='headings', height=6)
        for name, label, width in (('slots', 'Slots', 60), ('status', 'Resultado', 150), ('seconds', 'Segundos', 80),
                                    ('ram', 'RAM máx. aprox. (MB)', 155), ('free', 'RAM libre mín. (MB)', 145)):
            self.table.heading(name, text=label)
            self.table.column(name, width=width, minwidth=50)
        self.table.tag_configure('ok', foreground='#196f3d')
        self.table.tag_configure('failed', foreground='#b03a2e')
        scroll = ttk.Scrollbar(table_frame, orient='vertical', command=self.table.yview)
        self.table.configure(yscrollcommand=scroll.set)
        self.table.grid(row=0, column=0, sticky='nsew')
        scroll.grid(row=0, column=1, sticky='ns')
        self.render()

    @property
    def running(self) -> bool:
        return self.runner is not None and self.runner.running

    def render(self):
        busy = self.running or self.stopping
        if not busy:
            choices = {f'{item.key} · {item.name}': item.key for item in self.sessions() if item.yamls}
            if choices != self._choices:
                current = self._choices.get(self.selection.get())
                self._choices = choices
                self.combo.configure(values=list(choices))
                self.selection.set(next((label for label, key in choices.items() if key == current), next(iter(choices), '')))
        self.start_button.configure(state='normal' if not busy and self._choices and self.can_start() else 'disabled')
        self.stop_button.configure(state='normal' if self.running and not self.stopping else 'disabled')
        self.report_button.configure(state='normal' if self.run_dir is not None else 'disabled')
        self.combo.configure(state='disabled' if busy else 'readonly')
        for entry in (self.stages_entry, self.ram_entry, self.minutes_entry):
            entry.configure(state='disabled' if busy else 'normal')

    def start(self):
        if self.closed or self.running or self.stopping or not self.can_start():
            return
        key = self._choices.get(self.selection.get())
        if not key:
            return
        try:
            self.run_dir = create_run(self.data_dir(), key, self.stages.get(), int(self.ram.get()), int(self.minutes.get()))
            runner = BotRunner(self.project, self.run_dir, program='stress')
            runner.start()
            self.runner = runner
            self._last_report = None
            self._startup_error = ''
            self.status.set('Preparando copias de los archivos. Puedes ver la salida en CMD / Consola.')
            self.write_console('— Iniciando prueba de estrés local —')
        except (ValueError, OSError, RunnerError) as exc:
            messagebox.showerror('Prueba de estrés', str(exc))
        self.render()

    def stop(self):
        if self.stopping or not self.running:
            return
        self.stopping = True
        self.status.set('Deteniendo la prueba y sus procesos…')
        threading.Thread(target=_stop_worker, args=(self.runner, self.results), daemon=True).start()
        self.render()

    def stop_and_wait(self) -> bool:
        return self.runner is None or self.runner.stop(grace_seconds=5)

    def tick(self):
        if self.closed:
            return
        try:
            stopped = self.results.get_nowait()
            self.stopping = False
            if not stopped:
                self.status.set('No pude detener la prueba. Vuelve a pulsar Detener prueba.')
        except queue.Empty:
            pass
        if self.runner is not None:
            for line in self.runner.tick():
                self.write_console(line)
                if line.startswith('No se pudo proteger/iniciar Darwin:'):
                    self._startup_error = line
        if self.run_dir is not None and time.monotonic() >= self.next_report:
            self.next_report = time.monotonic() + .6
            try:
                path = self.run_dir/'report.json'
                if path.stat().st_size > 128*1024:
                    raise ValueError('El informe de la prueba es demasiado grande.')
                report = json.loads(path.read_text(encoding='utf-8'))
                if report != self._last_report:
                    self._last_report = report
                    self.table.delete(*self.table.get_children())
                    for row in report.get('results', []):
                        state = row.get('status')
                        self.table.insert('', 'end', values=(row.get('slots'), STATUS_LABELS.get(state, state), row.get('seconds'),
                                          row.get('peak_ram_mb'), row.get('minimum_available_mb')),
                                          tags=('ok' if state == 'ok' else 'failed' if state != 'running' else '',))
                    status = STATUS_LABELS.get(report.get('status'), report.get('status', ''))
                    if report.get('status') == 'running' and report.get('results'):
                        status = f"Probando {report['results'][-1].get('slots')} slots"
                        self.table.see(self.table.get_children()[-1])
                    detail = report.get('error')
                    if not detail and report.get('status') != 'running' and report.get('results'):
                        detail = report['results'][-1].get('detail')
                    detail = str(detail or report.get('note') or '')
                    if len(detail) > 240:
                        detail = detail[:237] + '…'
                    self.status.set(f"{status}. Mayor etapa completada: {report.get('largest_completed', 0)} slots. "
                                    + detail
                                    + (' El CSV no pudo actualizarse; el JSON contiene los datos actuales.' if report.get('csv_pending') else ''))
            except FileNotFoundError:
                pass
            except (OSError, ValueError, TypeError):
                self.status.set('No pude leer el informe. Revisa CMD / Consola.')
            if self.runner is not None and not self.running and self.runner.exit_code is not None:
                if self._last_report is None or self._last_report.get('status') == 'running':
                    self.status.set(self._startup_error or 'La prueba se interrumpió antes de cerrar el informe. Revisa CMD / Consola y la carpeta del informe.')
                self.runner.exit_code = None
        self.render()

    def open_report(self):
        if self.run_dir is None:
            return
        try:
            if not self.running and not self.stopping:
                report_path = self.run_dir/'report.json'
                if report_path.is_file() and report_path.stat().st_size <= 128*1024:
                    save_report(self.run_dir, json.loads(report_path.read_text(encoding='utf-8')))
                    self.next_report = 0.0
            if os.name == 'nt':
                os.startfile(self.run_dir)
            else:
                subprocess.Popen(['xdg-open', str(self.run_dir)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, ValueError, TypeError):
            messagebox.showinfo('Informe de la prueba', str(self.run_dir))
