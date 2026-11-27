import pyautogui
import pytesseract
pytesseract.pytesseract.tesseract_cmd = r'C:\Program Files\Tesseract-OCR\tesseract.exe'
import cv2
import numpy as np
import time
import json
import re
import ctypes
import threading
import pyperclip
import random
import win32gui
import win32con
from PIL import ImageGrab, Image

from detector import (
    DETECTION_PROFILES,
    UIDetector,
    guardar_thresholds,
)
from util.utils import inicializar_paddleocr

# ============================================================
# CONFIGURACIÓN
# ============================================================
DEBUG = True
CAPTURA_MODO = 'printscreen'
CAPTURA_ESPERA_APERTURA = 1
CAPTURA_ESPERA_POST_CLICK = 0.3
ESPERA_CURSOR_CHATBOT = 0.15
ESPERA_TEXTO_CHATBOT = 0
TIMEOUT_ENVIAR_CHATBOT = 20
TIMEOUT_RESPUESTA_CHATBOT = 60
VERIFICAR_CADA_N_PREGUNTAS = 3
ALT_TAB_ESPERA = 0.35

# Detención global: Ctrl + Alt + P. Se consulta con GetAsyncKeyState, así que
# funciona aunque la terminal de Conda no tenga el foco.
TECLAS_DETENCION = (0x11, 0x12, 0x50)  # VK_CONTROL, VK_MENU (Alt), VK_P
INTERVALO_DETENCION = 0.05
EVENTO_DETENCION = threading.Event()
_DETENCION_HILO_INICIADO = False
ULTIMA_RESPUESTA_CHATBOT = None
FIN_CHATBOT_RE = re.compile(
    r'\b(?:'
    r'finalizado|finalizada|terminado|terminada|finished|finish'
    r'|completado|completada|completed'
    r'|no\s+(?:hay|more)\s+(?:más\s+)?preguntas'
    r'|no\s+more\s+questions'
    r'|end|done|fin'
    r')\b',
    re.IGNORECASE)
ACCION_CHATBOT_RE = re.compile(
    r'(?:^|;)\s*(?:'
    r'C:\s*\d+'
    r'|W!?:\s*\d+\s*:'
    r'|D:\s*\d+\s*>\s*\d+'
    r'|S:\s*\d+\s*:'
    r'|B:[A-Za-z_]+'
    r')',
    re.IGNORECASE | re.MULTILINE)
SCROLL_ANTES_PRIORIDAD = True
SCROLL_ANTES_NEXT = True

# SMARTBOOK usa prioridad; QUIZ avanza sin prioridad; ASSIGNMENTS
# procesa una sola interacción por turno y vuelve a inspeccionar la pantalla.
FLUJO_ACTUAL = 'SMARTBOOK'

# Auto-scroll al detectar bloqueo
SCROLL_PASO = -800
SCROLL_MAX_INTENTOS = 5
ASSIGNMENTS_SCROLL_AMOUNT = -3000
ASSIGNMENTS_FOCUS_DELAY = 0.25
ASSIGNMENTS_POST_SCROLL_DELAY = 0.25
# Pausa tras aplicar una respuesta antes de pulsar Next, para que la página
# registre la selección.
ASSIGNMENTS_POST_ANSWER_DELAY = 0.4

ULTIMA_CAPTURA = {'ancho': 0, 'alto': 0, 'offset': (0, 0), 'escala': 1.0}

coordenadas = {
    'High': None, 'Medium': None, 'Low': None,
    'PEGAR': None, 'ENVIAR': None, 'Next_Question': None,
    'ENFOCAR': None, 'INICIO': None, 'FINAL': None,
    # Si se calibró a mano, sustituye el cálculo automático de escala/offset.
    'CALIBRACION_CLICKS': None,
}

COORDENADAS_BASE = ['PEGAR', 'ENVIAR', 'ENFOCAR', 'Next_Question', 'INICIO', 'FINAL']
COORDENADAS_PRIORIDAD = ['High', 'Medium', 'Low']

detector = None
USAR_FLORENCE = False
USAR_PADDLEOCR = True
COORDENADAS_FILE = 'coordenadas_ui.json'
ELEMENTOS_ACTUALES = []
# FINISHED_FLAG solo detiene el bucle; COMPLETADO_FLAG identifica un final real
# (pantalla de "great work") y habilita la cadena posterior de SmartBooks.
FINISHED_FLAG = False
COMPLETADO_FLAG = False
DETENCION_MANUAL_FLAG = False
MODULOS_PENDIENTES = []
# Con 2 monitores cada ventana vive en el suyo y no se alterna. Con 1 monitor
# se usa Alt+Tab; VENTANA_ACTIVA evita pulsarlo cuando ya estamos donde toca.
DOS_MONITORES = True
VENTANA_ACTIVA = 'CUESTIONARIO'
HWND_CUESTIONARIO = None
HWND_CHATBOT = None
MARCADOR_REALIZADOS = 'Further Study Recharge and Study Mode assignments'
SMARTBOOK_RE = re.compile(r'\bCh\s+(\d+)\s+SmartBook\b', re.IGNORECASE)


# ============================================================
# DETENCIÓN GLOBAL (Ctrl + Alt + P)
# ============================================================
def _monitorear_detencion():
    """Hilo daemon: detecta Ctrl+Alt+P aunque otra ventana tenga el foco."""
    pulsado_antes = False
    while True:
        try:
            pulsado = all(
                ctypes.windll.user32.GetAsyncKeyState(tecla) & 0x8000
                for tecla in TECLAS_DETENCION
            )
            if pulsado and not pulsado_antes and not EVENTO_DETENCION.is_set():
                EVENTO_DETENCION.set()
                print("\n🛑 Ctrl+Alt+P: deteniendo la automatización...")
            pulsado_antes = pulsado
        except Exception:
            pass
        time.sleep(INTERVALO_DETENCION)


def iniciar_monitor_detencion():
    """Arranca una sola vez el monitor de detención global."""
    global _DETENCION_HILO_INICIADO
    if _DETENCION_HILO_INICIADO:
        return
    _DETENCION_HILO_INICIADO = True
    threading.Thread(target=_monitorear_detencion, daemon=True).start()
    print("🛑 Detención global: Ctrl+Alt+P (aunque esta terminal no esté activa)")


def verificar_detencion():
    """Sale del bucle como Ctrl+C si se pulsó Ctrl+Alt+P."""
    if EVENTO_DETENCION.is_set():
        raise KeyboardInterrupt


# ============================================================
# MONITOR Y CAPTURA
# ============================================================
def _monitor_del_cursor():
    try:
        import win32api
        x, y = win32api.GetCursorPos()
        for hm, hdc, rect in win32api.EnumDisplayMonitors():
            left, top, right, bottom = rect
            if left <= x < right and top <= y < bottom:
                return (left, top, right - left, bottom - top)
    except Exception:
        pass
    w, h = pyautogui.size()
    return (0, 0, w, h)


def _abrir_snipping():
    if CAPTURA_MODO == 'winshifts':
        pyautogui.hotkey('win', 'shift', 's')
    else:
        pyautogui.press('printscreen')
    time.sleep(CAPTURA_ESPERA_APERTURA)


def capturar_pantalla_snipping(activar_ventana=None, guardar_debug=True):
    try:
        if activar_ventana:
            pyautogui.click(activar_ventana[0], activar_ventana[1])
            time.sleep(0.1)
        _abrir_snipping()
        if activar_ventana:
            pyautogui.click(activar_ventana[0], activar_ventana[1])
        elif coordenadas.get('ENFOCAR'):
            pyautogui.click(*coordenadas['ENFOCAR'])
        else:
            pyautogui.click(pyautogui.position())
        time.sleep(CAPTURA_ESPERA_POST_CLICK)
        img = ImageGrab.grabclipboard()
        if isinstance(img, Image.Image):
            if guardar_debug:
                try:
                    img.save('temp_capture.png')
                except Exception:
                    pass
            return img
        return None
    except Exception as e:
        print(f"   ❌ Error en captura: {e}")
        return None


def _copiar_imagen_a_portapapeles(img):
    win32clipboard = None
    clipboard_abierto = False
    try:
        import win32clipboard
        from io import BytesIO
        buf = BytesIO()
        img.save(buf, "BMP")
        data = buf.getvalue()[14:]
        buf.close()
        win32clipboard.OpenClipboard()
        clipboard_abierto = True
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(win32clipboard.CF_DIB, data)
        return True
    except Exception:
        return False
    finally:
        if clipboard_abierto:
            try:
                win32clipboard.CloseClipboard()
            except Exception:
                pass


def _registrar_captura(img):
    ox, oy, mw, mh = _monitor_del_cursor()
    ULTIMA_CAPTURA['ancho'] = img.size[0]
    ULTIMA_CAPTURA['alto'] = img.size[1]
    ULTIMA_CAPTURA['offset'] = (ox, oy)

    # La captura del portapapeles viene en píxeles físicos; pyautogui puede
    # moverse en coordenadas virtuales si el proceso no es DPI-aware. Usamos
    # el ancho del monitor donde está el cursor para deduce la escala real.
    escala = 1.0
    if img.size[0] and mw:
        escala = mw / img.size[0]
        if not 0.25 <= escala <= 4.0:
            print(f"⚠️ Escala de clics sospechosa ({escala:.3f}); se usa 1.0")
            escala = 1.0
    ULTIMA_CAPTURA['escala'] = escala
    if DEBUG:
        print(
            f"📐 Captura {img.size[0]}x{img.size[1]} | monitor virtual "
            f"{mw}x{mh} en ({ox},{oy}) | escala={escala:.3f}"
        )


def capturar_y_copiar_pantalla(activar_ventana=True):
    print("📸 Capturando pantalla...")
    ventana = coordenadas.get('ENFOCAR') if activar_ventana else None
    img = capturar_pantalla_snipping(activar_ventana=ventana)
    if img is not None and isinstance(ImageGrab.grabclipboard(), Image.Image):
        _registrar_captura(img)
        return True
    print("⚠️ Snipping falló, usando pyautogui.screenshot()...")
    try:
        screenshot = pyautogui.screenshot()
        screenshot.save('temp_capture.png')
        ok = _copiar_imagen_a_portapapeles(screenshot)
        if ok:
            _registrar_captura(screenshot)
        return ok
    except Exception as e:
        print(f"❌ Error: {e}")
        return False


def capturar_pantalla_inmediata():
    """Captura el monitor activo sin abrir Snipping ni hacer clics adicionales."""
    try:
        ox, oy, ancho, alto = _monitor_del_cursor()
        imagen = ImageGrab.grab(
            bbox=(ox, oy, ox + ancho, oy + alto), all_screens=True)
        imagen.save('temp_capture.png')
        _registrar_captura(imagen)
        return True
    except Exception as e:
        print(f"❌ Error en captura inmediata: {e}")
        return False


def capturar_pagina_automatica():
    """Un monitor: captura directa. Dos: Snipping en el monitor del cursor."""
    if DOS_MONITORES:
        return capturar_y_copiar_pantalla()
    return capturar_pantalla_inmediata()


# ============================================================
# VALIDACIÓN DE COORDENADAS UI
# ============================================================
def capturar_coordenada(nombre, instrucciones):
    print(f"\n📍 Para {nombre}:")
    for linea in instrucciones:
        print(f"   - {linea}")
    input("   Presiona Enter cuando el cursor esté posicionado...")
    x, y = pyautogui.position()
    print(f"   ✅ {nombre}: ({x}, {y})")
    return (x, y)


