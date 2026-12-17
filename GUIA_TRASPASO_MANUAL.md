# Guía manual de extracción e importación

Esta guía recoge únicamente los datos que pueden requerir una intervención
manual. No sustituye al paquete de migración: los bloques que el programa copia
automáticamente deben extraerse con la aplicación.

## Antes de empezar

1. Trabaja en el PC de origen con la cuenta de Windows que utiliza esos datos.
2. Al abrir la aplicación en Windows, acepta el aviso UAC de administrador.
   La aplicación no inicia la extracción sin esos permisos porque podrían omitirse
   archivos protegidos del perfil, NTUSER.DAT o el Registro de Outlook.
3. Prepara una memoria USB cifrada o una ubicación privada con permisos
   restringidos. No envíes contraseñas, CSV ni archivos PFX por correo.
4. Anota nombres de usuario, direcciones de correo, rutas e identificadores,
   pero no escribas contraseñas en documentos, capturas, informes o trazas.
5. Comprueba los archivos exportados antes de desconectar la memoria. Al acabar
   la importación, elimina de forma segura las copias temporales que contengan
   secretos.

## 1. Contraseñas guardadas en navegadores

Las contraseñas no se pueden trasladar copiando la carpeta del navegador. Hay
que exportarlas a un CSV e importarlo en el PC de destino. El CSV contiene las
contraseñas en texto legible: mantenlo protegido y no lo abras en un equipo
compartido.

### Exportar en el PC de origen

- **Chrome:** abre `chrome://password-manager/settings`, elige **Exportar
  contraseñas** y confirma la operación cuando Windows lo solicite.
- **Edge:** abre `edge://wallet/passwords`, entra en la configuración del
  administrador de contraseñas y elige **Exportar contraseñas**.
- **Brave:** abre `brave://password-manager/settings` y elige **Exportar
  contraseñas**.
- **Firefox:** abre `about:logins`, abre el menú de tres puntos y elige
  **Exportar inicios de sesión**. Confirma la advertencia.

Guarda cada CSV en una ubicación protegida con un nombre que identifique el
navegador, por ejemplo `Contraseñas_Edge.csv`. Si la opción no aparece, puede
estar deshabilitada por una directiva de empresa: consulta con el administrador
en vez de cambiar políticas o usar herramientas de terceros.

### Importar en el PC de destino

Instala o abre el mismo navegador y usa su función de importación:

- **Chrome:** `chrome://password-manager/settings` > **Importar contraseñas**.
- **Edge:** `edge://wallet/passwords` > configuración > **Importar contraseñas**.
- **Brave:** `brave://password-manager/settings` > **Importar contraseñas**.
- **Firefox:** `about:logins` > menú de tres puntos > **Importar desde un
  archivo**.

La aplicación no abre el navegador ni sus ajustes automáticamente: abre tú el
navegador y selecciona el CSV correspondiente. Los nombres de los botones
pueden variar según la versión o las políticas del navegador. Comprueba que
puedes iniciar sesión en algunos sitios antes de borrar el CSV. Después elimina
tanto la copia del USB como la del PC y vacía la Papelera.

## 2. Marcadores o favoritos

El programa copia automáticamente algunos datos de perfil del navegador si
está cerrado durante la fase final de la restauración. Antes de aplicar esos
archivos, la aplicación intenta cerrar Chrome, Edge, Brave y Firefox
normalmente y espera 15 segundos. Si algún proceso sigue activo, te pregunta
antes de forzar el cierre. Forzarlo puede perder sesiones o datos no guardados.
Si eliges no forzar, se omiten solo los perfiles del navegador y se conserva el
resto de la restauración; importa entonces los marcadores desde el HTML como se
indica abajo. La exportación HTML también es el respaldo manual recomendado si
quieres comprobarlos o importarlos por separado.
Durante la extracción busca perfiles de Chrome, Edge y Brave tanto en
`User Data` como en otras subcarpetas de datos de cada navegador, y copia todos
los perfiles compatibles que encuentre; Firefox se busca por separado. Si ve
la carpeta del navegador pero no encuentra archivos de perfil compatibles,
deja un aviso con la ruta revisada en el resumen.

