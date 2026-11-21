# Farol Archipelago REMAKE

Reconstrucción limpia del bot de Discord para organizar, generar y alojar partidas de Archipelago.

Esta versión no parte de los parches históricos del bot. La capa de entrada/generación fue rehecha alrededor del flujo nativo de **Archipelago 0.6.8** incluido en `Archipelago/`. La carpeta incluida es el runtime completo usado por el generador, con sus archivos `data/`, parches binarios y recursos; Farol no sustituye esa carpeta por el ZIP de código fuente de GitHub.

## Principio de generación

Farol no implementa un generador alternativo y no corrige lógica de los worlds:

1. Cada YAML cargado se conserva en bytes y se coloca en un directorio `Players` aislado de la sesión.
2. Cada `.apworld` se conserva en bytes. Farol solo inspecciona el ZIP por seguridad y obtiene metadatos cuando existen.
3. En el proceso hijo, los APWorld se exponen a Archipelago mediante su carpeta de usuario `worlds`.
4. Si un APWorld de la sesión reemplaza un juego incluido en core, Farol oculta únicamente ese world builtin **en el proceso aislado de esa generación**. No edita el core ni el APWorld.
5. La generación ejecuta el `Generate.py` real de Archipelago 0.6.8.
6. Si un YAML/APWorld es incompatible o tiene lógica defectuosa, Archipelago falla y Farol muestra el archivo/slot/world a revisar. No se aplican parches automáticos de reglas, fillers, locations ni items.

El proceso generador usa optimización de Python de nivel 1, igual que los módulos compilados de la distribución oficial de Archipelago (`build_exe.optimize = 1`). Esto evita activar comprobaciones de depuración del código fuente que el ejecutable oficial no incluye. El registro muestra `DARWIN_INFO:python_optimize=1`. El cambio se limita a ese proceso; no elimina las validaciones de entrada de Farol ni modifica el core, los YAML o los APWorld.

## APWorlds

La importación está diseñada para archivos comunitarios/release reales:

- adjunto `.apworld` o `.zip` en el hilo;
- `/apworld add`;
- `/apworld import-url` para archivo directo, GitHub `blob`, repositorio o Release;
- `/apworld import-local` desde `data/imports/`, incluyendo subcarpetas;
- si un Release ZIP contiene exactamente un `.apworld` ya construido, se extrae ese APWorld;
- no se compila un repositorio fuente de GitHub para convertirlo en APWorld;
- no se reempaqueta ni se renombra el contenido interno;
- si el asset externo tiene un nombre como `game-v2.apworld` pero su paquete interno válido es `game/`, Farol lo presenta temporalmente a Archipelago como `game.apworld` sin modificar sus bytes;
- paquetes legacy que Archipelago 0.6.8 todavía puede aceptar no son rechazados por una regla inventada de Farol.

Límites por defecto: 32 MB para adjunto directo de Discord y 512 MB para `import-url`/`import-local`. Son configurables en `.env`.

## YAMLs

- adjuntar `.yaml`/`.yml` en el hilo;
- `/seed add`;
- `/seed import-url` (también convierte URLs `github.com/.../blob/...` a raw);
- `/seed import-local` desde `data/imports/`;
- hasta 99 slots por defecto;
- Farol hace una lectura ligera para mostrar nombre/juego y asociar el slot al usuario, pero `Generate.py` de Archipelago sigue siendo la autoridad final sobre las opciones.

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
- el ganador recibe un `LocationChecks` real, y Farol informa ubicación, item y receptor solo después de confirmación del servidor;
- borrar el mensaje original de un YAML/APWorld elimina el archivo enlazado de la sesión mientras Farol está conectado; antes de generar se reconcilian también borrados hechos mientras estuvo desconectado;
- importación y procesos auxiliares en UTF-8 para Windows;
- sin Observer, sin slot técnico, sin tracker personalizado y sin Text Client persistente;
- no hay botón de consola; `/console` queda disponible solo para el organizador.

## Hora de las partidas

En el formulario de creación, **Hora local (24 h o AM/PM)** acepta tanto `14:00` como `2:00pm`, `2:00 PM` o `2:00 p. m.`. Todos representan la misma hora en la zona UTC seleccionada. `12am` es medianoche (`00:00`) y `12pm` es mediodía (`12:00`). Sin AM/PM se interpreta el formato de 24 horas. Se siguen rechazando fechas pasadas y horas contradictorias como `14:00pm`.

## Instalación limpia en Windows