def validar_coordenadas_completas():
    print("\n" + "=" * 60)
    print("VALIDACIÓN DE COORDENADAS DE LA UI")
    print("   (se guardan automáticamente en", COORDENADAS_FILE, ")")
    print("=" * 60)

    configurar_prioridad = input(
        "¿Este cuestionario usa prioridad High/Medium/Low (SmartBook)? (s/n): "
    ).strip().lower() == 's'
    for tipo in COORDENADAS_PRIORIDAD:
        if configurar_prioridad:
            coordenadas[tipo] = capturar_coordenada(
                tipo, [f"Ve a la opción {tipo}", "Cursor encima"])
        else:
            coordenadas[tipo] = None
        guardar_coordenadas_json()

    for tipo, desc in [('PEGAR', 'campo para pegar en chatbot'),
                       ('ENVIAR', 'botón enviar')]:
        coordenadas[tipo] = capturar_coordenada(tipo, [desc, "Cursor encima"])
        guardar_coordenadas_json()

    coordenadas['ENFOCAR'] = capturar_coordenada(
        'ENFOCAR', ["Página del cuestionario", "Punto para enfocar"])
    guardar_coordenadas_json()

    coordenadas['Next_Question'] = capturar_coordenada(
        'Next_Question', ["Botón Next Question"])
    guardar_coordenadas_json()

    coordenadas['INICIO'] = capturar_coordenada(
        'INICIO', ["Ventana chatbot", "Esquina sup. izq. de la respuesta"])
    guardar_coordenadas_json()

    coordenadas['FINAL'] = capturar_coordenada(
        'FINAL', ["Ventana chatbot", "Esquina inf. der. de la respuesta"])
    guardar_coordenadas_json()

    print("\n" + "=" * 60)
    print("🎯 RESUMEN:")
    for k, v in coordenadas.items():
        print(f"   {k}: {v}")
    print(f"\n💾 Persistidas en: {COORDENADAS_FILE}")
    return True


# ============================================================
# HELPERS DE ELEMENTOS
# ============================================================
def _elem_por_id(eid):
    for el in ELEMENTOS_ACTUALES:
        if el['id'] == eid:
            return el
    return None


def _punto_pantalla(punto):
    """Convierte un centro de la captura a coordenadas de pyautogui."""
    cx, cy = punto[0], punto[1]
    cal = coordenadas.get('CALIBRACION_CLICKS')
    if isinstance(cal, dict) and all(
            k in cal for k in ('escala_x', 'escala_y', 'offset_x', 'offset_y')):
        sx = float(cal['escala_x'])
        sy = float(cal['escala_y'])
        ox = float(cal['offset_x'])
        oy = float(cal['offset_y'])
    else:
        sx = sy = float(ULTIMA_CAPTURA.get('escala') or 1.0)
        ox, oy = ULTIMA_CAPTURA.get('offset', (0, 0))
    return (int(round(ox + cx * sx)), int(round(oy + cy * sy)))


def build_payload(elementos, flujo=None):
    lineas = []
    flujo = flujo or FLUJO_ACTUAL

    comunes = (
        "REGLAS GENERALES: Responde solo con acciones separadas por ';'. "
        "Sin markdown ni explicaciones. Usa solo IDs numéricos de la lista. "
        "El script gestiona la navegación: no pulses Next, Submit ni prioridad. "
        "Si no hay acción, deja el mensaje vacío: no escribas mensajes de cierre "
        "ni explicaciones."
    )

    if flujo == 'SMARTBOOK':
        nombre_flujo = 'SMARTBOOK (el script elige prioridad y pulsa Next)'
        recordatorio = (
            'RECORDATORIO SMARTBOOK:\n'
            '1. Resuelve la pregunta COMPLETA en esta respuesta: el script pulsa Next después de ejecutarla.\n'
            '2. Opción única: C:id_del_texto. Multi-select: C:id1,id2,...\n'
            '3. Fill in the blank: W:id:texto (o W!:id:texto si hace falta Enter).\n'
            '4. Matching / drag & drop: la imagen decide DÓNDE va cada cosa y el texto decide QUÉ empareja. '
            'Identifica el tile arrastrable y el hueco vacío (si una columna tiene cajas vacías, esa es el '
            'destino y la otra es el banco de respuestas); el hueco puede estar a la derecha, izquierda, '
            'arriba o abajo del texto, no siempre es el botón pegado a la etiqueta. '
            'Devuelve TODAS las parejas en esta misma respuesta, separadas por ";": '
            'D:origen>destino;D:origen2>destino2. Arrastra el elemento que la imagen muestra como tile '
            '(asa/borde), sea la descripción larga o la etiqueta corta; si el texto está partido en varias '
            'líneas, usa el fragmento del tile.\n'
            '5. Bloqueo: si ves "Read about the concept", usa B:block_read;C:id; si no, B:scroll. '
            'En la pantalla de lectura usa B:block_to_q;C:id_ToQuestions.\n'
            '6. Error skippable: si ves "Correct Answer" pero NO "Before moving on" ni '
            '"Select a concept resource", usa B:skip.'
        )
    elif flujo == 'ASSIGNMENTS':
        nombre_flujo = ('ASSIGNMENTS (interacción flexible; reanaliza después de cada paso; '
                        'B:question_done avanza a Next)')
        recordatorio = (
            'RECORDATORIO ASSIGNMENTS:\n'
            '1. Responde una sola interacción por turno y espera la nueva captura.\n'
            '2. Desplegables: si ves "(Click to select)", ábrelo con C:id; en la siguiente captura '
            'lee las opciones y usa S:id:texto_exacto. No pulses el texto del menú con C:id.\n'
            '3. Inputs: W:id:texto o W!:id:texto, un solo campo por turno.\n'
            '4. Matching / drag & drop: la imagen decide el hueco y el texto decide el emparejamiento; '
            'el hueco puede estar en cualquier dirección, no siempre junto a la etiqueta. Devuelve UN solo '
            'D:origen>destino por turno.\n'
            '5. Cuando la pregunta esté completa, devuelve B:question_done. El script avanza y detecta '
            'el final sin enviar el cuestionario. Si no queda acción, mensaje vacío.'
        )
    else:
        nombre_flujo = ('QUIZ (sin prioridad: responde y el script avanza; '
                        'al terminar se detiene sin enviar)')
        recordatorio = (
            'RECORDATORIO QUIZ:\n'
            '1. Opción única: C:id_del_texto. Multi-select: C:id1,id2,...\n'
            '2. Matching / drag & drop: si aparece, incluye TODAS las parejas en la misma respuesta; '
            'la imagen decide el hueco y el texto decide el emparejamiento.\n'
            '3. No pulses Next ni Submit: el script avanza solo y detecta el final sin enviar. '
            'Si no queda acción, mensaje vacío.'
        )

    lineas.append(f'MODO DE CUESTIONARIO: {nombre_flujo}')
    lineas.append(comunes)
    lineas.append(recordatorio)

    textos = ' '.join(
        (el.get('content') or '').lower()
        for el in elementos
        if el.get('type') == 'text'
    )
    if any(pista in textos for pista in (
            'match each', 'match the', 'matching', 'drag', 'drop here',
            'arrastr', 'emparej')):
        cierre = (
            'Devuelve un solo D:origen>destino por turno.'
            if flujo == 'ASSIGNMENTS'
            else 'Devuelve todas las parejas en esta misma respuesta, separadas por ";".'
        )
        lineas.append(
            'TIPO DETECTADO: emparejar / arrastrar. No pulses el texto de la opción: '
            'arrastra el tile al hueco vacío. Si una columna tiene cajas vacías, esa es el '
            'destino y la otra es el banco de respuestas. Usa el texto para decidir qué empareja '
            'y la imagen para ver dónde está el hueco (puede estar en cualquier dirección, '
            'no necesariamente junto a la etiqueta). ' + cierre
        )

    lineas.append('Elementos detectados:')
    for el in elementos:
        txt = el['content'][:120] if el['content'] else f"({el['type']})"
        lineas.append(f"[{el['id']}] {el['type']}: {txt}")
    return "\n".join(lineas)


# ============================================================
# DETECCIÓN DE BLOQUEO + AUTO-SCROLL
# ============================================================
def _contiene_bloqueo(elementos):
    """Detecta si la pantalla muestra el mensaje de bloqueo real."""
    texto = ' '.join(
        (el['content'] or '').lower()
        for el in elementos if el['type'] == 'text'
    )
    indicadores = [
        'before moving on',
        'select a concept resource to continue',
        'must review resource',
    ]
    return any(ind in texto for ind in indicadores)


def _contador_preguntas(elementos):
    """Lee el indicador inferior 'actual of total', si el OCR lo detectó."""
    import re

    alto = ULTIMA_CAPTURA.get('alto', 0)
    textos = [
        e for e in elementos
        if e.get('type') == 'text'
        and (not alto or e.get('center', [0, 0])[1] >= alto * 0.86)
    ]
    textos.sort(key=lambda e: (e.get('center', [0, 0])[1], e['bbox'][0]))
    candidatos = [e.get('content', '') for e in textos]
    for contenido in candidatos + [' '.join(candidatos)]:
        coincidencia = re.search(
            r'(?<!\d)(\d{1,3})\s*(?:of|0f|/)\s*(\d{1,3})(?!\d)',
            contenido, re.IGNORECASE)
        if coincidencia:
            return int(coincidencia.group(1)), int(coincidencia.group(2))
    return None


def _progreso_assignment(elementos):
    """Lee 'Part n of m' en cualquier zona de la pantalla, no solo el pie."""
    import re

    for elemento in elementos:
        if elemento.get('type') != 'text':
            continue
        texto = elemento.get('content', '') or ''
        coincidencia = re.search(
            r'\bpart\s+(\d{1,3})\s*(?:of|0f|/)\s*(\d{1,3})\b',
            texto, re.IGNORECASE)
        if coincidencia:
            actual, total = map(int, coincidencia.groups())
            if 1 <= actual <= total:
                return actual, total
    return None


def _tiene_read_about(elementos):
    """¿Está visible el botón 'Read about the concept'?"""
    for el in elementos:
        txt = (el['content'] or '').lower()
        if 'read about the concept' in txt:
            return True
    return False


def _perfil_detector():
    """Elige un perfil distinto sin tocar los umbrales históricos de SmartBook."""
    return 'SMARTBOOK' if FLUJO_ACTUAL == 'SMARTBOOK' else 'QUIZ'


def _scroll_y_re_detectar(elementos, max_intentos=SCROLL_MAX_INTENTOS):
    """
    Hace scroll hasta encontrar 'Read about the concept'.
    Devuelve (encontrado: bool, elementos_actualizados: list).
    """
    for i in range(max_intentos):
        if _tiene_read_about(elementos):
            print(f"   ✅ 'Read about the concept' visible (intento {i})")
            return True, elementos
        print(f"   ⬇️ Scroll {i+1}/{max_intentos} buscando 'Read about the concept'")
        if FLUJO_ACTUAL != 'ASSIGNMENTS':
            pyautogui.click(*coordenadas['ENFOCAR']); time.sleep(0.1)
        pyautogui.scroll(SCROLL_PASO); time.sleep(0.1)
        capturada = (
            capturar_pantalla_inmediata()
            if FLUJO_ACTUAL == 'ASSIGNMENTS'
            else capturar_y_copiar_pantalla(activar_ventana=False)
        )
        if not capturada:
            return False, elementos
        elementos = detector.detect(
            'temp_capture.png', profile=_perfil_detector())
        print(f"      {len(elementos)} elementos tras scroll")
    # último chequeo
    return _tiene_read_about(elementos), elementos


