# Canon imageFORMULA R10 en Linux

Este backend experimental permite escanear desde **Escáner de documentos
(Simple Scan)** en Linux. El R10 se detecta como `r10:r10` y admite hojas Carta
a color, a una o ambas caras, y lotes desde el alimentador. Se probó en Arch
Linux con firmware 2.02. El escaneo funciona sin Windows ni CaptureOnTouch.

## Instalación en Arch

```sh
sudo pacman -S --needed gcc sane python python-pillow simple-scan
sh build.sh
sudo sh install-system.sh
sudo install -m 0644 72-canon-r10.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
```

Si el volumen de comandos del R10 está montado, desmóntalo. Desconecta y vuelve
a conectar el escáner para aplicar la regla. Comprueba con `scanimage -L` que
aparezca **Canon imageFORMULA R10**. Después abre Escáner de documentos desde el
menú como usuario normal.

En las preferencias puedes elegir **Frente** o **Ambas caras** y usar
**150 ppp** para reducir el tamaño del archivo. Para escanear varias hojas juntas,
elige **Todas las páginas**. La salida es Carta a 150 ppp (1275 × 1650 píxeles)
o a 300 ppp (2550 × 3300). El perfil de hardware captura a 300 × 150 ppp y el
backend corrige la proporción antes de entregar la imagen.

Si necesitas reportar un fallo, indica si ocurrió a una cara o en dúplex, la
versión de SANE y el mensaje exacto. Las capturas USB pueden contener la imagen
completa de los documentos. Si vas a compartir una, utiliza una hoja de prueba.
