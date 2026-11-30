"""PP-OCRv6 (det+rec, PP-OCRv6_medium) en la GPU para SCANIA: devuelve cada renglón con su caja.
POST /ocr (cuerpo = imagen PNG/JPG) -> {"texts": [...], "boxes": [[x0,y0,x1,y1], ...], "scores": [...], "size": [w, h]}
Arranque: python app.py --host 0.0.0.0 --port 8089 -m PP-OCRv6_medium. El --port y el -m de la linea de
comandos son los que usa hw_exporter.py (_pids_por_puerto) para atribuir VRAM/CPU a este modelo, igual que
con llama-server.

Autorreparación (2026-11-03): la memoria de la GPU que retiene Paddle crece con el uso (434 MiB al arrancar, 2006 tras
19 h) hasta el tope FLAGS_gpu_memory_limit_mb; entonces una página densa no cabe, se lee en CPU (1-3 min por página) y
así se queda hasta reiniciar. Ahora, si una lectura tuvo que ir a la CPU o la memoria reservada pasa del 80 % del tope,
el servicio sale (código 3) en cuanto lleva IDLE_S sin peticiones y systemd lo vuelve a arrancar (Restart=on-failure),
limpio y en la GPU. SCANIA reintenta mientras tanto (facturas_json.ppocr_tokens). /ocr es síncrono (FastAPI lo corre en
su grupo de hilos): /health contesta también mientras se lee una página.

Guarda de tamaño (2026-11-30, decisión del usuario): una imagen con el lado mayor por encima de MAX_LADO (2800 px por
defecto, variable PPOCR_MAX_LADO) no cabe en el tope de memoria de la GPU y se leía en CPU (recibos de Florida Express:
páginas de 23 × 32,5" a 200 dpi = 4592 × 6495 px; medido con una de ellas recién arrancado: 2800 px en GPU 1,6 s,
3200 px en CPU 66 s). Aquí se reduce SIEMPRE antes de leer (nunca se rechaza), y las cajas se devuelven en las
coordenadas de la imagen recibida, así el cliente no nota nada. Si la reducción misma falla, se lee la imagen tal
cual (como antes). /health cuenta las imágenes reducidas.

GPU llena (2026-11-30): que una imagen quepa no depende solo de su tamaño. La GPU1 la comparten GLM, el embedding y el
reranker de la V3 y Qwen2.5-VL, que al despertar ocupa 6,9-8,2 GB y la deja en ~23,5 de 24,5 GB hasta que se duerme (30 s
sin tareas). Medido con la misma página de 2164 × 2800: con el VL dormido, GPU en 0,9 s; con el VL despierto, falta de
memoria → CPU en 60 s. Tras ese fallo la reserva de Paddle se quedaba en ~2,4-2,8 GB y TODAS las lecturas siguientes iban
a la CPU (15 seguidas el 2026-11-30, ~57 s y ~670 % de CPU cada una) hasta que hubiera IDLE_S sin peticiones, que con
trabajos encadenados no llegaba. Ahora, si la GPU no tiene memoria (la caché se suelta FUERA del `except`: dentro, el
traceback retiene los tensores del intento fallido): (1) se reduce la imagen por escalones (× 0,8) hasta PISO_LADO px,
siempre en la GPU (medido con el VL despierto: la hoja de Florida de 1980 × 2800 no cupo y el primer escalón, 2240 px,
sí, con las mismas cajas; esperar 40 s a la misma imagen no sirvió); (2) si ni el escalón más pequeño cabe, se reintenta
cada ESPERA_PASO s hasta ESPERA_GPU s (el VL se duerme a los 30 s); (3) solo si nada de eso entra, la CPU como antes. Cualquier fallo de GPU programa el reinicio limpio, ahora tras IDLE_S =
10 s sin peticiones (SCANIA reintenta 90 s, el arranque tarda ~13 s). La respuesta da en `reduccion` el factor total (la
guarda de tamaño × los escalones) para que SCANIA relea a resolución completa las zonas pequeñas (badge de la foto)."""
import os
import sys
import threading
import time

import cv2, numpy as np, paddle
from fastapi import Depends, FastAPI, Request, HTTPException
from paddleocr import PaddleOCR

