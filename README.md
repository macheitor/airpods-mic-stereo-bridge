# AirPods Mic + Stereo Bridge

Permite usar unos AirPods en el PC con **sonido estéreo de alta calidad y el micrófono de alta
calidad a la vez**, sin que el sistema pase al modo manos libres (HFP), que convierte el audio en mono
y de baja calidad.

Para ello usa un adaptador Bluetooth USB dedicado (TP-Link UB500) controlado directamente con
[Bumble](https://github.com/google/bumble): el micrófono se recibe por el canal privado de Apple
(protocolo documentado por [Pods](https://github.com/superultrainc/pods)) y el sonido se envía por
A2DP. El sistema ve un altavoz y un micrófono que solo están activos mientras los AirPods están
conectados. No requiere drivers propios.

Estado: funciona en Linux (PipeWire) y en Windows 11.

## Requisitos

- **Un adaptador Bluetooth USB dedicado con chip Realtek RTL8761BUV**, solo para el puente: el
  sistema no puede usarlo a la vez.
  - Probado: **TP-Link UB500** (`2357:0604`).
  - Mismo chip, debería servir (no probado): ASUS USB-BT500 (`0b05:190e`). Indícalo con
    `SPIKE_TRANSPORT=usb:0b05:190e`.
  - El firmware del chip está en `firmware/` y se carga solo en cada arranque.
- **AirPods probados:** AirPods Pro 2 (USB-C, A3047/A3048). Otros modelos con el mismo protocolo
  podrían funcionar, pero no se han probado.
- **Linux con PipeWire** (probado en Linux Mint 22) o **Windows 11**.
- Python 3.12. En Linux, además, Rust 1.85 o posterior (para compilar el decodificador del
  micrófono). En Windows no se compila nada: los códecs son `eld_decoder.py` y `sbc_encoder.py`,
  en Python, porque Smart App Control puede bloquear lo que se compila en el propio PC
  (`WinError 4551`).

## Instalación rápida

Un script por sistema prepara Python, compila lo necesario, comprueba el adaptador y el audio, y deja
el puente arrancando con la sesión y el comando `airpods` instalado:

```bash
# Linux
git clone https://github.com/macheitor/airpods-mic-stereo-bridge.git
cd airpods-mic-stereo-bridge
./install_linux.sh
```

```powershell
# Windows
git clone https://github.com/macheitor/airpods-mic-stereo-bridge.git
cd airpods-mic-stereo-bridge
powershell -ExecutionPolicy Bypass -File install_windows.ps1
```

Si falta algo que tengas que hacer tú, se para y dice qué es; hazlo y vuelve a ejecutarlo. Se puede
repetir sin riesgo: solo hace lo que falta y nunca toca las claves. Lo que siempre es manual:

- **Linux:** instalar Rust y volver a enchufar el adaptador. Pide la contraseña de `sudo` para los
  paquetes (`apt`; en otras distribuciones te dice cuáles faltan) y la regla udev.
- **Windows:** instalar los programas que falten (te da los comandos), Zadig y VB-CABLE.
- **Los dos:** emparejar los AirPods la primera vez (ver [Claves](#claves)).

Con `--no-autostart` (Linux) o `-NoAutostart` (Windows) no instala el arranque automático ni el
comando. Si ya existen y son de otra copia del proyecto, los deja como están; `--force` / `-Force` los
sustituye. No muevas la carpeta después de instalar.

Las dos secciones siguientes explican lo mismo paso a paso, para hacerlo a mano.

## Instalación en Linux

1. Paquetes del sistema (Debian, Ubuntu, Mint):
   ```
   sudo apt install git gcc python3-venv libsbc1 pipewire-bin wireplumber
   ```
   Rust con [rustup](https://rustup.rs): el `cargo` de los repositorios de Mint 22 es demasiado
   antiguo para este código (necesita la edición 2024).
2. Descargar el proyecto. El servicio de systemd espera la carpeta `~/projects/pods`; si usas otra,
   cambia las rutas en `packaging/airpods-bridge.service`.
   ```
   git clone https://github.com/macheitor/airpods-mic-stereo-bridge.git ~/projects/pods
   cd ~/projects/pods
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   cargo build --release --manifest-path tools/eld2wav/Cargo.toml
   ```
3. Reservar el adaptador para el puente: la regla udev da permiso a tu usuario y aparta a BlueZ
   (si BlueZ lo usa, Bumble se queda colgado al iniciarlo). Después, desenchufa y vuelve a enchufar
   el adaptador.
   ```
   sudo cp 70-ub500-bumble.rules /etc/udev/rules.d/
   sudo udevadm control --reload
   ```
   Para otro adaptador, cambia `2357`/`0604` en la regla por su identificador (`lsusb`).
4. Emparejar los AirPods con el adaptador (solo la primera vez, ver [Claves](#claves)).
5. Probar sin el sistema de audio: debe oírse un tono que cambia de oído cada segundo y grabarse el
   micrófono en `capture-*.eld` (se convierte a WAV con
   `tools/eld2wav/target/release/eld2wav capture-….eld capture.wav`).
   ```
   .venv/bin/python airpods_spike.py run AA:BB:CC:DD:EE:FF --play tone --mic 10
   ```
6. Probar el puente: `.venv/bin/python airpods_bridge.py`. Al conectar aparecen el altavoz
   "AirPods (UB500)" y el micrófono "AirPods (UB500) Micrófono".
7. Arranque automático con la sesión (servicio de usuario de systemd):
   ```
   mkdir -p ~/.config/systemd/user
   cp packaging/airpods-bridge.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now airpods-bridge
   ```
   Log: `journalctl --user -u airpods-bridge -f`. Tras actualizar el código:
   `systemctl --user restart airpods-bridge`.

## Instalación en Windows

Windows no deja que un programa cree dispositivos de audio, así que el puente usa lo que ya hay:

- **Altavoz:** una salida que nadie escucha, por defecto la **S/PDIF** del PC. Windows reproduce en
  ella y el puente la graba por *loopback* (WASAPI). Se elige otra con la variable `PODS_SPEAKER`
  (un texto del nombre de la salida). Si la renombras a "AirPods" en Configuración → Sonido, pon
  ese nombre en `PODS_SPEAKER`. La salida no debe estar conectada a altavoces, o sonará en los dos.
- **Micrófono:** [VB-CABLE](https://vb-audio.com/Cable/), gratuito pero no libre: cada usuario lo
  instala por su cuenta. El puente reproduce el micrófono en "CABLE Input" y las apps graban de
  "CABLE Output".
- Mientras los AirPods están conectados, esos dos pasan a ser los dispositivos predeterminados de
  Windows; al desconectar se restauran los anteriores (`PODS_SWITCH_DEFAULT=0` lo desactiva).

Pasos:

1. Python 3.12.
2. Descargar el proyecto (con Git, o el ZIP de GitHub) y crear el entorno:
   ```
   git clone https://github.com/macheitor/airpods-mic-stereo-bridge.git
   cd airpods-mic-stereo-bridge
   py -3.12 -m venv .venv
   .venv\Scripts\pip install -r requirements.txt
   ```
3. [Zadig](https://zadig.akeo.ie): Options → List All Devices → el adaptador dedicado (UB500,
   `2357 0604`) → **WinUSB** → Replace Driver. Cuidado con no elegir el Bluetooth que usa Windows:
   se quedaría sin Bluetooth. Solo afecta a este Windows; el adaptador no cambia.
4. Instalar VB-CABLE y, en Configuración → Privacidad y seguridad → Micrófono, permitir que las
   aplicaciones de escritorio accedan al micrófono.
5. Comprobar: `.venv\Scripts\python win_backend.py devices` debe encontrarlo todo, y
   `.venv\Scripts\python win_backend.py volume` debe decir que la compensación de volumen es correcta.
6. Emparejar los AirPods (solo la primera vez, ver [Claves](#claves)) y probar como en Linux:
   `.venv\Scripts\python airpods_spike.py run AA:BB:CC:DD:EE:FF --play tone --mic 10` y después
   `.venv\Scripts\python airpods_bridge.py`.
7. Arranque al iniciar sesión, sin consola (log en `bridge.log`):
   ```
   powershell -ExecutionPolicy Bypass -File packaging\install-windows-task.ps1
   Start-ScheduledTask -TaskName "AirPods bridge"
   ```
   Para quitarlo: `Unregister-ScheduledTask -TaskName "AirPods bridge" -Confirm:$false`.

## Claves

Los AirPods se emparejan **con el adaptador**, no con el sistema operativo. Los comandos se
ejecutan con el Python del entorno (`.venv/bin/python` en Linux, `.venv\Scripts\python` en Windows):

1. Averiguar la dirección de los AirPods: con el estuche abierto cerca del PC,
   `python airpods_spike.py scan`.
2. Poner el estuche en modo emparejamiento (botón del estuche hasta que la luz parpadee en blanco) y
   `python airpods_spike.py pair AA:BB:CC:DD:EE:FF`. La clave se guarda en `spike-keys.json`.
3. En la primera conexión del puente, los AirPods le dan sus claves de proximidad
   (`airpods-keys.json`). Con ellas el puente los reconoce por sus anuncios BLE y se conecta solo.
   Hasta entonces lo intenta cada 10 s.

Sin dirección, el puente y los scripts de Windows usan los AirPods emparejados en `spike-keys.json`.

**Los dos archivos de claves son secretos:** no los subas a ningún sitio (el `.gitignore` ya los
excluye). Para usar el mismo adaptador en Linux y en Windows, copia los dos archivos en lugar de
emparejar otra vez: un emparejamiento nuevo del mismo adaptador invalida la clave anterior.

## Uso diario

- **Conectar:** ponte los AirPods. El puente se conecta en unos segundos (espera 1 s con un
  auricular puesto, para no reaccionar a anuncios sueltos). También acepta que sean los AirPods
  quienes llamen al último equipo que usaron.
- **Micrófono bajo demanda:** los AirPods solo captan mientras alguna app graba del micrófono del
  puente. Se apaga 5 s después de que la última lo suelte y, si suena algo, en la primera pausa de
  al menos 1 s: al apagarlo hay que reiniciar el sonido (0,4 s) para que no se quede mudo uno de los
  auriculares. Así gastan menos batería. A cambio, al empezar a grabar hay algo más de medio segundo
  de silencio. Para controlarlo a mano, con el puente en marcha (vale hasta que se reinicie):

  ```
  airpods mic on      # siempre encendido
  airpods mic off     # siempre apagado: las apps graban silencio
  airpods mic auto    # solo mientras una app graba (por defecto)
  airpods mic         # cómo está ahora
  ```

  Estos no esperan a una pausa. `PODS_MIC_ALWAYS=1` hace que el puente arranque con él encendido.
- **El comando `airpods`:** sin nada más, trae los AirPods al PC (ver "Forzar la conexión"). Lo
  dejan listo los instaladores; a mano, desde la carpeta del repositorio:

  ```bash
  ln -s "$PWD/packaging/airpods" ~/.local/bin/airpods    # Linux
  ```

  ```powershell
  Set-Content "$env:LOCALAPPDATA\Microsoft\WindowsApps\airpods.cmd" "@call `"$PWD\packaging\airpods.cmd`" %*"    # Windows
  ```
- **Elegir los dispositivos:** en Linux, "AirPods (UB500)" y "AirPods (UB500) Micrófono" solo existen
  mientras están conectados. En Windows, la salida S/PDIF y "CABLE Output" pasan a ser los
  predeterminados.
- **Volumen:** el deslizador del sistema mueve el volumen de los AirPods, y el gesto de volumen de
  los AirPods mueve el deslizador.
- **Pulsar el tallo:** una pulsación es play/pausa, dos la siguiente pista y tres la anterior. En
  Windows llegan como las teclas multimedia del teclado; en Linux, al reproductor activo por MPRIS
  (Spotify, navegadores, VLC…), sin instalar nada más.
- **Con el iPhone:** si eliges los AirPods en el iPhone mientras los llevas puestos, el puente no los
  reclama hasta que vuelvan al estuche. Para recuperarlos en el PC, guárdalos y vuelve a sacarlos:
  durante 15 s tras salir del estuche, el puente los reclama aunque otro dispositivo lo intente.
- **Forzar la conexión:** para traerlos al PC sin pasar por el estuche (por ejemplo, desde el
  iPhone), con el puente en marcha:

  ```bash
  .venv/bin/python airpods_bridge.py --claim        # Linux
  .venv\Scripts\python airpods_bridge.py --claim    # Windows
  ```

  Lo intenta durante 30 s y responde si se han conectado. Necesita que estén fuera del estuche y
  cerca. Escucha solo en este equipo (127.0.0.1, puerto 47811; otro con `PODS_CLAIM_PORT`). El comando `airpods` hace lo mismo.
- **Fuera de alcance:** si se pierde el enlace, el puente se reconecta en cuanto vuelvan a estar
  puestos y libres.
- **Si el puente se cae** con los AirPods puestos (USB atascado, fallo), al volver los recupera aunque
  otro dispositivo los haya cogido en esos 30 s, o en 5 min si solo los tiene conectados sin sonido.

## Problemas frecuentes

- **Linux: Bumble se queda colgado al iniciar el adaptador.** BlueZ lo está usando: revisa que la
  regla udev esté instalada y vuelve a enchufar el adaptador.
- **"AAP handshake: no answer yet, retrying".** Justo después de otra sesión, los AirPods pueden
  tardar decenas de segundos en responder; el puente reintenta solo.
- **Windows: las apps no ven el micrófono o graban silencio.** Activa el acceso al micrófono para
  aplicaciones de escritorio (Privacidad y seguridad → Micrófono).
- **Windows: no suena nada.** Ejecuta `win_backend.py devices` para ver qué salida usa el puente y
  comprueba que sea la predeterminada mientras los AirPods están conectados.
- **Windows: el sonido sigue en la salida del puente tras cerrarlo.** Pasa si se detiene a la fuerza
  (Administrador de tareas, `Stop-ScheduledTask`). Los dispositivos anteriores quedan anotados en
  `default-devices.json` y vuelven cuando el puente arranca otra vez; si no lo vas a arrancar, cámbialos a mano.
- **Cortes de audio cortos.** Busca líneas `health:` en el log, con la hora de cada corte. Un
  `Bluetooth backlog` o `late A2DP packets dropped` apunta a la radio o al USB: conecta el adaptador
  fuera de hubs (un alargador USB 2.0 sirve), lejos de puertos USB 3 y de otros receptores de 2,4 GHz.
  Si persisten, `PODS_BITPOOL=45` baja un poco la calidad SBC a cambio de más margen.
- **El adaptador deja de responder (USB atascado).** El puente lo detecta en ~6 s, se cierra y el
  lanzador (Windows) o systemd (Linux) lo vuelven a arrancar; si tenías los AirPods puestos, los recupera.

## Pruebas

`tests/sim_airpods.py` simula los casos de uso de los AirPods (estuche, uno o dos auriculares,
el iPhone que se los lleva, fuera de alcance, reinicios del puente...) contra la lógica real del
puente, sin adaptador ni audio. Con `-j 8` (8 escenarios a la vez) tarda unos 20 s:

```
.venv/bin/python tests/sim_airpods.py -j 8       # Linux
.venv\Scripts\python tests\sim_airpods.py -j 8   # Windows
```

## Licencias

El decodificador AAC-ELD de `third_party/pods-aac` procede de Pods (licencia MIT, incluida).
`eld_decoder.py` es una adaptación suya a Python. libsbc (LGPL 2.1) no se incluye: en Windows es
opcional (`tools/sbc-win/build-sbc.cmd` compila `sbc.dll`, que gasta algo menos de CPU).
El firmware de `firmware/` es de Realtek y procede de linux-firmware.
