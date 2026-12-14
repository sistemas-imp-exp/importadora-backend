"""
Control de resguardos por nota en Excel y PDF: lo mismo que la pestaña
"Control por nota" (con sus filtros de cliente, estado y búsqueda, sin
paginar). Un renglón amarillo por nota y producto y sus entregas debajo,
como la hoja de cada cliente del control del área.
"""
from datetime import date
from decimal import Decimal
from io import BytesIO
from xml.sax.saxutils import escape

from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from reportlab.lib import colors
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from .formatos import FORMATO_KG, kg
from .resguardos import resguardos, retiros_de, serializar_resguardo

COLUMNAS = [
    'NOTA', 'FECHA', 'TALLA / SALIDA DE CÁMARA', 'LOTE DE VENTA / NOTA', 'CLIENTE', 'PROVEEDOR · LOTE · CÁMARA',
    'MASTER', 'KILOS POR MASTER', 'RESGUARDO', 'SALIDA', 'SALDO EN KILOS', 'RETIRO',
]
ESTADOS = {'pendiente': 'Por entregar', 'entregado': 'Entregados', 'todos': 'Todos'}
AMARILLO = 'FFF2CC'


def _fecha(texto):
    return date.fromisoformat(texto)


def filas_control(params):
    """[(es_bloque, [valores])] en el orden de la pantalla; kilos como Decimal."""
    ventas, retiros = resguardos(params)
    ventas = list(ventas)
    por_venta = retiros_de(ventas, retiros)
    filas = []
    for venta in ventas:
        r = serializar_resguardo(venta, por_venta)
        for linea in r['lineas']:
            kilos = Decimal(linea['kilos_resguardo'])
            por_master = kilos / linea['cajas_resguardo'] if linea['cajas_resguardo'] else None
            pendiente = Decimal(linea['kilos_pendientes'])
            filas.append((True, [
                r['notas'], _fecha(r['fecha']), linea['producto'], r['folio_de_salida'] or 'Sin salida',
                r['cliente']['nombre'], '', linea['cajas_resguardo'], por_master, kilos, None, pendiente,
                'Por entregar' if pendiente > 0 else 'Terminado',
            ]))
            for retiro in r['retiros']:
                for l in retiro['lineas']:
                    if l['retiro_de'] != linea['id']:
                        continue
                    filas.append((False, [
                        '', _fecha(retiro['fecha']), retiro['folio_de_salida'] or '', retiro['notas'], '',
                        f"{l['proveedor']} · {l['lote_proveedor'] or 'sin lote'} · {l['camara']}",
                        l['cajas'], None, None, Decimal(l['kilos']), None,
                        retiro['folio_retiro'] + (' (ligada)' if retiro['entrega_ligada'] else ''),
                    ]))
    return filas


def descripcion_filtros(params, nombre_cliente=None):
    partes = [f"Estado: {ESTADOS.get(params.get('estado', 'pendiente'), 'Por entregar')}"]
    if nombre_cliente:
        partes.append(f'Cliente: {nombre_cliente}')
    if (params.get('busqueda') or '').strip():
        partes.append(f"Búsqueda: {params['busqueda'].strip()}")
    return ' · '.join(partes)


def _generado():
    return f"Generado el {timezone.localtime(timezone.now()).strftime('%d/%m/%Y %H:%M')}"


