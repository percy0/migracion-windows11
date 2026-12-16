# Asistente de migración a Windows 11

Aplicación de escritorio con interfaz Flet para crear un paquete de migración y
restaurarlo en el equipo que recibirá los datos. El informe del origen se guarda
siempre antes de empezar cualquier copia.

## Requisitos

- Windows 10/11 para ejecutar la interfaz Flet; PowerShell, `reg.exe` y Robocopy.
- Python 3.10 o posterior para desarrollar/ejecutar desde código.
- La aplicación no necesita elevación para iniciar. En Docking, ejecutar como
  administrador puede permitir leer algunos perfiles protegidos. Sin elevación
  se continúa con las rutas accesibles y se indican los datos omitidos; si el
  perfil no se puede ni seleccionar, inicia la aplicación manualmente como
  administrador.

## Ejecutar

```powershell
Set-Location 'Z:\proyectos\traspasos'
py -3 -m pip install -r requirements.txt
py -3 main.py
```

## Empaquetar a EXE con PyInstaller

`flet pack` integra los recursos de escritorio de Flet y ejecuta PyInstaller:

```powershell
py -3 -m pip install flet-cli==1.1.4 pyinstaller
flet pack main.py --name MigracionWindows11
```

El ejecutable se genera en `dist\MigracionWindows11.exe`.
La aplicación no solicita elevación al arrancar. Si se ejecuta como
administrador, Robocopy puede recurrir al modo de copia de seguridad cuando
sea necesario; esto no anula bloqueos de Defender, archivos en uso ni cifrado.
Sin elevación, se continúa con las rutas accesibles y se registran las omitidas.
Las carpetas internas de Defender y los paquetes de migración previos se
excluyen intencionadamente de la búsqueda de PST. Las rutas se pasan a
Robocopy sin el prefijo `\\?\`, que Robocopy interpreta como una ruta de red.

## Descargar desde GitHub

Cada subida a `main` y cada ejecución manual de la acción genera el artefacto
`MigracionWindows11-exe`. Descárgalo desde la ejecución correcta en
[Actions](https://github.com/percy0/migracion-windows11/actions/workflows/release-exe.yml),
abre **Artifacts** y extrae `MigracionWindows11.exe` del ZIP. El artefacto de
Actions caduca a los 90 días.

Para una versión publicada, descarga `MigracionWindows11.exe` desde
[Releases](https://github.com/percy0/migracion-windows11/releases). La acción
adjunta el ejecutable a la release publicada. No se incluyen los directorios
locales `build` o `dist` del repositorio: GitHub Actions los genera a partir del
código y publica el ejecutable resultante.

## Métodos de trabajo

### Docking (disco antiguo en este PC)

Usa **Docking** para leer un disco Windows antiguo conectado y apagado.
Selecciona el disco que contiene `Users` o `Usuarios` y el perfil antiguo.
El programa propone guardar el paquete en la raíz del Windows actual como
`C:\Migracion_<Equipo>_<Usuario_antiguo>`; los informes quedan en
`00_Informe_Equipo` dentro de esa carpeta. Puedes cambiar el destino antes de
extraer. Si hay varios perfiles, elige uno: se crea un paquete por usuario y
ejecución. En Docking también puedes elegir **Restaurar datos**: la aplicación
busca automáticamente paquetes `Migracion_*` en la raíz del disco del sistema.
Al extraer, se omiten paquetes `Migracion_*` encontrados dentro del perfil para
evitar anidarlos en la nueva copia.
Al restaurar se ocultan los selectores del disco y perfil antiguos; elige el
paquete detectado y el perfil de Windows de destino. Si hay varias copias,
selecciona la correcta; si no aparece, usa **Examinar** y elige la carpeta que
contiene `06_Scripts_Windows11\Restaurar_Windows11.ps1`.
La restauración mueve al perfil de destino los archivos que aplica, en vez de
mantener duplicados en el paquete. Conserva una copia aparte del paquete antes
de empezar solo si necesitas repetir la restauración.

### Unidad intermedia (USB / disco externo)

Selecciona la unidad y elige **Extraer a unidad intermedia** o **Restaurar
desde unidad intermedia**. Al extraer, se propone una carpeta única
`Migracion_<Equipo>` (con sufijo si ya existe). Al restaurar, se buscan paquetes
en la raíz y hasta dos niveles de subcarpetas; usa **Examinar otra carpeta**
para seleccionar paquetes más profundos. Un paquete válido contiene
`06_Scripts_Windows11\Restaurar_Windows11.ps1` y
`06_Scripts_Windows11\restauracion_config.json`.

### Carpeta compartida en red

Indica la ruta UNC de la carpeta compartida (`\\equipo\recurso`) y elige si
vas a extraer o restaurar. **Para extraer, ejecuta la aplicación en el PC de
origen**: se copia el perfil del equipo donde está abierta, no el del PC que
aloja la carpeta compartida. Al extraer, la aplicación crea automáticamente
dentro del recurso una carpeta única `Migracion_<Equipo>`; muestra el destino
sugerido y añade un sufijo si esa carpeta ya existe. El recurso compartido debe
existir y ser accesible desde ambos equipos; el equipo que ejecuta la extracción
necesita permiso de escritura. Puede estar alojado en el PC de origen o en el de
destino; la aplicación crea la carpeta del paquete en el PC que aloja el recurso,
pero no configura la compartición de Windows. Después, ejecuta la aplicación en
el PC de destino para restaurar el paquete. Al restaurar, al seleccionar una
compartición o pulsar Intro en la ruta, se buscan paquetes en la raíz y hasta dos
niveles de subcarpetas; si hay varios, puedes elegir cuál restaurar. La aplicación
comprueba que la ruta de destino sea accesible y escribible antes de iniciar la
copia.
**Buscar en red** intenta listar equipos y carpetas compartidas visibles mediante
Windows; el descubrimiento de red, el firewall o los permisos pueden impedir que
aparezcan. También puedes escribir la ruta UNC directamente.

La opción para abrir los ajustes de contraseñas está disponible al restaurar
con Docking, unidad intermedia o carpeta compartida en red; se abre al finalizar
la restauración.

### Extracción y restauración

Activa los bloques deseados. Siempre se generan primero
`00_Informe_Equipo\INFORME_PC.html`, `INFORME_PC.txt` e `INFORME_PC.json`,
antes de iniciar las copias. El HTML presenta el inventario en secciones legibles
y se puede abrir en cualquier navegador. `02_Programas_No_Microsoft` conserva
las carpetas copiadas y `inventario.json`; el script de restauración las
identifica, pero no instala programas.

El botón **Generar informe**, en la parte superior de la aplicación, permite
crear ese inventario sin extraer ni restaurar archivos. Puedes analizar el PC
actual o elegir un disco conectado con una instalación de Windows y uno de sus
perfiles; después seleccionas dónde guardar el informe. La versión de Windows
se obtiene del registro del sistema analizado y se contrasta con su compilación
para distinguir Windows 10, Windows 11 y otras ediciones, incluido Windows
Server.

La aplicación registra pasos y diagnósticos en
`00_Informe_Equipo\traza_diagnostico.jsonl` y
`00_Informe_Equipo\DIAGNOSTICO_FALLOS.txt`. Para incluir trazas ampliadas,
iníciala con `python main.py --trace` o define `TRASPASO_TRACE=1`. Si falla
antes de crear el destino, los archivos se guardan bajo
`%LOCALAPPDATA%\MigracionWindows11\Diagnosticos` (o en la carpeta temporal si
esa ubicación no está disponible).
Al restaurar, los errores de cada archivo se incluyen con su ruta en el resumen,
la traza JSONL y el diagnóstico de fallos.

En los métodos que extraen el perfil actual (unidad intermedia y red), puedes
activar la exportación de certificados PFX y establecer una contraseña para los
certificados exportables. Docking extrae un perfil antiguo desconectado y no
puede acceder a las claves privadas protegidas por Windows; para exportar esos
certificados, inicia el Windows de origen y ejecuta la extracción desde allí.
La contraseña de extracción se usa en memoria y no se incluye en informes ni en
la configuración del paquete. La restauración desde la interfaz deja los `.pfx`
en el paquete. Para importarlos en el equipo de destino, inicia sesión en la
cuenta que los usará, pulsa **Win+R**, ejecuta `certmgr.msc` y ve a **Personal >
Certificados > Todas las tareas > Importar**. Selecciona el PFX, introduce su
contraseña y elige el almacén **Personal**. En el asistente marca **Marcar esta
clave como exportable** si aparece y necesitas volver a exportarla. Hazlo solo
con archivos de confianza: esa opción aumenta el riesgo si alguien obtiene el
PFX o el perfil. La importación se realiza en la cuenta con sesión iniciada.

El bloque AppData copia automáticamente los marcadores y archivos de perfil seleccionados de
Chrome, Edge, Brave y Firefox. No copia `Login Data` ni `Cookies` de Chrome,
Edge o Brave; usa CSV o sincronización para esas contraseñas. Para incluir un
CSV en el paquete, expórtalo manualmente antes de la extracción y guárdalo en
Descargas con el bloque **Perfil de usuario** activado; si lo exportas después,
añádelo manualmente al paquete. El CSV contiene contraseñas sin cifrar: protégelo,
impórtalo en el equipo de destino y elimínalo de forma segura al terminar.
Consulta la [guía de extracción e importación manual](./GUIA_TRASPASO_MANUAL.md)
para contraseñas, marcadores, certificados, Outlook, activación de Windows y
configuración de red.
También puedes detectar carpetas adicionales de aplicaciones en `AppData\Local`,
`Roaming` y `LocalLow` y marcar cuáles incluir antes de extraer. Solo se copian
las que marques. Se omiten ubicaciones conocidas de Windows, cachés, perfiles
de navegador ya tratados y algunos nombres conocidos de archivos de credenciales;
las elegidas se restauran en la ruta equivalente del perfil de destino. Los
ajustes de Outlook y las firmas se guardan en
`05_Outlook_Certificados\Datos_Outlook` y vuelven a sus rutas equivalentes de
AppData; no se duplican en `04_AppData`. Al activar Outlook, los PST de
`AppData\Local\Microsoft\Outlook` se conservan ahí; los de Documentos se
conservan en `03_Perfil` si también se activa ese bloque. Los PST de otras
rutas de AppData se guardan en `Archivos_PST`.
No se siguen junctions ni enlaces. No es posible reconocer todos los formatos
privados de terceros: algunos datos copiados aún podrían contener credenciales o
tokens, así que revisa el paquete antes de compartirlo.
Para importar marcadores HTML en el equipo de destino: Chrome, abre
`chrome://bookmarks/` y elige **Importar marcadores** en el menú; Edge, abre
`edge://favorites/` y elige **Importar favoritos**; Brave, abre
`brave://bookmarks/` y elige **Importar marcadores**; Firefox, pulsa
**Ctrl+Shift+O > Importar y respaldar > Importar marcadores desde HTML**.
Para importar contraseñas CSV: Chrome, `chrome://password-manager/settings`;
Edge, `edge://wallet/passwords`; Brave, `brave://password-manager/settings`;
Firefox, `about:logins`. En el gestor correspondiente elige **Importar desde
archivo/CSV** (el nombre y disponibilidad pueden variar por versión).
Los archivos permitidos de todos los perfiles detectados de Chrome, Edge,
Brave y Firefox se guardan en `04_AppData\<usuario>\Navegadores`, manteniendo
el nombre de cada perfil (`Default`, `Profile 1`, perfiles Firefox, etc.).
Durante la restauración, el progreso y cada
archivo que se mueve al destino aparecen en **Actividad y resultado**; no se abre una
ventana de consola. Los archivos duplicados normales se guardan con un nombre
alternativo. Los archivos permitidos del perfil del navegador reemplazan la
versión existente y se respaldan en la transacción para que Chrome pueda leer
los marcadores desde su nombre original. Al terminar el resto de la
restauración, la aplicación intenta cerrar Chrome, Edge, Brave y Firefox
normalmente y espera 15 segundos. Si algún proceso sigue activo, pregunta antes
de forzar su cierre. Si no autorizas el cierre forzado, omite solo esos perfiles
y conserva lo ya restaurado; puedes importar los marcadores manualmente según
la guía. Forzar el cierre puede perder sesiones o datos no guardados.

