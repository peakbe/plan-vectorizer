import io
import json
import math
import os
import unicodedata
from datetime import date

from flask import Flask, jsonify, render_template, request, send_file
from reportlab.lib.pagesizes import A4, landscape
from reportlab.pdfgen import canvas

app = Flask(__name__)

# Photos de murs : 10 Mo maximum (évite de saturer la mémoire du serveur)
app.config['MAX_CONTENT_LENGTH'] = 10 * 1024 * 1024

MAX_OPENINGS = 20
MAX_PLAN_ITEMS = 2000
MAX_FLOORS = 20


@app.errorhandler(413)
def too_large(_err):
    return jsonify({'status': 'error', 'message': 'Fichier trop volumineux (10 Mo maximum).'}), 413


@app.route('/')
def index():
    return render_template('index.html')


# --------------------------------------------------------------------------
# Détection des ouvrants
# --------------------------------------------------------------------------

def _fallback_openings(wall_length: float):
    """Génère des ouvrants probables proportionnels à la longueur du mur (en cm)."""
    if wall_length < 120:
        return []
    if wall_length < 260:
        return [
            {
                "type": "porte",
                "position": round(wall_length * 0.5, 1),
                "width": min(80, round(wall_length * 0.4)),
            }
        ]
    return [
        {
            "type": "porte",
            "position": round(wall_length * 0.2, 1),
            "width": 90,
        },
        {
            "type": "fenetre",
            "position": round(wall_length * 0.6, 1),
            "width": 120,
        },
    ]


def _normalize_type(value):
    """'Fenêtre', 'window', 'door'... -> 'porte' | 'fenetre' | None."""
    if not isinstance(value, str):
        return None
    text = unicodedata.normalize('NFD', value.lower())
    text = ''.join(ch for ch in text if unicodedata.category(ch) != 'Mn').strip()
    if text in ('porte', 'door'):
        return 'porte'
    if text in ('fenetre', 'window'):
        return 'fenetre'
    return None


def _clean_openings(raw, wall_length: float):
    """Valide la réponse du modèle : types connus, nombres bornés à la longueur du mur."""
    cleaned = []
    if not isinstance(raw, list):
        return cleaned
    for item in raw[:MAX_OPENINGS]:
        if not isinstance(item, dict):
            continue
        kind = _normalize_type(item.get('type'))
        if kind is None:
            continue
        try:
            position = float(item.get('position', 0))
            width = float(item.get('width', 90 if kind == 'porte' else 120))
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(position) and math.isfinite(width)):
            continue
        width = max(30.0, min(width, wall_length))
        position = max(0.0, min(position, wall_length))
        cleaned.append({'type': kind, 'position': round(position, 1), 'width': round(width, 1)})
    return cleaned


@app.route('/api/detect-openings', methods=['POST'])
def detect_openings():
    """Détecte les ouvrants (portes/fenêtres) sur la photo d'un mur."""
    try:
        wall_length = float(request.form.get('wallLength', 300))
        if not math.isfinite(wall_length) or wall_length <= 0:
            wall_length = 300.0
    except (ValueError, TypeError):
        wall_length = 300.0

    photo_file = request.files.get('photo') or request.files.get('file')
    if not photo_file or not photo_file.filename:
        return jsonify({'status': 'error', 'message': 'Aucune image fournie.'}), 400

    mimetype = photo_file.mimetype or ''
    if not mimetype.startswith('image/'):
        return jsonify({'status': 'error', 'message': 'Le fichier doit être une image.'}), 400

    image_bytes = photo_file.read()
    if not image_bytes:
        return jsonify({'status': 'error', 'message': 'Fichier image vide.'}), 400

    api_key = os.environ.get('GEMINI_API_KEY')
    if api_key:
        try:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=api_key)
            prompt = (
                f"Analyse cette photo de mur d'une longueur de {wall_length} cm. "
                "Identifie les portes et fenêtres visibles. "
                "Réponds uniquement en JSON valide selon ce schéma : "
                '{"openings": [{"type": "porte" ou "fenetre", "position": <cm depuis le bord gauche>, "width": <largeur en cm>}]}'
            )
            response = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=[
                    types.Part.from_bytes(data=image_bytes, mime_type=mimetype),
                    prompt,
                ],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                ),
            )
            parsed = json.loads(response.text or '{}')
            raw = parsed.get("openings", []) if isinstance(parsed, dict) else []
            return jsonify({
                'status': 'success',
                'simulated': False,
                'openings': _clean_openings(raw, wall_length),
            })
        except Exception as exc:  # noqa: BLE001 - l'IA est optionnelle, on se replie
            app.logger.warning("Analyse Gemini indisponible, repli sur calcul proportionnel : %s", exc)

    # 'simulated' permet à l'interface de prévenir que ce n'est PAS une vraie détection
    return jsonify({
        'status': 'success',
        'simulated': True,
        'openings': _fallback_openings(wall_length),
    })


# --------------------------------------------------------------------------
# Export PDF vectoriel
# --------------------------------------------------------------------------