# ============================================================
# PARSER
# ============================================================
def _mensaje_indica_fin(mensaje):
    """Detecta textos de cierre aunque no usen el formato de acción B:..."""
    if not mensaje:
        return False
    return bool(FIN_CHATBOT_RE.search(mensaje))


def procesar_mensaje_chatbot(mensaje):
    if not mensaje or not mensaje.strip():
        return None

    acciones = []
    for bruto in mensaje.strip().split(';'):
        bruto = bruto.strip()
        if not bruto:
            continue
        up = bruto.upper()

        if up.startswith('B:SKIP'):
            acciones.append({'tipo': 'SKIP'}); continue
        if up.startswith('B:BLOCK_READ'):
            acciones.append({'tipo': 'BLOCK_READ'}); continue
        if up.startswith('B:BLOCK_TO_Q'):
            acciones.append({'tipo': 'BLOCK_TO_Q'}); continue
        if up.startswith('B:BLOCK_NEXT'):
            acciones.append({'tipo': 'BLOCK_NEXT'}); continue
        if up.startswith('B:SCROLL'):
            acciones.append({'tipo': 'SCROLL'}); continue
        if up.startswith('B:FINISHED') or up.startswith('B:END'):
            print("ℹ️ B:finished/B:end ignorado: el final del cuestionario lo decide el programa")
            continue
        if up.startswith(('B:SUBMIT', 'B:CONFIRM')):
            print("ℹ️ B:submit/B:confirm ignorados: el programa nunca envía el cuestionario")
            continue
        if up.startswith('B:QUESTION_DONE'):
            acciones.append({'tipo': 'QUESTION_DONE'}); continue

        if up.startswith('K:'):
            acciones.append({'tipo': 'K', 'tecla': bruto[2:].strip()}); continue

        if up.startswith('D:'):
            try:
                a, b = bruto[2:].split('>')
                acciones.append({'tipo': 'D',
                                 'id_origen': int(a.strip()),
                                 'id_destino': int(b.strip())})
            except Exception:
                print(f"⚠️ D inválida: {bruto}")
            continue

        if up.startswith('S:'):
            try:
                id_str, opcion = bruto[2:].split(':', 1)
                opcion = opcion.strip()
                if not opcion:
                    raise ValueError
                acciones.append({'tipo': 'SELECT_OPTION',
                                 'id': int(id_str.strip()),
                                 'opcion': opcion})
            except Exception:
                print(f"⚠️ S inválida: {bruto}")
            continue

        if up.startswith('W!:') or up.startswith('W:'):
            con_enter = up.startswith('W!:')
            resto = bruto[3:] if con_enter else bruto[2:]
            try:
                id_str, texto = resto.split(':', 1)
                acciones.append({'tipo': 'W', 'id': int(id_str.strip()),
                                 'texto': texto, 'enter': con_enter})
            except Exception:
                print(f"⚠️ W inválida: {bruto}")
            continue

        if up.startswith('C:'):
            resto = bruto[2:]
            try:
                ids = [int(x.strip()) for x in resto.split(',')]
                acciones.append({'tipo': 'C', 'ids': ids})
            except Exception:
                print(f"⚠️ C inválida: {bruto}")
            continue

        print(f"⚠️ Desconocida: {bruto}")

    return acciones if acciones else None


# ============================================================
# EJECUTOR
# ============================================================
def ejecutar_accion_automatica(accion):
    if isinstance(accion, list):
        for a in accion:
            ejecutar_accion_individual(a)
            time.sleep(0.1)
        return
    ejecutar_accion_individual(accion)


def ejecutar_accion_individual(accion):
    """Ejecuta una acción.

    Devuelve True si la acción se aplicó (o si es una acción de control sin
    objetivo en pantalla). Devuelve False cuando era una acción de respuesta
    pero no se pudo aplicar, por ejemplo porque el id no existe en la captura.
    """
    tipo = accion['tipo']

    if tipo == 'C':
        aplicada = True
        for eid in accion['ids']:
            el = _elem_por_id(eid)
            if el:
                px, py = _punto_pantalla(el['center'])
                pyautogui.click(px, py)
                print(
                    f"🖱️ Click id={eid} → {el['center']} → pantalla ({px},{py}) "
                    f"| {el['content'][:50]}"
                )
                time.sleep(0.1)
            else:
                aplicada = False
                print(f"❌ No existe id={eid}")
        time.sleep(0.2)
        return aplicada

    if tipo == 'W':
        el = _elem_por_id(accion['id'])
        if el:
            px, py = _punto_pantalla(el['center'])
            pyautogui.click(px, py); time.sleep(0.1)
            pyautogui.write(accion['texto'], interval=0.05)
            if accion.get('enter'):
                pyautogui.press('enter')
            print(f"⌨️ id={accion['id']} en ({px},{py}) ← '{accion['texto']}'")
            aplicada = True
        else:
            print(f"❌ No existe id={accion['id']}")
            aplicada = False
        time.sleep(0.2)
        return aplicada

    if tipo == 'D':
        o = _elem_por_id(accion['id_origen'])
        d = _elem_por_id(accion['id_destino'])
        if o and d:
            ox, oy = _punto_pantalla(o['center'])
            dx, dy = _punto_pantalla(d['center'])
            pyautogui.moveTo(ox, oy, duration=0.5)
            pyautogui.mouseDown(); time.sleep(0.1)
            pyautogui.moveTo(dx, dy, duration=1)
            pyautogui.mouseUp()
            print(
                f"🔧 Drag {accion['id_origen']}→{accion['id_destino']}: "
                f"({ox},{oy}) → ({dx},{dy})"
            )
            aplicada = True
        else:
            print("❌ Drag: faltan ids")
            aplicada = False
        time.sleep(0.2)
        return aplicada

    if tipo == 'SELECT_OPTION':
        el = _elem_por_id(accion['id'])
        if el:
            # Al pegar la captura en el chatbot, el desplegable puede cerrarse.
            # Reabrirlo y elegir por texto evita depender de IDs efímeros del menú.
            px, py = _punto_pantalla(el['center'])
            pyautogui.click(px, py)
            time.sleep(0.15)
            pyautogui.write(accion['opcion'], interval=0.02)
            pyautogui.press('enter')
            print(
                f"🧾 Selección en desplegable id={accion['id']} en ({px},{py}): "
                f"{accion['opcion']}"
            )
            aplicada = True
        else:
            print(f"❌ No existe id={accion['id']} para el desplegable")
            aplicada = False
        time.sleep(0.2)
        return aplicada

    if tipo == 'K':
        p = accion['tecla'].split('+')
        if len(p) == 1:
            pyautogui.press(p[0])
        else:
            pyautogui.hotkey(*p)
        print(f"⌨️ Tecla '{accion['tecla']}'")

    elif tipo == 'QUESTION_DONE':
        print("✅ El chatbot indica que la pregunta está completa")

    elif tipo == 'SCROLL':
        print("⬇️ SCROLL (solicitado por chatbot)")
        pyautogui.click(*coordenadas['ENFOCAR']); time.sleep(0.1)
        pyautogui.scroll(SCROLL_PASO); time.sleep(0.1)

    elif tipo == 'SKIP':
        print("⏭️ SKIP: error skippable, saltando a siguiente pregunta")
        pyautogui.click(*coordenadas['ENFOCAR']); time.sleep(0.1)
        if SCROLL_ANTES_NEXT:
            pyautogui.scroll(-3000); time.sleep(0.1)
        pyautogui.click(*coordenadas['Next_Question']); time.sleep(0.1)

    elif tipo == 'BLOCK_READ':
        print("📖 Bloqueo real: 'Read about the concept' (click via C:id)")

    elif tipo == 'BLOCK_TO_Q':
        print("🔙 Bloqueo real: 'To Questions' (click via C:id)")

    elif tipo == 'BLOCK_NEXT':
        print("⏭️ Bloqueo real: siguiente pregunta")
        pyautogui.click(*coordenadas['ENFOCAR']); time.sleep(0.1)
        if SCROLL_ANTES_NEXT:
            pyautogui.scroll(-3000); time.sleep(0.1)
        pyautogui.click(*coordenadas['Next_Question']); time.sleep(0.1)

    time.sleep(0.2)
    return True


# ============================================================
# CHATBOT
# ============================================================
def _anotar_captura_para_chatbot(imagen, elementos):
    """Dibuja cajas e IDs grandes en una copia de la captura, sin tocar el original."""
    from PIL import ImageDraw, ImageFont
    from pathlib import Path
    import os

    anotada = imagen.copy().convert('RGB')
    draw = ImageDraw.Draw(anotada)
    font_size = max(16, min(24, round(anotada.width / 100)))
    font_path = Path(os.environ.get('WINDIR', r'C:\Windows')) / 'Fonts' / 'arial.ttf'
    try:
        font = ImageFont.truetype(str(font_path), font_size)
    except OSError:
        font = ImageFont.load_default()

    border_width = max(2, round(font_size / 8))
    margin = max(2, round(font_size / 7))
    for elemento in elementos:
        x1, y1, x2, y2 = (int(v) for v in elemento['bbox'])
        es_texto = elemento.get('type') == 'text'
        color = '#16a34a' if es_texto else '#ef2929'
        draw.rectangle((x1, y1, x2, y2), outline=color, width=border_width)

        # La lista pegada ya contiene el tipo; aquí basta el ID para evitar
        # etiquetas anchas que tapen opciones cercanas.
        etiqueta = str(elemento['id'])
        caja_texto = draw.textbbox((0, 0), etiqueta, font=font)
        ancho = caja_texto[2] - caja_texto[0]
        alto = caja_texto[3] - caja_texto[1]
        etiqueta_y = y1 - alto - margin * 2
        if etiqueta_y < 0:
            etiqueta_y = min(y1 + border_width, max(0, anotada.height - alto - margin * 2))
        etiqueta_x = min(max(0, x1), max(0, anotada.width - ancho - margin * 2))
        draw.rectangle(
            (etiqueta_x, etiqueta_y, etiqueta_x + ancho + margin * 2,
             etiqueta_y + alto + margin * 2), fill=color)
        draw.text((etiqueta_x + margin, etiqueta_y + margin - caja_texto[1]),
                  etiqueta, fill='white', font=font)
    return anotada


CURSORES_SISTEMA = {
    nombre: win32gui.LoadCursor(0, getattr(win32con, nombre))
    for nombre in (
        'IDC_ARROW', 'IDC_IBEAM', 'IDC_WAIT',
        'IDC_APPSTARTING', 'IDC_HAND', 'IDC_NO',
    )
}
NOMBRES_CURSOR = {
    handle: nombre.replace('IDC_', '').lower()
    for nombre, handle in CURSORES_SISTEMA.items()
}


def estado_cursor():
    """Devuelve (nombre, handle, posición) del cursor actual de Windows."""
    visible, hcursor, posicion = win32gui.GetCursorInfo()
    if not visible:
        return 'invisible', hcursor, posicion
    nombre = NOMBRES_CURSOR.get(hcursor, f'custom:{hcursor}')
    return nombre, hcursor, posicion


