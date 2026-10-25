# Darwin Archipelago REMAKE

Reconstrucción limpia del bot de Discord para organizar, generar y alojar partidas de Archipelago.

Esta versión no parte de los parches históricos del bot. La capa de entrada/generación fue rehecha alrededor del flujo nativo de **Archipelago 0.6.8** incluido en `Archipelago/`. La carpeta incluida es el runtime completo usado por el generador, con sus archivos `data/`, parches binarios y recursos; Darwin no sustituye esa carpeta por el ZIP de código fuente de GitHub.

## Principio de generación

Darwin no implementa un generador alternativo y no corrige lógica de los worlds:

1. Cada YAML cargado se conserva en bytes y se coloca en un directorio `Players` aislado de la sesión.
2. Cada `.apworld` se conserva en bytes. Darwin solo inspecciona el ZIP por seguridad y obtiene metadatos cuando existen.
3. En el proceso hijo, los APWorld se exponen a Archipelago mediante su carpeta de usuario `worlds`.
4. Si un APWorld de la sesión reemplaza un juego incluido en core, Darwin oculta únicamente ese world builtin **en el proceso aislado de esa generación**. No edita el core ni el APWorld.
5. La generación ejecuta el `Generate.py` real de Archipelago 0.6.8.
6. Si un YAML/APWorld es incompatible o tiene lógica defectuosa, Archipelago falla y Darwin muestra el archivo/slot/world a revisar. No se aplican parches automáticos de reglas, fillers, locations ni items.

## APWorlds

La importación está diseñada para archivos comunitarios/release reales:

- adjunto `.apworld` o `.zip` en el hilo;
- `/apworld add`;
- `/apworld import-url` para archivo directo, GitHub `blob`, repositorio o Release;
- `/apworld import-local` desde `data/imports/`, incluyendo subcarpetas;
- si un Release ZIP contiene exactamente un `.apworld` ya construido, se extrae ese APWorld;
- no se compila un repositorio fuente de GitHub para convertirlo en APWorld;
- no se reempaqueta ni se renombra el contenido interno;
- si el asset externo tiene un nombre como `game-v2.apworld` pero su paquete interno válido es `game/`, Darwin lo presenta temporalmente a Archipelago como `game.apworld` sin modificar sus bytes;
- paquetes legacy que Archipelago 0.6.8 todavía puede aceptar no son rechazados por una regla inventada de Darwin.

Límites por defecto: 32 MB para adjunto directo de Discord y 512 MB para `import-url`/`import-local`. Son configurables en `.env`.

## YAMLs

- adjuntar `.yaml`/`.yml` en el hilo;
- `/seed add`;
- `/seed import-url` (también convierte URLs `github.com/.../blob/...` a raw);
- `/seed import-local` desde `data/imports/`;
- hasta 99 slots por defecto;
- Darwin hace una lectura ligera para mostrar nombre/juego y asociar el slot al usuario, pero `Generate.py` de Archipelago sigue siendo la autoridad final sobre las opciones.

## Funciones del bot

- creación de evento desde Discord con selector UTC, día, hora, duración y cupos;
- rechazo de fechas/horas pasadas según el UTC elegido;
- botón **Participar** que registra y añade al hilo;
- panel de preparación agrupado **por persona**, mostrando sus YAMLs, APWorlds y qué archivo falta; los juegos core se reconocen como YAML-only;
- generación local con barra de progreso;
- subida a `archipelago.gg` y creación de sala oficial;
- muestra servidor, enlace de sala y tracker oficial;
- botón **Configurar sala** con `hint_cost`, `location_check_points`, `release_mode`, `collect_mode`, `remaining_mode` y el interruptor del **Chiste sorpresa** dentro del mismo menú;
- `/hint` privado mediante un Text Client **temporal de un solo uso**;
- `/release` temporal; el organizador puede liberar cualquier slot y el participante solo los suyos;
- monitor de logs oficiales para Goal/Release;
- Goal: `🎯 ... ha realizado goal a ...`;
- Release: `🏖️ ... ha hecho un Sandy ...`;
- chiste sorpresa opcional, programado entre 5 y 30 minutos cuando el tiempo del evento lo permite;
- el ganador recibe un `LocationChecks` real, y Darwin informa ubicación, item y receptor solo después de confirmación del servidor;
- borrar el mensaje original de un YAML/APWorld elimina el archivo enlazado de la sesión mientras Darwin está conectado; antes de generar se reconcilian también borrados hechos mientras estuvo desconectado;
- importación y procesos auxiliares en UTF-8 para Windows;
- sin Observer, sin slot técnico, sin tracker personalizado y sin Text Client persistente;
- no hay botón de consola; `/console` queda disponible solo para el organizador.

## Instalación limpia en Windows

