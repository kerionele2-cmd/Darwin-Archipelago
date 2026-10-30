"""Offline, staged native-generation benchmark. Never imports the Discord bot."""
from __future__ import annotations

import asyncio
import copy
import csv
from dataclasses import replace
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import platform
import re
import shutil
import time
import uuid

import yaml

from resource_usage import memory_sample


MAX_STRESS_SLOTS = 1000
DEFAULT_STAGES = '25,50,100,150,200,250'


def parse_stages(value: str) -> list[int]:
    pieces = value.replace(';', ',').split(',')
    if not 1 <= len(pieces) <= 20 or any(not piece.strip().isdigit() for piece in pieces):
        raise ValueError('Escribe hasta 20 etapas separadas por comas, por ejemplo 25,50,100,150,200.')
    stages = [int(piece.strip()) for piece in pieces]
    if stages != sorted(set(stages)) or not 1 <= stages[0] <= stages[-1] <= MAX_STRESS_SLOTS:
        raise ValueError(f'Las etapas deben subir sin repetirse, entre 1 y {MAX_STRESS_SLOTS} slots.')
    return stages


def write_json(path: Path, value: dict) -> None:
    temporary = path.with_suffix('.tmp')
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
        for attempt in range(6):
            try:
                temporary.replace(path)
                return
            except PermissionError:
                if attempt == 5:
                    raise
                # Windows can briefly deny rename while the panel or a virus
                # scanner is reading the previous report. Keep the old JSON
                # valid and retry instead of aborting an otherwise healthy run.
                time.sleep(.05)
    finally:
        temporary.unlink(missing_ok=True)


def create_run(data_dir: Path, key: str, stages: str, ram_percent: int, minutes: int) -> Path:
    counts = parse_stages(stages)
    if not 50 <= ram_percent <= 95 or not 1 <= minutes <= 120:
        raise ValueError('Usa un límite de RAM entre 50 y 95% y entre 1 y 120 minutos por etapa.')
    if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', key) is None:
        raise ValueError('Selecciona una sesión válida para la prueba.')
    directory = Path(data_dir).resolve()/'stress-tests'
    if directory.is_symlink() or directory.is_junction():
        raise ValueError('La carpeta de pruebas no puede ser un enlace.')
    directory.mkdir(parents=True, exist_ok=True)
    run = directory/(time.strftime('%Y%m%d-%H%M%S')+'-'+uuid.uuid4().hex[:8])
    run.mkdir(mode=0o700)
    write_json(run/'request.json', {'source_data_dir': str(Path(data_dir).resolve()), 'source_key': key,
                                  'stages': counts, 'ram_percent': ram_percent, 'seconds': minutes * 60})
    return run


