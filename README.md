# Reembolsos automatizados

Recibe gastos por portal o correo, los lee, aplica la política, gestiona las aprobaciones y genera el archivo para el ERP.
Todos los datos son ficticios.

## Demo en línea

<https://reembolsos-demo.vercel.app> · [Manual de usuario para las pruebas](documentos/6_Manual_de_Usuario.pdf)

- Se entra eligiendo una persona, sin contraseña. El portal es público: no subas datos ni comprobantes reales.
- Los datos no son permanentes: Vercel los borra al reciclar la instancia y se vuelven a cargar los de ejemplo.
- El menú «Comprobantes de prueba» genera facturas ficticias con fecha reciente. Las de `datos/Comprobantes` ya superan
  el plazo de 30 días.

## Instalación (Windows, Python 3.11 o superior)

```powershell
cd solucion
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

En Git Bash, activá el entorno con `source .venv/Scripts/activate`. El resto de los comandos es igual.

## Uso

```powershell
python -m reembolsos demo   # procesa los 32 correos y crea salida/ (reinicia la demo anterior)
python -m reembolsos web    # portal en http://127.0.0.1:8050
python -m pytest            # 78 pruebas
```

`demo` no necesita internet ni claves. Genera:

- `salida/Solicitudes_Procesadas.xlsx`: resultado, correos, aprobaciones, trazabilidad y auditoría del histórico
- `salida/lotes/REEMB-*.csv` y `.xlsx`: carga para el ERP. El CSV usa `;` y UTF-8

**Qué es simulado en la demo:** las decisiones de los aprobadores, el envío de avisos (quedan en cola) y la lectura de las
cinco imágenes, que está grabada en `datos/ia_grabada.json`.

## Lectura de imágenes con IA en vivo

Definí `ANTHROPIC_API_KEY` y `IA_FORZAR_API=1` como variables de entorno. Cada imagen se envía a la API de Claude y tiene
costo. Sin clave, las imágenes nuevas pasan a revisión manual.

## Producción con Microsoft 365

1. Registrar una aplicación en Entra ID con `Mail.ReadWrite` y `Mail.Send`, limitada al buzón de reembolsos.
2. Definir las variables de `.env.example` en el servicio. El programa no lee archivos `.env`.
3. Usar `AUTH_MODO=proxy` detrás de un proxy que autentique con Entra ID. El proxy **debe** sobrescribir el encabezado
   `X-MS-CLIENT-PRINCIPAL-NAME` y ser la única vía de acceso al puerto: quien llegue directo podría suplantar a otro.
4. Ejecutar `python -m reembolsos servicio` (correo, plazos y avisos) y `python -m reembolsos web` como dos servicios,
   en el mismo servidor.
5. Vigilar `/salud` desde un monitor externo.

La integración con Microsoft 365 se probó con respuestas simuladas, no con un tenant real.