Descarga [Farol organizado](https://github.com/kerionele2-cmd/Darwin-Archipelago/raw/refs/heads/main/actualizaciones/Farol_organizado.zip) y extrae el ZIP en una carpeta nueva. Su primera capa contiene únicamente:

```text
Farol.exe
Farol/
```

1. Necesitas **Python 3.12 de 64 bits** con su launcher de Windows y **Git** para la primera instalación de las dependencias oficiales.
2. Abre **Farol.exe**. Prepara las dependencias la primera vez y después abre Farol Panel.
3. Si ya usabas el bot, apaga la copia anterior y pulsa **Importar instalación anterior**. Selecciona la carpeta donde estaba el programa, sin buscar archivos individuales. Se copian la configuración y los datos, incluido el permiso de propietario de las salas, y se ajustan las rutas de las seeds. La instalación anterior se conserva intacta; no se sobrescribe un destino que ya tenga datos o configuración activa.
4. Para una instalación nueva, introduce el token, los IDs y tu nombre en el formulario. También puedes editar esos datos con **Configuración** mientras el bot está apagado.
5. En Discord Developer Portal activa **Intención de contenido de mensajes** y en el panel pulsa **ENCENDER**.

La configuración, sesiones, generador y entorno quedan dentro de `Farol/`. No muevas un entorno virtual antiguo a mano: el primer inicio prepara uno para esta instalación. No enciendas las dos copias a la vez. No publiques las carpetas de datos ni el archivo de configuración.

Desde **1.6.0**, el programa se llama **Farol** y utiliza el icono del farol con el símbolo de Archipelago. El panel, la configuración, la consola, los avisos de Discord y las actualizaciones muestran el nuevo nombre.

El panel y el bot comparten **Farol** en Windows: el mismo ejecutable `FarolArchipelago.exe`, descripción, icono e identidad de aplicación. El número entre paréntesis del Administrador de tareas cuenta los procesos internos. Se prepara una copia privada dentro de `.venv/.farol-host-…/`, conservando Python y el entorno originales. Las copias se verifican y cada versión usa su propia carpeta. Si Windows impide prepararlas, el programa puede continuar con Python. Cerrar el panel sigue apagando el bot y sus tareas.

### Bienvenida sin consola

Desde **1.6.2**, la bienvenida permanece visible **al menos dos segundos** y continúa abierta si la preparación tarda más. Muestra el farol, **Bienvenido, tu nombre** y **Farol se está iniciando...**, usando el nombre de operador guardado. Después abre el panel; el bot se enciende con **ENCENDER**. Cerrar la bienvenida cancela el arranque incluso cuando la preparación ya terminó.

Desde **1.6.3**, el acceso principal es **Farol.exe**, una aplicación de Windows con el icono del farol. Se abre directamente con doble clic, sin depender de la asociación de archivos `.vbs` ni abrir CMD.

Al actualizar y abrir el panel en Windows, Farol prepara **Farol.exe** en la primera capa y guarda los antiguos **INICIAR.vbs** e **INICIAR.bat** reconocidos dentro de `inicio_anterior/`, en la carpeta del programa. Así queda un solo acceso visible. El respaldo conserva los bytes originales; las carpetas de partidas, permisos, configuración y Python se mantienen en su sitio. El acceso conserva la instalación que se estaba usando, incluso si hay carpetas Farol y Darwin a la vez.

Los accesos personalizados y las copias de desarrollo con Git se conservan sin reorganizar. En esas copias también puedes abrir **Farol.exe**. Los scripts antiguos se conservan como compatibilidad dentro de `Farol/` o en el respaldo.

La preparación sigue respondiendo y sus procesos se detienen al cancelar. Los errores aparecen en una ventana y guardan un registro local en `.updates/startup.log`. Los comandos de preparación y los arranques del panel usan las opciones de Windows que evitan ventanas de consola.

### Discord y superposición

El nombre propio `FarolArchipelago.exe` evita la coincidencia anterior de `darwin.exe` con el juego **Darwin Project**. Farol no registra juegos en el cliente de Discord, no utiliza Rich Presence ni habilita la superposición. Discord decide qué procesos detecta; el programa no puede garantizar que el cliente nunca lo reconozca.

Si agregaste el programa manualmente, entra en **Discord → Ajustes de usuario → Juegos registrados**, desactiva su superposición y elimina la entrada que añadiste. La opción general está en **Superposición de juego**. La visibilidad de actividad es una preferencia independiente de Discord.

El nombre de la cuenta del bot y de su aplicación en Discord se cambia desde [Discord Developer Portal](https://discord.com/developers/applications): selecciona la aplicación y actualiza su nombre e icono. La actualización local no cambia ese perfil automáticamente.

### Actualizar una instalación anterior

En **Actualizaciones → Buscar ahora**, descarga la versión nueva, apaga el bot y pulsa **Instalar y abrir el panel**. Se mantienen las partidas, YAML/APWorld, salas, permisos, `.env`, `data` y el entorno instalado. La carpeta existente puede seguir llamándose `Darwin`; no necesitas renombrarla ni mover sus datos. `Farol.exe` admite instalaciones dentro de `Farol`, de `Darwin` y con archivos sueltos.

Si Windows te pide elegir una aplicación para abrir `.vbs`, descarga el [acceso Farol.exe](https://github.com/kerionele2-cmd/Darwin-Archipelago/raw/refs/heads/main/actualizaciones/Farol_acceso_1.6.3.zip). Extrae `Farol.exe` junto a tu acceso antiguo y ábrelo. Funciona con la instalación existente y lee la selección de carpeta del acceso anterior sin ejecutarlo. Después puedes instalar 1.6.3 desde el panel para respaldar los accesos antiguos.

Para reemplazar archivos a mano, descarga [Farol 1.6.6](https://github.com/kerionele2-cmd/Darwin-Archipelago/raw/refs/heads/main/actualizaciones/Farol_guardado_windows_1.6.6.zip). Apaga el bot y cierra el panel. Copia **el contenido** de `Farol` del ZIP sobre tu carpeta actual, junto a `bot.py`, aceptando reemplazar. Si ya tienes `Farol.exe`, conserva ese acceso: se actualiza al abrir el panel y mantiene seleccionada tu instalación. Si aún usas `INICIAR.vbs` o `INICIAR.bat`, copia el `Farol.exe` incluido junto a ese acceso. Conserva tus archivos privados. Si tu carpeta aún se llama `Darwin`, copia ahí el contenido; evita crear otra instalación vacía dentro de ella.

Los nombres internos de algunos módulos, variables, botones persistentes y paquetes automáticos se conservan para que las versiones anteriores puedan actualizarse y las partidas sigan funcionando. El repositorio conserva su dirección de GitHub. No se recupera la prueba de estrés.

### Encendido del bot

Al pulsar **ENCENDER**, Farol reutiliza el índice de juegos locales de `data/builtin_games.json` mientras los módulos y manifiestos de Archipelago no cambien. Si cambian, faltan los datos guardados o el archivo está dañado, reconstruye el índice sin importar los juegos. El primer encendido después de instalar esta mejora prepara esos datos.

El registro confirmado de comandos se guarda en `data/discord_commands.json`. Los arranques siguientes omiten la petición de registro si los comandos, la aplicación y el servidor siguen iguales. Un cambio de opciones, descripciones o ámbito fuerza su actualización; también se renueva después de siete días. Se mantiene la comprobación del panel de estado que impide encender dos copias. **CMD / Consola** muestra cuánto tarda el catálogo y el tiempo hasta que Farol está listo; la conexión a Discord depende también de la red y del servicio.

## Actualizaciones desde el panel

Abre **Actualizaciones → Conectar GitHub**. El repositorio es privado: necesitas una cuenta de GitHub con acceso y **Git para Windows con Git Credential Manager** instalado. Completa el inicio de sesión en el navegador si se solicita. Git guarda el acceso en este PC; no necesitas copiar ni compartir tokens. Esta conexión se hace una vez mientras el acceso siga siendo válido.

Si al pulsar **Conectar GitHub** no se abre ninguna ventana, desde 1.5.3 Farol busca Git también en las carpetas habituales de Windows y utiliza Git Credential Manager si está instalado pero no figura como gestor de acceso. El inicio de sesión solicitado desde el panel usa el navegador; las búsquedas automáticas se mantienen sin interacción. El aviso distingue entre Git ausente, gestor ausente, cancelación, fallo de red y cuenta sin acceso al repositorio. Si falta Git o su gestor, instala [Git para Windows](https://git-scm.com/download/win) incluyendo **Git Credential Manager**. Para reparar una copia que todavía muestra el aviso genérico, usa primero el [ZIP manual de conexión](https://github.com/kerionele2-cmd/Darwin-Archipelago/raw/refs/heads/main/actualizaciones/conexion_github_1.5.3.zip), con el bot y el panel cerrados.

La opción **Buscar y descargar actualizaciones automáticamente** está activada por defecto. Farol busca al abrir el panel y después cada hora. Descarga las versiones nuevas en segundo plano y las instala la próxima vez que abras **Farol.exe**, cuando el panel y el bot estén cerrados. Una descarga no apaga el bot ni interrumpe una generación. Después de instalar, el panel se abre con Farol apagado; tú decides cuándo encenderlo.

También puedes pulsar **Buscar ahora** y, cuando haya una versión descargada y el bot esté apagado, **Instalar y abrir el panel**. Si desactivas la opción automática, las búsquedas y la instalación desde esos botones siguen disponibles.

Las actualizaciones conservan `.env`, `data/`, los YAML y APWorld guardados, `permisos_discord.json`, `.venv/` y todo `Archipelago/`. Se comprueba la integridad del paquete antes de instalarlo y se conserva un respaldo del código anterior. Si se interrumpe una instalación, el siguiente inicio comprueba su estado antes de abrir el panel. Las preferencias, descargas y respaldos del actualizador se guardan en `Farol/.updates/`; esa carpeta no contiene el acceso de GitHub.

Desde 1.4.2, un fallo de instalación muestra un aviso y conserva su motivo visible en **Actualizaciones**, aunque la siguiente búsqueda vuelva a descargar la versión nueva. Se comprueba la versión instalada antes de dar por terminado el reinicio. Si la instalación está ocupada, el instalador no abre un segundo panel ni interrumpe el bot.

Si una copia 1.4.0 o 1.4.1 en Windows vuelve a abrirse con la misma versión después de instalar, reemplaza sus archivos una vez con el [ZIP manual actualizado](https://github.com/kerionele2-cmd/Darwin-Archipelago/raw/refs/heads/main/actualizaciones/actualizaciones_automaticas.zip), con el bot y el panel cerrados. Esas versiones intentaban sincronizar un respaldo abierto solo para lectura; Windows requiere un archivo abierto para escritura para esa operación. La reparación conserva los datos y permite instalar automáticamente las versiones siguientes.

Este mecanismo actualiza el código de Farol. Si una versión necesita cambiar Python, las dependencias o el runtime de Archipelago, el panel indicará que debes usar la instalación completa. Un fallo de conexión permite seguir usando la versión instalada y volver a buscar más tarde.

### Publicar una versión nueva

El código del acceso nativo está en `desktop/windows_entry.c`. Para reconstruirlo, usa Windows con las herramientas de compilación C++ de Visual Studio, el SDK de Windows y Python 3.12, y ejecuta `./desktop/build_entry.ps1` en PowerShell. Genera `Farol.exe` y `launcher_assets.py`, que permite instalar el acceso desde las actualizaciones de código. El flujo `windows-host.yml` compila y prueba los accesos en Windows antes de guardar ambos archivos como artefacto. Los usuarios descargan el ejecutable preparado.

Desde el repositorio de desarrollo, actualiza el número de `VERSION.txt` y ejecuta con Python 3.12:

```bash
python publicar_actualizacion.py --notas "Descripción breve de los cambios de esta versión"
```

El comando prepara un ZIP con los módulos de Farol, un ZIP para la primera actualización manual y `actualizaciones/update.json`. No incluye la configuración privada, las sesiones, el entorno virtual ni Archipelago. El paquete automático lleva la versión y parte de su SHA-256 en el nombre; conserva los paquetes ya publicados sin modificarlos.

Confirma y publica juntos el código, `actualizaciones/update.json`, el paquete correspondiente dentro de `actualizaciones/paquetes/` y `actualizaciones/actualizaciones_automaticas.zip` en la rama `main`. El manifiesto solo debe anunciar un paquete ya completo. Si cambias las dependencias, Python o Archipelago, prepara también una distribución completa para las instalaciones que no sean compatibles con la actualización de código.

La herramienta de prueba de estrés se retiró en 1.5.6. El panel ofrece **Sesiones**, **CMD / Consola**, **Actualizaciones** y **Protección**. Los informes antiguos que se hubieran guardado en `data/stress-tests/` se conservan como datos del usuario.

## Protección y revisión local

Desde **1.6.4**, los cambios de sesión, los datos de las salas y el permiso de propietario se escriben primero en un archivo temporal privado, se sincronizan a disco y se reemplazan de forma atómica. Se mantiene un respaldo local por archivo (`.backup`), renovado después de guardar correctamente. No se acumulan copias por cada cambio. Los datos válidos de instalaciones anteriores reciben su primer respaldo cuando el bot los carga, sin reescribir sus archivos. Una actualización no recupera por sí sola información que ya se hubiera perdido antes.

Si un estado guardado no se puede leer, Farol conserva sus archivos. No lo reemplaza por una sesión vacía ni interpreta una sala ilegible como autorización para crear otra. Una copia de respaldo no se restaura automáticamente: puede ser anterior al último cambio.

La pestaña **Protección → Comprobar ahora** revisa los metadatos y compara los YAML/APWorld con sus huellas guardadas, sin cargar sus juegos ni conectarse a Discord o Archipelago. La lectura se hace en segundo plano y no cambia los archivos. Una sospecha se vuelve a comprobar antes de mostrarla; un acceso denegado o un archivo que está cambiando queda como comprobación **sin completar**, sin anunciar corrupción. La revisión no abre ventanas de aviso, no envía mensajes a Discord y no se ejecuta periódicamente. Una generación lenta, un proceso silencioso o un fallo de red no son pruebas de corrupción.

**Guardar informe** exporta el resultado local, con las rutas relativas y los problemas confirmados. No incluye tokens, cookies ni contenido de configuración. Si se confirma que falta un archivo de metadatos o que no contiene datos válidos y existe un respaldo válido, selecciona la fila y pulsa **Restaurar respaldo seleccionado**. Requiere el bot apagado y una confirmación; vuelve a comprobar los archivos antes de escribir y conserva el original dañado en `.damaged`. Durante esa operación se bloquean el encendido, la configuración y la instalación de actualizaciones. Para un YAML/APWorld ausente o modificado, vuelve a subir el archivo correcto; restaurar metadatos no recupera sus bytes.

Al preparar una generación se verifica cada copia mientras se escribe, sin una lectura extra de los archivos correctos. Una diferencia de huella se comprueba otra vez antes de rechazarla. Si falta un archivo o no coincide, el ZIP anterior se conserva. Los cambios de archivos y sus asignaciones se bloquean mientras el generador los utiliza y durante la subida de la seed. Cancelar la preparación espera a que termine su copia antes de desbloquear la sesión. Esto también protege las acciones que ya estaban descargando un adjunto cuando empezó la generación.

Desde **1.6.6**, el guardado reintenta brevemente los bloqueos de acceso o uso compartido de Windows antes de darlo por fallido. Las lecturas de metadatos cierran el archivo antes de interpretar JSON o actualizar la interfaz. Los reintentos son limitados: si el bloqueo persiste, el estado anterior se conserva y el archivo afectado no recibe un ✅ de aceptación. No se reintentan como bloqueos errores distintos, como un disco lleno.

Si un YAML/APWorld llegó a copiarse pero no pudo registrarse en `state.json`, **Revisar archivos** puede retomar el registro de esa copia idéntica sin generar otro nombre ni confundirla con un archivo ya aceptado. Los reenviados guardan su asignación inicial **sin asignar** en la misma escritura que registra el archivo, evitando un segundo guardado para quitar el propietario. Un fallo al guardar únicamente el cursor del historial no invalida los archivos cuyo registro sí se completó. Los avisos de acceso que se publican en Discord no muestran rutas personales del PC.

## Administrador de Farol

Una cuenta puede tener los mismos permisos que el organizador en todas las partidas, aunque las haya creado otra persona. Con el bot apagado, abre **Configuración**, pega su ID numérico en **Tu ID de Discord (administrador)**, guarda y enciende Farol. El panel guarda ese permiso en `permisos_discord.json`, dentro de la carpeta Farol. Vacía el campo y guarda para desactivar el acceso.

El archivo de permisos tiene prioridad sobre las variables del proceso y `.env`, de modo que una variable antigua no anule lo guardado en el panel. Si no existe, se conserva la compatibilidad con `DISCORD_ADMIN_USER_ID` en `.env`. Un ZIP personalizado puede incluir el archivo con la cuenta ya configurada; reemplazarlo cambia explícitamente la cuenta administradora sin reemplazar `.env` ni los datos de las partidas.

Esa cuenta puede generar y detener partidas, configurar y administrar sus salas, asignar o eliminar archivos, gestionar participantes, cerrar sesiones y hacer release de cualquier slot. Cada partida conserva su creador y sus participantes originales. Los demás usuarios mantienen sus permisos habituales. Los hints siguen limitados a los slots propios, igual que para el organizador.

Para copiar el ID: Discord → **Ajustes de usuario → Avanzado → Modo desarrollador**; después, clic derecho en el perfil → **Copiar ID de usuario**. El acceso depende del número de cuenta y se aplica también a las sesiones ya guardadas al reiniciar Farol.

## Cierre del panel

Cerrar la ventana apaga Farol automáticamente. También se detiene cuando termina el bucle de la ventana por un error. El panel conserva una conexión privada con un proceso auxiliar: si finalizas el panel desde el Administrador de tareas, ese auxiliar detecta el cierre, pide apagar el bot y termina sus procesos si no responde. En Windows, el bot y sus generaciones quedan en un grupo del sistema que se cierra también si finalizas el auxiliar. Solo afecta a los procesos de esa ejecución; no finaliza otras aplicaciones Python.

El apagado conserva las partidas y los archivos. Después de detener el bot se intenta marcar su estado como **APAGADO** en Discord, comprobando que el mensaje todavía pertenezca a esa ejecución. Si se corta la luz o no hay conexión, el equipo no puede actualizar ese mensaje; la hora de última señal permite reconocer que quedó antiguo. El supervisor no enciende ni reinicia el bot automáticamente.

## Sesiones y archivos desde el panel

La pestaña **Sesiones** muestra las partidas en preparación, generadas, con sala creada y cerradas. Al seleccionar una, aparecen sus YAML y APWorld, el jugador/juego y si su copia local está presente o falta. Se actualiza cada tres segundos sin cargar los worlds ni leer los paquetes grandes. **Sala creada** indica que la sala está guardada; no confirma que el servidor remoto esté conectado.

Los botones inferiores aparecen en este orden: **Eliminar sesión seleccionada**, **Eliminar archivo seleccionado** y **Volver a preparación**. Cuando están disponibles se resaltan en rojo, naranja y azul, respectivamente, con texto blanco en negrita. Las acciones no disponibles se muestran en gris; para habilitarlas, enciende el bot y selecciona la sesión o el archivo correspondiente.

Para descartar una generación y conservar sus archivos, enciende el bot, selecciona la partida y pulsa **Volver a preparación**. Tras confirmar, se borran la seed local, el runtime temporal, los diagnósticos, el catálogo de hints, el progreso y los datos de sala de esa sesión. Se mantienen los mismos YAML/APWorld, asignaciones, participantes y ajustes. Se detienen su monitor y lector de hints, se retiran los avisos de sala del bot en el hilo y se actualizan la tarjeta original y el panel a preparación. Los mensajes de archivos se conservan con sus marcas. Si el hilo estaba archivado, se intenta reabrirlo. Una generación o subida en curso debe terminar o detenerse antes de usar esta opción.

**Volver a preparación no borra la sala remota de archipelago.gg**, cuyo servicio no ofrece una operación de borrado en la API utilizada. Farol elimina su vínculo y deja de gestionarla. El diálogo lo indica antes de confirmar. Si Discord deniega retirar avisos o actualizar mensajes, el panel informa de ello; los archivos de entrada siguen conservados. Los resultados se borran únicamente dentro de la carpeta de esta sesión, sin seguir una antigua ruta de ZIP hacia una carpeta externa.

Con Farol encendido puedes seleccionar un archivo y pulsar **Eliminar archivo seleccionado**, o seleccionar una partida y usar **Eliminar sesión seleccionada**. Ambos piden confirmación y esperan el resultado del bot. Para retirar un archivo durante una generación, detenla primero. Eliminar una sesión detiene sus tareas y borra sus archivos y resultados locales; Farol deja de gestionarla. **El hilo de Discord y la sala alojada en Archipelago se conservan**. Retirar un archivo de una partida generada tampoco modifica la seed ya alojada; necesitarás generar otra para aplicar el cambio.

La pestaña **CMD / Consola** muestra la salida del bot y del generador en directo. Incluye botones para copiar, guardar o limpiar la vista. Se conserva una cantidad limitada de líneas para controlar el uso de memoria; limpiar la vista no borra archivos ni detiene el bot.

Los mensajes de Discord reciben **✅** cuando todos sus archivos compatibles se han aceptado y conservan una copia local. También se reparan marcas pendientes al reiniciar, sin volver a importar los APWorld ya guardados. Un mensaje con archivos rechazados o ausentes no se marca como completamente aceptado. Si Discord deniega la reacción, el registro indica los permisos que faltan; un fallo al refrescar el panel no impide marcar un archivo correctamente recibido.

Si una persona envió sus archivos y sigue apareciendo como incompleta, el organizador puede pulsar **Revisar archivos** o usar **`/seed sync`** dentro del hilo. Se revisan también mensajes antiguos que hayan quedado sin detectar, aunque el bot ya haya procesado mensajes posteriores. Los archivos conocidos se comprueban por sus datos guardados sin descargar otra vez sus APWorld. Al arrancar y antes de generar se hace esta revisión para las partidas que aún están en preparación. Si un archivo ya está asignado a otra persona o quedó sin asignar, usa **Asignar archivos** para seleccionar su propietario real.

Desde **1.6.5**, una lista grande de archivos de una sola persona se divide también entre varios campos del mensaje. Se respetan los límites de 1024 caracteres por campo y el presupuesto total de Discord, incluyendo emojis. Si el detalle no cabe, el mensaje indica que puedes consultar todos los archivos en **Sesiones**. Esto solo abrevia la presentación: los archivos y los juegos de cada YAML siguen completos en la sesión. Corrige el error `50035: fields.1.value: Must be 1024 or fewer in length`, que rechazaba las ediciones y dejaba el panel mostrando una lista anterior.

Para APWorld antiguos sin `archipelago.json`, Farol intenta leer el nombre literal `game` de una clase World dentro del paquete mediante análisis estático, sin importar ni ejecutar su código. Un nombre dinámico o ambiguo queda sin identificar; no se inventan equivalencias por parecido. El manifiesto válido mantiene prioridad. Al restaurar una sesión en preparación o usar **Revisar archivos**, también se completa la identificación de APWorld ya guardados y sin juego, comprobando su huella cuando existe. Se conservan sus bytes, asignaciones, mensajes de origen y resultados. Los intentos sin un nombre identificable se guardan para evitar releer paquetes grandes en cada refresco; las salas ya alojadas no se modifican.

La revisión espera a que termine cualquier generación y conserva las partidas que ya tienen una sala alojada. Si Discord deniega leer el historial, el bot pide corregir los permisos y no anuncia la revisión como terminada.

**Borrar el mensaje con un YAML/APWorld dentro del hilo de la partida retira sus archivos de Farol.** Si el bot estaba apagado, comprueba los mensajes guardados al reiniciar y antes de generar. Solo un mensaje confirmado como inexistente provoca la retirada; un fallo de red o permisos no borra nada. Borrar el original de un reenvío en otro canal no equivale a borrar el mensaje dentro de esta partida. También puedes retirar archivos mediante `/seed remove`, `/apworld remove` o desde la app. Las retiradas se recuerdan para que recuperar el historial no vuelva a importar el mismo adjunto; subirlo de nuevo en otro mensaje sí permite añadirlo otra vez.

## Progreso y aviso de partida lista

El progreso conserva la última fase confirmada por el generador: preparación, carga de juegos, regiones, objetos, reglas, reparto y creación del ZIP. Un proceso silencioso no salta automáticamente al 30% ni se presenta como si estuviera avanzando. **CMD / Consola** registra la solicitud, la creación del proceso y sus mensajes desde el arranque.

Los procesos de generación y lectura de hints no heredan la entrada reservada a la supervisión del panel. Una pregunta por consola recibe fin de entrada y se informa como un error interactivo, en lugar de esperar indefinidamente una respuesta que Discord no puede enviar.

El generador escribe una traza de diagnóstico cada dos minutos para poder identificar una importación, espera o cálculo silencioso. Se obtiene desde un hilo de Python, sin activar el watchdog nativo de `faulthandler`. La traza empieza por `DARWIN_DIAGNOSTIC:stack_snapshot`, no cancela la generación y no incluye valores de variables ni lee archivos de código. Cuando el proceso falla, el registro conserva también su código de salida para distinguir una excepción de Python de una terminación abrupta. Si una partida no avanza, guarda o copia la salida de **CMD / Consola** después de iniciar ese intento; el registro de arranque del bot por sí solo no muestra la causa.

La tarjeta original del Archi muestra la barra de generación y, cuando la sala está lista, su servidor, enlace y tracker. El panel del hilo queda fijado. Discord mantiene los mensajes en orden cronológico: fijar el panel y actualizar la tarjeta inicial permite encontrar la información al entrar sin buscarla entre los mensajes recientes.

Un refresco o un nuevo fijado conserva la barra y el botón **Detener generación** mientras la generación sigue activa. Si se pulsa un botón de un mensaje antiguo, el progreso se muestra en el panel guardado y fijado de la partida.

Farol publica **«está listo para jugar»** en el hilo cuando dispone de la dirección y el puerto de conexión, tanto al generar automáticamente como al usar `/seed host`. El aviso es público y no menciona automáticamente a todos. Si la sala tarda en arrancar, el monitor comprueba la dirección y avisa cuando aparece el puerto.

En **`/hint`**, **slot** e **item** son obligatorios: elige primero tu jugador y después el objeto. Las sugerencias corresponden únicamente al slot seleccionado y a tus propios slots.

El catálogo de objetos se prepara en segundo plano al crear o restaurar una sala. Se vincula al ZIP de esa generación para que una seed nueva no reutilice objetos o nombres de jugadores de la anterior. La primera consulta espera brevemente al lector; si tarda más, continúa preparando la lista para la siguiente consulta. Escribir el nombre exacto del item directamente sigue siendo posible.

Si la lista está vacía, el organizador puede ejecutar **`/seed hints`** dentro del hilo para reconstruirla sin generar otra seed ni crear otra sala. El bot confirma el resultado o muestra el motivo del fallo. Si moviste la instalación, puede recuperar automáticamente el mismo ZIP dentro de `output` de esa sesión; no selecciona archivos de otras partidas. Los lectores se ejecutan de uno en uno para limitar el consumo al restaurar varias sesiones.

Las tarjetas se actualizan cuando cambian su contenido o sus botones. Las actualizaciones simultáneas se agrupan para evitar ediciones repetidas. Si aparece **HTTP 429**, Discord ha pedido esperar: la biblioteca respeta esa espera y reintenta; ese aviso por sí solo no indica un fallo de generación.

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
- Fijar mensajes
- Usar comandos de aplicaciones

No necesita permiso de Administrador.

**Fijar mensajes** es un permiso distinto de **Gestionar mensajes**. Actívalo para Farol en **Editar canal → Permisos**, dentro del canal donde se crean los archis. Los hilos heredan los permisos de ese canal. Si falta, Farol lo indica sin volver a intentarlo en cada actualización; al corregirlo, el siguiente refresco puede fijar el panel.

## Uso de archivos grandes

Copia un `.apworld`, `.zip`, `.yaml` o `.yml` a:

```text
data/imports/
```

Puede estar dentro de subcarpetas. Después usa `/apworld import-local` o `/seed import-local` y selecciónalo con autocompletado.

## Estado y caché

Cada sesión guarda su estado únicamente bajo `data/sessions/<guild-thread>/`. El paquete distribuido no incluye `data/`, `.env` ni `.venv`, así que una extracción nueva comienza limpia.

## Limpieza automática de sesiones

Mientras Farol esté conectado, revisa las sesiones al arrancar y después cada minuto. Elimina los archivos locales de una sesión en estos casos:

- Discord confirma que su hilo fue eliminado. También escucha el evento de borrado de hilos. Un hilo archivado, ausente de la caché, inaccesible por permisos o un error de red no bastan para borrarla.
- El tracker oficial confirma el **100% de los checks de todos los jugadores y equipos**. Hacer goal, un release aislado o un contador de mensajes del registro no bastan. La actualización del tracker puede retrasar la limpieza.

La limpieza detiene las tareas de esa sesión y borra su carpeta completa: YAMLs, APWorlds, copias de trabajo, resultados y estado. **Este borrado local es permanente.** No borra el hilo de Discord, la sala alojada en `archipelago.gg`, las importaciones compartidas de `data/imports/` ni la configuración global. Tras limpiar una partida completada, Farol deja de administrar esa sesión, aunque sus enlaces y mensajes anteriores permanezcan en Discord.

Si el tracker no responde o sus datos están incompletos, conserva la sesión y vuelve a comprobarla más tarde. Si un archivo bloqueado impide terminar el borrado, guarda un pequeño marcador en `data/.session-cleanup/` para reintentarlo incluso después de reiniciar. Si configuraste `DATA_DIR` para usar los datos de la instalación anterior, la limpieza se aplica a esa misma carpeta.

Para actualizar una instalación, utiliza la pestaña **Actualizaciones** o sustituye el código con Farol apagado, conservando tu `.env`, `data/` y entorno virtual. No ejecutes las dos copias a la vez.

Las pruebas de esta función se ejecutan desde la carpeta principal con:

```bash
python -m unittest discover -s tests -v
```

## Recuperar la administración de una sala anterior

Las partidas conservan su sala al actualizar Farol. Para que `/release`, `/console` y el monitor puedan administrarla, necesitan la sesión de propietario de Archipelago que creó esa sala. El token de Discord no sustituye ese permiso.

Si aparece un error de propietario, apaga Farol y comprueba que `DATA_DIR` apunta a la carpeta de datos original. Conserva un respaldo antes de sustituir archivos. Esa carpeta debe contener `.archipelago-webhost-session.json`, además de `sessions/`. Si ya copiaste `data` completa, reinicia el bot: ese archivo se carga al arrancar.

Si el problema continúa, busca el archivo original en la instalación que creó esa sala. Si el navegador propietario todavía puede abrir su consola en Archipelago, puedes administrar la partida desde allí; la página `/session` del WebHost permite guardar o recuperar su identidad. Ese código, enlace y archivo son credenciales privadas: no los publiques ni los pegues en el chat.

Para comprobar qué carpeta se está usando y en qué salas se conserva el permiso, ejecuta `Diagnosticar_salas.bat` desde la carpeta del programa. El diagnóstico muestra la ruta activa, si existe un archivo válido de propietario y si las salas ofrecen la consola con ese permiso. No muestra tokens, cookies ni enlaces secretos; no envía comandos, no libera objetos ni crea salas. Un error de red se informa como permiso no confirmado.

No uses `/seed host` para recuperar permisos de una partida existente: crea otra sala y no transfiere el progreso de la anterior. Sin una credencial original válida no es posible recuperar sus permisos únicamente a partir del enlace de la sala o los archivos de la partida.