### Exportar en el PC de origen

- **Chrome:** abre `chrome://bookmarks/` > menú de tres puntos > **Exportar
  marcadores**.
- **Edge:** abre `edge://favorites/` > menú de tres puntos > **Exportar
  favoritos**.
- **Brave:** abre `brave://bookmarks/` > menú de tres puntos > **Exportar
  marcadores**.
- **Firefox:** pulsa **Ctrl+Shift+O** > **Importar y respaldar** > **Exportar
  marcadores a HTML**.

Guarda el archivo `.html` en la ubicación protegida. Si vas a incluirlo en un
paquete de la aplicación, guárdalo en **Descargas antes de extraer** y activa el
bloque **Perfil de usuario**. También puedes conservarlo en el USB e importarlo
directamente.

### Importar en el PC de destino

- **Chrome:** `chrome://bookmarks/` > menú de tres puntos > **Importar
  marcadores**.
- **Edge:** `edge://favorites/` > menú de tres puntos > **Importar favoritos**.
- **Brave:** `brave://bookmarks/` > menú de tres puntos > **Importar
  marcadores**.
- **Firefox:** **Ctrl+Shift+O** > **Importar y respaldar** > **Importar
  marcadores desde HTML**.

Selecciona el HTML exportado y comprueba la carpeta de marcadores importados.
Evita importar el mismo archivo dos veces para no duplicar favoritos. La
aplicación no abre el navegador ni sus ajustes automáticamente.

## 3. Certificados digitales

Para trasladar un certificado con su clave privada hace falta un archivo PFX o
P12. La exportación solo es posible si la clave está marcada como exportable y
está disponible para la cuenta actual. Los certificados de tarjeta
inteligente, TPM o claves no exportables deben reemitirse o configurarse con el
administrador/entidad emisora.

### Exportar en el PC de origen

1. Inicia sesión en la cuenta de Windows que utiliza el certificado.
2. Pulsa **Win+R**, escribe `certmgr.msc` y pulsa Intro. Se abre el almacén del
   usuario actual.
3. En **Personal > Certificados**, busca el certificado correcto. Abre sus
   detalles para comprobar el titular, la entidad emisora y la fecha de validez.
4. Haz clic derecho > **Todas las tareas > Exportar**.
5. Si el asistente ofrece **Exportar la clave privada**, selecciónala.
   Elige **Intercambio de información personal (PFX/P12)** e incluye la cadena
   de certificados si se ofrece y es necesaria.
6. Establece una contraseña fuerte y única para el PFX. Guarda el archivo en la
   ubicación cifrada y conserva la contraseña en un gestor seguro, no dentro del
   mismo paquete.

Si no aparece la opción de exportar la clave privada, no se puede crear un PFX
válido desde ese certificado.

### Importar en el PC de destino

1. Inicia sesión en la cuenta de Windows que usará el certificado.
2. Pulsa **Win+R**, escribe `certmgr.msc` y abre **Personal > Certificados**.
3. Haz clic derecho > **Todas las tareas > Importar** y selecciona el PFX.
4. Escribe la contraseña del PFX y elige el almacén **Personal**.
5. Marca **Marcar esta clave como exportable** solo si necesitas exportarla de
   nuevo y confías en la seguridad del equipo.
6. Comprueba que el certificado aparece y que la aplicación o sitio requerido
   lo acepta.

La aplicación de migración puede dejar los PFX en
`05_Outlook_Certificados\Certificados_PFX`; la importación debe hacerse en la
sesión adecuada.

## 4. Licencia y activación de Windows

Primero comprueba **Configuración > Sistema > Activación** en el PC de origen.
Windows puede estar activado con una licencia digital y no tener una clave que
haya que copiar.