def _num(value, default=0.0):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _plan_bounds(walls, elements):
    xs, ys = [], []
    for w in walls:
        xs += [_num(w.get('x1')), _num(w.get('x2'))]
        ys += [_num(w.get('y1')), _num(w.get('y2'))]
    for el in elements:
        if el.get('type') == 'arrow':
            xs += [_num(el.get('x1')), _num(el.get('x2'))]
            ys += [_num(el.get('y1')), _num(el.get('y2'))]
        elif el.get('type') == 'circle':
            r = _num(el.get('r'))
            xs += [_num(el.get('x')) - r, _num(el.get('x')) + r]
            ys += [_num(el.get('y')) - r, _num(el.get('y')) + r]
        else:
            xs.append(_num(el.get('x')))
            ys.append(_num(el.get('y')))
            extent = max(_num(el.get('w')), _num(el.get('h')), _num(el.get('width')))
            xs.append(_num(el.get('x')) + extent)
            ys.append(_num(el.get('y')) + extent)
    if not xs:
        return 0, 0, 1000, 700
    return min(xs), min(ys), max(max(xs) - min(xs), 1), max(max(ys) - min(ys), 1)


def _draw_element(c, el, tx, ty, s):
    """Dessine un élément du plan. Repère local = repère SVG (y vers le bas), 1 unité = 1 cm."""
    kind = el.get('type')

    if kind == 'arrow':
        x1, y1, x2, y2 = tx(_num(el.get('x1'))), ty(_num(el.get('y1'))), tx(_num(el.get('x2'))), ty(_num(el.get('y2')))
        c.setStrokeColorRGB(0.86, 0.15, 0.15)
        c.setFillColorRGB(0.86, 0.15, 0.15)
        c.setLineWidth(1.2)
        c.line(x1, y1, x2, y2)
        angle = math.atan2(y2 - y1, x2 - x1)
        head = 8
        p = c.beginPath()
        p.moveTo(x2, y2)
        p.lineTo(x2 - head * math.cos(angle - 0.4), y2 - head * math.sin(angle - 0.4))
        p.lineTo(x2 - head * math.cos(angle + 0.4), y2 - head * math.sin(angle + 0.4))
        p.close()
        c.drawPath(p, stroke=0, fill=1)
        return

    if kind == 'circle':
        c.setStrokeColorRGB(0.86, 0.15, 0.15)
        c.setLineWidth(1.2)
        c.circle(tx(_num(el.get('x'))), ty(_num(el.get('y'))), _num(el.get('r')) * s, stroke=1, fill=0)
        return

    px, py = tx(_num(el.get('x'))), ty(_num(el.get('y')))
    rotation = _num(el.get('rotation'))

    if kind == 'text':
        c.saveState()
        c.translate(px, py)
        c.rotate(-rotation)
        c.setFillColorRGB(0.12, 0.16, 0.23)
        c.setFont("Helvetica-Bold", 8)
        c.drawCentredString(0, 0, str(el.get('text', ''))[:120])
        c.restoreState()
        return

    c.saveState()
    c.translate(px, py)
    c.rotate(-rotation)
    # y négatif pour retrouver l'orientation SVG (y vers le bas)
    c.scale(s * (_num(el.get('scaleX'), 1) or 1), -s * (_num(el.get('scaleY'), 1) or 1))
    hairline = 1.0 / s  # épaisseur constante à l'impression malgré la mise à l'échelle

    if kind in ('stairs', 'landing'):
        w, h = _num(el.get('w'), 100), _num(el.get('h'), 100)
        c.setStrokeColorRGB(0.06, 0.09, 0.18)
        c.setFillColorRGB(0.95, 0.96, 0.98 if kind == 'landing' else 1)
        c.setLineWidth(1.4 * hairline)
        c.rect(0, 0, w, h, stroke=1, fill=1)
        if kind == 'stairs':
            steps = max(4, round(h / 25))
            c.setLineWidth(0.7 * hairline)
            for i in range(1, steps):
                c.line(0, h / steps * i, w, h / steps * i)
    elif kind == 'door':
        w = _num(el.get('width'), 80)
        c.setStrokeColorRGB(0.15, 0.39, 0.92)
        c.setLineWidth(1.0 * hairline)
        c.line(0, 0, 0, -w)  # vantail
        k = 0.5523 * w
        c.setDash(3 * hairline, 3 * hairline)
        p = c.beginPath()
        p.moveTo(0, -w)
        p.curveTo(k, -w, w, -k, w, 0)
        c.drawPath(p, stroke=1, fill=0)
        c.setDash()
    elif kind == 'window':
        w = _num(el.get('width'), 100)
        c.setStrokeColorRGB(0.09, 0.64, 0.29)
        c.setFillColorRGB(0.9, 0.96, 0.92)
        c.setLineWidth(1.0 * hairline)
        c.rect(0, -4, w, 8, stroke=1, fill=1)
        c.line(0, 0, w, 0)
    c.restoreState()


def _clean_plan(raw_walls, raw_elements):
    walls = [w for w in (raw_walls if isinstance(raw_walls, list) else []) if isinstance(w, dict)][:MAX_PLAN_ITEMS]
    elements = [e for e in (raw_elements if isinstance(raw_elements, list) else []) if isinstance(e, dict)][:MAX_PLAN_ITEMS]
    return walls, elements


