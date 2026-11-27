# ADR 0001: convención de la hora 1–24 y zona horaria

- **Estado:** aceptada
- **Fecha:** 2026-11-21

## Contexto

Las planillas horarias de CAMMESA (demanda por provincia y por tipo) numeran la hora de 1 a 24, sin decir si la hora *h* es el intervalo que **termina** a las *h* o el que **empieza** a las *h*. Si se interpreta mal, toda la curva de demanda queda corrida una hora respecto del clima y del calendario.

La API de CAMMESA (`ObtieneDemandaYTemperaturaRegionByFecha`) publica la demanda cada 5 minutos con fecha y hora completas (`2026-09-30T00:05:00.000-0300`). Los meses de marzo a septiembre de 2026 están en las dos fuentes, así que se pueden cruzar.

## Medición

Para el 2026-09-30 se promediaron los puntos de 5 minutos de la API en cada intervalo candidato y se compararon con la planilla. Primero se corrigió el nivel con un factor `k = Σ planilla / Σ API`, porque las fuentes no miden la misma magnitud (ver *Consecuencias*). El error es el MAPE horario después de escalar:

| Interpretación de «hora *h*» | Córdoba | Mendoza | Total (suma de 22 provincias contra el SADI) |
| :--- | ---: | ---: | ---: |
| **(h−1, h]: la hora que termina** | **0,93 %** | **1,18 %** | **1,12 %** |
| [h, h+1): la hora que empieza | 3,76 % | 4,11 % | 3,57 % |
| Desfase de −1 h | 3,88 % | 4,02 % | 3,29 % |

Sin escalar, el 2026-07-15 dio el mismo orden: Córdoba 6,25 % frente a 7,55 % y Mendoza 2,80 % frente a 4,73 %.

## Decisión

1. La hora *h* de las planillas es el intervalo **(h−1, h]**: la hora 1 es de 00:00 a 01:00 y la hora 24 es de 23:00 a 24:00.
2. En *silver*, `ts` es el **inicio** del intervalo: `ts = fecha + (hora − 1) horas`.
3. Todas las marcas de tiempo se guardan en `America/Argentina/Buenos_Aires` (UTC−3). Argentina no tiene horario de verano desde 2009, así que todos los días tienen 24 horas; si eso cambiara, este ADR hay que revisarlo.
4. Las consultas de Open-Meteo se piden con `timezone=America/Argentina/Buenos_Aires`. Su `time` también es el inicio de la hora, así que la temperatura de `ts` se une con la demanda de `ts` sin desplazamientos.

## Consecuencias

- La planilla da **entre 2 y 7 % menos** que la API para el mismo día y lugar. El cociente planilla/API fue 0,932 para el total, 0,940 para Córdoba y 0,976 para Mendoza. No se deben concatenar: la serie de la API no sirve para cubrir octubre y noviembre de 2026 en la serie de la planilla.
- El modelo se entrena sobre la planilla. La comparación contra `demPrevista` (Fase 4) se hace en la escala de la API, o con un factor de conversión por región estimado en el período en que se solapan.
- Un test de *silver* verifica que el pico del total sea el 2025-02-10 a la hora 16, es decir `ts = 2025-02-10 15:00`.