def construir_excel(filas, filtros):
    wb = Workbook()
    ws = wb.active
    ws.title = 'Resguardos'
    ws.append(['Control de resguardos por nota'])
    ws['A1'].font = Font(bold=True, size=13)
    ws.append([f'{filtros} · {_generado()}'])
    ws['A2'].font = Font(italic=True, color='808080')
    ws.append([])
    ws.append(COLUMNAS)
    delgado = Side(style='thin', color='999999')
    borde = Border(left=delgado, right=delgado, top=delgado, bottom=delgado)
    encabezado = PatternFill('solid', fgColor='4472C4')
    for celda in ws[4]:
        celda.font = Font(bold=True, color='FFFFFF')
        celda.fill = encabezado
        celda.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        celda.border = borde
    amarillo = PatternFill('solid', fgColor=AMARILLO)
    for es_bloque, valores in filas:
        ws.append([float(v) if isinstance(v, Decimal) else v for v in valores])
        fila = ws.max_row
        for col, celda in enumerate(ws[fila], start=1):
            celda.border = borde
            if isinstance(celda.value, str):
                celda.data_type = 's'
            if es_bloque:
                celda.fill = amarillo
                celda.font = Font(bold=col in (1, 3, 11))
        ws.cell(fila, 2).number_format = 'DD/MM/YYYY'
        for col in (8, 9, 10, 11):
            ws.cell(fila, col).number_format = FORMATO_KG
    if not filas:
        ws.append(['No hay resguardos con estos filtros.'])
    for col, ancho in zip('ABCDEFGHIJKL', (14, 12, 22, 18, 34, 42, 9, 11, 13, 13, 14, 16)):
        ws.column_dimensions[col].width = ancho
    ws.freeze_panes = 'A5'
    buffer = BytesIO()
    wb.save(buffer)
    return buffer


def construir_pdf(filas, filtros):
    buffer = BytesIO()
    documento = SimpleDocTemplate(
        buffer, pagesize=landscape(letter), leftMargin=1 * cm, rightMargin=1 * cm,
        topMargin=1 * cm, bottomMargin=1 * cm, title='Control de resguardos',
    )
    estilos = getSampleStyleSheet()
    celda = ParagraphStyle('celda', parent=estilos['Normal'], fontSize=7, leading=8.5)
    negrita = ParagraphStyle('celda_b', parent=celda, fontName='Helvetica-Bold')
    encabezado = ParagraphStyle('enc', parent=celda, fontName='Helvetica-Bold', textColor=colors.white, alignment=1)

    def texto(valor, estilo=celda):
        return Paragraph(escape(str(valor)), estilo) if valor not in (None, '') else ''

    datos = [[texto(c, encabezado) for c in COLUMNAS]]
    estilo_tabla = [
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#4472C4')),
        ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#999999')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('FONTSIZE', (0, 1), (-1, -1), 7),
        ('ALIGN', (6, 1), (10, -1), 'RIGHT'),
    ]
    for es_bloque, v in filas:
        datos.append([
            texto(v[0], negrita), v[1].strftime('%d/%m/%Y'), texto(v[2], negrita if es_bloque else celda),
            texto(v[3]), texto(v[4]), texto(v[5]), f'{v[6]:,}',
            kg(v[7]) if v[7] is not None else '', kg(v[8]) if v[8] is not None else '',
            kg(v[9]) if v[9] is not None else '', kg(v[10]) if v[10] is not None else '', texto(v[11]),
        ])
        if es_bloque:
            estilo_tabla.append(('BACKGROUND', (0, len(datos) - 1), (-1, len(datos) - 1), colors.HexColor('#' + AMARILLO)))
    if not filas:
        datos.append([texto('No hay resguardos con estos filtros.')] + [''] * (len(COLUMNAS) - 1))
    anchos = [1.9, 1.6, 2.5, 2.2, 3.6, 4.6, 1.2, 1.6, 1.8, 1.8, 1.9, 2.0]
    escala = (27.94 - 2) / sum(anchos)
    tabla = Table(datos, colWidths=[a * escala * cm for a in anchos], repeatRows=1)
    tabla.setStyle(TableStyle(estilo_tabla))
    documento.build([
        Paragraph('Control de resguardos por nota', estilos['Title']),
        Paragraph(escape(f'{filtros} · {_generado()}'), estilos['Normal']),
        Spacer(1, 0.3 * cm),
        tabla,
    ])
    buffer.seek(0)
    return buffer