def esperar_envio_chatbot(timeout=TIMEOUT_ENVIAR_CHATBOT):
    """Espera a que el cursor sobre Enviar deje de ser de ocupado."""
    if not coordenadas.get('ENVIAR'):
        return False
    px, py = coordenadas['ENVIAR']
    pyautogui.moveTo(px, py)
    inicio = time.time()
    while time.time() - inicio < timeout:
        verificar_detencion()
        estado, _, _ = estado_cursor()
        if estado in ('arrow', 'hand'):
            return True
        if estado in ('wait', 'appstarting', 'no'):
            time.sleep(ESPERA_CURSOR_CHATBOT)
            continue
        print(f"   ⏳ Cursor '{estado}' sobre Enviar; esperando...")
        time.sleep(ESPERA_CURSOR_CHATBOT)
    return False


def esperar_texto_chatbot(timeout=TIMEOUT_RESPUESTA_CHATBOT):
    """Espera a que aparezca el cursor de texto sobre la respuesta."""
    if not coordenadas.get('INICIO') or not coordenadas.get('FINAL'):
        return False
    # INICIO es el punto calibrado sobre la respuesta: ahí aparece el I-beam
    # en cuanto existe texto. El punto medio puede caer en blanco si la
    # respuesta todavía es corta.
    sx, sy = coordenadas['INICIO']
    pyautogui.moveTo(sx, sy)
    inicio = time.time()
    while time.time() - inicio < timeout:
        verificar_detencion()
        estado, _, _ = estado_cursor()
        if estado in ('ibeam', 'hand'):
            time.sleep(ESPERA_TEXTO_CHATBOT)
            return True
        time.sleep(ESPERA_CURSOR_CHATBOT)
    return False


def _copiar_region_respuesta():
    """Selecciona INICIO..FINAL y devuelve lo que hay en el portapapeles."""
    sx, sy = coordenadas['INICIO']
    ex, ey = coordenadas['FINAL']
    pyautogui.click(sx, sy); time.sleep(0.1)
    pyautogui.moveTo(sx, sy); pyautogui.mouseDown()
    pyautogui.moveTo(ex, ey, duration=0.1); pyautogui.mouseUp()
    time.sleep(0.1)
    pyautogui.hotkey('ctrl', 'c'); time.sleep(0.1)
    return (pyperclip.paste() or '').strip()


def _ventana_actual():
    try:
        return win32gui.GetForegroundWindow()
    except Exception:
        return None


def _registrar_ventana(destino, hwnd):
    global HWND_CUESTIONARIO, HWND_CHATBOT
    if destino == 'CUESTIONARIO':
        HWND_CUESTIONARIO = hwnd
    else:
        HWND_CHATBOT = hwnd


def _cambiar_ventana(destino):
    """Alterna con Alt+Tab solo con un monitor, comprobando el foco real."""
    global VENTANA_ACTIVA
    if DOS_MONITORES:
        return

    actual = _ventana_actual()
    esperado = HWND_CUESTIONARIO if destino == 'CUESTIONARIO' else HWND_CHATBOT

    if esperado is None:
        # Todavía no conocemos esa ventana: si el estado ya apunta aquí no
        # hacemos nada; si no, alternamos y registramos lo que quede delante.
        if VENTANA_ACTIVA == destino:
            return
        for _ in range(3):
            anterior = actual
            pyautogui.hotkey('alt', 'tab')
            time.sleep(ALT_TAB_ESPERA)
            actual = _ventana_actual()
            if actual and actual != anterior:
                break
        _registrar_ventana(destino, actual)
        VENTANA_ACTIVA = destino
        return

    # Aunque VENTANA_ACTIVA diga otra cosa, si el foco real no es el esperado
    # hay que alternar. Así un tooltip o Snipping no deja el cambio a medias.
    for _ in range(3):
        if actual == esperado:
            break
        pyautogui.hotkey('alt', 'tab')
        time.sleep(ALT_TAB_ESPERA)
        actual = _ventana_actual()
    if actual != esperado:
        try:
            win32gui.ShowWindow(esperado, win32con.SW_RESTORE)
            win32gui.SetForegroundWindow(esperado)
            time.sleep(ALT_TAB_ESPERA)
        except Exception:
            pass
    VENTANA_ACTIVA = destino


def cambiar_a_chatbot():
    _cambiar_ventana('CHATBOT')


def cambiar_a_cuestionario():
    _cambiar_ventana('CUESTIONARIO')


def pegar_contexto_en_chatbot(payload):
    """Pega la captura anotada y el parseado de esa captura en el mismo mensaje."""
    try:
        with Image.open('temp_capture.png') as captura:
            imagen = _anotar_captura_para_chatbot(
                captura.convert('RGB'), ELEMENTOS_ACTUALES)
        if not _copiar_imagen_a_portapapeles(imagen):
            print("❌ No se pudo copiar la captura al portapapeles; no se envió el mensaje.")
            print("   Comprueba que pywin32 esté instalado: pip install pywin32")
            return False

        cambiar_a_chatbot()
        x, y = coordenadas['PEGAR']
        pyautogui.click(x, y); time.sleep(0.1)
        pyautogui.click(x, y); time.sleep(0.1)
        pyautogui.hotkey('ctrl', 'v')  # Adjunta la captura

        pyperclip.copy(payload)
        pyautogui.hotkey('ctrl', 'v')  # Añade el parseado al mismo mensaje
        return True
    except Exception as e:
        print(f"❌ Error al preparar captura y parseado para el chatbot: {e}")
        return False


def enviar_pregunta_chatbot():
    global ULTIMA_RESPUESTA_CHATBOT
    try:
        if not esperar_envio_chatbot():
            print("⚠️ El cursor no indicó Enviar disponible; se envía igual.")
        pyautogui.click(*coordenadas['ENVIAR'])
        ULTIMA_RESPUESTA_CHATBOT = None
        return True
    except Exception as e:
        print(f"❌ Error al enviar al chatbot: {e}")
        return False


def obtener_respuesta_chatbot():
    global ULTIMA_RESPUESTA_CHATBOT
    try:
        if not esperar_texto_chatbot():
            print("⚠️ No apareció cursor de texto; se intenta copiar igual.")

        # 0.4 s tras ver el texto. Si aún está a medias, un par de reintentos
        # cortos; no volvemos a esperar 3 s fijos.
        for intento in range(3):
            verificar_detencion()
            msg = _copiar_region_respuesta()
            if (msg and msg != ULTIMA_RESPUESTA_CHATBOT
                    and ACCION_CHATBOT_RE.search(msg)):
                ULTIMA_RESPUESTA_CHATBOT = msg
                return msg
            if intento < 2:
                time.sleep(ESPERA_TEXTO_CHATBOT)
        return None
    except Exception as e:
        print(f"❌ Error al leer la respuesta del chatbot: {e}")
        return None
    finally:
        # Tras copiar la respuesta volvemos al cuestionario; el siguiente
        # ciclo capturará esa ventana, no el chat.
        cambiar_a_cuestionario()


# ============================================================
# VALIDACIÓN Y NAVEGACIÓN
# ============================================================
def validar_respuesta_correcta():
    try:
        imagen = captura_pantalla_automatica()
        textos = procesar_imagen_automatica(imagen, 0, 0)
        if coordenadas['ENFOCAR']:
            rx, ry = coordenadas['ENFOCAR']
            malas = [t for t in textos
                     if any(p in t['texto'].lower()
                            for p in ['incorrect', 'wrong', 'error'])
                     and ((t['x'] - rx) ** 2 + (t['y'] - ry) ** 2) ** 0.5 <= 283]
            if malas:
                return False
            buenas = [t for t in textos
                      if any(p in t['texto'].lower()
                             for p in ['correct', 'right', 'exacto'])
                      and ((t['x'] - rx) ** 2 + (t['y'] - ry) ** 2) ** 0.5 <= 100]
            if buenas:
                return True
        return True
    except Exception:
        return True


def _progreso_actual():
    """Progreso visible del cuestionario: (pregunta actual, total).

    Quiz muestra el contador en el pie; Assignments usa 'Part n of m' en
    cualquier zona de la pantalla. Se consulta primero el indicador propio de
    cada modo y después el otro, para no confundir 'Part n of m' de una sección
    con el número de pregunta.
    """
    if FLUJO_ACTUAL == 'ASSIGNMENTS':
        return (_progreso_assignment(ELEMENTOS_ACTUALES)
                or _contador_preguntas(ELEMENTOS_ACTUALES))
    return (_contador_preguntas(ELEMENTOS_ACTUALES)
            or _progreso_assignment(ELEMENTOS_ACTUALES))


def _es_ultima_pregunta():
    """¿El contador visible indica que ya estamos en la última pregunta?"""
    progreso = _progreso_actual()
    return bool(progreso and progreso[0] >= progreso[1])


def _pantalla_final(elementos):
    """¿La pantalla muestra un mensaje de cuestionario completado?"""
    frases = ('great work', "you've completed", 'you have completed',
              'completed this assignment', 'completed this quiz',
              'all questions answered')
    texto = ' '.join(
        (el.get('content') or '').lower()
        for el in elementos if el.get('type') == 'text'
    )
    return any(frase in texto for frase in frases)


def _next_es_submit():
    """¿El control calibrado como Next_Question muestra 'Submit' ahora?

    En la última pregunta de un quiz el botón de avanzar ocupa el mismo lugar
    que el de entregar; pulsarlo enviaría el cuestionario.
    """
    siguiente = coordenadas.get('Next_Question')
    if not siguiente:
        return False
    sx, sy = siguiente
    margen = 45
    for el in ELEMENTOS_ACTUALES:
        texto = (el.get('content') or '').strip().lower()
        if not texto.startswith(('submit', 'enviar', 'entregar')):
            continue
        x0, y0 = _punto_pantalla((el.get('bbox') or (0, 0, 0, 0))[:2])
        x1, y1 = _punto_pantalla((el.get('bbox') or (0, 0, 0, 0))[2:4])
        if (x0 - margen <= sx <= x1 + margen
                and y0 - margen <= sy <= y1 + margen):
            return True
    return False


# ============================================================
# FLUJO POST-FINALIZACIÓN: BACK TO ASSIGNMENTS + SMARTBOOKS
# ============================================================
def _textos_captura_actual():
    """Texto OCR de temp_capture.png en coordenadas de la captura."""
    imagen = cv2.imread('temp_capture.png')
    if imagen is None:
        return []
    return procesar_imagen_automatica(imagen, 0, 0)


def _caja_tokens(textos, tokens, tolerancia_y=25, max_separacion=600):
    """Localiza una frase por sus palabras clave en la misma línea."""
    normalizados = []
    for t in textos:
        limpio = re.sub(r'[^a-z0-9]', '', (t.get('texto') or '').lower())
        if limpio:
            normalizados.append({
                'texto': limpio, 'x': t['x'], 'y': t['y'],
                'ancho': t['ancho'], 'alto': t['alto'],
            })
    tokens = [re.sub(r'[^a-z0-9]', '', str(p).lower()) for p in tokens]
    tokens = [p for p in tokens if p]
    if not tokens:
        return None

    for inicio in normalizados:
        if inicio['texto'] != tokens[0]:
            continue
        encontrados = [inicio]
        for token in tokens[1:]:
            ultimo = encontrados[-1]
            candidatos = [
                u for u in normalizados
                if u['texto'] == token
                and abs(u['y'] - inicio['y']) <= tolerancia_y
                and u['x'] > ultimo['x']
                and (u['x'] - ultimo['x']) <= max_separacion
            ]
            if not candidatos:
                break
            encontrados.append(candidatos[0])
        if len(encontrados) == len(tokens):
            x0 = min(u['x'] for u in encontrados)
            x1 = max(u['x'] + u['ancho'] for u in encontrados)
            y0 = min(u['y'] for u in encontrados)
            y1 = max(u['y'] + u['alto'] for u in encontrados)
            return (x0, y0, x1, y1)
    return None