Para consultar localmente una clave OEM guardada en el firmware, abre
PowerShell y ejecuta:

```powershell
(Get-CimInstance -ClassName SoftwareLicensingService).OA3xOriginalProductKey
```

Si no aparece ninguna clave, puede tratarse de una licencia digital, una clave
no guardada en el firmware o una licencia administrada por una organización.
`slmgr /dlv` muestra información de licencia y una parte de la clave, no es un
método para recuperar la clave completa. Guarda cualquier clave encontrada en
un gestor seguro; no la añadas al paquete de migración ni a los diagnósticos.

En el PC de destino:

1. Comprueba que Windows tiene la misma edición que permite la licencia
   (por ejemplo, Home o Pro).
2. Abre **Configuración > Sistema > Activación > Cambiar clave de producto** e
   introduce una clave válida.
3. Si la licencia digital está vinculada a una cuenta Microsoft, inicia sesión
   con esa cuenta y usa **Solucionar problemas** en la página de Activación si
   has cambiado el hardware.
4. Confirma que el estado indica que Windows está activado.

Las licencias OEM suelen estar vinculadas al equipo original y no siempre se
pueden transferir. Una licencia de empresa debe gestionarla su administrador.

## 5. Cuentas y contraseñas de correo

Las contraseñas de correo no se trasladan desde Outlook ni deben recuperarse
copiando archivos del perfil o del Administrador de credenciales.

### Preparar en el PC de origen

1. Anota las direcciones de correo y el proveedor (Microsoft 365/Exchange,
   Outlook.com, Gmail, proveedor de empresa, etc.).
2. Comprueba que puedes iniciar sesión en la web del proveedor y que tienes
   acceso al segundo factor (teléfono, aplicación autenticadora o llave).
3. Si no recuerdas la contraseña, cámbiala o recupérala desde la página oficial
   del proveedor mientras aún tienes acceso al método de verificación.
4. Si el proveedor requiere una contraseña de aplicación, genérala en su portal
   oficial solo cuando sea necesario.

### Configurar en el PC de destino

1. Abre Outlook u otra aplicación de correo y elige **Agregar cuenta**.
2. Escribe la dirección de correo y completa el inicio de sesión del proveedor.
3. Confirma el segundo factor y deja que se sincronicen los mensajes.
4. Comprueba envío y recepción. Para cuentas de empresa, VPN o servidores
   propios, pide al administrador los datos de configuración.

No escribas contraseñas en la guía, el paquete, archivos TXT, capturas o
conversaciones.

## 6. Perfil y archivos de Outlook

Un perfil de Outlook no es una copia portátil de la cuenta: contiene rutas y
ajustes ligados al usuario y al equipo. La aplicación exporta su configuración
del Registro a `05_Outlook_Certificados\Perfiles_Registro` e intenta importarla
en el usuario de destino cuando la versión de Office es compatible; las
contraseñas y el inicio de sesión no se transfieren. La aplicación separa los
elementos de Outlook: los ajustes de
`AppData\Local\Microsoft\Outlook` y las firmas de
`AppData\Roaming\Microsoft\Signatures` (o `Firmas`) quedan bajo
`Datos_Outlook`. Al seleccionar el bloque Outlook, los PST de
`AppData\Local\Microsoft\Outlook` se conservan en esa ruta del paquete. Los PST
del perfil se guardan en `03_Perfil` si se selecciona también ese bloque. Los
PST de otras rutas, incluidas otras carpetas de AppData, se guardan en
`Archivos_PST`.
La búsqueda de PST recorre el volumen de origen seleccionado, no solo el perfil
activo: incluye Documentos, AppData, Program Files y otras carpetas, y omite
Windows, cachés y paquetes de migración. Los PST idénticos ya preservados en las
rutas conocidas no se vuelven a copiar en `Archivos_PST`; los demás duplicados
se deduplican por contenido.
Si dos PST distintos tienen el mismo nombre, se conservan con nombres únicos.
Los directorios inaccesibles pueden producir avisos.
No se crea una copia vacía de Outlook en `04_AppData`. En el PC nuevo hay que
volver a iniciar sesión; las contraseñas no se transfieren.

