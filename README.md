# shaka-proxy

`shaka-proxy` es un proxy para convertir streams **MPEG-DASH, Smooth Streaming o HLS** en una salida **MPEG-TS o HLS** que se pueda abrir directamente con VLC, ffplay u otros reproductores IPTV.

Está pensado sobre todo para streams DASH en directo. El proxy lee el MPD, selecciona las pistas de vídeo y audio, descarga los fragmentos que van apareciendo y, si el contenido usa **CENC/ClearKey**, utiliza **Shaka Packager** para descifrarlo con las claves que se hayan configurado. Después **FFmpeg** remultiplexa el resultado a MPEG-TS sin volver a codificar el vídeo.

La idea es esta:

```text
MPD + segmentos DASH
        │
        ▼
   shaka-proxy
        │
        ├── descarga y sigue el directo
        ├── Shaka Packager (si hay cifrado)
        └── FFmpeg
        │
        ▼
 MPEG-TS / HLS
        │
        ▼
       VLC
```

Al final, en vez de tener que abrir el MPD original y gestionar todo lo que hay detrás, el cliente puede usar una URL normal:

```text
http://127.0.0.1:8090/live/3e7c7e64b3c366ad87d1826a/stream.ts
```

o:

```text
http://127.0.0.1:8090/live/3e7c7e64b3c366ad87d1826a/index.m3u8
```

> `shaka-proxy` no obtiene claves DRM ni solicita licencias. Las claves ClearKey, tokens, cookies o credenciales que necesite un origen deben ser proporcionadas por el usuario. Úsalo únicamente con contenido para el que tengas autorización.

---

## Qué puede hacer

Actualmente el proxy incluye, entre otras cosas:

- DASH en directo a MPEG-TS.
- **Smooth Streaming (ISM/ISML)** en directo, con la misma salida MPEG-TS/HLS, incluido PlayReady/PIFF con clave del usuario.
- **HLS de entrada** (`.m3u8`/`.m3u`): listas maestras y de medios, MPEG-TS y fMP4, AES-128 y SAMPLE-AES con claves proporcionadas.
- Resolución de `BaseURL` en los niveles MPD, Period, AdaptationSet y Representation.
- Salida HLS.
- Streams CENC/ClearKey mediante Shaka Packager.
- Streams DASH sin cifrar.
- Remux con FFmpeg usando `-c copy`, sin transcodificación.
- Selección automática de calidad con límite configurable.
- Selección de audio.
- Subtítulos TTML/WebVTT convertidos a subtítulos DVB.
- Listas M3U como entrada.
- `#KODIPROP:inputstream.adaptive.license_key`.
- ClearKey en formato KID/KEY, JSON y JWK.
- Headers por canal.
- User-Agent y Referer personalizados.
- Tokens que se pueden actualizar desde un archivo sin reiniciar el proxy.
- Reintentos cuando el CDN todavía no tiene disponible un segmento.
- Caché compartida entre clientes.
- Un solo pipeline de procesamiento por canal aunque haya varios espectadores.
- Continuidad MPEG-TS independiente para cada conexión.
- HLS generado a partir de los mismos segmentos ya procesados.
- EPG XMLTV.
- Playlist M3U final generada automáticamente.
- Panel de estado y endpoint JSON.
- Límite de canales activos y cierre automático de sesiones inactivas.
- Proxy de salida, bind a una IP concreta y DNS de egress.
- Soporte para varias instancias usando el mismo código.

---

## Índice

