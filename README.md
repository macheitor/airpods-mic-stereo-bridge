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

## Windows

Windows no deja que un programa cree dispositivos de audio, así que el puente usa lo que ya hay:

- **Altavoz:** una salida que nadie escucha, por defecto la **S/PDIF** del PC. Windows reproduce en
  ella y el puente la graba por *loopback* (WASAPI). Se elige otra con la variable `PODS_SPEAKER`
  (un texto del nombre de la salida). Si la renombras a "AirPods" en Configuración → Sonido, pon
  ese nombre en `PODS_SPEAKER`.
- **Micrófono:** [VB-CABLE](https://vb-audio.com/Cable/), gratuito pero no libre: cada usuario lo
  instala por su cuenta. El puente reproduce el micrófono en "CABLE Input" y las apps graban de
  "CABLE Output".
- Mientras los AirPods están conectados, esos dos pasan a ser los dispositivos predeterminados de
  Windows; al desconectar se restauran los anteriores (`PODS_SWITCH_DEFAULT=0` lo desactiva).

Instalación:

1. Python 3.12, [Rust](https://rustup.rs) y Visual Studio Build Tools con el compilador de C++.
2. `py -3.12 -m venv .venv` y `.venv\Scripts\pip install -r requirements.txt`.
3. [Zadig](https://zadig.akeo.ie): Options → List All Devices → el adaptador dedicado (UB500,
   `2357 0604`) → **WinUSB** → Replace Driver. Cuidado con no elegir el Bluetooth que usa Windows.
4. Compilar el decodificador y libsbc:
   ```
   cargo build --release --manifest-path tools\eld2wav\Cargo.toml
   git clone --depth 1 https://git.kernel.org/pub/scm/bluetooth/sbc.git third_party\sbc
   tools\sbc-win\build-sbc.cmd
   ```
5. Instalar VB-CABLE y, en Configuración → Privacidad y seguridad → Micrófono, permitir que las
   aplicaciones de escritorio accedan al micrófono.
6. Comprobar: `.venv\Scripts\python win_backend.py devices` debe encontrarlo todo.
7. Emparejar una vez (`airpods_spike.py pair <dirección>`, con el estuche en modo emparejamiento)
   o copiar las claves de otra instalación que use el mismo adaptador, y probar con
   `.venv\Scripts\python airpods_bridge.py <dirección>`.
8. Arranque al iniciar sesión, sin consola (log en `bridge.log`):
   `powershell -ExecutionPolicy Bypass -File packaging\install-windows-task.ps1 <dirección>`

Si el adaptador no es el UB500, indica el tuyo con `SPIKE_TRANSPORT` (por ejemplo `usb:0b05:190e`).

## Licencias

El decodificador AAC-ELD de `third_party/pods-aac` procede de Pods (licencia MIT, incluida).
En Windows, `sbc.dll` se compila a partir de libsbc (LGPL 2.1), que no se incluye en el repositorio.
El firmware de `firmware/` es de Realtek y procede de linux-firmware.