### Exportar correo a PST desde Outlook clásico

1. En Outlook clásico, espera a que termine **Enviar y recibir**.
2. Abre **Archivo > Abrir y exportar > Importar o exportar**.
3. Elige **Exportar a un archivo > Archivo de datos de Outlook (.pst)**.
4. Selecciona la cuenta o carpeta que quieres conservar y activa **Incluir
   subcarpetas**.
5. Elige una ubicación protegida y guarda el PST. Si exportas varios buzones o
   archivos históricos, ponles nombres distintos.
6. Comprueba que el archivo existe y tiene un tamaño razonable antes de
   desconectar el medio.

Un `.ost` es una caché sincronizada y no sustituye al inicio de sesión ni es un
archivo PST portátil. Se incluye junto con los datos de
`AppData\Local\Microsoft\Outlook` y se restaura en
`%LOCALAPPDATA%\Microsoft\Outlook`, junto con el perfil. Al abrir Outlook,
vuelve a autenticarte; si Outlook no puede reutilizar esa caché, la reconstruirá
desde el servidor. La contraseña y los tokens de inicio de sesión no se migran.

### Abrir Outlook en el PC de destino

1. Después de restaurar los datos, abre Outlook clásico y prueba el perfil
   restaurado. Cuando lo solicite, inicia sesión con la contraseña y completa
   la verificación adicional que use tu cuenta. Espera a que Outlook conecte y
   sincronice el buzón.
2. Para consultar un PST sin mezclarlo con el buzón, usa **Archivo > Abrir y
   exportar > Abrir archivo de datos de Outlook**.
3. Para incorporar su contenido al buzón, usa **Archivo > Abrir y exportar >
   Importar o exportar > Importar de otro programa o archivo > Archivo de
   datos de Outlook (.pst)**. Elige cómo tratar los duplicados.
4. La restauración mueve los PST del paquete, no deja otra copia:
   - Los de `Datos_Outlook\Local\Microsoft\Outlook` vuelven a
     `%LOCALAPPDATA%\Microsoft\Outlook`.
   - Los de `03_Perfil` y `04_AppData` vuelven a su ruta relativa en el perfil
     del usuario de destino.
   - Los de `Archivos_PST` u otras rutas sin correspondencia conocida van a
     `Outlook Files` o `Archivos de Outlook` dentro de Documentos. Si ya hay
     un PST idéntico en el destino, se conserva ese archivo y se retira la copia
     redundante del paquete.
   Si Outlook pide localizar un archivo, selecciónalo desde
   **Configuración de la cuenta > Archivos de datos**.

   Tras una importación correcta, los PST movidos ya no permanecen en el
   paquete. Si necesitas conservarlo para otro PC, guarda una copia aparte
   antes de restaurar. Cuando el paquete y el destino están en unidades
   distintas, Windows transfiere el archivo y elimina el origen al terminar.
   El perfil importado se remapea a las rutas de PST restauradas; si Outlook no
   reconoce el perfil por una diferencia de versión, crea uno nuevo y abre los
   PST desde la carpeta indicada arriba.

Si el perfil restaurado no abre, crea uno nuevo desde **Panel de control >
Correo (Microsoft Outlook) > Mostrar perfiles > Agregar**, configura la cuenta
y después abre o importa el PST. Outlook nuevo puede no mostrar todas las
opciones de PST; usa Outlook clásico o consulta al administrador.

### Firmas y reglas, si no aparecen

- **Firmas de Outlook clásico:** en el paquete abre
  `05_Outlook_Certificados\Datos_Outlook\Roaming\Microsoft\Signatures` (o
  `Firmas`). La restauración automática las coloca en
  `%APPDATA%\Microsoft\Signatures` (o `%APPDATA%\Microsoft\Firmas`) del usuario
  de destino. Si no aparecen, copia su contenido manualmente y vuelve a abrir
  Outlook.
  En Outlook nuevo, revisa **Configuración > Cuentas > Firmas** y recréalas si
  no se sincronizaron.