La restauración propone por defecto el usuario actual, pero permite elegir otro
perfil de Windows existente en el equipo de destino; la aplicación no crea
cuentas. Para otro perfil se recomienda ejecutar la aplicación como
administrador. Los archivos y ajustes de Outlook se dirigen al perfil elegido;
los PFX deben importarse manualmente desde la sesión adecuada. Las contraseñas
de correo no se transfieren: abre Outlook o Thunderbird en el equipo de destino,
vuelve a iniciar sesión con la contraseña actual y completa la verificación en
dos pasos si se solicita.
Antes de importar los perfiles Outlook, el script adapta las rutas de usuario de los
archivos `.reg`; si Outlook solicita reubicar un `.pst` almacenado en formato
binario, reasígnalo en **Archivos de datos** sin rehacer el perfil.
Si el origen es Office 2007 (Registro 12.0), no se importa automáticamente el
perfil `.reg` heredado: confirma la compatibilidad antes de configurarlo
manualmente. Al activar el bloque Outlook, los `.pst` se buscan recursivamente
solo en el volumen de origen seleccionado, incluidos Documentos, AppData,
Program Files y otras carpetas. Se excluyen Windows, carpetas de caché y
paquetes de migración; los archivos inaccesibles pueden generar avisos. Los PST
de `AppData\Local\Microsoft\Outlook` y, si está activado el bloque Perfil, los
de Documentos se conservan en sus ubicaciones relativas del paquete. Los PST
idénticos que ya están en esas ubicaciones no se copian además a
`Archivos_PST`; los demás PST se guardan ahí. Los PST distintos se conservan,
incluso si comparten nombre. En el destino, el script consolida los PST de
todas esas ubicaciones en una carpeta plana de Outlook en Documentos. Reutiliza
`Outlook Files` o `Archivos de Outlook` si ya existe; si no, crea
`Archivos de Outlook`. Un PST ya presente en AppData no impide que se restaure
el PST del paquete en esa carpeta. Los `.ost` son cachés y Outlook debe
reconstruirlos al iniciar sesión.
Las firmas clásicas de Outlook se restauran en `%APPDATA%\Microsoft\Signatures`
(o `Firmas`).
Los archivos de marcadores `.html` y contraseñas `.csv` con el nombre o la ruta
del navegador se asocian a Chrome, Edge, Brave o Firefox y se indican como
importaciones manuales pendientes. La aplicación no abre navegadores ni pestañas
automáticamente. Importa esos archivos desde el gestor del navegador después de
la restauración; las contraseñas no se escriben directamente en sus bases de
datos porque su cifrado depende de DPAPI, App-Bound Encryption o NSS. Los HTML
y CSV permanecen en la carpeta de traspaso; no se dejan copias en el Escritorio.
El resumen indica los CSV pendientes de importar y limpiar de forma segura.

