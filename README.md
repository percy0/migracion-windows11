# Asistente de migración a Windows 11

Aplicación de escritorio con interfaz Flet para crear un paquete de migración y
restaurarlo en el equipo que recibirá los datos. El informe del origen se guarda
siempre antes de empezar cualquier copia.

## Requisitos

- Windows 10/11 para ejecutar la interfaz Flet; PowerShell, `reg.exe` y Robocopy.
- Python 3.10 o posterior para desarrollar/ejecutar desde código.
- Para leer `NTUSER.DAT` de un Windows conectado, se recomienda ejecutar como
  administrador. El disco fuente debe estar desbloqueado y accesible.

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
El ejecutable solicita elevación UAC para que Robocopy pueda usar `/ZB` y sus
privilegios de respaldo al acceder a carpetas protegidas.

## Métodos de trabajo

### Docking (disco antiguo en este PC)

Usa **Docking** para leer un disco Windows antiguo conectado y apagado.
Selecciona el disco que contiene `Users` o `Usuarios` y el perfil antiguo.
El programa propone guardar el paquete en la raíz del Windows actual como
`C:\Migracion_<Equipo>_<Usuario_antiguo>`; los informes quedan en
`00_Informe_Equipo` dentro de esa carpeta. Puedes cambiar el destino antes de
extraer. Si hay varios perfiles, elige uno: se crea un paquete por usuario y
ejecución. Este método crea paquetes; la restauración se hace desde unidad
intermedia o red.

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
vas a extraer o restaurar. Al extraer puedes crear automáticamente una carpeta
única `Migracion_<Equipo>`. La aplicación comprueba que la ruta de destino sea
accesible y escribible antes de iniciar la copia. **Buscar en red** intenta
listar equipos y carpetas compartidas visibles mediante Windows; el
descubrimiento de red, el firewall o los permisos pueden impedir que aparezcan.
También puedes escribir la ruta UNC directamente.

### Extracción y restauración

Activa los bloques deseados. Siempre se generan primero
`00_Informe_Equipo\INFORME_PC.html`, `INFORME_PC.txt` e `INFORME_PC.json`,
antes de iniciar las copias. El HTML presenta el inventario en secciones legibles
y se puede abrir en cualquier navegador. `02_Programas_No_Microsoft` conserva
las carpetas copiadas y `inventario.json`; el script de restauración las
identifica, pero no instala programas.

La aplicación registra pasos y diagnósticos en
`00_Informe_Equipo\traza_diagnostico.jsonl` y
`00_Informe_Equipo\DIAGNOSTICO_FALLOS.txt`. Para incluir trazas ampliadas,
iníciala con `python main.py --trace` o define `TRASPASO_TRACE=1`. Si falla
antes de crear el destino, los archivos se guardan bajo
`%LOCALAPPDATA%\MigracionWindows11\Diagnosticos` (o en la carpeta temporal si
esa ubicación no está disponible).

En métodos que extraen el perfil actual, puedes activar la exportación de
certificados PFX y establecer una contraseña única para todos los certificados
exportables. La contraseña se usa en memoria y no se incluye en informes ni en
la configuración del paquete. Los archivos PFX se importan en lote durante la
restauración.

El bloque AppData copia marcadores y archivos de perfil seleccionados de
Chrome, Edge, Brave y Firefox. No copia `Login Data` ni `Cookies` de Chrome,
Edge o Brave; usa CSV o sincronización para esas contraseñas.
Los archivos de cada navegador se guardan y restauran desde una sola ruta:
`04_AppData\<usuario>\Navegadores`; los marcadores forman parte de esos perfiles.

La restauración propone por defecto el usuario actual, pero permite elegir otro
perfil de Windows existente en el equipo de destino; la aplicación no crea
cuentas. Para otro perfil se recomienda ejecutar la aplicación como
administrador. Los archivos y ajustes de Outlook se dirigen al perfil elegido;
los certificados PFX solo se importan en la cuenta con sesión iniciada.
Confirma la operación y cierra Outlook/navegadores antes de continuar. Si un navegador está abierto,
el script avisa y omite la restauración de perfiles de navegador. Antes de
importar los perfiles Outlook, el script adapta las rutas de usuario de los
archivos `.reg`; si Outlook solicita reubicar un `.pst` almacenado en formato
binario, reasígnalo en **Archivos de datos** sin rehacer el perfil.
Si el origen es Office 2007 (Registro 12.0) y el destino detectado es Office
16/Microsoft 365, no se importa automáticamente el perfil `.reg` heredado:
configura primero la cuenta en Outlook y agrega los `.pst` restaurados desde
`Documents\Outlook Files`. Si no se detecta la versión de destino, la
importación heredada requiere confirmación explícita.
La opción **Al finalizar, abrir los ajustes de contraseñas del navegador**
abre un navegador compatible. La gestión del CSV sigue siendo manual: guárdalo
fuera del paquete durante la exportación, protégelo y elimínalo después de
importarlo.

Al restaurar, si un archivo ya existe en el destino, PowerShell pregunta para
cada archivo si se omite, se reemplaza o se guarda como `nombre copia.ext`
(añade un número si ese nombre también existe). **Cancelar tarea** termina el
archivo actual antes de detener la restauración; no mueve ni elimina los
archivos del paquete; el resumen indica cuántos se copiaron y permite conservar
la copia parcial o deshacerla. **Deshacer última restauración** también está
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

No se descifran contraseñas de navegador. `Login Data` y `Cookies` de Chrome,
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
