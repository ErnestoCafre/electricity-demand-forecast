# ADR 0002: captura de la API de CAMMESA

- **Estado:** aceptada
- **Fecha:** 2026-11-21

## Contexto

La API pública `api.cammesa.com/demanda-svc/demanda/` ofrece dos lecturas que se pierden si no se guardan:

1. **`demPrevista`**, el pronóstico horario oficial. Solo lo publica `ObtieneDemandaYTemperaturaRegion` para el **día en curso**, y solo para el total del SADI y 9 regiones. `…ByFecha` no lo devuelve para días pasados.
2. **La demanda cada 5 minutos** de las entidades del catálogo (`RegionesDemanda`: 36 filas, 35 `id` únicos), que incluye las provincias y las distribuidoras. `…ByFecha` la devuelve para días pasados, pero con una historia limitada. El 2026-11-21 el día más viejo era el 2026-03-08, y durante el relleno se vio cómo se borraba: el primer punto disponible de ese día pasó de las 06:55 a las 13:40 en unos segundos. La historia se **purga de forma continua**.

Otros hechos del catálogo: el `id` 425 figura dos veces («Buenos Aires» y «Provincia de Buenos Aires»), y Tierra del Fuego (`id` 23) siempre devuelve `[]` porque no está en el sistema interconectado.

## Decisión

1. **Dos capturas separadas**, cada una con su propio *script*, su `flock` y su log, para que una falla no frene a la otra:
   - `captura_prevista.py`, cada 30 minutos: las 10 entidades con `demPrevista`. Guarda la respuesta cruda con su **hora de consulta**, porque la API no informa la hora de emisión del pronóstico.
   - `cammesa_api.py cierre`, diario a las 03:00: D−1 y D−2 de las 35 entidades con `id` único. D−2 se vuelve a leer para detectar correcciones tardías. Los domingos relee los últimos 30 días (unas 1.050 consultas, ~20 min), por si CAMMESA corrige más atrás. Además, cada cierre completa los días de los últimos 30 (`--ventana`) que no tengan un resultado definitivo en el manifiesto: si no falta nada, no hace consultas extra.
2. **Cierre diario en lugar de sondeo cada 5 minutos** (el manual pedía lo segundo). `…ByFecha` entrega el día completo a 5 minutos una vez cerrado, así que sondear durante el día no agrega datos. El sondeo cada 5 minutos vuelve en la Fase 5, para el monitor en vivo.
3. **Relleno único** desde el 2026-03-08 con `cammesa_api.py relleno`, del día más viejo al más nuevo, porque los más viejos son los primeros en desaparecer. Se puede cortar y retomar: saltea los pares `(fecha, id)` que ya tienen un resultado definitivo en el manifiesto.
4. **El crudo nunca se pisa.** La primera versión de un día es `fecha=AAAA-MM-DD/<id>.json.gz`. Si una relectura trae otro SHA-256, se escribe `<id>.v2.json.gz` y se registra `corregido`. Si es igual, se registra `repetido`. Se escribe en un `.part` y se renombra. En `captura_prevista.py`, una respuesta idéntica a la consulta anterior de la misma región (dos corridas en el mismo minuto) se registra como `repetido` y no agrega filas al CSV; la carpeta del día es la del primer punto de la respuesta, no la del reloj.
5. **Manifiesto *append-only*** en `data/bronze/cammesa_api_dia/manifiesto.jsonl`, con los eventos `archivado`, `repetido`, `corregido`, `vacio` y `error`, más `puntos`, `puntos_grilla`, `puntos_fuera_grilla`, `completo` (289 puntos de demanda en la grilla de 5 minutos, de 00:00 a 24:00) y SHA-256. Un `error` no cuenta como visto: se reintenta en la próxima corrida. Un `vacio` es definitivo solo para Tierra del Fuego (`id` 23); para el resto cuenta recién al repetirse, porque puede ser una falla pasajera.
6. **El catálogo** se guarda una vez por día en `catalogo/AAAA-MM-DD.json`, por si cambia.
7. **Clave en *silver*** (paso 6): `(id_region, ts_evento)` para la demanda, **solo con los puntos de la grilla de 5 minutos**; `(id_region, fecha_objetivo, hora_consulta)` para `demPrevista`, deduplicando respuestas con el mismo SHA-256.

## Consecuencias

- El relleno hace unas 9.000 consultas, con 0,5 s de pausa entre una y otra: unas 2 horas, una sola vez. El cierre diario son 70 consultas.
- Resultado del relleno (2026-11-21): 9.030 consultas, 8.772 `archivado`, 258 `vacio` (todos del `id` 23), 0 `error`; 258 días × 35 entidades, 38 MB. Solo el 2026-03-08 quedó a medio purgar (34 archivos, entre 4 y 206 puntos): es parcial para siempre.
- 35 archivos traen entre 1 y 27 **puntos fuera de grilla** (minutos como 01:13 o 09:03), con solo `temp` y valores que no se parecen a sus vecinos (25,9 °C a las 01:13 contra 15,0 °C a las 01:15). Se consideran ruido y *silver* los descarta. Las primeras 69 entradas del manifiesto se escribieron con la regla vieja (`completo = puntos == 289`) y 35 dicen `completo = false` sin serlo: el manifiesto no se reescribe, así que *silver* recalcula `completo` desde el crudo.
- `demPrevista` del 20 y del 21 de noviembre de 2026 se perdió porque el cron no estaba instalado. La demanda real de esos días sí quedó cubierta por el relleno.
- **El cron no recupera corridas perdidas.** Las noches del 22, 23 y 24 de noviembre la máquina estaba apagada a las 03:00 y el cierre no corrió: el 2026-11-21 y el 2026-11-22 faltaban en bronze. Se recuperaron el 2026-11-25 con `relleno --desde 2026-11-21 --hasta 2026-11-22` (68 `archivado`, 2 `vacio` del `id` 23, todos completos). Como `cierre` solo mira D−1 y D−2, más de dos noches seguidas sin correr dejan un hueco hasta el domingo siguiente en que corra. Lo mismo pasa con `demPrevista`: entre el 21 y el 25 de noviembre hubo entre 21 y 28 capturas por día de 48, ninguna entre las 00:00 y las 10:30. Se repitió las noches del 26 y 27 de noviembre; el hueco lo tapó la relectura de 30 días del domingo 29. **Resuelto el 2026-12-02 en el cierre:** completa los días faltantes de los últimos 30, así que basta con que el cron corra una vez dentro de ese plazo. Para `demPrevista` no hay arreglo posible desde el código: lo que no se captura en el día se pierde.
- **CAMMESA corrige días con hasta 16 días de atraso.** La relectura del 2026-11-29 encontró 4 `corregido`: Litoral (`id` 417) del 13/11, NEA (418) del 16/11, y NOA (419) y Centro (422) del 23/11. Releer solo D−2 no alcanza; la relectura semanal de 30 días es necesaria. Las versiones previas quedan intactas (`<id>.json.gz` junto a `<id>.v2.json.gz`).
- Si la máquina está apagada más tiempo del que conserva la API, esos días se pierden. Una copia del crudo en otro disco o en almacenamiento de objetos queda para cuando el volumen lo justifique (hoy son unos pocos MB por mes).