Los documentos reconocibles de correo y ficha de equipo/red se muestran en el
resumen final, no en una ventana aparte durante la copia. Los informes de
diagnóstico y la guía manual no se previsualizan. El contenido puede incluir
credenciales: solo se conserva en memoria para presentarlo y no se incluye en
las trazas, diagnósticos ni el JSON del resumen.

Al restaurar desde la aplicación, si un archivo ya existe en el destino se
conserva y el restaurado se guarda como `nombre copia.ext` (añade un número si
ese nombre también existe). **Cancelar tarea** termina el
archivo actual antes de detener la restauración; los archivos ya restaurados se
han movido al destino y el resto permanece en el paquete. El resumen indica
cuántos se restauraron y permite conservar la restauración parcial o deshacerla.
**Deshacer última restauración** también está
disponible después de completar una restauración: elimina archivos nuevos y
recupera las versiones reemplazadas. Si un archivo cambió después de la
restauración, se conserva y se indica en el resumen. El registro y las copias originales para deshacer se
guardan en el perfil de destino, en
`AppData\Local\MigracionWindows11\Transacciones`.

El deshacer cubre los archivos y carpetas copiados; no revierte importaciones
del registro de Outlook ni certificados PFX. Al cancelar una extracción a red
o USB, la carpeta parcial permanece en ese destino y el resumen indica su ruta;
no hay restauración en el PC que deshacer. Al cerrar la aplicación se pide
confirmación, y una tarea en curso debe finalizar o cancelarse de forma segura.

