# VPS Desk — usa Claude Code y Antigravity en tu VPS desde el Mac

[Русский](README.md) · [English](README.en.md) · [Español](README.es.md) · [简体中文](README.zh-CN.md)

VPS Desk es una aplicación para macOS que simplifica el desarrollo con agentes de IA en tu propio VPS con Ubuntu. Elige archivos en el Mac, describe la tarea en el chat y revisa los cambios antes de aplicarlos. Si estás probando el *vibe coding*, puedes pasar de «arregla esta prueba» a una corrección que puedes comprobar. Si prefieres la línea de comandos, abre la CLI del agente en el mismo proyecto.

Por ejemplo, tienes cambios sin confirmar en dos archivos. Envíalos por SSH a la copia de trabajo del chat, pide al agente que corrija una prueba y recupera solo el fragmento que te interesa. Puedes hacerlo sin crear un commit ni dar al agente acceso a GitHub.

## Descargar la aplicación

[Descarga el ZIP para Apple Silicon e Intel](https://github.com/Dinar987/VPSDesk/releases/latest/download/VPSDesk-macOS-universal.zip). Descomprímelo y mueve **VPS Desk.app** a Aplicaciones. Al actualizar, cierra la versión anterior con **⌘Q** y vuelve a abrir la aplicación. La suma de verificación está en la [página de la versión](https://github.com/Dinar987/VPSDesk/releases/latest).

Carece de firma Developer ID y de notarización de Apple, por lo que Gatekeeper puede bloquear el primer inicio.

## ¿VPS Desk, una terminal SSH o una carpeta montada con SSHFS?

| Forma de trabajar | Qué ocurre con los archivos | Cuándo conviene |
| --- | --- | --- |
| Terminal SSH | Entras en el VPS y ejecutas la CLI en un directorio remoto. Comparas versiones con Git o diff y decides cómo transferir los cambios. | Ya tienes configurado el servidor y te basta con la terminal y tus scripts. |
| Carpeta montada con SSHFS | Montas el directorio del VPS en el Mac por SFTP. Al guardar en esa carpeta, modificas el archivo remoto. | Quieres editar los archivos del servidor con tu editor habitual. [Cómo funciona SSHFS](https://github.com/libfuse/sshfs) |
| VPS Desk | El asistente configura el servidor. Eliges los archivos para el chat, el agente modifica su copia, y tú revisas las diferencias y aplicas archivos o fragmentos en el Mac. | Quieres un chat, una terminal integrada y decidir qué cambios llegan al proyecto local. |

Si alternas entre el editor del Mac y el agente remoto, activa el envío automático al VPS en ese chat. Mientras la aplicación esté abierta, enviará los cambios guardados y los nuevos archivos de código que cumplan los filtros. Puedes usar la copia temporal del chat o conectar un repositorio Git existente en una carpeta persistente del VPS. En este último caso el agente tiene acceso a toda esa carpeta. Los cambios del agente llegan al Mac cuando los revisas y los aceptas.

## Cómo usar herramientas MCP a través de tu Mac

Abre **MCP** (Model Context Protocol) en el chat y elige qué herramientas puede usar el agente para esa tarea. Desde tu Mac, VPS Desk recoge la solicitud del agente en el VPS por SSH, comprueba el permiso, te muestra los argumentos si hace falta aprobación, llama al servidor MCP local y devuelve el resultado al agente. Mantén la aplicación abierta durante la llamada.

La configuración de la conexión y las credenciales de MCP permanecen en el Mac. Tú decides qué herramientas ve el agente. Tu servidor MCP determina el contenido de cada respuesta. Configúralo para devolver solo las líneas pertinentes y eliminar los tokens y los datos personales antes de enviar el resultado al VPS. Para el diagnóstico, la pestaña de registros permite conceder acceso a los registros de un solo servicio durante una hora. Puedes revocarlo antes.

## Qué necesitas

- Un Mac con Apple Silicon o Intel y macOS 12 o posterior.
- Un VPS dedicado con Ubuntu Server 24.04 o 26.04 LTS y systemd. Para la primera conexión por SSH necesitas acceso como root o como usuario con permisos de sudo. El asistente está pensado para un solo propietario por VPS. Cada chat tiene su propio directorio de trabajo y los procesos de los agentes comparten una cuenta del sistema.
- Una cuenta del agente que vayas a utilizar. Para abrir el escritorio remoto e iniciar sesión desde él, instala TigerVNC Viewer en tu Mac.

## Primeros pasos y configuración automática del VPS

El asistente instala Claude Code y Antigravity en tu VPS dedicado con Ubuntu y configura el acceso por clave SSH. Puedes elegir ruso, inglés o chino simplificado en los ajustes de idioma. Los pasos siguientes muestran los nombres de los controles en ruso.

1. Abre **Настройки** (Ajustes), introduce la dirección del VPS y pulsa **Проверить SSH** (Comprobar SSH). Compara la huella de la clave del servidor con la que aparece en la consola de tu proveedor. Conserva el acceso a esa consola por si necesitas recuperar el servidor. El asistente activa el cortafuegos UFW y deshabilita tanto el acceso como root por SSH como la autenticación por contraseña por SSH.
2. Pulsa **Настроить сервер** (Configurar servidor). Cuando termine la instalación, inicia sesión en tu cuenta del agente desde **Лимиты агентов** (Límites de los agentes).
3. Pulsa **Новый проект** (Nuevo proyecto), elige una carpeta y marca los archivos que quieres enviar. Escribe la tarea en el chat. Si cierras la aplicación, la tarea en curso sigue ejecutándose en el VPS hasta que necesite una respuesta tuya o datos de tu Mac.
4. Pulsa **Проверить изменения** (Revisar cambios), marca los fragmentos que quieras conservar y selecciona **Применить на Mac** (Aplicar en el Mac). Si has editado el mismo archivo en tu Mac mientras tanto, la aplicación te avisará del conflicto.

La copia de trabajo está en el VPS. El historial y las instantáneas de la sesión se guardan en el Mac.

La configuración del VPS, el almacenamiento de datos, el uso de varios chats por proyecto y la descarga de archivos se explican en la [guía de uso en ruso](docs/usage.md).

## Compilar y ejecutar

Necesitas las herramientas de línea de comandos de Xcode y una compilación de Python 3.12 para cada arquitectura de Mac. Ejecuta estos comandos desde la raíz del repositorio. El primero usa `uv` para descargar ambas compilaciones de Python.

```sh
uv python install --no-bin cpython-3.12-macos-aarch64-none cpython-3.12-macos-x86_64-none
./build.sh
open "build/VPS Desk.app"
```

El script compila una aplicación universal para Mac que incluye Python y le aplica una firma ad hoc local. También guarda `VPSDesk-macOS-universal.zip` y `SHA256SUMS.txt` en `build/` tras comprobar si el ZIP contiene rutas de carpetas personales de macOS.

## Pruebas

Ejecuta las pruebas locales desde la raíz del repositorio en un Mac con Python 3.11 o 3.12.

```sh
python3 -B -m unittest -q test_desk test_setup test_downloads test_chat_mcp test_terminal test_workspace_sync test_release_tools
```

Las pruebas usan archivos temporales y respuestas simuladas de los agentes. Puedes ejecutarlas sin conectarte a un VPS.