- [Cómo funciona](#cómo-funciona)
- [DASH, CENC y ClearKey](#dash-cenc-y-clearkey)
- [Smooth Streaming (ISM/ISML)](#smooth-streaming-ismisml)
- [HLS de entrada](#hls-de-entrada)
- [Qué hace Shaka Packager](#qué-hace-shaka-packager)
- [Qué hace FFmpeg](#qué-hace-ffmpeg)
- [Sincronía de audio y vídeo](#sincronía-de-audio-y-vídeo)
- [Selección de vídeo](#selección-de-vídeo)
- [Selección de audio](#selección-de-audio)
- [Subtítulos](#subtítulos)
- [Seguimiento del directo](#seguimiento-del-directo)
- [Reintentos y segmentos que todavía no existen](#reintentos-y-segmentos-que-todavía-no-existen)
- [Caché](#caché)
- [Varios clientes y continuidad MPEG-TS](#varios-clientes-y-continuidad-mpeg-ts)
- [Salida MPEG-TS](#salida-mpeg-ts)
- [Salida HLS](#salida-hls)
- [M3U de entrada](#m3u-de-entrada)
- [Headers por canal](#headers-por-canal)
- [Tokens dinámicos](#tokens-dinámicos)
- [Acceso al CDN](#acceso-al-cdn)
- [Playlist generada](#playlist-generada)
- [EPG / XMLTV](#epg--xmltv)
- [Estado](#estado)
- [Gestión de sesiones](#gestión-de-sesiones)
- [Instalación](#instalación)
- [Configuración](#configuración)
- [Arranque](#arranque)
- [Reverse proxy / HTTPS](#reverse-proxy--https)
- [Logs](#logs)
- [Tests](#tests)
- [Limitaciones](#limitaciones)

---

# Cómo funciona

Cuando alguien abre un canal, `shaka-proxy` crea una sesión para ese canal o reutiliza la que ya exista.

A partir de ahí el proceso es más o menos este:

```text
Cliente pide /live/3e7c7e64b3c366ad87d1826a/stream.ts
              │
              ▼
       cargar / actualizar MPD
              │
              ▼
      elegir vídeo y audio
              │
              ▼
      localizar nuevos segmentos
              │
              ▼
        descargar fragmentos
              │
              ▼
        Shaka Packager
              │
              ▼
            FFmpeg
              │
              ▼
          segmento .ts
              │
        ┌─────┴─────┐
        ▼           ▼
    stream.ts      HLS
```

El MPD se sigue actualizando mientras el canal esté activo. Cuando aparecen nuevos fragmentos, se procesan en orden y se añaden a la ventana del canal.

Una cosa importante es que el procesamiento se hace **por canal**, no por cliente.

Si hay tres VLC viendo el mismo canal:

```text
                    ┌── VLC 1
DASH → Shaka → TS ──┼── VLC 2
                    └── VLC 3
```

No se lanzan tres pipelines completos contra el origen. Los clientes comparten los segmentos que ya ha preparado la sesión del canal.

---

# DASH, CENC y ClearKey

## DASH

Un stream DASH no suele ser un flujo único. El MPD describe varias pistas y una serie de fragmentos pequeños.

Por ejemplo:

```text
manifest.mpd

video/
  init.mp4
  100.m4s
  101.m4s
  102.m4s

audio/
  init.mp4
  300.m4s
  301.m4s
  302.m4s
```

El MPD también puede ofrecer varias calidades de vídeo, diferentes audios, codecs, bitrates, etc.

`shaka-proxy` analiza esa información y decide qué representación utilizar.

## CENC

Si el contenido está cifrado con CENC, los fragmentos descargados no se pueden mandar directamente a FFmpeg como si estuvieran en claro.

En el MPD puede aparecer un `default_KID`. Ese KID identifica la clave que corresponde a una pista.

```text
KID  ->  KEY
```

La KEY no se obtiene del MPD. Tiene que estar ya disponible en la configuración del canal.

## ClearKey

Una entrada M3U puede incluir una clave de esta forma:

```m3u
#KODIPROP:inputstream.adaptive.license_type=clearkey
#KODIPROP:inputstream.adaptive.license_key={00112233445566778899aabbccddeeff:ffeeddccbbaa99887766554433221100}
```

El parser también entiende otros formatos habituales, como un objeto JSON KID -> KEY o una estructura JWK ClearKey.

No es necesario que audio y vídeo utilicen la misma clave. Si el MPD usa KID diferentes, el proxy puede pasar varias claves a Shaka.

---

# Smooth Streaming (ISM/ISML)

Además de DASH, el proxy acepta canales **Smooth Streaming**. Se detectan por la URL (`.../canal.ism/Manifest`, `.../canal.isml/manifest`) y se usan igual que un MPD en el M3U de entrada, con los mismos headers, tokens, bind/DNS de egress y claves:

```m3u
#EXTINF:-1,Canal Smooth
#KODIPROP:inputstream.adaptive.license_key={kid:key}
https://host/canal.isml/manifest
```

Si la URL contiene `.mpd` (por ejemplo `canal.ism/.mpd`) se trata como DASH.

Un fragmento Smooth es un `moof+mdat` suelto, y para llevarlo a MPEG-TS hacen falta tres cosas que DASH ya trae resueltas:

1. **No hay init segment.** Se sintetiza un `ftyp+moov` desde `CodecPrivateData` (avcC para H.264, esds para AAC; para AC-3/E-AC-3 basta la entrada `ac-3`/`ec-3`, FFmpeg lee los parámetros de las tramas).
2. **No hay `tfdt`.** Se inserta el tiempo absoluto del manifiesto en cada fragmento, igual que el `$Time$` de DASH, así que el reloj común y el offset de MPEG-TS funcionan sin cambios.
3. **Los chunks de audio y vídeo no coinciden.** Cada chunk de audio se asigna al segmento de vídeo en el que empieza, de modo que el audio queda cubierto una sola vez, sin huecos ni solapes.

Las URLs se construyen con la plantilla `QualityLevels({bitrate})/Fragments(video={start time})`, y el query del manifiesto (tokens) se hereda en cada fragmento.

## PlayReady / PIFF

Los fragmentos cifrados (`senc` o la caja `uuid` PIFF, AES-CTR) se descifran en Python con la clave que se haya configurado, sin Shaka Packager. Se usa el KID de `ProtectionHeader` para elegir la clave; si no coincide con ninguno, se usa la primera. El proxy **no** pide licencias ni obtiene claves. Si un fragmento está cifrado y el canal no tiene clave, el segmento falla con un error explícito en vez de producir vídeo corrupto.

Se pasan todas las pistas de audio AAC (`AACL`/`AACH`), AC-3 y E-AC-3 (`AC-3`/`EC-3`) y todas las de subtítulos TTML (ver [Subtítulos](#subtítulos)). Limitaciones de Smooth: vídeo solo H.264 (sin HEVC), y la calidad de vídeo se elige al arrancar la sesión.

---

# HLS de entrada

Las URLs cuya ruta termina en `.m3u8` o `.m3u` se procesan como HLS. Se admiten listas maestras, selección de calidad con `max_height`, audio integrado o separado, segmentos MPEG-TS y fMP4 con `EXT-X-MAP`, y recursos con `EXT-X-BYTERANGE`. Los redirects determinan la base de las URLs relativas y se conservan las consultas firmadas de cada recurso.

El cifrado **AES-128** admite claves binarias de 16 bytes desde una URI HTTP(S), IV explícito o derivado de `MEDIA-SEQUENCE`, rotación de claves y `METHOD=NONE`. **SAMPLE-AES en MPEG-TS H.264/AAC**, como el ejemplo `mvhls.m3u`, admite claves KID/KEY en `#KODIPROP:inputstream.adaptive.license_key`. Los descriptores `skd://` del ejemplo aportan KID e IV; el proxy usa la clave configurada, sin solicitar licencias FairPlay. Un KID explícito sin su clave produce un error, sin probar otra clave.

Las salidas siguen siendo `/live/<id>/stream.ts` y `/live/<id>/index.m3u8`. El estado muestra `HLS · DRM` o `HLS · CLEAR`, con el método de cifrado en el detalle. Usa el mismo egress, proxy, headers y opción `cdn_token_enabled` que DASH/Smooth.

HLS requiere **FFmpeg y FFprobe** en el mismo directorio. FFmpeg recibe únicamente listas, medios y claves locales; el proxy realiza todas las descargas. Los archivos de claves tienen permisos `0600` y se eliminan al terminar cada fragmento, incluso si falla o se cancela. Se conservan como máximo 32 descriptores por pista, la caché de salida respeta `hls_window`, y al cerrar la sesión se elimina su contenido. No se guarda el historial del directo.

Esta entrada sigue segmentos completos de directo; no implementa partes LL-HLS, subtítulos HLS, negociación de licencias DRM ni reproducción VOD/catchup. SAMPLE-AES en fMP4 depende del soporte de cifrado de FFmpeg y no está validado por estas pruebas.

La interpretación de manifiestos sigue [RFC 8216](https://www.rfc-editor.org/rfc/rfc8216). El manejo de claves de prueba FairPlay usa el formato `identity` descrito por [Apple TN2454](https://developer.apple.com/library/archive/technotes/tn2454/_index.html).

# Qué hace Shaka Packager

Shaka Packager se utiliza para procesar cada pista DASH.

Para un segmento concreto, el proxy descarga:

```text
init segment
+
media segment
```

y prepara un archivo temporal que Shaka pueda procesar.

Si el canal tiene claves configuradas, se construye el argumento de raw keys:

```text
label=k0:key_id=<KID>:key=<KEY>
label=k1:key_id=<KID>:key=<KEY>
...
```

y Packager se ejecuta con raw-key decryption.

El flujo queda así:

```text
init + fragmento cifrado
          │
          │ KID / KEY
          ▼
    Shaka Packager
          │
          ▼
     pista en claro
```

Si el stream no está cifrado, el mismo pipeline puede procesarlo sin activar el descifrado.

`shaka-proxy` no implementa el cifrado/descifrado CENC por su cuenta. Esa parte se deja a Shaka Packager.

---

# Qué hace FFmpeg

Después de Shaka quedan las pistas de vídeo y audio procesadas, pero siguen estando en el formato de entrada usado por DASH/fMP4.

FFmpeg se encarga de remultiplexarlas a MPEG-TS.

No se pretende transcodificar:

```text
H.264  -> H.264
HEVC   -> HEVC
audio  -> mismo audio
```

El pipeline usa `-c copy`, por lo que normalmente el coste de CPU es mucho menor que el de volver a codificar el canal y no se pierde calidad por una nueva compresión.

Para H.264 y HEVC se aplican los bitstream filters necesarios para llevar el vídeo de MP4 al formato esperado dentro de MPEG-TS.

---

# Sincronía de audio y vídeo

Audio y vídeo no tienen por qué empezar exactamente en el mismo timestamp dentro de cada fragmento.

El proxy intenta conservar el reloj original de DASH para no introducir pequeños saltos o drift al juntar los segmentos.

FFmpeg trabaja con los timestamps originales y aplica un offset común cuando hace falta mantenerlos positivos.

Esto es especialmente importante en un stream que puede quedarse abierto durante horas: un pequeño error repetido en cada fragmento terminaría notándose bastante.

---

# Selección de vídeo

El MPD puede ofrecer varias representaciones:

```text
576p
720p
1080p
2160p
```

El proxy las ordena principalmente por resolución y bitrate.

La altura máxima se controla con:

```json
"max_height": 1080
```

Con ese valor intentará utilizar la mejor representación disponible hasta 1080p.

Con:

```json
"max_height": 0
```

no se aplica un límite de altura.

También se ignoran representaciones que parecen estar destinadas a I-frames/trick mode en lugar de reproducción normal.

---

# Selección de audio

El proxy busca los `AdaptationSet` de audio del MPD.

Desde la versión 1.0.6 se incluyen todas las pistas de audio procesables, con una
representación de la mejor calidad disponible por pista. El español aparece
primero y se marca como predeterminado al remultiplexar; se reconocen `spa`,
`es` y variantes como `es-ES`. Si no hay español se conserva el orden del MPD.

Cuando el contenido está cifrado también se comprueba que exista una clave
conocida para el KID de cada pista. Los audios se incluyen tanto en `stream.ts`
como en los segmentos TS de HLS, con su etiqueta de idioma.

El reproductor puede aplicar su propia preferencia de idioma. Procesar más
pistas aumenta las descargas y el trabajo por segmento; un fallo de audio
mantiene los reintentos existentes para evitar publicar segmentos incompletos.

---

# Subtítulos

Desde la versión 1.2.0 se incluyen todas las pistas de subtítulos de texto, con
el español primero:

- DASH: `AdaptationSet` de texto en fMP4 (`stpp` TTML, `wvtt` WebVTT) o
  segmentos TTML/WebVTT sueltos, siempre que no estén cifrados;
- Smooth: `StreamIndex Type="text"` con `FourCC="TTML"`.

Un MPEG-TS no admite subtítulos de texto: FFmpeg los escribiría como datos
opacos que VLC, ExoPlayer/TiviMate o Kodi no muestran. Por eso el proxy lee los
textos y sus tiempos, los dibuja con Pillow (texto blanco con borde negro, en un
lienzo 1920x1080 que el reproductor escala) y los codifica como **subtítulos
DVB** (ETSI EN 300 743), que FFmpeg copia en el TS con su etiqueta de idioma.
Cada segmento empieza repitiendo lo que hay en pantalla, así que un cliente que
entra a mitad de una frase la ve igual. No vienen activados por defecto: se
eligen en el reproductor.

Los subtítulos son opcionales: si su descarga falla, el segmento sale igual sin
texto y no se reintenta ni se retrasa el vídeo. Necesitan `pillow`
(`requirements.txt`); sin Pillow, o con `"subtitles": false` en `config.json`,
se ignoran. Las pistas de subtítulos en imagen (PNG dentro de TTML) no se
admiten.

---

# Seguimiento del directo

Una vez iniciada una sesión, el proxy no vuelve a empezar desde cero con cada cliente.

Mantiene una posición dentro del directo y va actualizando el MPD para encontrar los nuevos segmentos.

Al empezar intenta entrar cerca del borde del directo, pero utilizando un segmento que ya debería estar cerrado y disponible en el CDN.

Después continúa en orden:

```text
... 100 101 102 103 104 105 ...
                ↑
              inicio
```

y pasa a:

```text
103 -> 104 -> 105 -> 106 -> ...
```

Si el MPD cambia de representación de vídeo o audio, la sesión cambia de generación y evita mezclar segmentos producidos con configuraciones incompatibles.

---

# Reintentos y segmentos que todavía no existen

En streaming en directo es bastante normal que un MPD anuncie un segmento y que algún nodo del CDN tarde un poco más en tenerlo listo.

Por eso una descarga no se da por perdida inmediatamente ante determinados errores.

Se contemplan respuestas temporales como:

```text
404
425
429
500
502
503
```

y se reintenta durante un pequeño periodo.

El número general de intentos se puede ajustar con:

```json
"cdn_retries": 3
```

Además, si un segmento falla repetidamente, `segment_failures_before_skip` limita cuánto tiempo puede bloquear el avance del canal.

```json
"segment_failures_before_skip": 2
```

Después de superar ese umbral se marca como fallido y el productor puede continuar con los siguientes segmentos.

---

# Caché

Los segmentos MPEG-TS terminados se mantienen en una pequeña ventana local.

```json
"hls_window": 6
```

Con una ventana de 6, el proxy conserva aproximadamente los últimos seis segmentos preparados.

Esa caché la comparten:

- los clientes de `stream.ts`;
- la salida HLS;
- nuevas conexiones que entren al canal.

Los segmentos antiguos se van eliminando junto con el estado interno que ya no hace falta, de forma que una sesión que permanezca abierta durante mucho tiempo no tenga que conservar todo el historial del canal.

Los buffers de vídeo y audio de trabajo se liberan al terminar cada segmento, también si el canal sigue abierto durante horas. Los helpers de procesamiento no mantienen referencias circulares a esos buffers en la versión compilada.

La caché compartida de initialization segments tiene un límite de 16 MiB y 128 entradas: descarta primero las menos utilizadas recientemente y elimina las de un canal al cerrar su sesión.

---

# Varios clientes y continuidad MPEG-TS

Aunque el contenido procesado se comparta, cada conexión a `stream.ts` tiene su propio estado MPEG-TS.

Los paquetes TS utilizan continuity counters por PID. Si se concatena contenido sin tener esto en cuenta, algunos reproductores pueden interpretar que existen pérdidas o discontinuidades.

Por eso `shaka-proxy` ajusta los continuity counters al enviar los paquetes a cada cliente.

```text
segmentos compartidos
       │
       ├── VLC 1 -> continuidad propia
       ├── VLC 2 -> continuidad propia
       └── VLC 3 -> continuidad propia
```

Los `.ts` almacenados no se modifican; el ajuste se hace durante la entrega al cliente.

---

# Evitar procesar dos veces el mismo segmento

Cada segmento tiene sincronización propia.

Si el productor, HLS o varios clientes necesitan el mismo fragmento a la vez, el primero lo procesa y el resto reutiliza el resultado cuando está listo.

Esto evita lanzar Shaka y FFmpeg dos veces para el mismo timestamp.

---

# Salida MPEG-TS

La salida principal de un canal es:

```text
/live/<id>/stream.ts
```

Ejemplo:

```bash
vlc http://127.0.0.1:8090/live/3e7c7e64b3c366ad87d1826a/stream.ts
```

`stream.ts` es una respuesta HTTP continua.

Los segmentos se van escribiendo a medida que están disponibles y la entrega se acompasa para no mandar varios segundos de vídeo de golpe y quedarse esperando después.

La respuesta utiliza `video/mp2t` y desactiva el buffering de reverse proxies compatibles mediante:

```text
X-Accel-Buffering: no
```

---

# Salida HLS

También se genera:

```text
/live/<id>/index.m3u8
```

Los segmentos de la playlist se sirven en:

```text
/live/<id>/seg_<timestamp>.ts
```

El HLS utiliza la misma caché MPEG-TS que `stream.ts`, por lo que no hace falta volver a procesar el canal solo por utilizar la salida HLS.

La ventana se controla con `hls_window`.

Ejemplo:

```bash
vlc http://127.0.0.1:8090/live/3e7c7e64b3c366ad87d1826a/index.m3u8
```

---

# M3U de entrada

La lista de canales se indica con:

```json
"source_m3u": "channels.m3u"
```

Una entrada DASH mínima puede ser:

```m3u
#EXTM3U

#EXTINF:-1 tvg-id="demo" tvg-name="Canal Demo",Canal Demo
https://example.invalid/live/manifest.mpd
```

Con ClearKey:

```m3u
#EXTM3U

#EXTINF:-1 tvg-id="demo" tvg-name="Canal Demo",Canal Demo
#KODIPROP:inputstream=inputstream.adaptive
#KODIPROP:inputstream.adaptive.manifest_type=mpd
#KODIPROP:inputstream.adaptive.license_type=clearkey
#KODIPROP:inputstream.adaptive.license_key={00112233445566778899aabbccddeeff:ffeeddccbbaa99887766554433221100}
https://example.invalid/live/manifest.mpd
```

Las líneas `#KODIPROP` pueden quedarse en la lista aunque el cliente final sea VLC. El proxy lee lo que necesita y no depende de que VLC entienda esas propiedades.

---

# Headers por canal

Se pueden indicar User-Agent y Referer mediante las opciones habituales de VLC:

```m3u
#EXTVLCOPT:http-user-agent=Mozilla/5.0
#EXTVLCOPT:http-referrer=https://example.invalid/
```

También se pueden añadir headers detrás de la URL:

```text
https://example.invalid/manifest.mpd|Header=Value|Otro-Header=Value
```

Estos headers se utilizan al acceder al MPD y a los recursos del origen según corresponda.

Para valores globales existen:

```json
"default_ua": "Mozilla/5.0 Proxy-Shaka",
"referer": "",
"origin": ""
```

No metas tokens, claves o credenciales reales en una playlist que vayas a subir al repositorio.

---

# Tokens dinámicos

Hay soporte para cargar `x-tcdn-token` desde un archivo independiente.

En `config.json`:

```json
"token_file": "token.json"
```

Ejemplo del archivo:

```json
{
  "access_token": "TOKEN",
  "access_token_exp": 1770000000
}
```

El proxy comprueba si el archivo cambia y vuelve a leer el token sin necesidad de reiniciar todo el proceso.

Esto viene bien cuando otro script se encarga de renovar la autenticación:

```text
script de login/renovación
          │
          ▼
      token.json
          │
          ▼
     shaka-proxy
```

`shaka-proxy` únicamente consume el valor. No implementa el login ni la renovación específica de ningún proveedor.

---

# Acceso al CDN

Las descargas del origen admiten dos transportes: `curl` (por defecto) y
`aiohttp` (`"origin_transport": "aiohttp"`). Con muchos canales conviene
`aiohttp`: reutiliza conexiones HTTP/TLS y caché DNS, y evita arrancar un
proceso y crear archivos temporales por cada petición. Los dos transportes
respetan las cabeceras, redirecciones, proxy y salida WireGuard configurados.

Esto permite controlar algunas cosas que son útiles cuando el servidor tiene varias salidas de red:

- IPv4.
- HTTP/1.1.
- redirects.
- timeouts.
- reintentos.
- headers.
- bind a una IP/interfaz.
- proxy.
- resolución DNS específica.

## Proxy

```json
"proxy_url": "socks5://127.0.0.1:1080"
```

Si está configurado, las conexiones de origen pueden salir por ese proxy.
Para usar un proxy únicamente en las peticiones de manifiestos, deja el proxy
general vacío y configura `manifest_proxy_url`.

```json
{
  "proxy_url": "",
  "manifest_proxy_url": "socks5h://proxy.example:1080"
}
```

La ruta del manifiesto se mantiene durante los reintentos y las redirecciones de
DASH, Smooth y las listas HLS. Los segmentos y las inicializaciones mantienen la
ruta general. Si se configura `egress_bind`, la interfaz local tiene prioridad
sobre ambos proxies. Si el proxy falla, el servidor conserva la ruta configurada
en los reintentos.

El cliente SOCKS vuelve a resolver el nombre del proxy al abrir una conexión TCP.
Las conexiones que siguen funcionando se reutilizan con `aiohttp`. Tras dos fallos
de conexión consecutivos en la descarga de segmentos, el canal vuelve a solicitar
su manifiesto con esperas de 5, 10, 20, 40 y hasta 60 segundos. Una entrega
correcta restablece el intervalo. Los demás canales conservan sus conexiones.

## Bind a una IP

```json
"egress_bind": "172.18.10.2"
```

Permite forzar la conexión hacia el CDN a través de una dirección local concreta.

Puede ser útil con WireGuard, policy routing o servidores con varias interfaces.

## DNS de egress

```json
"egress_dns": "1.1.1.1"
```

Cuando se utiliza junto con `egress_bind`, la resolución se realiza usando ese
camino de salida. `curl` recibe la IP resuelta; `aiohttp` utiliza el resolver de
egress y almacena el resultado en su caché DNS.

---

# Playlist generada

El proxy genera automáticamente:

```text
/playlist.m3u8
```

Las entradas DASH se sustituyen por la URL local del proxy.

Por ejemplo:

```text
https://cdn.example/manifest.mpd
```

pasa a ser algo como:

```text
http://127.0.0.1:8090/live/3e7c7e64b3c366ad87d1826a/stream.ts
```

Las entradas de la M3U que no sean DASH pueden mantenerse como passthrough con su URL original.

De esta manera la misma lista puede mezclar canales procesados por `shaka-proxy` y canales normales.

---

# Identificadores de canal

Desde la versión 1.0.7, las URLs publicadas contienen un identificador opaco de
24 caracteres hexadecimales. Por ejemplo, el canal `La 1` se sirve en:

```text
/live/83abedb89a2c19d6032309a6/stream.ts
```

El identificador se deriva del slug interno con SHA-256 y permanece estable al
renovar tokens, regenerar listas y reiniciar el servicio. Si cambia el slug
del canal en la lista de entrada, también cambia su identificador.

La lista `/playlist.m3u8` proporciona las URLs correspondientes a cada canal.
Los nombres y metadatos siguen visibles en la lista y en el panel de estado.
HLS también publica los segmentos con el identificador opaco.

Las URLs antiguas con slug siguen siendo compatibles y comparten la misma sesión
y caché que las nuevas. Internamente se conservan los slugs y los sufijos que
distinguen canales con nombres duplicados.

---

# Recarga de channels.m3u

La playlist de entrada se vuelve a leer cuando cambia su fecha de modificación.

Eso permite editar `channels.m3u` y que la lista generada y los endpoints de estado recojan los cambios sin tener que reiniciar necesariamente el servicio completo.

---

# EPG / XMLTV

Si la cabecera M3U tiene `url-tvg`, el proxy puede descargar una guía XMLTV:

```m3u
#EXTM3U url-tvg="https://example.invalid/epg.xml"
```

También acepta XMLTV comprimido:

```m3u
#EXTM3U url-tvg="https://example.invalid/epg.xml.gz"
```

El EPG intenta relacionar los canales con la M3U usando `tvg-id` y nombre.

La comparación de nombres es tolerante con diferencias simples de mayúsculas, acentos, espacios y signos.

La guía se mantiene en memoria, se actualiza periódicamente y se puede consultar en:

```text
/epg
```

Desde la versión 1.0.8, al pasar el ratón sobre un programa se abre una ficha
flotante con el canal, fecha y horario, título, subtítulo, categoría y sinopsis
disponibles en XMLTV. También se puede abrir con el teclado o tocando el programa
en el móvil. Se cierra con Escape o al pulsar fuera; permite mover el ratón sobre
la ficha y desplazarse por descripciones largas.

Desde la versión 1.0.9, la ficha muestra el póster XMLTV a la izquierda, el título
y los datos a la derecha, y la sinopsis debajo. La imagen se carga al abrir la
ficha y se oculta si no está disponible. El cursor del programa es el normal.

---

# Estado

Hay dos endpoints:

```text
/status
/status.json
```

`/status` muestra una página sencilla para ver qué está haciendo el proxy.

Entre los datos disponibles están:

- canales cargados;
- sesiones activas;
- programa que se está emitiendo en cada canal y su horario, según la EPG (hora de Madrid);
- espectadores;
- clientes conectados;
- IP y User-Agent;
- tiempo conectado;
- segmentos en caché;
- resolución y framerate seleccionados;
- esquema de cifrado detectado en las pistas seleccionadas y uso de ClearKey;
- estado del productor;
- estado del token;
- tiempo de actividad/inactividad.

`/status.json` devuelve la misma clase de información en un formato más cómodo para scripts o monitorización.

`cdn_token_enabled` controla el uso del token CDN y su cuadro en esta página. Por defecto es `true`. Con `false` no se consulta `token_file`, no se envía la cabecera `x-tcdn-token` (tampoco desde la M3U) y el cuadro se oculta desde la primera carga; las otras tres tarjetas se redistribuyen. Cambia el booleano en `config.json` y reinicia la instancia para aplicarlo. Esta opción no modifica las tareas externas de renovación del token.

La programación se actualiza sin recargar la página. La guía se carga en segundo plano y se reutiliza entre consultas; si no hay un programa vigente en la EPG, se muestra solo el nombre del canal. No se analiza el vídeo: la información corresponde a la programación de ese canal en la guía.

El badge de estado muestra el formato de entrada y el cifrado, por ejemplo `DASH · DRM` o `ISML · DRM`; los streams sin cifrar muestran `DASH · CLEAR` o `ISML · CLEAR`. Antes de inspeccionar las pistas muestra solo el formato (`DASH` o `ISML`). El detalle de cifrado (`DRM · ClearKey`, cuando corresponda) queda disponible al pasar el cursor, y `/status.json` conserva el campo `encryption` sin exponer claves ni identificadores. La etiqueta aparece centrada a la derecha del nombre y del programa, sin aumentar la altura de la fila.

---

# Gestión de sesiones

Los canales se crean bajo demanda.

La primera petición a:

```text
/live/3e7c7e64b3c366ad87d1826a/stream.ts
```

crea una sesión. Las siguientes reutilizan esa misma sesión mientras siga viva.

El número máximo de canales que pueden estar activos al mismo tiempo se controla con:

```json
"max_channels": 8
```

Si se llega al límite, el proxy intenta cerrar primero una sesión inactiva.

Las sesiones sin clientes se eliminan después de:

```json
"idle_seconds": 45
```

Cuando una sesión se cierra también se detienen su productor y workers y se limpia su caché temporal, manifiesto y referencias a las pistas. Al cerrar la última sesión se realiza una recolección completa y, en sistemas con `malloc_trim`, se devuelve al sistema la memoria libre del asignador. Esto sucede fuera del bucle de eventos y no se ejecuta por cada fragmento.

---

# `public_base`

Por defecto las URLs se pueden construir a partir de la propia petición, pero si el proxy está detrás de un dominio o un reverse proxy conviene configurar:

```json
"public_base": "https://tv.example.com"
```

Entonces `/playlist.m3u8` utilizará:

```text
https://tv.example.com/live/3e7c7e64b3c366ad87d1826a/stream.ts
```

También puede incluir un prefijo:

```json
"public_base": "https://example.com/proxy1"
```

Esto permite montar varias instancias detrás del mismo dominio.

---

# Varias instancias

`PROXY_SHAKA_HOME` permite reutilizar el mismo código con configuraciones independientes.

Por ejemplo:

```text
/opt/shaka-proxy/             # código

/etc/shaka-proxy/a/
    config.json
    channels.m3u
    token.json
    hls/
    logs/

/etc/shaka-proxy/b/
    config.json
    channels.m3u
    token.json
    hls/
    logs/
```

Cada instancia puede tener su propio puerto, M3U, token, caché y logs.

---

# Instalación

## Requisitos

- Python 3.11 o superior.
- `curl`.
- FFmpeg.
- Shaka Packager.
- Un compilador C y las cabeceras de Python para el build actual.
- Dependencias de `requirements.txt`.

Shaka Packager no se incluye en el repositorio.

Puedes dejarlo en:

```text
bin/packager
```

o configurar otra ruta.

Comprueba primero que todo está disponible:

```bash
python3 --version
curl --version
ffmpeg -version
bin/packager --version
```

## Clonar el repo

```bash
git clone https://github.com/mateodd1/shaka-proxy.git
cd shaka-proxy
```

Crear el entorno virtual:

```bash
python3 -m venv .venv
```

El proyecto incluye `build.sh`:

```bash
./build.sh
```

Después copia los ejemplos:

```bash
cp config.example.json config.json
cp channels.example.m3u channels.m3u
```

y edítalos con tu configuración.

---

# Configuración

Ejemplo:

```json
{
  "listen_host": "127.0.0.1",
  "listen_port": 8090,
  "public_base": "",

  "source_m3u": "channels.m3u",
  "token_file": "token.json",
  "cdn_token_enabled": true,

  "proxy_url": "",
  "manifest_proxy_url": "",
  "egress_bind": "",
  "egress_dns": "",

  "referer": "",
  "origin": "",
  "default_ua": "Mozilla/5.0 Proxy-Shaka",

  "max_height": 1080,

  "idle_seconds": 45,
  "max_channels": 8,
  "origin_concurrency": 4,

  "cdn_retries": 3,
  "remux_timeout": 20,
  "segment_failures_before_skip": 2,

  "hls_window": 6,

  "ffmpeg": "/usr/bin/ffmpeg",
  "packager": "bin/packager",

  "hls_dir": "hls",
  "log_dir": "logs"
}
```

Las opciones principales:

| Opción | Uso |
| --- | --- |
| `listen_host` | IP donde escucha el servidor. |
| `listen_port` | Puerto HTTP. |
| `public_base` | URL pública usada al generar enlaces. |
| `source_m3u` | M3U de entrada. |
| `token_file` | Archivo del token dinámico. |
| `cdn_token_enabled` | `true` activa el token CDN y su cuadro de estado; `false` desactiva ambos. Por defecto `true`. |
| `proxy_url` | Proxy general para el acceso al origen. |
| `manifest_proxy_url` | Proxy opcional para manifiestos y listas. Si se deja vacío, se usa la ruta general. |
| `egress_bind` | IP local usada para salir hacia el CDN. |
| `egress_dns` | DNS utilizado con el egress. |
| `referer` | Referer global. |
| `origin` | Origin global. |
| `default_ua` | User-Agent por defecto. |
| `max_height` | Resolución vertical máxima preferida. |
| `subtitles` | `false` desactiva los subtítulos (por defecto activos si hay Pillow). |
| `idle_seconds` | Tiempo antes de cerrar un canal sin clientes. |
| `max_channels` | Máximo de sesiones activas; `0` desactiva el límite. |
| `origin_concurrency` | Máximo global de segmentos descargándose a la vez, compartido entre todos los canales. |
| `origin_transport` | `curl` (por defecto) o `aiohttp`, con conexiones persistentes. |
| `origin_connections` | Máximo de conexiones del transporte `aiohttp` (por defecto 512). |
| `media_process_concurrency` | Máximo global de procesos FFmpeg/Shaka simultáneos (por defecto 16). |
| `cpu_workers` | Procesos para analizar manifiestos y descifrar Smooth en varios núcleos; `0` usa el proceso principal y sus threads. |
| `mux_backend` | `ffmpeg` (por defecto) o `pyav`, que remultiplexa dentro de los workers persistentes. Con PyAV se conservan los subtítulos DVB y se dispone de respaldo por canal. |
| `cdn_retries` | Reintentos para peticiones al CDN. |
| `remux_timeout` | Timeout del remux. |
| `segment_failures_before_skip` | Fallos antes de saltar un segmento. |
| `hls_window` | Tamaño de la ventana HLS/caché. |
| `ffmpeg` | Ruta a FFmpeg. |
| `packager` | Ruta a Shaka Packager. |
| `hls_dir` | Directorio temporal de segmentos. |
| `log_dir` | Directorio de logs. |

---

# Arranque

Desde la raíz del proyecto:

```bash
PROXY_SHAKA_HOME="$PWD" .venv/bin/python run.py
```

Con el puerto del ejemplo:

```text
http://127.0.0.1:8090/
```

Endpoints útiles:

| URL | Descripción |
| --- | --- |
| `/playlist.m3u8` | Playlist lista para usar. |
| `/live/<id>/stream.ts` | MPEG-TS continuo. |
| `/live/<id>/index.m3u8` | HLS. |
| `/live/<id>/seg_<t>.ts` | Segmentos HLS. |
| `/status` | Estado en web. |
| `/status.json` | Estado en JSON. |
| `/epg` | Guía XMLTV. |

Por ejemplo:

```bash
vlc http://127.0.0.1:8090/playlist.m3u8
```

---

# Reverse proxy / HTTPS

Una configuración habitual es dejar `shaka-proxy` escuchando solo en localhost:

```json
"listen_host": "127.0.0.1"
```

y poner Caddy o Nginx delante:

```text
Internet
   │
 HTTPS
   ▼
Caddy / Nginx
   │
 HTTP
   ▼
shaka-proxy
```

Si la URL externa no coincide con la interna, configura `public_base`.

Para `stream.ts` es importante que el reverse proxy no acumule demasiado contenido antes de enviarlo al cliente.

---

# Logs

Los logs se guardan en:

```text
<log_dir>/proxy-shaka.log
```

Hay rotación automática del fichero para que no crezca indefinidamente.

En ellos se pueden ver cosas como:

- inicio y cierre de sesiones;
- cambios de representación;
- conexiones de clientes;
- reintentos del CDN;
- segmentos fallidos;
- errores de Shaka;
- errores de FFmpeg;
- gaps y stalls.

---

# Algunas decisiones de diseño

Hay varias cosas del proyecto que están hechas específicamente pensando en canales en directo.

### No publicar un segmento a medias

Cada segmento se procesa primero dentro de un directorio temporal. El `.ts` final solo aparece cuando Shaka y FFmpeg han terminado correctamente.

Así un cliente no debería poder abrir un fichero que todavía se esté escribiendo.

### Cancelar procesos correctamente

Si una tarea que estaba ejecutando Shaka o FFmpeg expira o se cancela, el proxy intenta terminar también el subprocess.

La idea es no dejar procesos huérfanos después de cerrar una sesión.

### Mantener el orden

Los workers pueden preparar trabajo en paralelo, pero los segmentos se publican siguiendo el orden del directo.

### Recuperarse de un fallo puntual

Que falle un fragmento no debería tirar todo el canal. Se reintenta y, cuando el fallo persiste más de lo razonable, se puede saltar ese timestamp y continuar.

---

# Muchos canales simultáneos

Perfil inicial para dimensionar una instancia con hasta 200 canales:

```json
{
  "max_channels": 0,
  "origin_transport": "aiohttp",
  "origin_concurrency": 256,
  "origin_connections": 512,
  "media_process_concurrency": 16,
  "cpu_workers": 4,
  "mux_backend": "pyav",
  "hls_dir": "/dev/shm/shaka-proxy"
}
```

Las descargas y los procesos multimedia tienen límites independientes. Así un
canal puede descargar mientras otros remultiplexan, y una apertura masiva no
arranca cientos de FFmpeg a la vez. Cada canal admite hasta dos trabajos de
segmento simultáneos. Un fallo de un canal con `aiohttp` no cierra el pool HTTP
que utilizan los demás.

`cpu_workers` reparte el análisis de manifiestos y el descifrado Smooth entre
procesos persistentes para utilizar varios núcleos sin bloquear el servidor
HTTP. La continuidad MPEG-TS usa un bucle nativo en el módulo compilado.

`mux_backend: "pyav"` utiliza las bibliotecas de FFmpeg en esos mismos procesos,
evitando arrancar un ejecutable por cada segmento. Conserva las pistas de audio,
idiomas y el reloj compartido de vídeo, audio y subtítulos DVB. Se aplica a DASH
y Smooth. Si PyAV falla, falta una pista o la salida es demasiado pequeña, se
reintenta el mismo segmento con FFmpeg en modo copia. Ese canal usa FFmpeg
durante 60 segundos antes de volver a probar PyAV. `av` se instala desde
`requirements.txt`. El valor predeterminado de `mux_backend` sigue siendo `ffmpeg`.

Para entradas HLS, el reloj usa microsegundos enteros. Al actualizar la lista,
se corrigen diferencias de redondeo de hasta 4 ms entre segmentos consecutivos.
Se respetan las discontinuidades declaradas y los saltos mayores. Los contadores
de continuidad se ajustan mediante `mmap` en el archivo temporal antes de publicar
cada segmento en el directo. Cada conexión TS mantiene sus propios contadores.

`/dev/shm` evita escrituras continuas al disco y necesita espacio y RAM para la
caché y los archivos de trabajo. A 6 Mb/s y seis segmentos de 2 s, 200 canales
ocupan aproximadamente 1,8 GB solo en segmentos finales. Usa una ruta exclusiva
para cada instancia: el proxy vacía ese directorio al arrancar y cerrar.

200 canales a 6 Mb/s requieren aproximadamente 1,2 Gb/s de entrada, más audio,
manifiestos y sobrecarga. Un espectador por canal añade un caudal de salida
similar. La salida WireGuard, el proveedor y la interfaz física deben sostener
ese tráfico. Este perfil configura la concurrencia; la capacidad se determina
con una prueba sobre la red y el contenido utilizados.

`status.json` incluye por canal `download_wait_s`, `download_s`, `processing_s`,
`last_segment_age_s` y `expired_segments` para localizar colas y retrasos.

La siguiente prueba usa un origen local, manifiestos de dos horas y fragmentos
1080p cifrados generados a 6 Mb/s. Abre sesiones independientes y clientes TS,
y ejecuta el descifrado y el motor PyAV reales. No usa el CDN ni la lista del servicio:

```bash
.venv/bin/python tools/load_channels.py --channels 200 --duration 60 --ramp 20 --report /tmp/shaka-load.json
```

El resultado mide el procesamiento y transporte local; no mide la capacidad de
la VPN ni las restricciones del CDN.

# Tests

Para ejecutar los tests directamente contra el código fuente:

```bash
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
```

O contra el módulo instalado:

```bash
.venv/bin/python -m unittest discover -s tests -v
```

Algunas pruebas multimedia necesitan FFmpeg/Shaka disponibles (las de Smooth solo necesitan FFmpeg). Las pruebas que no los necesitan pueden ejecutarse de forma independiente.

---

# Limitaciones

El proxy está hecho alrededor de los MPD y casos de uso para los que lo he ido desarrollando. No pretende implementar absolutamente toda la especificación MPEG-DASH.

A día de hoy:

- el parser está orientado principalmente a `SegmentTemplate` y `SegmentTimeline`;
- el flujo principal trabaja con segmentos identificados por `$Time$`;
- se prioriza `lang="spa"`;
- el remux de vídeo está pensado para H.264 y HEVC (en Smooth solo H.264);
- los subtítulos de texto se convierten a DVB en imagen, sin estilos ni posición del original;
- no hay transcodificación;
- no hay cliente de licencias DRM;
- no se obtienen claves;
- no se implementan logins ni renovación de tokens específicos de proveedores;
- FFmpeg y Shaka Packager siguen siendo dependencias externas.

Si un MPD utiliza una estructura bastante distinta, seguramente haya que ampliar el parser.

---

## Resumen rápido

Si solo quieres entender qué hace el proyecto, es esto:

```text
DASH
  │
  ├── si está cifrado: Shaka Packager + ClearKey
  │
  └── si no: procesamiento normal
  │
  ▼
FFmpeg (-c copy)
  │
  ▼
MPEG-TS / HLS
  │
  ▼
VLC
```

Todo lo demás —MPD, segmentos, caché, reintentos, clientes, EPG, tokens y estado— lo gestiona `shaka-proxy` por detrás.