def _draw_plan_page(c, title, walls, elements, page_w, page_h):
    """Dessine une page de plan (un étage) sur le canvas reportlab."""
    # Fond papier + en-tête
    c.setFillColorRGB(0.98, 0.96, 0.93)
    c.rect(0, 0, page_w, page_h, fill=1, stroke=0)
    c.setFillColorRGB(0.06, 0.09, 0.18)
    c.setFont("Helvetica-Bold", 14)
    c.drawString(30, page_h - 32, "DOSSIER ARCHITECTURAL - PLAN DE PROJET")
    c.setFont("Helvetica", 9)

    # Cadre du plan et mise à l'échelle (1 unité du plan = 1 cm)
    frame_x, frame_y = 30, 40
    frame_w, frame_h = page_w - 60, page_h - 100
    c.setStrokeColorRGB(0.06, 0.09, 0.18)
    c.setLineWidth(1)
    c.rect(frame_x, frame_y, frame_w, frame_h, stroke=1, fill=0)

    min_x, min_y, span_x, span_y = _plan_bounds(walls, elements)
    pad = 24
    s = min((frame_w - 2 * pad) / span_x, (frame_h - 2 * pad) / span_y)  # points par cm
    off_x = frame_x + (frame_w - span_x * s) / 2
    off_top = frame_y + frame_h - (frame_h - span_y * s) / 2

    def tx(x):
        return off_x + (x - min_x) * s

    def ty(y):
        return off_top - (y - min_y) * s

    mm_per_cm = s * 25.4 / 72  # millimètres papier par cm réel
    denominator = max(1, round(10 / mm_per_cm / 5) * 5)
    c.drawString(30, page_h - 46, f"{title} | Échelle approximative 1:{denominator} | A4 vectoriel | {date.today():%d/%m/%Y}")

    # Murs
    c.setStrokeColorRGB(0.06, 0.09, 0.18)
    c.setLineCap(2)
    c.setLineWidth(max(2.0, 8 * s))
    for w in walls:
        c.line(tx(_num(w.get('x1'))), ty(_num(w.get('y1'))), tx(_num(w.get('x2'))), ty(_num(w.get('y2'))))
    c.setLineCap(0)

    # Cotes des murs
    c.setFont("Helvetica", 7)
    c.setFillColorRGB(0.81, 0.38, 0.27)
    for w in walls:
        mx = (tx(_num(w.get('x1'))) + tx(_num(w.get('x2')))) / 2
        my = (ty(_num(w.get('y1'))) + ty(_num(w.get('y2')))) / 2
        length = _num(w.get('length'), math.hypot(_num(w.get('x2')) - _num(w.get('x1')), _num(w.get('y2')) - _num(w.get('y1'))))
        c.drawCentredString(mx, my + 7, f"{round(length)} cm")

    for el in elements:
        _draw_element(c, el, tx, ty, s)

    # Légende : textes du plan (noms de pièces et surfaces)
    labels = [str(e.get('text')) for e in elements if e.get('type') == 'text' and e.get('text')]
    c.setFillColorRGB(0.06, 0.09, 0.18)
    c.setFont("Helvetica-Bold", 9)
    c.drawString(30, 24, "LÉGENDE")
    c.setFont("Helvetica", 8)
    c.drawString(85, 24, (" | ".join(labels) or "-")[:170])


@app.route('/api/export-pdf', methods=['POST'])
def export_pdf():
    """Génère un PDF A4 paysage vectoriel, une page par étage.
    Corps JSON : {"title": str, "floors": [{"name": str, "walls": [...], "elements": [...]}]}
    (l'ancien format {"walls": [...], "elements": [...]} reste accepté : un seul étage)."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'status': 'error', 'message': 'JSON {floors} ou {walls, elements} attendu.'}), 400

    raw_floors = data.get('floors')
    if not isinstance(raw_floors, list):
        raw_floors = [{'name': '', 'walls': data.get('walls'), 'elements': data.get('elements')}]

    pages = []
    for f in [f for f in raw_floors if isinstance(f, dict)][:MAX_FLOORS]:
        walls, elements = _clean_plan(f.get('walls'), f.get('elements'))
        if walls or elements:
            pages.append((str(f.get('name') or '')[:40], walls, elements))
    if not pages:
        return jsonify({'status': 'error', 'message': 'Le plan est vide.'}), 400

    title = str(data.get('title') or 'Plan de projet')[:80]

    buffer = io.BytesIO()
    page_w, page_h = landscape(A4)
    c = canvas.Canvas(buffer, pagesize=(page_w, page_h))
    c.setTitle(title)

    for name, walls, elements in pages:
        page_title = f"{title} | Étage : {name}" if name else title
        _draw_plan_page(c, page_title, walls, elements, page_w, page_h)
        c.showPage()

    c.save()
    buffer.seek(0)
    return send_file(buffer, mimetype='application/pdf', as_attachment=True, download_name="plan_architecte.pdf")


if __name__ == '__main__':
    # Développement local uniquement. En production : gunicorn app:app (voir Procfile)
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5000)), debug=False)