ocr = PaddleOCR(use_doc_orientation_classify=False, use_doc_unwarping=False, use_textline_orientation=False, device="gpu:0")
lock = threading.Lock()
_cpu = []
TOPE_MIB = int(os.environ.get("FLAGS_gpu_memory_limit_mb") or 0)
UMBRAL = 0.8   # fracción del tope a partir de la cual se programa el reinicio
IDLE_S = 10    # segundos sin peticiones antes de reiniciar (era 30: con trabajos encadenados no llegaba)
MAX_LADO = int(os.environ.get("PPOCR_MAX_LADO") or 2800)  # lado mayor máximo (px) de la imagen que se lee
PISO_LADO = int(os.environ.get("PPOCR_PISO_LADO") or 1400)  # lado mínimo de los escalones de reducción por memoria
ESPERA_GPU = 40   # s reintentando en la GPU a que se libere memoria (el VL se duerme a los 30 s sin tareas)
ESPERA_PASO = 5
estado = {"reiniciar": "", "ultima": time.time(), "en_cpu": 0, "lecturas": 0, "reducidas": 0,
          "sin_memoria_gpu": 0, "resueltas_esperando": 0, "resueltas_reduciendo": 0}


def cpu_ocr():
    """PP-OCRv6 en CPU, creado la primera vez que la GPU se queda sin memoria (2026-10-22, 32560: OOM en la GPU1)."""
    if not _cpu:
        _cpu.append(PaddleOCR(use_doc_orientation_classify=False, use_doc_unwarping=False, use_textline_orientation=False, device="cpu", enable_mkldnn=False))  # oneDNN falla en este paddle (NotImplementedError PIR)
    return _cpu[0]


def reservada_mib():
    try:
        return int(paddle.device.cuda.memory_reserved() / 2**20)
    except Exception:  # noqa: BLE001
        return -1


def vigia():
    """Sale del proceso (systemd lo reinicia) cuando hay un reinicio pendiente y el servicio lleva IDLE_S parado."""
    while True:
        time.sleep(5)
        if estado["reiniciar"] and not lock.locked() and time.time() - estado["ultima"] >= IDLE_S:
            print(f"PP-OCRv6: reinicio programado ({estado['reiniciar']}); saliendo para que systemd lo arranque limpio",
                  file=sys.stderr, flush=True)
            os._exit(3)


threading.Thread(target=vigia, daemon=True).start()
app = FastAPI(title="SCANIA PP-OCRv6")


@app.get("/health")
def health():
    return {"status": "ok", "model": "PP-OCRv6_medium det+rec", "device": "gpu:0",
            "reservada_mib": reservada_mib(), "tope_mib": TOPE_MIB, "lecturas": estado["lecturas"],
            "lecturas_en_cpu": estado["en_cpu"], "reinicio_pendiente": estado["reiniciar"],
            "max_lado": MAX_LADO, "reducidas": estado["reducidas"], "sin_memoria_gpu": estado["sin_memoria_gpu"],
            "resueltas_esperando": estado["resueltas_esperando"], "resueltas_reduciendo": estado["resueltas_reduciendo"]}


def _gpu(img):
    """(resultado, None) o (None, error). El error se devuelve como texto: así la excepción (y su traceback, que
    retiene los tensores del intento fallido) muere aquí y empty_cache puede soltar esa memoria."""
    try:
        return ocr.predict(img)[0], None
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {str(e)[:160]}"


def _reducir(img, lado):
    alto, ancho = img.shape[:2]
    f = lado / max(alto, ancho)
    return cv2.resize(img, (max(1, round(ancho * f)), max(1, round(alto * f))), interpolation=cv2.INTER_AREA), f


async def _cuerpo(request: Request):
    """El cuerpo en bruto (la imagen) se lee en una dependencia asíncrona para que /ocr pueda ser síncrono."""
    return await request.body()


