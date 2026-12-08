# VPS Desk

[Русский](README.md) · [English](README.en.md) · [Español](README.es.md) · [简体中文](README.zh-CN.md)

VPS Desk es una aplicación para macOS que te permite trabajar con Claude Code y Antigravity en tu propio VPS. Eliges los archivos del proyecto en tu Mac, le pides una tarea al agente en el chat y revisas sus cambios. Puedes aplicar un archivo entero o solo los fragmentos que te interesen.

Por ejemplo, tienes cambios pendientes en dos archivos. Puedes enviarlos por SSH, pedirle al agente que corrija una prueba y recuperar un solo cambio. Para hacerlo no necesitas crear un commit ni darle acceso a GitHub.

## Qué necesitas

- Un Mac con Apple Silicon o Intel y macOS 12 o posterior.
- Un VPS dedicado con Ubuntu Server 24.04 o 26.04 LTS y systemd. Para la primera conexión por SSH necesitas acceso como root o como usuario con permisos de sudo. El asistente está pensado para un solo propietario por VPS. Cada chat tiene su propio directorio de trabajo y los procesos de los agentes comparten una cuenta del sistema.
- Una cuenta del agente que vayas a utilizar. Para abrir el escritorio remoto e iniciar sesión desde él, instala TigerVNC Viewer en tu Mac.

## Descargar la aplicación

[Descarga el ZIP para Apple Silicon e Intel](https://github.com/Dinar987/VPSDesk/releases/latest/download/VPSDesk-macOS-universal.zip). Descomprímelo y mueve **VPS Desk.app** a Aplicaciones. Al actualizar, cierra la versión anterior con **⌘Q** y vuelve a abrir la aplicación. La suma de verificación está en la [página de la versión](https://github.com/Dinar987/VPSDesk/releases/latest).

Carece de firma Developer ID y de notarización de Apple, por lo que Gatekeeper puede bloquear el primer inicio.

## Compilar y ejecutar

Necesitas las herramientas de línea de comandos de Xcode y una compilación de Python 3.12 para cada arquitectura de Mac. Ejecuta estos comandos desde la raíz del repositorio. El primero usa `uv` para descargar ambas compilaciones de Python.

```sh
uv python install --no-bin cpython-3.12-macos-aarch64-none cpython-3.12-macos-x86_64-none
./build.sh
open "build/VPS Desk.app"
```

El script compila una aplicación universal para Mac que incluye Python y le aplica una firma ad hoc local. También guarda `VPSDesk-macOS-universal.zip` y `SHA256SUMS.txt` en `build/` tras comprobar si el ZIP contiene rutas de carpetas personales de macOS.

## Primera sesión

Puedes elegir ruso, inglés o chino simplificado en los ajustes de idioma. Los pasos siguientes muestran los nombres de los controles en ruso.

1. Abre **Настройки** (Ajustes), introduce la dirección del VPS y pulsa **Проверить SSH** (Comprobar SSH). Compara la huella de la clave del servidor con la que aparece en la consola de tu proveedor. Conserva el acceso a esa consola por si necesitas recuperar el servidor. El asistente activa el cortafuegos UFW y deshabilita tanto el acceso como root por SSH como la autenticación por contraseña por SSH.
2. Pulsa **Настроить сервер** (Configurar servidor). Cuando termine la instalación, inicia sesión en tu cuenta del agente desde **Лимиты агентов** (Límites de los agentes).
3. Pulsa **Новый проект** (Nuevo proyecto), elige una carpeta y marca los archivos que quieres enviar. Escribe la tarea en el chat. Si cierras la aplicación, la tarea en curso sigue ejecutándose en el VPS hasta que necesite una respuesta tuya o datos de tu Mac.
4. Pulsa **Проверить изменения** (Revisar cambios), marca los fragmentos que quieras conservar y selecciona **Применить на Mac** (Aplicar en el Mac). Si has editado el mismo archivo en tu Mac mientras tanto, la aplicación te avisará del conflicto.

La copia de trabajo se guarda en el VPS. El historial y las instantáneas de la sesión se guardan en tu Mac. El acceso a los registros se concede por separado para el servicio que elijas. Si lo autorizas, tu servidor MCP local debe eliminar los secretos y los datos personales antes de enviar los registros al agente.

Abre **MCP** en el chat para elegir las herramientas y los permisos de este Mac o añadir un servidor stdio desde un archivo JSON o TOML.

La configuración del VPS, el almacenamiento de datos, el uso de varios chats por proyecto y la descarga de archivos se explican en la [guía de uso en ruso](docs/usage.md).

## Pruebas

Ejecuta las pruebas locales desde la raíz del repositorio en un Mac con Python 3.11 o 3.12.

```sh
python3 -B -m unittest -q test_desk test_setup test_downloads
```

Las pruebas usan archivos temporales y respuestas simuladas de los agentes. Puedes ejecutarlas sin conectarte a un VPS.