Al terminar una restauración sin fallos, avisos ni cancelación, la aplicación
elimina automáticamente las transacciones y diagnósticos locales y consume la
carpeta independiente `Migracion_*` del paquete. Por eso ya no se podrá deshacer
esa restauración. Si hay incidencias, se conserva el paquete y el registro de
transacciones para poder revisar o reintentar; el botón **Borrar datos locales**
permite borrar manualmente los diagnósticos y transacciones. Nunca se elimina la
raíz de un disco ni un recurso compartido: solo se consume una carpeta de paquete
independiente que se pueda validar. Tras borrar los diagnósticos, no se guardarán
nuevos durante esa ejecución de la aplicación; vuelve a iniciarla para reactivar
ese registro.

## Informes y errores

- `00_Informe_Equipo`: inventario TXT/JSON y `RESUMEN_TRASPASO.txt/json`.
- Ambos TXT incluyen **NO AUTOMATIZADO Y ALTERNATIVAS**. El script de restauración
  cuenta las advertencias, muestra el total al finalizar y la interfaz señala
  **Completado con avisos** cuando las hubo. Si falta un PST, indica que se
  reasigne en Outlook > **Archivos de datos**.
- La pantalla final separa bloques completados, omitidos y fallidos, indica
  causas y propone pasos para reintentarlos.