@app.post("/ocr")
def run(data: bytes = Depends(_cuerpo)):
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise HTTPException(400, "imagen no válida")
    img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)  # el prototipo local pasa RGB
    alto, ancho = img.shape[:2]
    k = 1.0  # factor para devolver las cajas a las coordenadas de la imagen recibida
    if max(alto, ancho) > MAX_LADO:
        try:
            f = MAX_LADO / max(alto, ancho)
            img = cv2.resize(img, (max(1, round(ancho * f)), max(1, round(alto * f))), interpolation=cv2.INTER_AREA)
            k = 1 / f
            estado["reducidas"] += 1
            print(f"PP-OCRv6: imagen {ancho}x{alto} reducida a {img.shape[1]}x{img.shape[0]} (tope {MAX_LADO} px)",
                  file=sys.stderr, flush=True)
        except Exception as e:  # noqa: BLE001  si la reducción falla, se lee la imagen tal cual (como antes)
            print(f"PP-OCRv6: no se pudo reducir {ancho}x{alto} ({type(e).__name__}); se lee entera", file=sys.stderr, flush=True)
            k = 1.0
    with lock:
        try:
            r, err = _gpu(img)
            if r is None:  # GPU sin memoria (la comparte con otros modelos)
                estado["sin_memoria_gpu"] += 1
                estado["reiniciar"] = estado["reiniciar"] or "la GPU se quedó sin memoria en una lectura"
                print(f"PP-OCRv6: sin memoria en la GPU con {img.shape[1]}x{img.shape[0]} ({err})", file=sys.stderr, flush=True)
                # (1) escalones de reducción, siempre en la GPU. Medido el 2026-11-30 con el VL despierto: la hoja de
                # Florida (1980 × 2800, 65 renglones) no cupo, el primer escalón (2240 px) sí, con las mismas 65 cajas;
                # esperar a la misma imagen 40 s no sirvió (choca con el tope de Paddle, no con la GPU física).
                lado = max(img.shape[:2])
                img2, f = img, 1.0
                while r is None and int(lado * 0.8) >= PISO_LADO:
                    paddle.device.cuda.empty_cache()
                    lado = int(lado * 0.8)
                    try:
                        img2, f = _reducir(img, lado)
                    except Exception:  # noqa: BLE001  la reducción falla: se sigue con lo que haya
                        img2, f = img, 1.0
                        break
                    r, err = _gpu(img2)
                if r is not None:
                    estado["resueltas_reduciendo"] += 1
                    print(f"PP-OCRv6: leída en la GPU reducida a {img2.shape[1]}x{img2.shape[0]}", file=sys.stderr, flush=True)
                # (2) ni el escalón más pequeño cabe: esperar a que otro modelo (el VL) suelte memoria de la GPU
                fin = time.time() + ESPERA_GPU
                while r is None and time.time() < fin:
                    paddle.device.cuda.empty_cache()
                    time.sleep(ESPERA_PASO)
                    r, err = _gpu(img2)
                    if r is not None:
                        estado["resueltas_esperando"] += 1
                        print(f"PP-OCRv6: leída en la GPU tras esperar ({img2.shape[1]}x{img2.shape[0]})", file=sys.stderr, flush=True)
                if r is not None:
                    k *= 1 / f
                if r is None:  # (3) último recurso: la misma lectura en CPU (lenta, mucha CPU y RAM)
                    paddle.device.cuda.empty_cache()
                    r = cpu_ocr().predict(img)[0]
                    estado["en_cpu"] += 1
                    estado["reiniciar"] = "una lectura tuvo que ir a la CPU"
                    print(f"PP-OCRv6: leída en CPU ({err})", file=sys.stderr, flush=True)
        finally:
            paddle.device.cuda.empty_cache()  # el asignador retiene bloques libres; sin esto se fragmenta hasta el tope
            estado["lecturas"] += 1
            estado["ultima"] = time.time()
            m = reservada_mib()
            if TOPE_MIB and m >= UMBRAL * TOPE_MIB and not estado["reiniciar"]:
                estado["reiniciar"] = f"memoria reservada {m} MiB de {TOPE_MIB}"
    return {"texts": list(r["rec_texts"]), "boxes": [[int(round(v * k)) for v in b] for b in r["rec_boxes"]],
            "scores": [round(float(s), 4) for s in r["rec_scores"]], "size": [ancho, alto], "reduccion": round(k, 4)}


if __name__ == "__main__":
    import argparse
    import uvicorn
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8089)
    ap.add_argument("-m", "--model", default="PP-OCRv6_medium", help="informativo (lo lee hw_exporter.py)")
    a = ap.parse_args()
    uvicorn.run(app, host=a.host, port=a.port, workers=1)
