"""Opt-in local diagnostics: no popups, automatic repairs or Discord requests."""
from __future__ import annotations

from pathlib import Path
import queue
import threading
from tkinter import filedialog, messagebox, ttk

from integrity_checks import CheckReport, check_local_data, restore_backup


class ProtectionTab:
    def __init__(self, parent, *, data_dir, can_restore):
        self.data_dir, self.can_restore = data_dir, can_restore
        self.report = CheckReport()
        self.report_dir = None
        self.busy = False
        self.repairing = False
        self.events = queue.Queue()
        self.parent = parent
        ttk.Label(parent, text='Protección de tus partidas', font=('Segoe UI', 16, 'bold')).pack(anchor='w', padx=12, pady=(12, 6))
        ttk.Label(parent, wraplength=850, text='Los datos se guardan con respaldo local y los archivos se verifican al preparar una generación. '
                  'Esta revisión es local y no interrumpe las partidas. Solo muestra incidencias que se pudieron confirmar.').pack(anchor='w', padx=12)
        row = ttk.Frame(parent)
        row.pack(fill='x', padx=12, pady=10)
        self.check = ttk.Button(row, text='Comprobar ahora', command=self.run_check)
        self.check.pack(side='left')
        self.save = ttk.Button(row, text='Guardar informe…', command=self.save_report, state='disabled')
        self.save.pack(side='left', padx=8)
        self.restore = ttk.Button(row, text='Restaurar respaldo seleccionado', command=self.restore_selected, state='disabled')
        self.restore.pack(side='left')
        self.status = ttk.Label(parent, text='Puedes comprobar las sesiones cuando lo necesites.', wraplength=850)
        self.status.pack(fill='x', padx=12, pady=(0, 8))
        self.tree = ttk.Treeview(parent, columns=('file', 'detail'), show='headings', selectmode='browse')
        self.tree.heading('file', text='Archivo')
        self.tree.heading('detail', text='Incidencia confirmada')
        self.tree.column('file', width=320)
        self.tree.column('detail', width=500)
        self.tree.pack(fill='both', expand=True, padx=12, pady=(0, 8))
        self.tree.bind('<<TreeviewSelect>>', lambda _event: self.controls())
        ttk.Label(parent, text='Restaurar requiere el bot apagado y tu confirmación. Se conserva el archivo dañado. '
                  'La revisión y el informe no incluyen tokens, cookies ni contenido de configuración.', wraplength=850).pack(anchor='w', padx=12, pady=(0, 10))

    def selected(self):
        selection = self.tree.selection()
        return self.report.findings[int(selection[0])] if selection else None

    def controls(self):
        item = self.selected()
        self.check.configure(state='disabled' if self.busy else 'normal')
        self.restore.configure(state='normal' if not self.busy and item and item.recoverable and self.report_dir == Path(self.data_dir()) and self.can_restore() else 'disabled')

    def _work(self, action):
        self.busy = True
        self.controls()
        directory = Path(self.data_dir())
        def run():
            try:
                action(directory)
                report = check_local_data(directory)
                self.events.put((directory, report, None))
            except Exception:
                self.events.put((directory, None, 'No se pudo completar la revisión. No hay un resultado confirmado; vuelve a comprobar los datos.'))
        threading.Thread(target=run, daemon=True).start()

    def run_check(self):
        if self.busy:
            return
        self.save.configure(state='disabled')
        self.status.configure(text='Comprobando archivos en segundo plano…')
        self._work(lambda directory: None)

    def tick(self):
        try:
            directory, report, error = self.events.get_nowait()
        except queue.Empty:
            if self.report_dir is not None and self.report_dir != Path(self.data_dir()):
                self.report = CheckReport()
                self.report_dir = None
                self.tree.delete(*self.tree.get_children())
                self.save.configure(state='disabled')
                self.status.configure(text='La carpeta de datos cambió. Pulsa Comprobar ahora.')
            self.controls()
            return
        self.busy = False
        self.repairing = False
        if directory != Path(self.data_dir()):
            self.status.configure(text='La carpeta de datos cambió. Pulsa Comprobar ahora.')
            self.report = CheckReport()
            self.report_dir = None
            self.save.configure(state='disabled')
        elif error:
            self.report = CheckReport(unverified=1)
            self.report_dir = None
            self.save.configure(state='disabled')
            self.status.configure(text=error)
        else:
            self.report = report
            self.report_dir = directory
            text = (f'{len(report.findings)} incidencia(s) confirmada(s).' if report.findings
                    else 'Revisión terminada: no se confirmaron incidencias.')
            if report.unverified:
                text += f' {report.unverified} comprobación(es) sin completar; eso no confirma un error.'
            self.status.configure(text=text)
            self.save.configure(state='normal')
        self.tree.delete(*self.tree.get_children())
        for index, finding in enumerate(self.report.findings):
            self.tree.insert('', 'end', iid=str(index), values=(finding.path, finding.message))
        self.controls()

    def save_report(self):
        destination = filedialog.asksaveasfilename(parent=self.parent, title='Guardar revisión', defaultextension='.txt', initialfile='farol_revision.txt')
        if destination:
            try:
                Path(destination).write_text(self.report.text(), encoding='utf-8')
                self.status.configure(text='Informe guardado.')
            except OSError:
                self.status.configure(text='No se pudo guardar el informe en esa carpeta. Elige otra ubicación.')

    def restore_selected(self):
        finding = self.selected()
        if self.busy or not finding or not finding.recoverable or self.report_dir != Path(self.data_dir()) or not self.can_restore():
            return
        if not messagebox.askyesno('Restaurar respaldo',
                f'Restaurar {finding.path} desde su última copia válida guardada.\n\n'
                'El respaldo puede ser anterior al último cambio. Se conserva el archivo dañado y no se crean ni borran salas. ¿Continuar?', parent=self.parent):
            return
        if not self.can_restore():
            return
        self.repairing = True
        self.status.configure(text='Restaurando el respaldo seleccionado y comprobando los datos…')
        self._work(lambda directory: restore_backup(directory, finding))