- **Reintentar solo lo fallido** conserva origen y destino, y activa únicamente
  los bloques que fallaron. En extracción, Robocopy puede continuar porque no
  elimina archivos.
- Durante la copia se muestra la duración total aproximada desde el inicio de
  la operación hasta terminar las copias. Incluye el tiempo ya transcurrido en
  la preparación y estima el tiempo restante a partir del tamaño seleccionado y
  una breve medición de escritura en el destino. El número puede variar según
  la red, el disco y la cantidad de archivos.

## Límites

No se descifran contraseñas de navegador ni contraseñas de correo. `Login Data` y `Cookies` de Chrome,
Edge y Brave se excluyen por su protección DPAPI; usa CSV o sincronización para
esas credenciales. Firefox incluye `logins.json` y `key4.db` cifrados dentro de
los archivos del perfil, por lo que su disponibilidad puede depender de la
contraseña primaria de Firefox. Los certificados offline no se exportan como
PFX. Las carpetas de aplicaciones copiadas no reemplazan la reinstalación de
sus programas.

La interfaz Flet se ejecuta en Windows 10/11. Para una restauración en un PC
Windows 7/8 donde no pueda ejecutarse Flet, el paquete incluye
`06_Scripts_Windows11\Restaurar_Windows11.bat` como alternativa de ejecución
manual; revise compatibilidad de PowerShell y aplicaciones antes de usarlo.