- **Reglas:** en Outlook clásico abre **Archivo > Administrar reglas y
  alertas > Opciones > Exportar reglas**. En el destino usa **Importar reglas**
  desde ese mismo menú y revisa que las reglas apuntan al buzón correcto.

Los ajustes de Outlook clásico, las firmas, los PST y el OST de Outlook quedan
agrupados en `05_Outlook_Certificados`. Si Outlook no reconoce los ajustes
restaurados, configura una cuenta/perfil nuevo y vuelve a iniciar sesión; no
hagas una segunda copia manual en otras carpetas del paquete.

## 7. Configuración de red del PC

### Registrar la IP en el PC de origen

1. Abre PowerShell o Símbolo del sistema y ejecuta `ipconfig /all`.
2. Para el adaptador Ethernet o Wi-Fi que uses, anota: DHCP activado o no,
   dirección IPv4, máscara de subred, puerta de enlace y servidores DNS.
3. Anota también si el equipo usa VPN, dominio o sufijo DNS de empresa. No
   copies la dirección física/MAC a otro PC.

### Configurar el PC de destino

1. Si el origen usa DHCP, deja el destino en **Automático (DHCP)**.
2. Solo si la red exige IP fija, consulta al administrador y confirma que la
   dirección está libre. No reutilices una IP mientras el PC antiguo siga
   conectado.
3. En Windows 11 abre **Configuración > Red e Internet > Ethernet** o **Wi-Fi
   > Asignación de IP > Editar**. Elige **Manual**, activa IPv4 e introduce la
   IP, máscara/prefijo, puerta de enlace y DNS acordados.
4. Guarda y comprueba la conexión. Si no tienes los datos o permisos, no
   adivines valores: solicita la configuración al administrador.

### Carpetas de red y unidades asignadas

En el origen, anota la letra de unidad y la ruta UNC, por ejemplo
`Z:` y `\\servidor\recurso`. Para listar asignaciones en PowerShell:

```powershell
Get-SmbMapping | Select-Object LocalPath, RemotePath
```

Esto no exporta las contraseñas. En el destino:

1. Abre el Explorador > **Este equipo > … > Conectar a unidad de red**.
2. Elige la letra, escribe la ruta UNC y marca **Conectar de nuevo al iniciar
   sesión** solo si corresponde.
3. Si Windows pide credenciales, introdúcelas en el cuadro seguro. No las
   guardes en un TXT ni en el paquete.
4. Abre la unidad y comprueba que puedes leer y escribir donde corresponda.

Si una carpeta estaba compartida desde el PC antiguo, anota además qué equipo
la alojaba, su ruta local y quién tenía permisos. La aplicación no crea
comparticiones ni migra permisos: el equipo anfitrión debe estar encendido y el
administrador debe volver a configurar el recurso y sus permisos.

### VPN e impresoras de red, si se utilizan

Anota el nombre de la VPN, el portal/servidor y el método de segundo factor;
instala el cliente oficial y solicita al administrador el perfil de conexión.
Para una impresora compartida, anota su nombre o ruta
`\\servidor\impresora` y vuelve a agregarla desde **Configuración >
Bluetooth y dispositivos > Impresoras y escáneres**. No copies credenciales
guardadas de Windows.

## Lista final

- CSV de contraseñas importados y luego eliminados.
- Marcadores revisados, sin importarlos dos veces.
- PFX importados en la cuenta correcta y contraseña guardada aparte.
- Windows activado con una licencia transferible y edición compatible.
- Cuentas de correo autenticadas y segundo factor disponible.
- PST abierto/importado; cuenta Outlook sincronizando.
- IP y DNS acordes a la red, sin duplicar la dirección del PC antiguo.
- Unidades compartidas, VPN e impresoras probadas.