def _componentes_azules(imagen):
    """Bloques azules de la captura (botones de la página)."""
    if imagen is None:
        return []
    b, g, r = cv2.split(imagen.astype(int))
    mask = ((b > 120) & (b > g + 35) & (b > r + 20) & (g > 50)).astype('uint8')
    _, _, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    componentes = []
    for x, y, w, h, area in stats[1:]:
        if area >= 100 and w >= 15 and h >= 8:
            componentes.append({
                'x': int(x), 'y': int(y), 'w': int(w), 'h': int(h),
                'area': int(area),
            })
    return componentes


def _clic_caja(caja):
    """Convierte una caja de la captura a pantalla y hace clic en su centro."""
    x0, y0, x1, y1 = caja
    punto = _punto_pantalla(((x0 + x1) / 2, (y0 + y1) / 2))
    pyautogui.click(*punto)
    return punto


def _capturar_pagina():
    """Captura el monitor de la página, no el del chatbot."""
    if coordenadas.get('ENFOCAR'):
        pyautogui.moveTo(*coordenadas['ENFOCAR'])
        time.sleep(0.1)
    return capturar_pantalla_inmediata()


def _confirmar_pantalla_completada(intentos=10, espera=1.0):
    """¿La página muestra la pantalla final? Reintenta mientras carga."""
    frases = ('great work', "you've completed", 'you have completed',
              'completed this assignment', 'completed this quiz',
              'all questions answered')
    for _ in range(intentos):
        if not _capturar_pagina():
            return False
        textos = _textos_captura_actual()
        if _caja_tokens(textos, ['back', 'assignments']):
            return True
        junto = ' '.join((t.get('texto') or '').lower() for t in textos)
        if any(frase in junto for frase in frases):
            return True
        time.sleep(espera)
    return False


def volver_a_assignments():
    """Pulsa 'Back to Assignments' localizándolo por OCR en la captura."""
    if not _capturar_pagina():
        print("❌ No se pudo capturar la pantalla para buscar 'Back to Assignments'.")
        return False
    caja = _caja_tokens(_textos_captura_actual(), ['back', 'assignments'])
    if not caja:
        print("❌ No se encontró 'Back to Assignments' en la captura.")
        return False
    _clic_caja(caja)
    time.sleep(1.0)
    return True


def copiar_pagina_completa():
    """Ctrl+A/Ctrl+C sobre la página y devuelve el texto del portapapeles."""
    def _copiar():
        pyautogui.hotkey('ctrl', 'a')
        time.sleep(0.15)
        pyautogui.hotkey('ctrl', 'c')
        time.sleep(0.2)
        return (pyperclip.paste() or '').strip()

    try:
        texto = _copiar()
        if ('assignments' not in texto.lower() and coordenadas.get('ENFOCAR')):
            pyautogui.click(*coordenadas['ENFOCAR'])
            time.sleep(0.2)
            texto = _copiar()
        return texto
    except Exception as e:
        print(f"❌ No se pudo copiar la página: {e}")
        return ''


def obtener_smartbooks_pendientes(texto):
    """SmartBooks antes del marcador de 'Further Study' (aún por hacer)."""
    if not texto:
        return []
    pos = texto.lower().find(MARCADOR_REALIZADOS.lower())
    pendiente = texto[:pos] if pos >= 0 else texto
    nombres = []
    for m in SMARTBOOK_RE.finditer(pendiente):
        nombre = f'Ch {int(m.group(1))} SmartBook'
        if nombre not in nombres:
            nombres.append(nombre)
    return nombres


def _localizar_fila_smartbook(nombre):
    """Busca la fila y su botón azul, desplazando la página si hace falta."""
    partes = nombre.split()
    _capturar_pagina()  # deja el cursor en la página antes de hacer scroll
    pyautogui.scroll(5000)  # empezar desde arriba
    time.sleep(0.3)
    for _ in range(12):
        verificar_detencion()
        if not _capturar_pagina():
            return None, None
        textos = _textos_captura_actual()
        caja = _caja_tokens(textos, partes)
        if caja:
            x1 = caja[2]
            y0, y1 = caja[1], caja[3]
            botones = [
                b for b in _componentes_azules(cv2.imread('temp_capture.png'))
                if b['x'] > x1 + 50
                and 20 <= b['w'] <= 120
                and 1000 <= b['area'] <= 20000
                and b['y'] <= y1 + 60
                and b['y'] + b['h'] >= y0 - 60
            ]
            if botones:
                boton = min(botones, key=lambda b: abs(
                    (b['y'] + b['h'] / 2) - (y0 + y1) / 2))
                return caja, boton
        pyautogui.scroll(-600)
        time.sleep(0.35)
    return None, None


def abrir_smartbook(nombre):
    """Fila -> botón azul -> Begin -> Start Questions."""
    _, boton = _localizar_fila_smartbook(nombre)
    if not boton:
        print(f"❌ No se encontró '{nombre}' o su botón azul; se omite.")
        return False
    _clic_caja((boton['x'], boton['y'],
                boton['x'] + boton['w'], boton['y'] + boton['h']))
    time.sleep(1.0)

    if not _capturar_pagina():
        return False
    grandes = [
        b for b in _componentes_azules(cv2.imread('temp_capture.png'))
        if b['w'] >= 200 and b['area'] >= 8000 and b['y'] > 300
    ]
    if grandes:
        boton_begin = max(grandes, key=lambda b: b['area'])
        caja = (boton_begin['x'], boton_begin['y'],
                boton_begin['x'] + boton_begin['w'],
                boton_begin['y'] + boton_begin['h'])
    else:
        caja = _caja_tokens(_textos_captura_actual(), ['begin'])
    if not caja:
        print("❌ No se encontró 'Begin'.")
        return False
    _clic_caja(caja)
    time.sleep(1.0)

    if not _capturar_pagina():
        return False
    caja = _caja_tokens(_textos_captura_actual(), ['start', 'questions'])
    if not caja:
        print("❌ No se encontró 'Start Questions'.")
        return False
    _clic_caja(caja)
    time.sleep(1.0)
    return True


def flujo_post_finalizacion():
    """Vuelve a Assignments y ejecuta los SmartBooks pendientes en orden."""
    global FLUJO_ACTUAL, DETENCION_MANUAL_FLAG, MODULOS_PENDIENTES
    print("\n" + "=" * 60)
    print("🔁 POST-FINALIZACIÓN: volver a Assignments y hacer SmartBooks")
    print("=" * 60)

    if not volver_a_assignments():
        return

    texto = copiar_pagina_completa()
    if not texto:
        print("❌ Portapapeles vacío; no se puede obtener la lista de módulos.")
        return
    print(f"📋 Página copiada al portapapeles ({len(texto)} chars)")
    MODULOS_PENDIENTES = obtener_smartbooks_pendientes(texto)
    if not MODULOS_PENDIENTES:
        print("✅ No hay SmartBooks pendientes antes de 'Further Study...'.")
        return
    print(f"🔹 Pendientes: {', '.join(MODULOS_PENDIENTES)}")

    detenido = False
    for nombre in list(MODULOS_PENDIENTES):
        verificar_detencion()
        if not abrir_smartbook(nombre):
            print(f"⚠️ No se pudo abrir {nombre}; se intenta el siguiente.")
            continue
        print(f"🚀 Iniciando {nombre}")
        FLUJO_ACTUAL = 'SMARTBOOK'
        # Un SmartBook termina con "sin respuesta" del chatbot, así que la
        # ausencia de COMPLETADO_FLAG no detiene la cadena: solo la detiene
        # Ctrl+Alt+P (verificar_detencion) o quedarse sin módulos.
        automatizacion_completa()
        if DETENCION_MANUAL_FLAG:
            print("🛑 Detenido con Ctrl+Alt+P: se cancela la cadena de SmartBooks.")
            detenido = True
            break
        verificar_detencion()
        if not volver_a_assignments():
            print("⚠️ No se pudo volver a Assignments; se intenta el siguiente.")
            continue
        texto = copiar_pagina_completa()
        MODULOS_PENDIENTES = obtener_smartbooks_pendientes(texto)

    if detenido:
        print("🛑 Cadena de SmartBooks cancelada por el usuario.")
    else:
        print("🏁 Todos los SmartBooks pendientes han sido procesados.")


def pasar_a_siguiente_pregunta():
    global FINISHED_FLAG
    if FLUJO_ACTUAL in ('QUIZ', 'ASSIGNMENTS') and (
            _es_ultima_pregunta() or _next_es_submit()):
        FINISHED_FLAG = True
        print("🏁 Última pregunta del cuestionario: se detiene la automatización "
              "(no se pulsa Next ni se envía nada).")
        return
    if coordenadas['Next_Question']:
        pyautogui.click(*coordenadas['ENFOCAR'])
        if SCROLL_ANTES_NEXT:
            pyautogui.scroll(-3000); time.sleep(0.1)
        pyautogui.click(*coordenadas['Next_Question'])
    time.sleep(0.1)


def finalizar_pregunta():
    opciones = [k for k in ['High', 'Medium', 'Low'] if coordenadas[k]]
    if opciones:
        sel = random.choice(opciones)
        pyautogui.click(*coordenadas['ENFOCAR'])
        if SCROLL_ANTES_PRIORIDAD:
            pyautogui.scroll(-3000); time.sleep(0.1)
        pyautogui.click(*coordenadas[sel])
        print(f"✅ Prioridad {sel}")


