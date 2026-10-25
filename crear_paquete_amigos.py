"""Crea un ZIP de Darwin listo para pasárselo a un amigo.

Uso (desde la carpeta del bot):
    crear_paquete_amigos.bat                      -> solo el programa (sin token, sin ROMs, sin datos)
    crear_paquete_amigos.bat --incluir-datos      -> además tus sesiones (YAMLs, APWorlds, estado), SIN ROMs

Nunca incluye: .env (tu token), .venv, ROMs de juegos comerciales, logs ni archivos temporales.
"""
from __future__ import annotations

import argparse
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ROM_EXTENSIONS = {
    ".z64", ".n64", ".v64", ".sfc", ".smc", ".nes", ".gb", ".gbc", ".gba", ".nds", ".3ds", ".iso", ".cia",
    ".gcm", ".wbfs", ".rvz", ".nsp", ".xci", ".gen", ".sms", ".gg", ".pce", ".a26",
}  # (no se incluyen .bin/.md: Archipelago los usa para sus propios datos y documentación)
SKIP_DIRS = {".venv", "venv", "__pycache__", ".git", ".idea", ".vscode", "node_modules"}
SKIP_SUFFIXES = {".pyc", ".pyo", ".log", ".tmp", ".part", ".zip", ".rar", ".7z"}
# Rutas (relativas a ROOT) que nunca se empaquetan.
SKIP_PATHS = {".env", "Archipelago/host.yaml", "Archipelago/output", "Archipelago/Players",
              "data/status_panel.json", "data/lobby_panel.json"}

README = """\
DARWIN ARCHIPELAGO - PARA ENCENDERLO EN TU PC
=============================================

Reglas de oro
- Solo UNA persona puede tener el bot encendido a la vez. Si intentas encenderlo y ya hay otro, se niega a
  arrancar y te avisa (y el canal del lobby muestra quién lo tiene encendido).
- Para apagarlo usa el botón APAGAR de Darwin Panel (o cierra su ventana): el lobby pasa a "APAGADO".
- Nunca compartas ni publiques tu .env: tiene el token del bot.

Primera vez (una sola vez por PC)
1. Instala Python 3.12 de 64 bits (python.org). Marca "Add python.exe to PATH" y deja el launcher "py".
2. Descomprime esta carpeta donde quieras (ruta corta, sin carpetas de sincronización si puedes evitarlo).
3. Doble clic en setup.bat y espera a que termine.
4. Copia .env.example como .env y rellena:
     DISCORD_TOKEN=   (te lo pasa el dueño del bot, por privado)
     DISCORD_GUILD_ID=  y  ARCHIPELAGO_LOBBY_CHANNEL_ID=   (igual que los del dueño)
     OPERATOR_NAME=   (tu nombre: sale en el panel "Lo tiene encendido ...")
5. Si el bot trae una carpeta data\\ con sesiones, déjala donde está. Si no, las partidas ya creadas
   no las conocerá este PC (el estado vive en data\\).
6. Algunos juegos necesitan tu propia ROM (por ejemplo OoT o DK64). No vienen incluidas: ponlas en las
   rutas que indica el dueño.

Cada vez que quieras encenderlo
- Doble clic en Darwin_Panel.bat: se abre una ventana con el botón ENCENDER (verde) y APAGAR (rojo).
  Cuando el indicador diga ENCENDIDO y el canal del lobby muestre 🟢, listo.
- Para apagarlo: botón APAGAR, o cierra la ventana (te pregunta). En ambos casos el lobby pasa a 🔴.
- (Alternativa sin ventana: start.bat, como siempre.)

Si dice que ya está encendido en otro PC
- Pídele al otro que lo apague (Ctrl+C / cerrar la ventana) y vuelve a probar. Si se cayó sin avisar,
  espera 3 minutos. Solo si estás SEGURO de que no hay otro: define DARWIN_FORCE_START=1 antes de start.bat.
"""


def skipped(rel: Path, include_data: bool) -> str | None:
    rel_posix = rel.as_posix()
    if any(part in SKIP_DIRS for part in rel.parts):
        return "carpeta excluida"
    if rel.suffix.lower() in ROM_EXTENSIONS:
        return "ROM / archivo de juego comercial"
    if rel.suffix.lower() in SKIP_SUFFIXES:
        return "temporal/log/comprimido"
    for blocked in SKIP_PATHS:
        if rel_posix == blocked or rel_posix.startswith(blocked + "/"):
            return "privado/local"
    if rel.parts and rel.parts[0] == "data":
        if not include_data:
            return "datos (usa --incluir-datos)"
        # data/sessions/<id>/runtime|out|logs se regeneran en cada generación
        if any(part in {"runtime", "out", "logs"} for part in rel.parts[2:]):
            return "se regenera"
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--incluir-datos", action="store_true", help="incluye data/ (sesiones) sin ROMs")
    ap.add_argument("--salida", default=str(ROOT.parent / "Darwin_para_amigos.zip"))
    args = ap.parse_args()

    out = Path(args.salida).resolve()
    count = total = 0
    roms: list[str] = []
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for path in sorted(ROOT.rglob("*")):
            if not path.is_file() or path.resolve() == out:
                continue
            rel = path.relative_to(ROOT)
            reason = skipped(rel, args.incluir_datos)
            if reason:
                if reason.startswith("ROM"):
                    roms.append(rel.as_posix())
                continue
            z.write(path, Path("Darwin_Archipelago") / rel)
            count += 1
            total += path.stat().st_size
        z.writestr("Darwin_Archipelago/LEEME_AMIGOS.txt", README)

    print(f"Paquete creado: {out}")
    print(f"  {count} archivos, {total / 1048576:.1f} MB sin comprimir ({out.stat().st_size / 1048576:.1f} MB zip)")
    print("  NO incluye: .env (token), .venv, logs", "" if args.incluir_datos else ", data/", sep="")
    if roms:
        print(f"  Se dejaron fuera {len(roms)} ROM(s) de juegos comerciales (cada quien pone la suya):")
        for r in roms[:8]:
            print("    -", r)
    print("\nSigue pendiente: pásale el token POR PRIVADO (no dentro del ZIP).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