def snapshot_inputs(data_dir: Path, key: str, destination: Path) -> tuple[list[dict], list[dict]]:
    """Read and copy inputs only; never construct a store pointing at real data."""
    from session_overview import read_session_snapshot
    session = data_dir/'sessions'/key
    for path in (data_dir, data_dir/'sessions', session, session/'state.json', session/'Players', session/'APWorlds'):
        if path.is_symlink() or path.is_junction():
            raise ValueError('La sesión o sus archivos no pueden estar en enlaces.')
    summary = next((row for row in read_session_snapshot(data_dir).sessions if row.key == key), None)
    if summary is None or not summary.yamls:
        raise ValueError('La sesión no contiene YAML legibles para usar como plantilla.')
    templates, worlds = [], []
    files = []
    for item in summary.files:
        name = item.stored_filename
        if not item.present or Path(name).name != name or any(char in name for char in ('/', '\\', ':')):
            raise ValueError(f'Falta o no es válido un archivo de la sesión: {item.filename}')
        path = session/('Players' if item.kind == 'YAML' else 'APWorlds')/name
        files.append((item, path))
    # Baseline + isolated session + runtime can require three copies. Keep
    # headroom on the drive before starting any of those copies.
    if shutil.disk_usage(destination).free < 3 * sum(path.stat().st_size for _, path in files) + 2**30:
        raise ValueError('No hay espacio libre suficiente para las copias temporales de la prueba y su margen de disco.')
    for item, path in files:
        name = item.stored_filename
        if item.kind == 'YAML':
            content = path.read_bytes()
            if item.sha256 and hashlib.sha256(content).hexdigest() != item.sha256:
                raise ValueError(f'El archivo cambió: {item.filename}. Actualiza la sesión antes de probar.')
            for document in yaml.safe_load_all(content.decode('utf-8-sig')):
                if document is None:
                    continue
                if not isinstance(document, dict):
                    raise ValueError(f'YAML inválido: {item.filename}')
                quantity = document.get('quantity', 1)
                if type(quantity) is not int or not 1 <= quantity <= MAX_STRESS_SLOTS or len(templates) + quantity > MAX_STRESS_SLOTS:
                    raise ValueError('La plantilla supera los 1000 slots o contiene quantity inválido.')
                document = copy.deepcopy(document)
                document.pop('quantity', None)
                templates.extend(copy.deepcopy(document) for _ in range(quantity))
        else:
            # Stream large APWorlds instead of loading their bytes into RAM.
            target = destination/name
            shutil.copyfile(path, target)
            if item.sha256:
                with target.open('rb') as stream:
                    digest = hashlib.file_digest(stream, 'sha256').hexdigest()
                if digest != item.sha256:
                    raise ValueError(f'El APWorld cambió: {item.filename}')
            worlds.append({'filename': name})
    if not templates:
        raise ValueError('La plantilla no contiene slots YAML.')
    return templates, worlds


async def stage_inputs(store, key: str, count: int, templates: list[dict], worlds: list[dict], baseline: Path) -> None:
    """Only copies change: unique names and quantity=1, same game options."""
    data = store._default()
    players, packages = store.players_dir(key), store.apworlds_dir(key)
    for index in range(count):
        document = copy.deepcopy(templates[index % len(templates)])
        slot = f'Stress{index+1:04}'
        document['name'] = slot
        name = f'{index+1:04}.yaml'
        content = yaml.safe_dump(document, allow_unicode=True, sort_keys=False).encode('utf-8')
        (players/name).write_bytes(content)
        game = document.get('game')
        games = [game] if isinstance(game, str) else list(game) if isinstance(game, dict) else []
        data['yamls'][name] = {'original_name': name, 'slots': [slot], 'games': games,
                               'document_count': 1, 'sha256': hashlib.sha256(content).hexdigest()}
    from ingest import inspect_apworld
    for item in worlds:
        name = item['filename']
        info = await asyncio.to_thread(inspect_apworld, name, (baseline/name).read_bytes(),
                                      max_uncompressed=store.config.max_apworld_uncompressed_bytes,
                                      max_files=store.config.max_apworld_files)
        shutil.copyfile(baseline/name, packages/name)
        data['apworlds'][name] = {'original_name': name, 'game': info.game, 'package_root': info.package_root,
                                 'sha256': info.sha256, 'world_version': info.world_version}
    store.save(key, data)


def save_report(run: Path, report: dict) -> None:
    buffer = io.StringIO(newline='')
    fields = ['slots', 'status', 'seconds', 'peak_ram_mb', 'minimum_available_mb', 'detail']
    writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction='ignore')
    writer.writeheader()
    for row in report['results']:
        safe = dict(row)
        text = str(safe.get('detail', ''))
        safe['detail'] = "'"+text if text.startswith(('=', '+', '-', '@')) else text
        writer.writerow(safe)
    temporary = run/'report.csv.tmp'
    try:
        temporary.write_text(buffer.getvalue(), encoding='utf-8-sig')
        temporary.replace(run/'report.csv')
        report.pop('csv_pending', None)
    except PermissionError:
        # Excel can lock a CSV for its entire lifetime on Windows. That must
        # not turn a healthy native generation into a failed stress test.
        report['csv_pending'] = True
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except PermissionError:
            pass
    write_json(run/'report.json', report)