# ============================================================
# BUCLE PRINCIPAL
# ============================================================
def automatizacion_completa():
    global ELEMENTOS_ACTUALES, FINISHED_FLAG, COMPLETADO_FLAG
    global DETENCION_MANUAL_FLAG, VENTANA_ACTIVA

    FINISHED_FLAG = False
    COMPLETADO_FLAG = False
    DETENCION_MANUAL_FLAG = False
    VENTANA_ACTIVA = 'CUESTIONARIO'
    EVENTO_DETENCION.clear()

    requeridas = COORDENADAS_BASE + (
        COORDENADAS_PRIORIDAD if FLUJO_ACTUAL == 'SMARTBOOK' else [])
    faltantes = [k for k in requeridas if not coordenadas.get(k)]
    if faltantes:
        print(f"❌ Faltan coordenadas: {', '.join(faltantes)}. Ejecuta validación primero.")
        return

    print("\n" + "=" * 60)
    print("AUTOMATIZACIÓN (IDs + auto-scroll en bloqueo)")
    print("=" * 60)

    detenido_manualmente = False
    try:
        n = 1
        reintentos_bloqueo = 0
        assignments_omitir_scroll_una_vez = False
        acciones_fallidas = []

        while True:
            verificar_detencion()
            if FINISHED_FLAG:
                print("🏁 Detenido por fin de asignación")
                break

            print(f"\n🔹 Iteración {n}")
            print("-" * 40)

            cambiar_a_cuestionario()

            # 1. Enfocar + capturar. En Assignments no abrir Snipping ni
            # hacer otro clic después del enfoque, para preservar overlays.
            if FLUJO_ACTUAL == 'ASSIGNMENTS':
                if assignments_omitir_scroll_una_vez:
                    print("↕️ Se conserva abierto el desplegable para capturar sus opciones")
                    assignments_omitir_scroll_una_vez = False
                else:
                    pyautogui.click(*coordenadas['ENFOCAR'])
                    time.sleep(ASSIGNMENTS_FOCUS_DELAY)
                    if SCROLL_ANTES_NEXT:
                        pyautogui.scroll(ASSIGNMENTS_SCROLL_AMOUNT)
                        time.sleep(ASSIGNMENTS_POST_SCROLL_DELAY)
                        print(
                            "↕️ Scroll grande de Assignments tras enfocar "
                            f"({ASSIGNMENTS_SCROLL_AMOUNT})"
                        )
                captura_ok = capturar_pantalla_inmediata()
            else:
                pyautogui.click(*coordenadas['ENFOCAR'])
                time.sleep(0.1)
                captura_ok = capturar_pagina_automatica()
            if not DOS_MONITORES:
                _registrar_ventana('CUESTIONARIO', _ventana_actual())
            if not captura_ok:
                n += 1; continue

            # 2. Detectar elementos
            print("🔍 Detectando elementos...")
            try:
                ELEMENTOS_ACTUALES = detector.detect(
                    'temp_capture.png', profile=_perfil_detector())
            except Exception as e:
                print(f"❌ Error detector: {e}")
                if USAR_PADDLEOCR:
                    print("🛑 Se detiene la ejecución porque PaddleOCR falló; "
                          "no se repetirá el mismo error en cada iteración.")
                    break
                n += 1; continue
            print(f"   {len(ELEMENTOS_ACTUALES)} elementos")

            # 2b. Si hay bloqueo → auto-scroll hasta ver "Read about the concept"
            if _contiene_bloqueo(ELEMENTOS_ACTUALES):
                print("🚨 BLOQUEO detectado en pantalla → scroll para ver recursos")
                encontrado, ELEMENTOS_ACTUALES = _scroll_y_re_detectar(ELEMENTOS_ACTUALES)
                if not encontrado:
                    print("⚠️ No apareció 'Read about the concept' tras scroll.")
                    print("   Saltando a Next Question como fallback.")
                    pasar_a_siguiente_pregunta()
                    n += 1
                    reintentos_bloqueo = 0
                    continue
                print(f"   📋 {len(ELEMENTOS_ACTUALES)} elementos tras scroll")

            # 2c. Pantalla de cuestionario completado → parar sin enviar nada
            if (FLUJO_ACTUAL in ('QUIZ', 'ASSIGNMENTS')
                    and _pantalla_final(ELEMENTOS_ACTUALES)):
                FINISHED_FLAG = True
                print("🏁 La pantalla indica que el cuestionario está completo: "
                      "se detiene la automatización sin enviar nada.")
                break

            # 3. Enviar al chatbot
            payload = build_payload(ELEMENTOS_ACTUALES, FLUJO_ACTUAL)
            if acciones_fallidas:
                ids_fallidos = ', '.join(
                    sorted({str(i) for i in acciones_fallidas}))
                payload += (
                    f"\nCONTROL DEL SCRIPT: los ids {ids_fallidos} no existen en la "
                    "captura actual; no los uses. Devuelve de nuevo la acción de "
                    "respuesta usando solo ids visibles en la captura."
                )
                acciones_fallidas = []
            if DEBUG:
                print(f"📤 Payload ({len(payload)} chars):")
                print(payload[:500] + ("..." if len(payload) > 500 else ""))

            if not pegar_contexto_en_chatbot(payload):
                n += 1
                continue
            time.sleep(0.1)
            enviar_pregunta_chatbot()
            print("⏳ Esperando respuesta (cursor sobre Enviar / texto)...")

            # 4. Obtener respuesta
            msg = obtener_respuesta_chatbot()
            if not msg:
                print("❌ Sin respuesta del chatbot tras los intentos")
                print("🏁 Se detiene la automatización.")
                FINISHED_FLAG = True
                break
            print(f"📨 Chatbot: {msg[:200]}")

            if _mensaje_indica_fin(msg):
                print("🏁 El chatbot indicó que terminó; se detiene la automatización.")
                FINISHED_FLAG = True
                break

            # 5. Parsear
            accion = procesar_mensaje_chatbot(msg)
            if not accion:
                print("❌ No se pudo parsear la respuesta del chatbot")
                print("🏁 Se detiene la automatización.")
                FINISHED_FLAG = True
                break
            if DEBUG:
                print(f"🧩 Acciones parseadas: {accion}")

            # 5b. Fallback: B:block_read sin C:id → scroll y reintentar (sin avanzar n)
            if (any(a['tipo'] == 'BLOCK_READ' for a in accion) and
                    not any(a['tipo'] == 'C' for a in accion) and
                    reintentos_bloqueo < SCROLL_MAX_INTENTOS):
                reintentos_bloqueo += 1
                print(f"⚠️ B:block_read sin C:id (reintento {reintentos_bloqueo}/{SCROLL_MAX_INTENTOS})")
                print("   → scroll + re-detectar y volver a preguntar")
                pyautogui.click(*coordenadas['ENFOCAR']); time.sleep(0.1)
                pyautogui.scroll(SCROLL_PASO); time.sleep(0.1)
                continue  # mismo n

            reintentos_bloqueo = 0  # resetear tras éxito

            # 6. Ejecutar
            verificar_detencion()
            if FLUJO_ACTUAL == 'ASSIGNMENTS':
                # Reúne las acciones que responden la pregunta. Solo se avanza
                # si todas se aplicaron de verdad sobre la captura actual.
                if accion and all(a['tipo'] == 'SELECT_OPTION' for a in accion):
                    # Un grupo completo de selecciones S se aplica de corrido.
                    respuestas = accion
                    acciones_completadas = True
                # También admite una respuesta seguida de B:question_done,
                # por ejemplo C:67;B:question_done, como una secuencia única.
                elif (accion[-1]['tipo'] == 'QUESTION_DONE'
                      and len(accion) > 1
                      and all(a['tipo'] in ('C', 'SELECT_OPTION', 'W', 'D')
                              for a in accion[:-1])):
                    respuestas = accion[:-1]
                    acciones_completadas = True
                else:
                    respuestas = []
                    acciones_completadas = False

                if acciones_completadas:
                    aplicadas = [ejecutar_accion_individual(a) for a in respuestas]
                    fallidas = [a for a, ok in zip(respuestas, aplicadas) if not ok]
                    if fallidas:
                        ids = []
                        for a in fallidas:
                            if a.get('ids'):
                                ids.extend(a['ids'])
                            elif a.get('id') is not None:
                                ids.append(a['id'])
                            else:
                                ids.extend([a.get('id_origen'), a.get('id_destino')])
                        print("⚠️ No se avanza: la respuesta no se pudo aplicar "
                              f"(ids inexistentes en la captura: {ids}).")
                        acciones_fallidas.extend(ids)
                        n += 1
                        continue
                    time.sleep(ASSIGNMENTS_POST_ANSWER_DELAY)
                    pasar_a_siguiente_pregunta()
                    n += 1
                    continue

                # Para cualquier otro tipo de acción, conserva el ciclo de
                # una interacción y una captura.
                accion_unica = accion[0]
                if accion_unica['tipo'] == 'QUESTION_DONE':
                    pasar_a_siguiente_pregunta()
                    n += 1
                    continue
                if accion_unica['tipo'] == 'C' and len(accion_unica['ids']) > 1:
                    accion_unica = {
                        'tipo': 'C', 'ids': [accion_unica['ids'][0]]}
                if not ejecutar_accion_individual(accion_unica):
                    ids = accion_unica.get('ids') or [accion_unica.get('id')]
                    print("⚠️ Acción no aplicada; se pedirá una nueva captura "
                          f"(ids inexistentes: {ids}).")
                    acciones_fallidas.extend(ids)
                if FINISHED_FLAG:
                    break
                if accion_unica['tipo'] == 'C':
                    assignments_omitir_scroll_una_vez = any(
                        'click to select' in (_elem_por_id(eid) or {}).get(
                            'content', '').lower()
                        for eid in accion_unica['ids']
                    )
                # La acción acaba de devolver el foco a la página del
                # cuestionario; la próxima captura debe ser directa, sin
                # un clic adicional en ENFOCAR que pueda cerrar un overlay.
                if accion_unica['tipo'] == 'SKIP':
                    n += 1
                    continue
                n += 1
                continue

            ejecutar_accion_automatica(accion)

            # 7. Determinar flujo
            if FINISHED_FLAG:
                break

            if any(a['tipo'] == 'SKIP' for a in accion):
                n += 1
                continue

            es_bloqueo = any(a['tipo'].startswith('BLOCK_') for a in accion)
            if es_bloqueo:
                if any(a['tipo'] == 'BLOCK_TO_Q' for a in accion):
                    time.sleep(0.1)
                    pasar_a_siguiente_pregunta()
                n += 1
                continue

            if FLUJO_ACTUAL == 'QUIZ':
                # Un turno equivale a una respuesta: el script avanza con Next.
                # En la última pregunta pasar_a_siguiente_pregunta() detiene la
                # automatización en lugar de enviar el cuestionario.
                pasar_a_siguiente_pregunta()
                n += 1
                continue

            # 8. Flujo normal
            finalizar_pregunta()
            if validar_respuesta_correcta():
                print("✅ Correcta")
                pasar_a_siguiente_pregunta()
            else:
                print("❌ Incorrecta: próxima iteración el chatbot decidirá skip o block")

            n += 1

    except KeyboardInterrupt:
        detenido_manualmente = True
        DETENCION_MANUAL_FLAG = True
        EVENTO_DETENCION.clear()
        print("\n🛑 Detenido por el usuario")
    finally:
        # Solo se encadena el flujo posterior si la pantalla confirma que el
        # cuestionario terminó de verdad, no si fue un error de copia/parseo.
        if not detenido_manualmente and _confirmar_pantalla_completada():
            COMPLETADO_FLAG = True


# ============================================================
# AUXILIARES
# ============================================================
def captura_pantalla_automatica():
    return cv2.cvtColor(np.array(pyautogui.screenshot()), cv2.COLOR_RGB2BGR)


def procesar_imagen_automatica(imagen, ox, oy):
    gris = cv2.cvtColor(imagen, cv2.COLOR_BGR2GRAY)
    try:
        datos = pytesseract.image_to_data(
            gris, config=r'--oem 3 --psm 6',
            output_type=pytesseract.Output.DICT, lang='spa+eng')
    except Exception:
        datos = pytesseract.image_to_data(
            gris, config=r'--oem 3 --psm 6',
            output_type=pytesseract.Output.DICT)
    res = []
    for i in range(len(datos['text'])):
        if int(datos['conf'][i]) > 30:
            t = datos['text'][i].strip()
            if t:
                res.append({'texto': t, 'x': ox + datos['left'][i],
                            'y': oy + datos['top'][i],
                            'ancho': datos['width'][i],
                            'alto': datos['height'][i]})
    return res