Descarga [Darwin organizado](https://github.com/kerionele2-cmd/Darwin-Archipelago/raw/refs/heads/main/actualizaciones/Darwin_organizado.zip) y extrae el ZIP en una carpeta nueva. Su primera capa contiene únicamente:

```text
INICIAR.bat
Darwin/
```

1. Necesitas **Python 3.12 de 64 bits** con su launcher de Windows y **Git** para la primera instalación de las dependencias oficiales.
2. Abre **INICIAR.bat**. Prepara las dependencias la primera vez y después abre Darwin Panel.
3. Si ya usabas el bot, apaga la copia anterior y pulsa **Importar instalación anterior**. Selecciona la carpeta donde estaba el programa, sin buscar archivos individuales. Se copian la configuración y los datos, incluido el permiso de propietario de las salas, y se ajustan las rutas de las seeds. La instalación anterior se conserva intacta; no se sobrescribe un destino que ya tenga datos o configuración activa.
4. Para una instalación nueva, introduce el token, los IDs y tu nombre en el formulario. También puedes editar esos datos con **Configuración** mientras el bot está apagado.
5. En Discord Developer Portal activa **Intención de contenido de mensajes** y en el panel pulsa **ENCENDER**.

La configuración, sesiones, generador y entorno quedan dentro de `Darwin/`. No muevas un entorno virtual antiguo a mano: el primer inicio prepara uno para esta instalación. No enciendas las dos copias a la vez. No publiques las carpetas de datos ni el archivo de configuración.

## Sesiones y archivos desde el panel

La pestaña **Sesiones** muestra las partidas abiertas, tanto en preparación como generadas o con sala creada. Al seleccionar una, aparecen sus YAML y APWorld, el jugador/juego y si su copia local está presente o falta. Se actualiza cada tres segundos sin importar los worlds ni leer los paquetes grandes. **Sala creada** indica que la sala está guardada; no confirma que el servidor remoto esté conectado. La pestaña **Registro** mantiene los mensajes de funcionamiento.

Los mensajes de Discord reciben **✅** cuando todos sus archivos compatibles se han aceptado y conservan una copia local. También se reparan marcas pendientes al reiniciar, sin volver a importar los APWorld ya guardados. Un mensaje con archivos rechazados o ausentes no se marca como completamente aceptado. Si Discord deniega la reacción, el registro indica los permisos que faltan; un fallo al refrescar el panel no impide marcar un archivo correctamente recibido.

## Permisos de Discord recomendados

- Ver canales
- Enviar mensajes
- Enviar mensajes en hilos
- Crear hilos públicos
- Gestionar hilos
- Leer historial de mensajes
- Añadir reacciones
- Adjuntar archivos
- Insertar enlaces
- Gestionar mensajes
- Usar comandos de aplicaciones

No necesita permiso de Administrador.

## Uso de archivos grandes

Copia un `.apworld`, `.zip`, `.yaml` o `.yml` a:

```text
data/imports/
```

Puede estar dentro de subcarpetas. Después usa `/apworld import-local` o `/seed import-local` y selecciónalo con autocompletado.

## Estado y caché

Cada sesión guarda su estado únicamente bajo `data/sessions/<guild-thread>/`. El paquete distribuido no incluye `data/`, `.env` ni `.venv`, así que una extracción nueva comienza limpia.

## Limpieza automática de sesiones

Mientras Darwin esté conectado, revisa las sesiones al arrancar y después cada minuto. Elimina los archivos locales de una sesión en estos casos:

- Discord confirma que su hilo fue eliminado. También escucha el evento de borrado de hilos. Un hilo archivado, ausente de la caché, inaccesible por permisos o un error de red no bastan para borrarla.
- El tracker oficial confirma el **100% de los checks de todos los jugadores y equipos**. Hacer goal, un release aislado o un contador de mensajes del registro no bastan. La actualización del tracker puede retrasar la limpieza.

La limpieza detiene las tareas de esa sesión y borra su carpeta completa: YAMLs, APWorlds, copias de trabajo, resultados y estado. **Este borrado local es permanente.** No borra el hilo de Discord, la sala alojada en `archipelago.gg`, las importaciones compartidas de `data/imports/` ni la configuración global. Tras limpiar una partida completada, Darwin deja de administrar esa sesión, aunque sus enlaces y mensajes anteriores permanezcan en Discord.

Si el tracker no responde o sus datos están incompletos, conserva la sesión y vuelve a comprobarla más tarde. Si un archivo bloqueado impide terminar el borrado, guarda un pequeño marcador en `data/.session-cleanup/` para reintentarlo incluso después de reiniciar. Si configuraste `DATA_DIR` para usar los datos de la instalación anterior, la limpieza se aplica a esa misma carpeta.

Para actualizar una instalación, apaga Darwin, sustituye el código conservando tu `.env`, `data/` y entorno virtual, y vuelve a encenderlo. No ejecutes las dos copias a la vez.

Las pruebas de esta función se ejecutan desde la carpeta principal con:

```bash
python -m unittest discover -s tests -v
```

## Recuperar la administración de una sala anterior

Las partidas conservan su sala al actualizar Darwin. Para que `/release`, `/console` y el monitor puedan administrarla, necesitan la sesión de propietario de Archipelago que creó esa sala. El token de Discord no sustituye ese permiso.

Si aparece un error de propietario, apaga Darwin y comprueba que `DATA_DIR` apunta a la carpeta de datos original. Conserva un respaldo antes de sustituir archivos. Esa carpeta debe contener `.archipelago-webhost-session.json`, además de `sessions/`. Si ya copiaste `data` completa, reinicia el bot: ese archivo se carga al arrancar.

Si el problema continúa, busca el archivo original en la instalación que creó esa sala. Si el navegador propietario todavía puede abrir su consola en Archipelago, puedes administrar la partida desde allí; la página `/session` del WebHost permite guardar o recuperar su identidad. Ese código, enlace y archivo son credenciales privadas: no los publiques ni los pegues en el chat.

Para comprobar qué carpeta se está usando y en qué salas se conserva el permiso, ejecuta `Diagnosticar_salas.bat` desde la carpeta del programa. El diagnóstico muestra la ruta activa, si existe un archivo válido de propietario y si las salas ofrecen la consola con ese permiso. No muestra tokens, cookies ni enlaces secretos; no envía comandos, no libera objetos ni crea salas. Un error de red se informa como permiso no confirmado.

No uses `/seed host` para recuperar permisos de una partida existente: crea otra sala y no transfiere el progreso de la anterior. Sin una credencial original válida no es posible recuperar sus permisos únicamente a partir del enlace de la sala o los archivos de la partida.