async def run_suite(run: Path) -> dict:
    from config import Config
    from generation import GenerationEngine, GenerationError
    from storage import SessionStore

    request = json.loads((run/'request.json').read_text(encoding='utf-8'))
    stages = parse_stages(','.join(str(n) for n in request['stages']))
    ram_limit, seconds = int(request['ram_percent']), int(request['seconds'])
    if not 50 <= ram_limit <= 95 or not 60 <= seconds <= 7200:
        raise ValueError('Los límites de la prueba no son válidos.')
    key = request['source_key']
    if not isinstance(key, str) or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', key) is None:
        raise ValueError('La sesión elegida no es válida.')
    sample = memory_sample()
    report = {'status': 'running', 'started_at': time.time(),
              'system': {'ram_total_mb': round(sample.total/2**20), 'processor': platform.processor(),
                         'logical_cpus': os.cpu_count(), 'platform': platform.system(), 'python': platform.python_version()},
              'stages': stages, 'ram_limit_percent': ram_limit, 'seconds_per_stage': seconds,
              'results': [], 'largest_completed': 0, 'note': 'La mayor etapa completada no garantiza un máximo ni sirve para otras mezclas de juegos.'}
    if os.environ.get('DARWIN_STRESS_JOB_LIMIT_BYTES', '').isdigit():
        report['system']['windows_memory_budget_mb'] = round(int(os.environ['DARWIN_STRESS_JOB_LIMIT_BYTES'])/2**20)
    save_report(run, report)
    if sample.percent >= ram_limit:
        raise ValueError('La RAM del equipo ya supera el límite elegido. Cierra aplicaciones o ajusta el límite antes de iniciar.')
    config = replace(Config.from_env(), data_dir=run/'work', max_players=max(stages),
                     archipelago_auto_host=False, max_generation_result_bytes=2**63-1,
                     generation_timeout_seconds=seconds)
    store = SessionStore(config)
    engine = GenerationEngine(config, store)
    baseline = run/'baseline'
    baseline.mkdir()
    try:
        templates, worlds = await asyncio.to_thread(snapshot_inputs, Path(request['source_data_dir']), key, baseline)
    except BaseException:
        shutil.rmtree(baseline, ignore_errors=True)
        raise
    report.update(template_slots=len(templates), apworlds=len(worlds))
    report['game_candidates'] = sorted({str(game) for document in templates
        for game in ([document['game']] if isinstance(document.get('game'), str)
                     else document.get('game', {}) if isinstance(document.get('game'), dict) else [])})
    logging.basicConfig(level=logging.INFO, format='%(message)s')
    print('Darwin listo · prueba de estrés local, sin conexión a Discord ni creación de salas.', flush=True)
    try:
        for count in stages:
            sample = memory_sample()
            stage_key = f'stress-{count}'
            row = {'slots': count, 'status': 'running', 'seconds': 0, 'peak_ram_mb': round(sample.process_rss/2**20, 1),
                   'minimum_available_mb': round(sample.available/2**20, 1), 'detail': ''}
            report['results'].append(row)
            save_report(run, report)
            started, reason = time.monotonic(), ''
            task = None
            try:
                await stage_inputs(store, stage_key, count, templates, worlds, baseline)
                async def progress(percent, label):
                    print(f'PRUEBA {count} slots · {percent}% · {label}', flush=True)
                task = asyncio.create_task(engine.generate(stage_key, seed=83171, spoiler=False, progress=progress))
                # Let the engine register its cancellation event before a RAM,
                # time or Stop guard can ask it to stop. Cancelling before its
                # first turn would otherwise be a no-op.
                await asyncio.sleep(0)
                while not task.done():
                    sample = memory_sample()
                    row['peak_ram_mb'] = max(row['peak_ram_mb'], round(sample.process_rss/2**20, 1))
                    row['minimum_available_mb'] = min(row['minimum_available_mb'], round(sample.available/2**20, 1))
                    row['seconds'] = round(time.monotonic()-started, 2)
                    save_report(run, report)
                    if not reason:
                        if (run/'stop.request').exists():
                            reason = 'cancelled'
                        elif sample.percent >= ram_limit:
                            reason = 'memory_limit'
                        elif shutil.disk_usage(run).free < 2**30:
                            reason = 'disk_limit'
                        elif time.monotonic()-started >= seconds:
                            reason = 'timeout'
                        if reason:
                            await engine.cancel(stage_key)
                    await asyncio.wait({task}, timeout=.3)
                result = await task
                if reason:
                    row['status'] = reason
                else:
                    row['status'] = 'ok'
                    report['largest_completed'] = count
                    print(f'ETAPA COMPLETA: {count} slots; {result.elapsed_seconds:.1f} s.', flush=True)
            except GenerationError as exc:
                row['status'] = reason or 'generation_error'
                row['detail'] = str(exc)[:2000]
                log = store.generation_log_path(stage_key)
                if log.is_file():
                    shutil.copyfile(log, run/f'{count}-generation.log')
                    with log.open('rb') as stream:
                        stream.seek(max(0, log.stat().st_size - 64000))
                        tail = stream.read()
                    if not reason and any(marker in tail for marker in (b'MemoryError', b'std::bad_alloc', b'Cannot allocate memory')):
                        row['status'] = 'memory_limit'
                        row['detail'] = 'El generador no pudo reservar más memoria. Revisa el presupuesto y la RAM libre del informe.'
            except Exception as exc:
                row['status'] = 'error'
                row['detail'] = str(exc)[:2000]
                report['status'] = 'error'
                raise
            finally:
                if reason:
                    row['detail'] = {
                        'memory_limit': f'La RAM total usada alcanzó el límite elegido de {ram_limit}%.',
                        'disk_limit': 'Queda menos de 1 GB libre en el disco de la prueba.',
                        'timeout': f'La etapa alcanzó el límite elegido de {seconds // 60} minutos.',
                        'cancelled': 'La prueba recibió una solicitud para detenerse.',
                    }[reason]
                row['seconds'] = round(time.monotonic()-started, 2)
                save_report(run, report)
                if task is not None and not task.done():
                    await engine.cancel(stage_key)
                    await asyncio.gather(task, return_exceptions=True)
                # Release staged copies, archives and runtimes after every
                # stage. Reports/logs remain; real sessions stay untouched.
                await asyncio.to_thread(shutil.rmtree, store.session_dir(stage_key), True)
                store._cache.pop(stage_key, None)
            if row['status'] != 'ok' or (run/'stop.request').exists():
                report['status'] = row['status'] if row['status'] != 'ok' else 'cancelled'
                break
        else:
            report['status'] = 'completed'
    finally:
        shutil.rmtree(baseline, ignore_errors=True)
        save_report(run, report)
    print(f"Prueba terminada: {report['status']}. Mayor etapa completada: {report['largest_completed']} slots.", flush=True)
    return report


def main() -> int:
    if not os.environ.get('DARWIN_MANAGED_INSTANCE_ID'):
        print('Inicia la prueba desde la pestaña Prueba de estrés del panel de Darwin.', flush=True)
        return 1
    run = Path(os.environ['DATA_DIR']).resolve()
    try:
        report = asyncio.run(run_suite(run))
        return 0 if report['status'] == 'completed' else 2
    except Exception as exc:
        # Reports never include the environment, Discord token or owner cookie.
        try:
            existing = json.loads((run/'report.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            existing = {'results': [], 'largest_completed': 0}
        existing.update(status='error', error=str(exc)[:2000])
        save_report(run, existing)
        print(f'La prueba no pudo completarse: {exc}', flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