def guardar_coordenadas_json():
    """Guarda SIEMPRE al mismo archivo (persistente entre sesiones)."""
    with open(COORDENADAS_FILE, 'w', encoding='utf-8') as f:
        json.dump(coordenadas, f, indent=4)
    print(f"💾 Coordenadas guardadas en {COORDENADAS_FILE}")
    return COORDENADAS_FILE


def cargar_coordenadas_json():
    """Carga coordenadas del disco si existen y están completas."""
    import os
    if not os.path.exists(COORDENADAS_FILE):
        return False
    try:
        with open(COORDENADAS_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception as e:
        print(f"⚠️ No se pudo leer {COORDENADAS_FILE}: {e}")
        return False

    faltantes = [k for k in COORDENADAS_BASE if not data.get(k)]
    if faltantes:
        print(f"⚠️ {COORDENADAS_FILE} incompleto. Faltan: {faltantes}")
        return False

    for k in coordenadas:
        v = data.get(k)
        coordenadas[k] = tuple(v) if isinstance(v, list) else v
    return True


def borrar_coordenadas_json():
    """Borra el archivo de coordenadas (para forzar re-validación)."""
    import os
    if os.path.exists(COORDENADAS_FILE):
        os.remove(COORDENADAS_FILE)
        print(f"🗑️ {COORDENADAS_FILE} borrado")
    for k in coordenadas:
        coordenadas[k] = None


def probar_conversion_clics():
    """Muestra el clic antiguo frente al convertido, sin modificar nada."""
    global ELEMENTOS_ACTUALES

    if not coordenadas.get('ENFOCAR'):
        print("❌ Primero calibra las coordenadas UI (opción 1), incluido ENFOCAR.")
        return
    if detector is None and not configurar_detector(USAR_FLORENCE, USAR_PADDLEOCR):
        return
    if not capturar_y_copiar_pantalla():
        print("❌ No se pudo capturar la pantalla del cuestionario.")
        return

    ELEMENTOS_ACTUALES = detector.detect(
        'temp_capture.png', profile=_perfil_detector())
    if not ELEMENTOS_ACTUALES:
        print("❌ No se detectaron elementos en la captura.")
        return

    print("\nElige un elemento visible para la prueba:")
    for el in ELEMENTOS_ACTUALES:
        contenido = el['content'][:80] if el['content'] else f"({el['type']})"
        print(f"[{el['id']}] {el['type']}: {contenido} | centro={el['center']}")

    while True:
        entrada = input("\nID del elemento de prueba (o 'q' para cancelar): ").strip().lower()
        if entrada == 'q':
            print("Prueba cancelada.")
            return
        try:
            eid = int(entrada)
        except ValueError:
            print("Escribe un ID numérico de la lista.")
            continue
        el = _elem_por_id(eid)
        if not el:
            print(f"No existe el ID {eid} en esta captura.")
            continue
        break

    crudo = tuple(el['center'])
    convertido = _punto_pantalla(crudo)
    posicion_original = tuple(pyautogui.position())

    cal = coordenadas.get('CALIBRACION_CLICKS')
    if isinstance(cal, dict):
        escala_texto = (f"escala_x={cal['escala_x']:.3f}, "
                        f"escala_y={cal['escala_y']:.3f}, "
                        f"offset=({cal['offset_x']},{cal['offset_y']}) (manual)")
    else:
        escala_texto = (f"escala={ULTIMA_CAPTURA['escala']:.3f}, "
                        f"offset={ULTIMA_CAPTURA['offset']} (automática)")

    print("\nPRUEBA DE CONVERSIÓN")
    print(f"   {escala_texto}")
    print(f"   Centro del [{eid}] en la captura: {crudo}")
    print(f"   Coordenada SIN convertir (como antes): {crudo}")
    print(f"   Coordenada CON convertido (como ahora): {convertido}")
    print("   Moveré el cursor a cada punto. NO se hará clic.")

    resultados = []
    for etiqueta, punto in (
            ("SIN convertir", crudo),
            ("CON convertido", convertido)):
        pyautogui.moveTo(punto[0], punto[1], duration=0.3)
        time.sleep(0.4)
        respuesta = input(
            f"¿El cursor está sobre [{eid}] con {etiqueta} {punto}? (s/n): "
        ).strip().lower()
        resultados.append(respuesta == 's')

    pyautogui.moveTo(posicion_original[0], posicion_original[1], duration=0.2)
    if resultados[0] and resultados[1]:
        print("✅ Ambos puntos caen igual: en este estado no hay desajuste.")
    elif not resultados[0] and resultados[1]:
        print("✅ Confirmado: el punto SIN convertir fallaba y el convertido acierta.")
    else:
        print("⚠️ Resultado no claro. Prueba con otro ID o usa la calibración manual.")


def calibrar_escala_clics():
    """Ajusta la conversión entre píxeles de captura y coordenadas de pyautogui."""
    global ELEMENTOS_ACTUALES

    if not coordenadas.get('ENFOCAR'):
        print("❌ Primero calibra las coordenadas UI (opción 1), incluido ENFOCAR.")
        return

    print("\nCALIBRACIÓN DE CLICS")
    print("1. Automática (recalcula con el monitor activo; borra calibración manual)")
    print("2. Manual con dos puntos en pantalla")
    print("3. Probar conversión con un punto (no modifica nada)")
    opcion = input("Elige 1, 2 o 3: ").strip()
    if opcion == '3':
        probar_conversion_clics()
        return
    if opcion == '1':
        coordenadas['CALIBRACION_CLICKS'] = None
        guardar_coordenadas_json()
        print("✅ Calibración automática activada.")
        print(f"   {ULTIMA_CAPTURA['ancho']}x{ULTIMA_CAPTURA['alto']} de captura → "
              f"escala={ULTIMA_CAPTURA['escala']:.3f}, "
              f"offset={ULTIMA_CAPTURA['offset']}")
        return
    if opcion != '2':
        print("❌ Opción inválida")
        return

    if detector is None and not configurar_detector(USAR_FLORENCE, USAR_PADDLEOCR):
        return
    if not capturar_y_copiar_pantalla():
        print("❌ No se pudo capturar la pantalla del cuestionario.")
        return

    ELEMENTOS_ACTUALES = detector.detect(
        'temp_capture.png', profile=_perfil_detector())
    if len(ELEMENTOS_ACTUALES) < 2:
        print("❌ La captura tiene menos de dos elementos; abre más contenido y repite.")
        return

    print("\nElige dos elementos visibles, separados en X e Y si es posible.")
    for el in ELEMENTOS_ACTUALES:
        contenido = el['content'][:80] if el['content'] else f"({el['type']})"
        print(f"[{el['id']}] {el['type']}: {contenido} | centro={el['center']}")

    puntos = []
    for numero in (1, 2):
        while True:
            entrada = input(
                f"\nID del elemento {numero} (o 'q' para cancelar): ").strip().lower()
            if entrada == 'q':
                print("Calibración cancelada.")
                return
            try:
                eid = int(entrada)
            except ValueError:
                print("Escribe un ID numérico de la lista.")
                continue
            el = _elem_por_id(eid)
            if not el:
                print(f"No existe el ID {eid} en esta captura.")
                continue
            break

        print(f"Centro del [{eid}] en la captura: {el['center']}")
        input(
            "Coloca el cursor real sobre ESE MISMO elemento en pantalla "
            "y pulsa Enter..."
        )
        cursor = pyautogui.position()
        puntos.append((tuple(el['center']), (cursor[0], cursor[1])))

    (c1x, c1y), (p1x, p1y) = puntos[0]
    (c2x, c2y), (p2x, p2y) = puntos[1]
    automatica = float(ULTIMA_CAPTURA.get('escala') or 1.0)

    escala_x = ((p2x - p1x) / (c2x - c1x)
                if abs(c2x - c1x) > 20 else automatica)
    escala_y = ((p2y - p1y) / (c2y - c1y)
                if abs(c2y - c1y) > 20 else automatica)
    for nombre, valor in (('X', escala_x), ('Y', escala_y)):
        if not 0.25 <= valor <= 4.0:
            print(f"⚠️ Escala {nombre} sospechosa ({valor:.3f}); se usa la automática.")
            if nombre == 'X':
                escala_x = automatica
            else:
                escala_y = automatica

    offset_x = round(p1x - c1x * escala_x)
    offset_y = round(p1y - c1y * escala_y)
    coordenadas['CALIBRACION_CLICKS'] = {
        'escala_x': escala_x,
        'escala_y': escala_y,
        'offset_x': offset_x,
        'offset_y': offset_y,
    }
    guardar_coordenadas_json()
    print("✅ Calibración manual guardada:")
    print(f"   escala_x={escala_x:.4f} | escala_y={escala_y:.4f}")
    print(f"   offset=({offset_x},{offset_y})")
    print(f"   comprobación [{puntos[0][0]}] → "
          f"({round(offset_x + c1x * escala_x)},"
          f"{round(offset_y + c1y * escala_y)})")


def configurar_detector(use_florence, use_paddleocr=True):
    """Carga el detector si cambian Florence o el motor OCR."""
    global detector, USAR_FLORENCE, USAR_PADDLEOCR

    if (detector is not None
            and detector.use_florence == use_florence
            and detector.use_paddleocr == use_paddleocr):
        USAR_FLORENCE = use_florence
        USAR_PADDLEOCR = use_paddleocr
        return True

    if use_florence:
        from pathlib import Path
        carpeta = Path('weights/icon_caption_florence')
        necesarios = ['config.json', 'generation_config.json', 'model.safetensors']
        faltan = [nombre for nombre in necesarios if not (carpeta / nombre).is_file()]
        if faltan:
            print(f"❌ Faltan pesos de Florence-2 en {carpeta}: {', '.join(faltan)}")
            print("   Consulta la sección Florence-2 opcional del README para descargarlos.")
            return False

    try:
        extras = []
        if use_florence:
            extras.append('Florence-2')
        if use_paddleocr:
            extras.append('PaddleOCR')
        print("🔄 Cargando detector" + (f" con {', '.join(extras)}..." if extras else "..."))
        nuevo_detector = UIDetector(
            use_florence=use_florence, use_paddleocr=use_paddleocr)
    except Exception as e:
        print(f"❌ No se pudo cargar el detector: {e}")
        return False

    detector = nuevo_detector
    USAR_FLORENCE = use_florence
    USAR_PADDLEOCR = use_paddleocr
    print("✅ Detector listo")
    return True


def calibrar_threshold():
    """Prueba thresholds YOLO/OCR de un perfil sobre una captura fija."""
    import os
    from PIL import ImageDraw

    if not coordenadas.get('ENFOCAR'):
        print("❌ Primero calibra las coordenadas UI (opción 1), incluido ENFOCAR.")
        return
    if detector is None and not configurar_detector(USAR_FLORENCE, USAR_PADDLEOCR):
        return

    print("\nPerfil a calibrar:")
    print("1. SMARTBOOK (conserva su configuración independiente)")
    print("2. QUIZ / ASSIGNMENTS (perfil de controles y navegación)")
    seleccion = input("Elige 1 o 2: ").strip()
    if seleccion not in ('1', '2'):
        print("❌ Opción inválida")
        return
    perfil = 'SMARTBOOK' if seleccion == '1' else 'QUIZ'
    print("\nParámetro a calibrar:")
    print("1. box_threshold (cajas de controles YOLO; no modifica el texto verde)")
    print("2. text_threshold (sensibilidad de detección de texto OCR)")
    print("3. low_text (recupera texto débil; puede añadir ruido)")
    print("4. link_threshold (cómo conecta regiones de texto cercanas)")
    print("5. min_size (tamaño mínimo de texto; bájalo para títulos pequeños)")
    print("6. x_gap_max (distancia horizontal para unir cajas; bájala para separar textos vecinos)")
    parametro_seleccion = input("Elige 1-6: ").strip()
    parametros = {
        '1': ('box_threshold', 'YOLO'),
        '2': ('text_threshold', 'OCR'),
        '3': ('low_text', 'OCR'),
        '4': ('link_threshold', 'OCR'),
        '5': ('min_size', 'OCR_INT'),
        '6': ('x_gap_max', 'MERGE_INT'),
    }
    if parametro_seleccion not in parametros:
        print("❌ Opción inválida")
        return
    parametro, tipo_parametro = parametros[parametro_seleccion]
    perfil_valores = (
        'SMARTBOOK'
        if perfil == 'QUIZ' and tipo_parametro in ('OCR', 'OCR_INT')
        else perfil
    )
    perfil_guardado = perfil_valores
    if perfil == 'QUIZ' and perfil_valores == 'SMARTBOOK':
        print("ℹ️ Quiz y Assignments comparten los ajustes OCR de SmartBook.")

    def leer_valor():
        if tipo_parametro == 'YOLO':
            return DETECTION_PROFILES[perfil][parametro]
        if tipo_parametro == 'MERGE_INT':
            return DETECTION_PROFILES[perfil][parametro]
        return DETECTION_PROFILES[perfil_valores]['ocr'][parametro]

    def escribir_valor(valor):
        if tipo_parametro in ('YOLO', 'MERGE_INT'):
            DETECTION_PROFILES[perfil][parametro] = valor
        else:
            DETECTION_PROFILES[perfil_valores]['ocr'][parametro] = valor

    valor_guardado = leer_valor()

    if not capturar_y_copiar_pantalla():
        print("❌ No se pudo capturar la pantalla del cuestionario.")
        return

    from pathlib import Path
    preview_dir = Path(__file__).resolve().parent
    print("\nSe reutiliza esta captura para comparar thresholds.")
    print("El parser y la vista previa se vuelven a generar para cada valor.")
    print("En la vista previa, verde = texto OCR; rojo = controles YOLO.")

    while True:
        try:
            elementos = detector.detect('temp_capture.png', profile=perfil)
        except Exception as e:
            escribir_valor(valor_guardado)
            print(f"❌ Falló el parser: {e}")
            return

        preview_path = preview_dir / f"calibracion_{perfil.lower()}_{time.time_ns()}.png"
        with Image.open('temp_capture.png') as captura:
            preview = captura.convert('RGB')
        draw = ImageDraw.Draw(preview)
        for el in elementos:
            x1, y1, x2, y2 = el['bbox']
            color = '#e53935' if el['type'] != 'text' else '#1e8e3e'
            draw.rectangle((x1, y1, x2, y2), outline=color, width=2)
            draw.text((x1, max(0, y1 - 14)), f"{el['id']} {el['type']}", fill=color)
        try:
            preview.save(str(preview_path))
            preview_ok = True
        except OSError as e:
            preview_ok = False
            print(f"⚠️ No se pudo guardar la vista previa: {e}")

        valor_actual = leer_valor()
        print(f"\nPerfil {perfil} | {parametro}={valor_actual}")
        if preview_ok:
            print(f"Elementos detectados: {len(elementos)} | vista previa: {preview_path}")
        else:
            print(f"Elementos detectados: {len(elementos)} | compara la lista con la pantalla capturada")
        for el in elementos:
            contenido = el['content'][:100] if el['content'] else ''
            print(f"[{el['id']}] {el['type']}: {contenido} | bbox={el['bbox']}")
        if preview_ok:
            try:
                os.startfile(str(preview_path))
            except Exception:
                print("Abre la vista previa indicada arriba para revisar las cajas.")

        opcion = input(
            "\nThreshold numérico (0.03, 0.05, 0.10...) | [s] guardar | [r] recapturar | [v] abrir preview | [q] cancelar: "
        ).strip().lower()
        if opcion == 's':
            if guardar_thresholds(perfil_guardado):
                print(f"✅ Guardado {perfil_guardado}: {parametro}={valor_actual:.3f}")
            return
        if opcion == 'q':
            escribir_valor(valor_guardado)
            print("Calibración cancelada; se conservó el valor anterior.")
            return
        if opcion == 'v':
            if not preview_ok:
                print("No hay vista previa guardada para esta prueba.")
            else:
                try:
                    os.startfile(str(preview_path))
                except Exception as e:
                    print(f"No se pudo abrir la vista previa: {e}")
            continue
        if opcion == 'r':
            if not capturar_y_copiar_pantalla():
                print("❌ No se pudo recapturar; continúa con la captura anterior.")
            continue
        try:
            if tipo_parametro in ('OCR_INT', 'MERGE_INT'):
                nuevo = int(opcion)
                limite = (5, 100) if tipo_parametro == 'OCR_INT' else (0, 500)
                if not limite[0] <= nuevo <= limite[1]:
                    raise ValueError
            else:
                nuevo = float(opcion)
                if not 0.0 <= nuevo <= 1.0 or (tipo_parametro == 'YOLO' and nuevo == 0.0):
                    raise ValueError
            escribir_valor(nuevo)
        except ValueError:
            if tipo_parametro == 'OCR_INT':
                print("Escribe un entero entre 5 y 100, o elige s, r, v o q.")
            elif tipo_parametro == 'MERGE_INT':
                print("Escribe un entero entre 0 y 500 píxeles, o elige s, r, v o q.")
            else:
                print("Escribe un valor entre 0 y 1 (por ejemplo 0.04 o 0.75), o elige s, r, v o q.")


def copiar_prompt_chatbot():
    """Copia solo el bloque de prompt, sin la explicación ni el Markdown externo."""
    from pathlib import Path
    import re

    ruta_prompt = Path(__file__).resolve().parent / 'PROMPT_CHATBOT.md'
    try:
        contenido = ruta_prompt.read_text(encoding='utf-8')
        coincidencia = re.search(r'```text\s*\n(.*?)\n```', contenido, re.DOTALL)
        if not coincidencia:
            print("❌ No encontré el bloque de prompt delimitado por ```text en PROMPT_CHATBOT.md")
            return
        prompt = coincidencia.group(1).strip()
        pyperclip.copy(prompt)
        print(f"✅ Prompt copiado al portapapeles ({len(prompt)} caracteres).")
        print("   Se copió solo el bloque de instrucciones, sin el resto del archivo.")
        print("   Ya puedes pegarlo en el chatbot con Ctrl+V.")
    except FileNotFoundError:
        print(f"❌ No se encontró el archivo: {ruta_prompt}")
    except Exception as e:
        print(f"❌ No se pudo copiar el prompt: {e}")


def mostrar_menu():
    print("\n" + "=" * 60)
    print("🎯 SISTEMA AUTOMATIZADO (IDs + auto-scroll)")
    print("=" * 60)
    print("1. Validar coordenadas UI")
    print("2. Ejecutar automatización")
    print("3. Borrar coordenadas guardadas")
    print("4. Calibrar threshold del parser")
    print("5. Copiar prompt del chatbot al portapapeles")
    print("6. Verificar/calibrar escala de clics")
    print("7. Salir")
    print("🛑  Detener con Ctrl+Alt+P (aunque esta terminal no esté activa)")
    while True:
        op = input("\nOpción (1-7): ").strip()
        if op in '1234567':
            return op

def main():
    global FLUJO_ACTUAL, DOS_MONITORES
    iniciar_monitor_detencion()
    print("El detector se carga al calibrar o iniciar una ejecución. Florence-2 es opcional y está desactivado por defecto.\n")

    # Intentar cargar coordenadas persistidas
    if cargar_coordenadas_json():
        print(f"✅ Coordenadas cargadas desde {COORDENADAS_FILE}:")
        for k, v in coordenadas.items():
            print(f"   {k}: {v}")
        if coordenadas.get('CALIBRACION_CLICKS'):
            print("   ↳ calibración de clics activa (opción 6 para cambiarla)")
        print()
    else:
        print(f"⚠️ No hay coordenadas en {COORDENADAS_FILE} o están incompletas.")
        print("   Usa la opción 1 para validarlas (solo la primera vez).\n")

    while True:
        op = mostrar_menu()
        if op == '1':
            if input("   ¿Sobrescribir coordenadas actuales? (s/n): ").strip().lower() == 's':
                validar_coordenadas_completas()
        elif op == '2':
            print("\nTipo de cuestionario:")
            print("1. SmartBook (el script elige prioridad y pulsa Next)")
            print("2. Quiz (responde y avanza; al final se detiene sin enviar)")
            print("3. Assignments (interacción flexible y reanálisis por turno)")
            tipo_flujo = input("Elige 1, 2 o 3: ").strip()
            if tipo_flujo not in ('1', '2', '3'):
                print("❌ Opción inválida")
                continue
            FLUJO_ACTUAL = {
                '1': 'SMARTBOOK',
                '2': 'QUIZ',
                '3': 'ASSIGNMENTS',
            }[tipo_flujo]
            requeridas = COORDENADAS_BASE + (
                COORDENADAS_PRIORIDAD if FLUJO_ACTUAL == 'SMARTBOOK' else [])
            faltantes = [k for k in requeridas if not coordenadas.get(k)]
            if faltantes:
                print(f"❌ Faltan coordenadas: {', '.join(faltantes)}. Usa la opción 1 primero.")
                continue
            respuesta_monitores = input(
                "¿Usas 2 monitores? (S/n, predeterminado: sí): "
            ).strip().lower()
            DOS_MONITORES = respuesta_monitores not in ('n', 'no')
            if not DOS_MONITORES:
                print("ℹ️ Un monitor: Alt+Tab alternará cuestionario y chatbot. "
                      "Deja el cuestionario delante antes de iniciar.")
            usar_florence = input(
                "¿Activar Florence-2 para clasificar controles ambiguos? (s/N): "
            ).strip().lower() == 's'
            respuesta_paddle = input(
                "¿Usar PaddleOCR para leer texto? (S/n, predeterminado: sí): "
            ).strip().lower()
            usar_paddleocr = respuesta_paddle not in ('n', 'no')
            if usar_paddleocr and not inicializar_paddleocr():
                continue
            if not configurar_detector(usar_florence, usar_paddleocr):
                continue
            print("\n🚀 Iniciando en 5s...")
            time.sleep(5)
            automatizacion_completa()
            if COMPLETADO_FLAG:
                print(f"✅ {FLUJO_ACTUAL} completado; continúa el flujo posterior.")
                try:
                    flujo_post_finalizacion()
                except KeyboardInterrupt:
                    print("\n🛑 Detenido por el usuario")
            elif FINISHED_FLAG:
                print(f"✅ Ejecución de {FLUJO_ACTUAL} finalizada; regreso al menú.")
        elif op == '3':
            borrar_coordenadas_json()
        elif op == '5':
            copiar_prompt_chatbot()
        elif op == '4':
            calibrar_threshold()
        elif op == '6':
            calibrar_escala_clics()
        elif op == '7':
            print("👋 ¡Hasta luego!")
            break

if __name__ == "__main__":
    main()
