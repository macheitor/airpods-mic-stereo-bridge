# Pendiente

## Activar el aislamiento de voz de los propios AirPods

El micrófono que recibe el puente deja pasar mucho ruido y voces ajenas. En las llamadas del
iPhone, los AirPods Pro 2 filtran eso en el chip H2 (beamforming + acelerómetro de voz + aislamiento
de voz). Puede que solo lo activen cuando el iPhone lo pide con una orden AAP que no conocemos.

Por orden:

1. **Buscar si ya está documentado:** Pods, LibrePods y las definiciones del protocolo AAP en
   GitHub. Mirar las órdenes de control (opcode 0x09 + identificador del ajuste) relacionadas con
   el micrófono, el aislamiento de voz o el modo de llamada, y los parámetros de la orden que
   arranca el micrófono (0x58): alguno podría elegir el modo de procesado (Siri frente a llamada).
2. **Capturar el tráfico iPhone ↔ AirPods durante una llamada:** ver "Captura con el iPhone".
3. **Probar órdenes y medir:** enviar variantes desde el puente y grabar 10 s con alguien hablando
   cerca después de cada una; comparar cuánta voz ajena se cuela. Restablecer los AirPods desde el
   iPhone si algo queda raro.

## Captura con el iPhone

Sirve para las dos cosas: qué orden activa el aislamiento de voz y cómo apaga el iPhone el micrófono
sin que se calle un auricular. Los nombres de los menús pueden variar según la versión de iOS.

1. En el iPhone, abrir en Safari <https://developer.apple.com/bug-reporting/profiles-and-logs>,
   iniciar sesión, descargar el perfil **Bluetooth** para iOS, instalarlo en Ajustes → General →
   VPN y gestión de dispositivos, y reiniciar el iPhone.
2. Conectar los AirPods al iPhone y poner música.
3. Hacer una llamada corta y colgar, **anotando la hora con segundos** en que empieza y en que
   termina. Dejar sonar la música unos segundos más.
4. Pulsar a la vez los dos botones de volumen y el lateral durante 1 o 2 s. Unos 10 minutos después
   aparece `sysdiagnose_...` en Ajustes → Privacidad y seguridad → Análisis y mejoras → Datos de
   análisis.
5. Pasarlo directamente al PC, **fuera del repositorio**: contiene datos personales del teléfono.
   Borrar el perfil al terminar.
6. Buscar las órdenes AAP (PSM 0x1001) alrededor de esas horas, sobre todo las 0x58 y 0x09. Lo normal
   es abrirlo con PacketLogger en un Mac; falta ver cuánto se puede leer desde Windows o Linux.

## Otras mejoras

- Apagar el micrófono (orden 0x58) sin que se calle el auricular secundario: ahora hay que reiniciar
  el sonido (0,4 s de corte), y por eso se espera a un silencio. Buscar qué orden usa el iPhone (ver "Captura con el iPhone").
- Lanzador y atajo de teclado para `--claim` (Linux: entrada en el menú de Cinnamon; Windows:
  acceso directo en el menú Inicio).
- Registro más limpio: con un auricular en el estuche y otro fuera, cada uno anuncia su propio
  estado y el registro se llena de líneas que alternan. Anotar solo los cambios reales.
- Mensaje claro cuando un intento de conexión se queda sin respuesta (ahora sale
  "could not connect:" vacío).
- El UB500 se queda unos segundos sin responder al abrir y cerrar el estuche varias veces
  (el puente se reinicia solo). Comprobar si lo causan las ráfagas de anuncios BLE.
- Probar en la vida real el caso de alejarse hasta perder la señal y volver.
- Al abrir la tapa para sacar el otro auricular, el que está puesto corta el enlace con el PC
  (motivo 0x08) y vuelve a llamar al momento. Investigar si se evita dejando que los AirPods
  dirijan el enlace (cambio de rol a maestro, como hace el iPhone) o con otro tiempo de supervisión.
